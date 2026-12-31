//! One serialized input owner per session. Its inbox contains reservations,
//! not acknowledgements. Only the durable callbacks retire in-flight IDs.
pub(crate) mod acp;
pub(crate) mod codex;
mod events;
mod executor;
pub(crate) mod rpc;

use crate::{
    host::{Host, Secrets},
    interaction::InteractionPort,
    native::*,
    process::driver,
    *,
};
use serde_json::{Value, json};
use starlink_domain::{Code, Fault, Result, wire::SessionId};
use std::{
    collections::{BTreeSet, HashMap},
    sync::{Arc, Mutex, MutexGuard},
    time::{Duration, Instant},
};
use tokio::sync::{mpsc, oneshot};
use tokio_util::sync::CancellationToken;

const NATIVE: [DriverKind; 6] = [
    DriverKind::ClaudeCode,
    DriverKind::Codex,
    DriverKind::AntigravityCli,
    DriverKind::Opencode,
    DriverKind::GrokBuild,
    DriverKind::DeepseekHarness,
];

pub fn native_drivers(
    secrets: Arc<Secrets>,
    port: Option<u16>,
    shutdown: CancellationToken,
) -> Vec<Registration> {
    NATIVE
        .into_iter()
        .map(|kind| {
            let mid = matches!(kind, DriverKind::ClaudeCode | DriverKind::Codex);
            let mut interactions = BTreeSet::from([InteractionKind::Permission]);
            if mid || kind == DriverKind::AntigravityCli {
                interactions.insert(InteractionKind::UserInput);
            }
            Registration::Native(Arc::new(Adapter {
                kind,
                port,
                secrets: secrets.clone(),
                live: Arc::default(),
                shutdown: shutdown.clone(),
                caps: Capabilities {
                    supports_mid_turn_input: mid,
                    supports_warm_process: true,
                    max_in_flight_inputs: if mid { 16 } else { 1 },
                    supports_concurrent_executors: false,
                    delivery_guarantee: Guarantee::ProcessStdinDispatched,
                    supports_model_listing: true,
                    supports_managed_execution: true,
                    interaction_kinds: interactions,
                },
            }))
        })
        .collect()
}

type Events = Arc<dyn DispatchCallbacks>;
type SubmitResult = std::result::Result<SubmitAck, SubmitError>;
struct Job {
    input: Input,
    events: Events,
    text: String,
    timing: Timing,
    admitted: oneshot::Sender<SubmitResult>,
}
struct Config {
    cwd: String,
    extra_dirs: Vec<String>,
    options: Value,
    bound: Option<String>,
    model: Option<String>,
}
struct Start {
    kind: DriverKind,
    config: Config,
    host: Host,
    endpoint: String,
    port: Option<u16>,
    ticket: String,
    interactions: Arc<dyn InteractionPort>,
    secrets: Arc<Secrets>,
}
type Owners = Arc<Mutex<HashMap<SessionId, Arc<Live>>>>;
fn lock<T>(value: &Mutex<T>) -> MutexGuard<'_, T> {
    value.lock().unwrap_or_else(|e| e.into_inner())
}
struct Live {
    snapshot: Mutex<Snapshot>,
    channel: mpsc::Sender<Job>,
    stop: CancellationToken,
    done: CancellationToken,
}
impl Live {
    fn snapshot(&self) -> Snapshot {
        let mut v = lock(&self.snapshot).clone();
        if self.stop.is_cancelled() {
            v.can_append_now = false;
            v.starting = true;
        }
        v
    }
    async fn close(&self) -> Result<()> {
        self.stop.cancel();
        tokio::time::timeout(Duration::from_secs(20), self.done.cancelled())
            .await
            .map_err(|_| driver("Owned runtime did not finish draining."))?;
        Ok(())
    }
}

struct Adapter {
    kind: DriverKind,
    port: Option<u16>,
    caps: Capabilities,
    secrets: Arc<Secrets>,
    live: Owners,
    shutdown: CancellationToken,
}
fn yield_now() -> SubmitError {
    SubmitError::Barrier(Fault::new(
        Code::DispatchYielded,
        "Native runtime cannot accept this input now.",
    ))
}
impl Adapter {
    fn host(&self, env: Environment<'_>) -> Result<Host> {
        Host::new(env.definition, &self.secrets)
    }
    fn offer(
        &self,
        submission: Submission<'_>,
        launch: &Launch<'_>,
        events: Events,
    ) -> std::result::Result<oneshot::Receiver<SubmitResult>, SubmitError> {
        let input = submission.input.clone();
        let identity = input
            .runtime
            .clone()
            .filter(|r| r.session == input.subject)
            .ok_or_else(yield_now)?;
        let (admitted, receipt) = oneshot::channel();
        let mut runtimes = lock(&self.live);
        if self.shutdown.is_cancelled() {
            return Err(yield_now());
        }
        let sid = input.subject;
        let bound = submission.external_session_id.map(str::to_owned);
        let job = Job {
            input,
            text: submission.text.to_owned(),
            timing: submission.timing,
            events,
            admitted,
        };
        if let Some(live) = runtimes.get(&sid) {
            let state = live.snapshot();
            if state.identity != identity
                || state.starting
                || state.native_session != bound
                || state.busy() && (!state.can_append_now || job.timing == Timing::Later)
                || state.inputs.len() >= self.caps.max_in_flight_inputs
            {
                return Err(yield_now());
            }
            live.channel.try_send(job).map_err(|_| yield_now())?;
            return Ok(receipt);
        }
        // A cold owner must have a freshly issued secret. A warm reservation
        // cannot silently replace an exited process using the old generation.
        if launch.ticket.is_empty() {
            return Err(yield_now());
        }
        let config = Config {
            cwd: launch.workspace.into(),
            extra_dirs: launch.additional_workspaces.to_vec(),
            options: launch.runtime_config.clone(),
            bound: bound.clone(),
            model: launch.model.map(str::to_owned),
        };
        let host = self.host(launch.environment).map_err(SubmitError::Barrier)?;
        let start = Start {
            host,
            config,
            kind: self.kind,
            port: self.port,
            endpoint: launch.endpoint.into(),
            ticket: launch.ticket.into(),
            interactions: launch.interactions.clone(),
            secrets: self.secrets.clone(),
        };
        let (channel, rx) = mpsc::channel(self.caps.max_in_flight_inputs);
        let snapshot = Snapshot {
            identity,
            environment: launch.environment.id,
            native_session: bound,
            inputs: BTreeSet::new(),
            turn_active: false,
            can_append_now: false,
            last_activity: Instant::now(),
            starting: true,
            has_pending_request: false,
            blocking: BTreeSet::new(),
            supported: if self.kind == DriverKind::Codex {
                BTreeSet::from([InteractionKind::Permission])
            } else {
                self.caps.interaction_kinds.clone()
            },
            pending_count: 0,
        };
        let live = Arc::new(Live {
            snapshot: Mutex::new(snapshot),
            channel,
            stop: self.shutdown.child_token(),
            done: CancellationToken::new(),
        });
        runtimes.insert(sid, live.clone());
        let owners = self.live.clone();
        tokio::spawn(async move {
            let task = tokio::spawn(executor::drive(start, job, live.clone(), rx));
            if task.await.is_err() {
                eprintln!("Native execution owner failed. Its generation is closed to new input.")
            }
            let mut map = lock(&owners);
            if map.get(&sid).is_some_and(|v| Arc::ptr_eq(v, &live)) {
                map.remove(&sid);
            }
            live.done.cancel();
        });
        Ok(receipt)
    }
    async fn close_matching(&self, f: impl Fn(&Snapshot) -> bool) -> Result<usize> {
        let selected = lock(&self.live)
            .values()
            .filter(|v| f(&v.snapshot()))
            .cloned()
            .collect::<Vec<_>>();
        for live in &selected {
            live.stop.cancel()
        }
        for live in &selected {
            live.close().await?
        }
        Ok(selected.len())
    }
}
impl Driver for Adapter {
    fn kind(&self) -> DriverKind {
        self.kind
    }
    fn capabilities(&self) -> &Capabilities {
        &self.caps
    }
    fn submit_input<'a>(
        &'a self,
        submission: Submission<'a>,
        target: Target<'a>,
        events: Events,
    ) -> Call<'a, SubmitResult> {
        Box::pin(async move {
            let Target::Managed(launch) = target else {
                return Err(SubmitError::Barrier(Fault::invalid("Expected native launch.")));
            };
            if let Some(connection) = &launch.connection {
                return crate::connected::submit(self.kind, connection, launch.workspace, submission, events)
                    .await;
            }
            let receipt = self.offer(submission, launch, events)?;
            receipt
                .await
                .map_err(|_| SubmitError::Barrier(driver("Native owner exited during submission.")))?
        })
    }
}

impl NativeDriver for Adapter {
    fn check_ownership<'a>(
        &'a self,
        env: Environment<'a>,
        id: &'a str,
        cwd: &'a str,
    ) -> Call<'a, Result<()>> {
        Box::pin(
            async move { crate::inventory::require_available(&self.host(env)?, self.kind, id, cwd).await },
        )
    }
    fn snapshots(&self, environment: Option<i64>) -> Vec<Snapshot> {
        lock(&self.live)
            .values()
            .map(|v| v.snapshot())
            .filter(|v| environment.is_none_or(|e| e == v.environment))
            .collect()
    }
    fn active_runtime(&self, sid: SessionId) -> Option<Snapshot> {
        lock(&self.live).get(&sid).map(|v| v.snapshot())
    }
    fn close_runtime<'a>(&'a self, identity: &'a RuntimeIdentity, _why: &'a str) -> Call<'a, Result<()>> {
        Box::pin(async move { self.close_matching(|v| &v.identity == identity).await.map(|_| ()) })
    }
    fn close_environment<'a>(&'a self, env: i64, _why: &'a str) -> Call<'a, Result<()>> {
        Box::pin(async move { self.close_matching(|v| v.environment == env).await.map(|_| ()) })
    }
    fn reap_idle(&self, idle: Duration) -> Call<'_, Result<usize>> {
        Box::pin(async move {
            self.close_matching(|v| !v.busy() && v.inputs.is_empty() && v.last_activity.elapsed() >= idle)
                .await
        })
    }
    fn close(&self) -> Call<'_, Result<()>> {
        Box::pin(async move { self.close_matching(|_| true).await.map(|_| ()) })
    }
    fn probe_directories<'a>(
        &'a self,
        env: Environment<'a>,
        dirs: &'a [String],
    ) -> Call<'a, Result<Vec<Check>>> {
        Box::pin(async move { self.host(env)?.directories(dirs).await })
    }
    fn list_models<'a>(&'a self, env: Environment<'a>) -> Call<'a, Result<Models>> {
        Box::pin(async move { crate::inventory::models(&self.host(env)?, self.kind).await })
    }
    fn list_conversations<'a>(
        &'a self,
        env: Environment<'a>,
        root: Option<&'a str>,
    ) -> Call<'a, Result<Vec<Conversation>>> {
        Box::pin(async move { crate::inventory::conversations(&self.host(env)?, self.kind, root).await })
    }
    fn resolve_conversation_workspace<'a>(
        &'a self,
        env: Environment<'a>,
        id: &'a str,
    ) -> Call<'a, Result<Conversation>> {
        Box::pin(async move { crate::inventory::resolve(&self.host(env)?, self.kind, id).await })
    }
    fn read_private_history<'a>(
        &'a self,
        env: Environment<'a>,
        id: &'a str,
        root: Option<&'a str>,
        limit: usize,
    ) -> Call<'a, Result<Vec<HistoryMessage>>> {
        Box::pin(async move { crate::inventory::history(&self.host(env)?, self.kind, id, root, limit).await })
    }
    fn observe_execution<'a>(
        &'a self,
        env: Environment<'a>,
        targets: &'a [Observation<'a>],
    ) -> Call<'a, Result<HashMap<String, Activity>>> {
        Box::pin(async move { crate::inventory::observe(&self.host(env)?, self.kind, targets).await })
    }
}
pub async fn probe(env: Environment<'_>, secrets: &Secrets, port: Option<u16>) -> Result<Vec<Check>> {
    Host::new(env.definition, secrets)?.probe(port).await
}
