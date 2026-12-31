//! Single scheduler. SQL owns every durable transition. Signals only cause an
//! earlier scan; a restart or missed signal never strands a queued delivery.
mod intent;
mod ownership;
pub use ownership::running;
mod page;
mod queue;
mod settlement;
use crate::{
    App,
    error::{Failure, Result},
    signals::Signal,
    store::{Db, records::Dispatch},
};
use rusqlite::params;
pub use settlement::startup;
use starlink_domain::{
    Code, Fault,
    diagnostic::sanitize,
    wire::{now, random_id},
};
use starlink_runtime::{
    Call, DispatchCallbacks, DriverKind, Evidence, Input, Outcome, RuntimeIdentity, StreamEvent, Submission,
    SubmitError, Target, http_push::Endpoint,
};
use std::{collections::BTreeSet, sync::Arc, time::Duration};
use tokio::{sync::broadcast, task::JoinSet};

const PARALLELISM: usize = 32;
const TICK: Duration = Duration::from_millis(250);
#[derive(Clone)]
struct Dispatcher {
    app: App,
    worker: String,
    pauses: ownership::Pauses,
}

fn fault(e: Failure) -> Fault {
    e.0
}

struct Callbacks {
    dispatcher: Dispatcher,
    // Full payload, launch token and attachments are needed only up to the
    // dispatch barrier. A warm process may outlive many message bodies.
    page: std::sync::Weak<queue::Claimed>,
    input: Input,
    number: i64,
    authority: Option<Arc<crate::managed::Authority>>,
}
impl Callbacks {
    fn db(&self) -> &Db {
        &self.dispatcher.app.db
    }
    fn pending_page(&self) -> starlink_domain::Result<Arc<queue::Claimed>> {
        self.page
            .upgrade()
            .ok_or_else(|| Fault::new(Code::DispatchYielded, "Reservation no longer pending."))
    }
    fn verify(&self, input: &Input) -> starlink_domain::Result<()> {
        if *input != self.input {
            return Err(Fault::new(Code::Conflict, "Input identity mismatch."));
        }
        Ok(())
    }
}

impl DispatchCallbacks for Callbacks {
    fn before_external_dispatch<'a>(&'a self, input: &'a Input) -> Call<'a, starlink_domain::Result<i64>> {
        Box::pin(async move {
            self.verify(input)?;
            let d = self.dispatcher.clone();
            let attempt = self.pending_page()?;
            self.db()
                .write(move |w| queue::barrier(w, &d.app, &attempt, &d.worker))
                .await
                .map_err(fault)?
                .ok_or_else(|| Fault::new(Code::DispatchYielded, "Delivery is no longer eligible."))
        })
    }
    fn on_session_bound<'a>(
        &'a self,
        input: &'a Input,
        external: &'a str,
    ) -> Call<'a, starlink_domain::Result<()>> {
        Box::pin(async move {
            self.verify(input)?;
            let worker = self.dispatcher.worker.clone();
            let id = external.to_owned();
            if let Some(authority) = self.authority.clone() {
                let input = self.input.clone();
                let number = self.number;
                let bound = self
                    .db()
                    .reserve_finish()
                    .execute(move |w| ownership::bind(w, &input, number, &authority, &id))
                    .await
                    .map_err(fault)?;
                if let Some(page) = self.page.upgrade()
                    && let Some(reservation) = &page.native
                    && reservation.bound.set(bound.clone()).is_err()
                    && reservation.bound.get() != Some(&bound)
                {
                    return Err(Fault::new(Code::Conflict, "Conflicting native identity."));
                }
                return Ok(());
            }
            let a = self.pending_page()?;
            self.db()
                .reserve_finish()
                .execute(move |w| settlement::bind_http(w, &worker, &a.input, &a.env, &id))
                .await
                .map_err(fault)
        })
    }
    fn on_stream_event<'a>(
        &'a self,
        input: &'a Input,
        event: StreamEvent,
    ) -> Call<'a, starlink_domain::Result<()>> {
        Box::pin(async move {
            self.verify(input)?;
            // Stream text is private. Never synthesize a collaboration message.
            if let StreamEvent::Error(e) = event {
                return Err(e);
            }
            Ok(())
        })
    }
    fn on_input_receipt<'a>(
        &'a self,
        input: &'a Input,
        proof: Evidence,
    ) -> Call<'a, starlink_domain::Result<bool>> {
        Box::pin(async move {
            let worker = self.dispatcher.worker.clone();
            let input = input.clone();
            self.db()
                .reserve_finish()
                .execute(move |w| settlement::evidence(w, &worker, &input, proof))
                .await
                .map_err(fault)
        })
    }
    fn on_execution_outcome<'a>(
        &'a self,
        mut outcome: Outcome,
    ) -> Call<'a, starlink_domain::Result<BTreeSet<String>>> {
        Box::pin(async move {
            let mut persisted = BTreeSet::new();
            if let Some(error) = outcome.error.as_mut() {
                error.message = sanitize(&error.message, &self.dispatcher.app.settings.secrets);
            }
            for id in std::mem::take(&mut outcome.settled_input_ids) {
                let worker = self.dispatcher.worker.clone();
                let item = Outcome {
                    subject: outcome.subject,
                    runtime: outcome.runtime.clone(),
                    settled_input_ids: [id].into(),
                    guarantee: outcome.guarantee,
                    external_session_id: outcome.external_session_id.clone(),
                    ack: outcome.ack.clone(),
                    error: outcome.error.clone(),
                    fatal_runtime_closed: outcome.fatal_runtime_closed,
                };
                match self
                    .db()
                    .reserve_finish()
                    .execute(move |w| settlement::outcome(w, &worker, &item))
                    .await
                {
                    Ok(batch) => persisted.extend(batch),
                    Err(e) => eprintln!("Input settlement deferred: {}", e.code.as_str()),
                }
            }
            Ok(persisted)
        })
    }
    fn on_runtime_closed<'a>(
        &'a self,
        runtime: &'a RuntimeIdentity,
        _reason: &'a str,
    ) -> Call<'a, starlink_domain::Result<()>> {
        Box::pin(async move {
            if self.input.runtime.as_ref() != Some(runtime) || runtime.worker != self.dispatcher.worker {
                return Err(Fault::new(Code::Conflict, "Runtime ownership mismatch."));
            }
            self.dispatcher.app.interactions.close(runtime);
            let r = runtime.clone();
            self.db()
                .reserve_finish()
                .execute(move |w| {
                    if !w.query_row(
                        "SELECT EXISTS(SELECT 1 FROM session_runtime_lease
                            WHERE session_id=? AND owner_worker_id=? AND runtime_instance_id=?
                            AND generation=? AND runtime_fingerprint=?)",
                        params![r.session.0, r.worker, r.instance, r.generation, r.fingerprint],
                        |r| r.get::<_, bool>(0),
                    )? {
                        return Err(Failure::conflict("Stale runtime."));
                    }
                    let unresolved = w
                        .prepare(
                            "SELECT * FROM delivery_task WHERE status='claimed'
                            AND claimed_by_runtime_id=? AND claimed_by_worker_id=?",
                        )?
                        .query_map(params![r.instance, r.worker], Dispatch::row)?
                        .collect::<rusqlite::Result<Vec<_>>>()?;
                    for task in unresolved {
                        if task.dispatch_phase == "dispatching" {
                            settlement::failed(
                                w,
                                &task,
                                "runtime_closed",
                                "delivery_outcome_unknown",
                                "Runtime closed before confirmation.",
                                false,
                            )?;
                        } else {
                            queue::unclaim(w, &task)?;
                        }
                    }
                    ownership::release(w, &r)
                })
                .await
                .map_err(fault)
        })
    }
}
impl Dispatcher {
    async fn failed(
        &self,
        a: &queue::Claimed,
        stage: &'static str,
        code: &'static str,
        why: &str,
        retry: bool,
    ) -> Result<()> {
        let detail = sanitize(why, &self.app.settings.secrets);
        let input = a.input.clone();
        let worker = self.worker.clone();
        let attempt = a.task.attempts;
        self.app
            .db
            .reserve_finish()
            .execute(move |w| {
                let Some(d) = Dispatch::find(w, &input.delivery_id)? else {
                    return Ok(());
                };
                if d.attempts != attempt || !queue::owns(&d, &worker, &input, w.at) {
                    return Ok(());
                }
                settlement::failed(w, &d, stage, code, &detail, retry)
            })
            .await
    }
    async fn extend(&self, claimed: &queue::Claimed) -> Result<bool> {
        let input = claimed.input.clone();
        let worker = self.worker.clone();
        let attempt = claimed.task.attempts;
        self.app
            .db
            .reserve_finish()
            .execute(move |w| {
                Ok(w.execute(
                    "UPDATE delivery_task SET lease_expires_at_ms=?1,version=version+1,updated_at_ms=?2
                        WHERE delivery_id=?3 AND input_uuid=?4 AND claimed_by_worker_id=?5
                        AND attempts=?6 AND lease_expires_at_ms>?2
                        AND status='claimed' AND claimed_by_runtime_id IS NULL",
                    params![
                        w.at + queue::LEASE_MS,
                        w.at,
                        input.delivery_id,
                        input.input_id,
                        worker,
                        attempt
                    ],
                )? == 1)
            })
            .await
    }
    async fn execute(&self, claim: queue::Claimed) -> Result<()> {
        let a = Arc::new(claim);
        let callbacks = Arc::new(Callbacks {
            dispatcher: self.clone(),
            page: Arc::downgrade(&a),
            input: a.input.clone(),
            number: a.task.attempts,
            authority: a.native.as_ref().map(|v| v.owner.clone()),
        });
        let source = page::source(&a.task)?;
        if a.native.is_some() {
            return self.native_input(&a, callbacks, source).await;
        }
        let endpoint: Endpoint = match serde_json::from_value(a.env.transport.clone()) {
            Ok(cfg) => cfg,
            Err(_) => {
                return self
                    .failed(
                        &a,
                        "driver_config",
                        "driver_error",
                        "Invalid HTTP transport.",
                        false,
                    )
                    .await;
            }
        };
        let driver = self
            .app
            .drivers
            .get(DriverKind::HttpPush)
            .ok_or_else(|| Failure::store("Unregistered HTTP driver."))?;
        let submit = Submission {
            input: &a.input,
            source,
            timing: a.body.timing,
            external_session_id: a.session.external_session_id.as_deref(),
            envelope: &a.body.envelope,
            text: &a.body.prompt,
        };
        let mut operation = driver.submit_input(submit, Target::Http(&endpoint), callbacks.clone());
        let result = loop {
            tokio::select! {
                result = &mut operation => break result,
                _ = tokio::time::sleep(Duration::from_millis((queue::LEASE_MS / 4) as u64)) => {
                    if !self.extend(&a).await? {
                        return Ok(());
                    }
                }
            }
        };
        match result {
            Ok(ack) => {
                if let Some(out) = ack.immediate_outcome {
                    let committed = callbacks.on_execution_outcome(out).await?;
                    if !committed.contains(&a.input.input_id) {
                        return Err(Failure::conflict("Late or uncommitted HTTP outcome."));
                    }
                }
                Ok(())
            }
            Err(SubmitError::Barrier(e)) if e.code == Code::DispatchYielded => Ok(()),
            Err(SubmitError::Barrier(e)) => {
                self.failed(
                    &a,
                    "delivery",
                    e.code.as_str(),
                    &e.message,
                    matches!(e.code, Code::RuntimeBusy | Code::PersistenceError),
                )
                .await
            }
            Err(SubmitError::Driver(e)) => {
                self.failed(&a, e.stage, "driver_error", &e.message, e.retryable)
                    .await
            }
        }
    }

    async fn claim(&self, plan: queue::Plan) -> Result<Option<queue::Claimed>> {
        let scheduler = self.clone();
        self.app
            .db
            .write(move |w| {
                if scheduler.app.stop.is_cancelled()
                    || scheduler.app.drivers.get(DriverKind::HttpPush).is_none()
                {
                    return Ok(None);
                }
                queue::claim(w, &scheduler.worker, plan, &scheduler.app)
            })
            .await
    }
    async fn scan(&self, after: &mut queue::Cursor, jobs: &mut JoinSet<Result<()>>) -> Result<Duration> {
        let capacity = PARALLELISM.saturating_sub(jobs.len());
        let cursor = *after;
        let scope = self.scope();
        let (expired, mut batch) = self
            .app
            .db
            .read(move |db| {
                let at = now();
                let expired = db
                    .prepare_cached(
                        "SELECT EXISTS(SELECT 1 FROM delivery_task
                        WHERE status='claimed' AND lease_expires_at_ms<=?1) OR EXISTS(SELECT 1 FROM session_runtime_lease r WHERE lease_expires_at_ms<=?1 AND NOT EXISTS(SELECT 1 FROM delivery_task d WHERE d.status='claimed' AND d.claimed_by_runtime_id=r.runtime_instance_id))",
                    )?
                    .query_row([at], |r| r.get::<_, bool>(0))?;
                let ready = queue::candidates(db, at, cursor, capacity, &scope)?;
                Ok((expired, ready))
            })
            .await?;
        if expired {
            self.app.db.write(settlement::reap).await?;
        }
        let mut progress = false;
        for (cursor, d) in batch.items.drain(..) {
            if self.app.stop.is_cancelled() {
                break;
            }
            *after = cursor;
            let plan = self.app.db.read(move |db| queue::preview(db, d)).await?;
            if let Some(id) = plan.probe_session() {
                let pending = self.pauses.probing(id);
                let scheduler = self.clone();
                jobs.spawn(async move {
                    let mut plan = plan;
                    let result = tokio::select! {
                        _=scheduler.app.stop.cancelled()=>return Ok(()),
                        checked=plan.verify(&scheduler.app)=>checked
                    };
                    if result.is_err() {
                        scheduler.pauses.defer(id);
                        return Ok(());
                    }
                    let claim = scheduler.claim(plan).await?;
                    if claim.is_none() {
                        scheduler.pauses.defer(id);
                    }
                    drop(pending);
                    if let Some(claim) = claim {
                        scheduler.execute(claim).await?;
                    }
                    Ok(())
                });
                progress = true;
                continue;
            }
            let claim = self.claim(plan).await?;
            if let Some(claim) = claim {
                let driver = self.clone();
                jobs.spawn(async move { driver.execute(claim).await });
                progress = true;
            }
        }
        if progress && jobs.len() < PARALLELISM {
            return Ok(Duration::from_millis(1));
        }
        Ok(batch
            .next_ms
            .map(|due| TICK.min(Duration::from_millis((due - now()).max(1) as u64)))
            .unwrap_or(TICK))
    }
    async fn run(self) {
        let mut inbox = self.app.db.subscribe();
        let mut jobs = JoinSet::new();
        let mut cursor = (0, 0);
        while !self.app.stop.is_cancelled() {
            let delay = match self.scan(&mut cursor, &mut jobs).await {
                Ok(d) => d,
                Err(err) => {
                    eprintln!("Dispatch scan: {}", err.code.as_str());
                    TICK
                }
            };
            let timer = tokio::time::sleep(delay);
            tokio::pin!(timer);
            loop {
                tokio::select! {
                    _ = self.app.stop.cancelled() => break,
                    _ = &mut timer => break,
                    Some(done) = jobs.join_next(), if !jobs.is_empty() => {
                        Self::observe(done);
                        break;
                    }
                    event = inbox.recv() => match event {
                        Ok(Signal::Delivery(_)) | Err(broadcast::error::RecvError::Lagged(_))
                            if jobs.len() < PARALLELISM => break,
                        Err(broadcast::error::RecvError::Closed) => break,
                        _ => {}
                    }
                }
            }
        }
        while let Some(done) = jobs.join_next().await {
            Self::observe(done);
        }
    }
    fn observe(done: std::result::Result<Result<()>, tokio::task::JoinError>) {
        match done {
            Ok(Ok(())) => (),
            Ok(Err(e)) => eprintln!("Dispatch worker: {}", e.code.as_str()),
            Err(_) => eprintln!("Dispatch worker aborted; claim retained for recovery"),
        }
    }
}

pub fn start(app: &App) -> Result<()> {
    if app.drivers.get(DriverKind::HttpPush).is_some() {
        let dispatcher = Dispatcher {
            app: app.clone(),
            worker: random_id("worker_", 10)?,
            pauses: ownership::Pauses::default(),
        };
        if app.settings.options.managed() {
            app.tasks.spawn(dispatcher.clone().maintain());
        }
        app.tasks.spawn(dispatcher.run());
    }
    Ok(())
}
#[cfg(test)]
mod tests;
