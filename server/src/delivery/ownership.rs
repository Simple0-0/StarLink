//! Generation ownership is committed with the frozen page, never inferred
//! from a PID or from a previously observed busy/idle display state.
use super::{
    Dispatcher,
    queue::{self, Claimed, LEASE_MS},
};
use crate::{
    App,
    auth::{self, TicketOrigin},
    error::{Failure, Result},
    inspection::Connection as Link,
    managed::{self, Authority},
    registry::{native::Host, native_owner, sessions},
    signals::Signal,
    store::{
        Write,
        records::{Dispatch, Environment, Session},
    },
};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use starlink_domain::wire::{fingerprint, native_id, random_id, token};
use starlink_runtime::{DriverKind, Registry, RuntimeIdentity, Snapshot, Timing};
use std::{
    collections::{HashMap, HashSet},
    sync::{Arc, Mutex, OnceLock},
    time::{Duration, Instant},
};

const TICKET_MS: i64 = 3_600_000;
const REFRESH_MS: i64 = 600_000;
pub struct Scan {
    pub managed: bool,
    pub blocked: Value,
    pub links: Value,
}
impl Scan {
    pub fn http() -> Self {
        Self {
            managed: false,
            blocked: json!([]),
            links: json!([]),
        }
    }
}
#[derive(Clone, Default)]
pub struct Pauses(Arc<Mutex<HashMap<i64, Option<Instant>>>>);
pub struct Probing {
    sid: i64,
    pauses: Pauses,
}
impl Drop for Probing {
    fn drop(&mut self) {
        let mut slots = self.pauses.0.lock().unwrap_or_else(|e| e.into_inner());
        if slots.get(&self.sid) == Some(&None) {
            slots.remove(&self.sid);
        }
    }
}
impl Pauses {
    pub fn probing(&self, sid: i64) -> Probing {
        self.0.lock().unwrap_or_else(|e| e.into_inner()).insert(sid, None);
        Probing {
            sid,
            pauses: self.clone(),
        }
    }
    pub fn defer(&self, sid: i64) {
        self.0
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .insert(sid, Some(Instant::now() + Duration::from_secs(1)));
    }
    fn blocked(&self) -> Vec<i64> {
        let mut until = self.0.lock().unwrap_or_else(|e| e.into_inner());
        until.retain(|_, t| t.is_none_or(|at| at > Instant::now()));
        until.keys().copied().collect()
    }
}
pub fn snapshots(drivers: &Registry) -> Vec<(DriverKind, Snapshot)> {
    drivers
        .kinds()
        .filter_map(|k| drivers.native(k).map(|d| (k, d)))
        .flat_map(|(k, d)| d.snapshots(None).into_iter().map(move |s| (k, s)))
        .collect()
}
fn desired(s: &Session, e: &Environment) -> String {
    fingerprint(&json!([
        managed::environment_key(e),
        s.config_version,
        s.workspace_root,
        s.additional_workspaces,
        s.runtime_config,
        s.model
    ]))
}
pub struct Reservation {
    pub owner: Arc<Authority>,
    pub secret: Option<String>,
    pub link: Option<Link>,
    pub bound: OnceLock<String>,
}
impl Reservation {
    pub fn valid(&self, db: &Connection, app: &App, s: &Session, e: &Environment, at: i64) -> Result<bool> {
        let current = app.native.connection(s, at);
        if desired(s, e) != self.owner.runtime.fingerprint
            || current != self.link
            || s.active_lease_id.is_some()
                && s.active_lease_expires_at_ms.is_some_and(|t| t > at)
                && current.is_none()
        {
            return Ok(false);
        }
        self.owner.check(db)?;
        Ok(true)
    }
    pub fn activate(&self, w: &mut Write<'_>) -> Result<()> {
        let r = &self.owner.runtime;
        if w.execute("UPDATE session_runtime_lease SET state='active',last_activity_at_ms=?1,updated_at_ms=?1,lease_expires_at_ms=?2
            WHERE session_id=?3 AND runtime_instance_id=?4 AND owner_worker_id=?5 AND generation=?6 AND lease_expires_at_ms>?1 AND state!='closing'",
            params![w.at,w.at+LEASE_MS,r.session.0,r.instance,r.worker,r.generation])?!=1{return Err(Failure::conflict("Native ownership lost."))}
        w.notify(Signal::Directory);
        Ok(())
    }
}

fn live_ticket(db: &Connection, r: &RuntimeIdentity, at: i64) -> Result<Option<(String, i64)>> {
    Ok(db.query_row("SELECT ticket_id,expires_at_ms FROM access_ticket
        WHERE issued_by_runtime_id=? AND session_id=? AND status='active' AND ticket_origin='managed_runtime' AND expires_at_ms>?",
        params![r.instance,r.session.0,at],|v|Ok((v.get(0)?,v.get(1)?))).optional()?)
}
fn count(db: &Connection, id: i64, at: i64) -> Result<i64> {
    Ok(db.query_row("SELECT count(*) FROM session_runtime_lease r JOIN agent_session s USING(session_id) WHERE s.agent_id=? AND r.lease_expires_at_ms>?",params![id,at],|r|r.get(0))?)
}
pub fn running(db: &Connection, sid: i64, at: i64) -> Result<bool> {
    Ok(db.query_row("SELECT EXISTS(SELECT 1 FROM session_runtime_lease WHERE session_id=? AND state!='closing' AND lease_expires_at_ms>?)",params![sid,at],|r|r.get(0))?)
}
pub fn reserve(
    w: &mut Write<'_>,
    app: &App,
    worker: &str,
    s: &Session,
    e: &Environment,
    task: &Dispatch,
    timing: Timing,
) -> Result<Option<Reservation>> {
    let host = Host::open(app, e)?;
    let _ = sessions::runtime_config(e, &s.runtime_config)?;
    sessions::validate_folders(
        &app.settings.options,
        e,
        s.workspace_root.as_deref(),
        &s.additional_workspaces,
    )?;
    let link = app.native.connection(s, w.at);
    if s.active_lease_id.is_some() && s.active_lease_expires_at_ms.is_some_and(|t| t > w.at) && link.is_none()
    {
        return Ok(None);
    }
    let key = desired(s, e);
    let claimed = w.query_row(
        "SELECT count(*) FROM delivery_task WHERE target_session_id=? AND status='claimed'",
        [s.session_id],
        |row| row.get::<_, i64>(0),
    )? as usize;
    if let Some(snap) = host.driver.active_runtime(s.id()) {
        let rt = &snap.identity;
        if link.is_some()
            || snap.starting
            || rt.worker != worker
            || rt.fingerprint != key
            || snap.native_session != s.external_session_id
            || !managed::owned(w, rt, w.at)?
        {
            return Ok(None);
        }
        let Some((ticket, _)) = live_ticket(w, rt, w.at)? else {
            return Ok(None);
        };
        if snap.busy() || claimed > 0 {
            if task.delivery_kind != "chat_messages"
                || timing == Timing::Later
                || !snap.can_append_now
                || claimed.max(snap.inputs.len()) >= host.driver.capabilities().max_in_flight_inputs.min(16)
            {
                return Ok(None);
            }
            if w.query_row("SELECT EXISTS(SELECT 1 FROM delivery_task WHERE target_session_id=? AND delivery_id<>?
                AND delivery_timing='later' AND created_at_ms<=? AND status IN ('pending','retry_wait') AND coalesce(available_at_ms,0)<=?)",
                params![s.session_id,task.delivery_id,task.created_at_ms,w.at],|r|r.get::<_,bool>(0))?{return Ok(None)}
        }
        return Ok(Some(Reservation {
            owner: Authority::capture(rt, &ticket, e, s),
            secret: None,
            link: None,
            bound: OnceLock::new(),
        }));
    }
    if claimed != 0 {
        return Ok(None);
    }
    let old=w.query_row("SELECT generation,lease_expires_at_ms,runtime_instance_id FROM session_runtime_lease WHERE session_id=?",[s.session_id],
        |v|Ok((v.get::<_,i64>(0)?,v.get::<_,i64>(1)?,v.get::<_,String>(2)?))).optional()?;
    if old.as_ref().is_some_and(|v| v.1 > w.at) {
        return Ok(None);
    }
    if let Some(cap) = e.max_live_sessions
        && count(w, e.agent_id, w.at)? >= cap
    {
        return Ok(None);
    }
    if let Some(native) = &s.external_session_id {
        let ns = e.host().ok_or_else(queue::invalid)?;
        let owner = native_owner(w, &ns, native, w.at)?;
        if !owner.is_some_and(|row| row.id() == s.id()) {
            return Ok(None);
        }
    }
    let rt = RuntimeIdentity {
        session: s.id(),
        instance: random_id("rt_", 10)?,
        worker: worker.into(),
        generation: old.as_ref().map_or(1, |v| v.0 + 1),
        fingerprint: key,
    };
    let at = w.at;
    if let Some((_, _, id)) = old {
        auth::revoke_tickets(w, "issued_by_runtime_id=?2", params![at, id])?;
        w.execute("DELETE FROM session_runtime_lease WHERE session_id=? AND runtime_instance_id=? AND lease_expires_at_ms<=?",params![s.session_id,id,at])?;
    }
    w.execute("INSERT INTO session_runtime_lease(session_id,runtime_instance_id,owner_worker_id,state,runtime_fingerprint,lease_expires_at_ms,generation,last_activity_at_ms,created_at_ms,updated_at_ms)
        VALUES(?1,?2,?3,'starting',?4,?5,?6,?7,?7,?7)",params![s.session_id,rt.instance,worker,rt.fingerprint,at+LEASE_MS,rt.generation,at])?;
    let (ticket, secret) = auth::new_ticket(
        w,
        s.id(),
        TicketOrigin::Managed {
            worker,
            instance: &rt.instance,
        },
        Some(at + TICKET_MS),
    )?;
    w.notify(Signal::Directory);
    Ok(Some(Reservation {
        owner: Authority::capture(&rt, &ticket, e, s),
        secret: Some(secret),
        link,
        bound: OnceLock::new(),
    }))
}

pub fn bind(
    w: &mut Write<'_>,
    input: &starlink_runtime::Input,
    number: i64,
    owner: &Authority,
    external: &str,
) -> Result<String> {
    let r = &owner.runtime;
    owner.check(w)?;
    let d = Dispatch::get(w, &input.delivery_id)?;
    if !queue::owns(&d, &r.worker, input, w.at) || d.attempts != number {
        return Err(Failure::conflict("Delivery changed before binding."));
    }
    let env = Environment::get(w, owner.agent_id)?;
    let raw = token(external, "external_session_id", 255)?;
    let id = native_id(&env.driver_kind, raw);
    let s = Session::get(w, r.session.0)?;
    if s.external_session_id.as_ref() == Some(&id) {
        return Ok(id);
    }
    if s.binding_status != "unbound" || s.external_session_id.is_some() {
        return Err(Failure::conflict("Session already bound."));
    }
    let host = env.host().ok_or_else(queue::invalid)?;
    if native_owner(w, &host, &id, w.at)?.is_some_and(|other| other.id() != s.id()) {
        return Err(Failure::conflict(
            "Native conversation already has a different owner.",
        ));
    }
    if w.execute("UPDATE agent_session SET external_session_id=?,active_external_binding_key=?,binding_status='bound',version=version+1,updated_at_ms=?
        WHERE session_id=? AND binding_status='unbound' AND version=?",params![id,format!("{}:{id}",env.namespace()?),w.at,s.session_id,s.version])?!=1{
        return Err(Failure::conflict("Session changed when binding native conversation."))
    }
    w.notify(Signal::Directory);
    Ok(id)
}

pub fn release(w: &mut Write<'_>, r: &RuntimeIdentity) -> Result<()> {
    if w.execute("DELETE FROM session_runtime_lease WHERE session_id=? AND runtime_instance_id=? AND owner_worker_id=? AND generation=? AND runtime_fingerprint=?",
        params![r.session.0,r.instance,r.worker,r.generation,r.fingerprint])?==1{
        let at=w.at;auth::revoke_tickets(w,"issued_by_runtime_id=?2",params![at,r.instance])?;
        w.notify(Signal::Directory);
    }
    Ok(())
}
fn heartbeat(
    w: &mut Write<'_>,
    snap: &Snapshot,
    worker: &str,
    idle: Duration,
    pressure: &mut HashSet<i64>,
) -> Result<bool> {
    let r = &snap.identity;
    let at = w.at;
    if r.worker != worker || !managed::owned(w, r, at)? {
        return Ok(false);
    }
    let s = Session::get(w, r.session.0)?;
    let e = Environment::get(w, s.agent_id)?;
    let Some((tk, expires)) = live_ticket(w, r, at)? else {
        return Ok(false);
    };
    if s.status != "active" || e.status != "active" || s.agent_id != snap.environment {
        return Ok(false);
    }
    let busy = snap.busy()
        || !snap.inputs.is_empty()
        || w.query_row(
            "SELECT EXISTS(SELECT 1 FROM delivery_task WHERE status='claimed' AND claimed_by_runtime_id=?)",
            [&r.instance],
            |v| v.get::<_, bool>(0),
        )?;
    let matches = desired(&s, &e) == r.fingerprint;
    let evict = if !busy && pressure.contains(&e.agent_id) && e.max_live_sessions.is_some_and(|v| v > 0) {
        let needed=count(w,e.agent_id,at)? >= e.max_live_sessions.unwrap_or_default()&&
          w.query_row("SELECT EXISTS(SELECT 1 FROM delivery_task d JOIN agent_session s ON s.session_id=d.target_session_id
           WHERE d.status IN ('pending','retry_wait') AND s.agent_id=?1 AND s.status='active' AND coalesce(d.available_at_ms,0)<=?2
           AND s.session_id NOT IN (SELECT session_id FROM session_runtime_lease WHERE lease_expires_at_ms>?2)
           AND (s.active_lease_expires_at_ms IS NULL OR s.active_lease_expires_at_ms<=?2))",params![e.agent_id,at],|row|row.get::<_,bool>(0))?;
        if needed {
            pressure.remove(&e.agent_id);
        }
        needed
    } else {
        false
    };
    if !busy && (!matches || snap.last_activity.elapsed() >= idle || evict) {
        w.execute("UPDATE session_runtime_lease SET state='closing',updated_at_ms=? WHERE runtime_instance_id=? AND generation=?",params![at,r.instance,r.generation])?;
        return Ok(false);
    }
    w.execute("UPDATE session_runtime_lease SET state=?1,lease_expires_at_ms=?2,updated_at_ms=?3,
        last_activity_at_ms=CASE WHEN ?4 THEN ?3 ELSE last_activity_at_ms END WHERE runtime_instance_id=?5 AND generation=?6",
        params![if snap.starting{"starting"}else if busy{"active"}else{"idle"},at+LEASE_MS,at,busy,r.instance,r.generation])?;
    if busy {
        w.execute("UPDATE delivery_task SET lease_expires_at_ms=?1,version=version+1,updated_at_ms=?2 WHERE status='claimed'
            AND claimed_by_runtime_id=?3 AND claimed_by_worker_id=?4 AND lease_expires_at_ms>?2",params![at+LEASE_MS,at,r.instance,worker])?;
        if matches && expires - at <= REFRESH_MS {
            w.execute("UPDATE access_ticket SET expires_at_ms=?1,version=version+1,updated_at_ms=?2 WHERE ticket_id=?3 AND expires_at_ms>?2 AND status='active'",params![at+TICKET_MS,at,tk])?;
        }
    }
    Ok(true)
}
impl Dispatcher {
    pub fn scope(&self) -> Scan {
        if !self.app.settings.options.managed() {
            return Scan::http();
        }
        let mut blocked = self.pauses.blocked();
        for (_, s) in snapshots(&self.app.drivers) {
            if s.busy() && !s.can_append_now {
                blocked.push(s.identity.session.0)
            }
        }
        Scan {
            managed: true,
            blocked: json!(blocked),
            links: json!(self.app.native.links()),
        }
    }
    async fn refresh_owners(&self) -> Result<()> {
        let mut all = snapshots(&self.app.drivers);
        if all.is_empty() {
            return Ok(());
        }
        all.sort_by_key(|(_, s)| s.last_activity);
        let worker = self.worker.clone();
        let ttl = Duration::from_secs(self.app.settings.options.runtime_idle_ttl_seconds as u64);
        let close = self
            .app
            .db
            .reserve_finish()
            .execute(move |w| {
                let mut pressure = all.iter().map(|(_, s)| s.environment).collect();
                let mut close = vec![];
                for (k, s) in all {
                    if !heartbeat(w, &s, &worker, ttl, &mut pressure)? {
                        close.push((k, s.identity))
                    }
                }
                Ok(close)
            })
            .await?;
        for (kind, r) in close {
            self.app.interactions.close(&r);
            if let Some(driver) = self.app.drivers.native(kind) {
                driver.close_runtime(&r, "lease_change").await?;
            }
        }
        Ok(())
    }
    pub async fn maintain(self) {
        let mut events = self.app.db.subscribe();
        let mut tick = tokio::time::interval(Duration::from_secs(5));
        tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        loop {
            tokio::select! {
                _=self.app.stop.cancelled()=>break,
                _=tick.tick()=>{},
                change=events.recv()=>match change{
                    Ok(Signal::TicketsRevoked(_)|Signal::Directory)|Err(tokio::sync::broadcast::error::RecvError::Lagged(_))=>{},
                    Err(tokio::sync::broadcast::error::RecvError::Closed)=>break,
                    _=>continue
                }
            }
            if let Err(err) = self.refresh_owners().await {
                eprintln!("Runtime maintenance: {}", err.code.as_str());
            }
        }
        let mut groups = tokio::task::JoinSet::new();
        for kind in self.app.drivers.kinds().filter(|k| *k != DriverKind::HttpPush) {
            let drivers = self.app.drivers.clone();
            groups.spawn(async move {
                if let Some(driver) = drivers.native(kind) {
                    driver.close().await
                } else {
                    Ok(())
                }
            });
        }
        while let Some(result) = groups.join_next().await {
            if !matches!(result, Ok(Ok(()))) {
                eprintln!("Native process shutdown unconfirmed.");
            }
        }
    }
}

impl Dispatcher {
    pub(super) async fn native_input(
        &self,
        attempt: &Arc<Claimed>,
        events: Arc<super::Callbacks>,
        source: starlink_runtime::Source<'_>,
    ) -> Result<()> {
        use starlink_runtime::{
            DispatchCallbacks, Submission, SubmitError, Target,
            native::{ExistingConnection, Launch},
        };
        let r = attempt.native.as_ref().ok_or_else(queue::invalid)?;
        let s = &attempt.session;
        let host = Host::open(&self.app, &attempt.env)?;
        let dirs = serde_json::from_value::<Vec<String>>(s.additional_workspaces.clone())?;
        let launch = Launch {
            environment: host.target(),
            workspace: s.workspace_root.as_deref().ok_or_else(queue::invalid)?,
            additional_workspaces: &dirs,
            model: s.model.as_deref(),
            runtime_config: &s.runtime_config,
            endpoint: &self.app.settings.mcp_url,
            ticket: r.secret.as_deref().unwrap_or_default(),
            connection: r.link.as_ref().map(|l| ExistingConnection {
                active_lease_id: &l.lease,
                native_id: &l.external,
                port: l.port,
                secret: &l.secret,
            }),
            interactions: self.app.interactions.port(r.owner.clone()),
        };
        let submission = Submission {
            input: &attempt.input,
            source,
            timing: attempt.body.timing,
            external_session_id: s.external_session_id.as_deref(),
            envelope: &attempt.body.envelope,
            text: &attempt.body.prompt,
        };
        let submitted = host
            .driver
            .submit_input(submission, Target::Managed(&launch), events.clone())
            .await;
        let mut release = r.link.is_some();
        let runtime = r.owner.runtime.clone();
        let result = match submitted {
            Ok(ack) => {
                if let Some(outcome) = ack.immediate_outcome {
                    match events.on_execution_outcome(outcome).await {
                        Ok(done) if done.contains(&attempt.input.input_id) => Ok(()),
                        _ => {
                            self.failed(
                                attempt,
                                "native_receipt",
                                "delivery_outcome_unknown",
                                "Native queue accepted but local confirmation failed.",
                                false,
                            )
                            .await
                        }
                    }
                } else {
                    Ok(())
                }
            }
            Err(err) => {
                let (stage, reason, code, retry) = match err {
                    SubmitError::Barrier(e) => (
                        "native_dispatch",
                        e.message,
                        e.code,
                        matches!(
                            e.code,
                            starlink_domain::Code::RuntimeBusy
                                | starlink_domain::Code::PersistenceError
                                | starlink_domain::Code::DriverError
                        ),
                    ),
                    SubmitError::Driver(e) => (
                        e.stage,
                        e.message,
                        starlink_domain::Code::DriverError,
                        e.retryable,
                    ),
                };
                let yielded = code == starlink_domain::Code::DispatchYielded;
                if yielded {
                    self.pauses.defer(s.session_id)
                }
                let reason = starlink_domain::diagnostic::sanitize(&reason, &self.app.settings.secrets);
                let a = attempt.clone();
                let worker = self.worker.clone();
                let res = self
                    .app
                    .db
                    .reserve_finish()
                    .execute(move |w| {
                        let d = Dispatch::get(w, &a.task.delivery_id)?;
                        if d.attempts != a.task.attempts || !queue::owns(&d, &worker, &a.input, w.at) {
                            return Ok(());
                        }
                        if d.dispatch_phase == "dispatching" {
                            super::settlement::failed(
                                w,
                                &d,
                                stage,
                                "delivery_outcome_unknown",
                                "Native input not confirmed after publication.",
                                false,
                            )
                        } else if yielded {
                            queue::unclaim(w, &d)
                        } else {
                            super::settlement::failed(w, &d, stage, code.as_str(), &reason, retry)
                        }
                    })
                    .await;
                if r.secret.is_some()
                    && host
                        .driver
                        .active_runtime(s.id())
                        .is_none_or(|v| v.identity != runtime || v.starting)
                {
                    release = true;
                }
                res
            }
        };
        if release {
            self.app.interactions.close(&runtime);
            self.app
                .db
                .reserve_finish()
                .execute(move |w| self::release(w, &runtime))
                .await?;
        }
        result
    }
}
