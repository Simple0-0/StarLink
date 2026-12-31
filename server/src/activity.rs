//! A private activity probe is never a delivery permit. Directory reads
//! recheck the visible page after I/O. Empty incoming reads only peek.
use crate::{
    App, delivery,
    error::Result,
    inspection::Connection as Link,
    registry::native::Host,
    store::records::{Environment, Session},
};
use rusqlite::Connection;
use serde_json::{Value, json};
use starlink_domain::wire::{now, sha};
use starlink_runtime::{
    Activity, InteractionKind, Snapshot,
    native::{ExistingConnection, Observation},
};
use std::{
    collections::HashMap,
    sync::Mutex,
    time::{Duration, Instant},
};
use tokio::sync::{Semaphore, watch};

#[derive(Clone, PartialEq, Eq, Hash)]
struct Key {
    session: i64,
    session_version: i64,
    environment: i64,
    version: i64,
    id: String,
    lease: Option<String>,
    connection: Option<(u16, i64, String)>,
}
struct Target {
    env: Environment,
    root: Option<String>,
    link: Option<Link>,
}
#[derive(Default)]
pub struct Page {
    queries: HashMap<Key, Target>,
    observed: HashMap<Key, Activity>,
}
type Waiting = watch::Receiver<Option<Activity>>;
#[derive(Default)]
struct Cache {
    values: HashMap<Key, (Instant, Activity)>,
    pending: HashMap<Key, Waiting>,
}
pub struct Observations {
    cache: Mutex<Cache>,
    capacity: Semaphore,
}
impl Observations {
    pub fn new() -> Self {
        Self {
            cache: Mutex::default(),
            capacity: Semaphore::new(6),
        }
    }
    fn cached(&self, k: &Key) -> Option<Activity> {
        self.cache
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .values
            .get(k)
            .filter(|t| t.0 > Instant::now())
            .map(|v| v.1)
    }
}
pub struct State {
    pub activity: Activity,
    snapshot: Option<Snapshot>,
    pub running: bool,
}
impl State {
    pub fn projection(&self, app: &App, e: &Environment) -> Value {
        let snapshot = self.snapshot.as_ref();
        let mut active = snapshot
            .map(|s| s.supported.iter().copied().collect::<Vec<_>>())
            .unwrap_or_default();
        let mut advertised = e
            .available(&app.drivers)
            .map(|c| c.interaction_kinds.iter().copied().collect::<Vec<_>>())
            .unwrap_or_default();
        active.sort();
        advertised.sort();
        json!({"active_interaction_kinds":active,"has_pending_server_request":snapshot.is_some_and(|s|s.has_pending_request),
            "pending_count":snapshot.map_or(0,|s|s.pending_count),"runtime_active":snapshot.is_some(),"static_interaction_kinds":advertised,
            "supports_mid_turn_now":snapshot.is_some_and(|s|s.can_append_now)})
    }
}

impl Page {
    pub fn needs_io(&self) -> bool {
        !self.queries.is_empty()
    }
    pub fn state(
        &mut self,
        app: &App,
        db: &Connection,
        s: &Session,
        e: &Environment,
        peek: bool,
    ) -> Result<State> {
        let mut state = State {
            activity: Activity::Unknown,
            snapshot: None,
            running: false,
        };
        if s.status != "active" || e.status != "active" || e.wakeup_mode != "sdk_driver" {
            return Ok(state);
        }
        let at = now();
        state.running = delivery::running(db, s.session_id, at)?;
        let Some(driver) = e.driver_kind_id().and_then(|k| app.drivers.native(k)) else {
            return Ok(state);
        };
        if let Some(snap) = driver.active_runtime(s.id()) {
            if !state.running
                || !crate::managed::owned(db, &snap.identity, at)?
                || snap.environment != e.agent_id
                || snap
                    .native_session
                    .as_ref()
                    .zip(s.external_session_id.as_ref())
                    .is_some_and(|(a, b)| a != b)
            {
                return Ok(state);
            }
            state.activity = match (
                snap.blocking.contains(&InteractionKind::Permission),
                snap.blocking.contains(&InteractionKind::UserInput),
            ) {
                (true, true) => Activity::WaitingInteraction,
                (true, false) => Activity::WaitingApproval,
                (false, true) => Activity::WaitingInput,
                _ if snap.busy() => Activity::Running,
                _ if !snap.inputs.is_empty() => Activity::Unknown,
                _ => Activity::Idle,
            };
            state.snapshot = Some(snap);
            return Ok(state);
        }
        if state.running {
            return Ok(state);
        }
        let Some(id) = s.external_session_id.as_ref() else {
            if !peek && s.active_lease_expires_at_ms.is_none_or(|v| v <= at) {
                state.activity = Activity::Idle;
            }
            return Ok(state);
        };
        let link = app.native.connection(s, at);
        let k = Key {
            session: s.session_id,
            session_version: s.version,
            environment: e.agent_id,
            version: e.version,
            id: id.clone(),
            lease: s.active_lease_id.clone(),
            connection: link.as_ref().map(|l| {
                (
                    l.port,
                    s.active_lease_expires_at_ms.unwrap_or_default(),
                    sha(&l.secret),
                )
            }),
        };
        if let Some(v) = self.observed.get(&k).copied().or_else(|| app.activity.cached(&k)) {
            state.activity = v
        } else if !peek {
            self.queries.insert(
                k,
                Target {
                    env: e.clone(),
                    root: s.workspace_root.clone(),
                    link,
                },
            );
        }
        Ok(state)
    }
    pub async fn collect(&mut self, app: &App) {
        let mut waits = vec![];
        let mut batches = HashMap::new();
        {
            let mut cache = app.activity.cache.lock().unwrap_or_else(|e| e.into_inner());
            cache.values.retain(|_, v| v.0 > Instant::now());
            for (k, t) in self.queries.drain() {
                if let Some((_, status)) = cache.values.get(&k) {
                    self.observed.insert(k, *status);
                    continue;
                }
                let wait = if let Some(rx) = cache.pending.get(&k) {
                    rx.clone()
                } else {
                    let (tx, rx) = watch::channel(None);
                    cache.pending.insert(k.clone(), rx.clone());
                    let group = (k.environment, k.version, t.link.as_ref().map(|_| k.session));
                    batches
                        .entry(group)
                        .or_insert_with(Vec::new)
                        .push((k.clone(), t, tx));
                    rx
                };
                waits.push((k, wait))
            }
        }
        let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
        for ((_, _, link), items) in batches {
            let owner = app.clone();
            app.tasks.spawn(async move {
                let io = async {
                    let _permit = owner.activity.capacity.acquire().await.ok()?;
                    let h = Host::open(&owner, &items.first()?.1.env).ok()?;
                    let targets = items
                        .iter()
                        .map(|(key, item, _)| Observation {
                            native_id: &key.id,
                            workspace: item.root.as_deref(),
                            connection: item.link.as_ref().map(|c| ExistingConnection {
                                active_lease_id: &c.lease,
                                native_id: &c.external,
                                port: c.port,
                                secret: &c.secret,
                            }),
                        })
                        .collect::<Vec<_>>();
                    h.driver.observe_execution(h.target(), &targets).await.ok()
                };
                let interval = Duration::from_secs(if link.is_some() { 2 } else { 5 });
                let results = tokio::select! {
                    _=owner.stop.cancelled()=>None,
                    res=tokio::time::timeout(interval,io)=>res.ok().flatten(),
                };
                let mut cache = owner.activity.cache.lock().unwrap_or_else(|e| e.into_inner());
                for (k, _, tx) in items {
                    let status = results
                        .as_ref()
                        .and_then(|m| m.get(&k.id))
                        .copied()
                        .unwrap_or(Activity::Unknown);
                    cache.pending.remove(&k);
                    if k.connection.is_none() {
                        cache
                            .values
                            .insert(k, (Instant::now() + Duration::from_secs(2), status));
                    }
                    tx.send_replace(Some(status));
                }
            });
        }
        for (k, mut rx) in waits {
            let value = tokio::time::timeout_at(deadline, rx.wait_for(Option::is_some))
                .await
                .ok()
                .and_then(|v| v.ok().and_then(|s| *s));
            self.observed.insert(k, value.unwrap_or(Activity::Unknown));
        }
    }
}
pub fn direct_peer(app: &App, db: &Connection, chat: i64, reader: i64) -> Result<Option<Activity>> {
    let mut st=db.prepare_cached("SELECT m.session_id FROM chat_member m JOIN chat c USING(chat_id) WHERE m.chat_id=? AND m.status='active' AND c.status='active' AND c.chat_kind='direct'")?;
    let ids = st
        .query_map([chat], |r| r.get::<_, i64>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    if ids.len() != 2 || !ids.contains(&reader) {
        return Ok(None);
    }
    let Some(id) = ids.into_iter().find(|v| *v != reader) else {
        return Ok(None);
    };
    let Some(s) = Session::find(db, id)?.filter(|s| s.discoverable && s.status == "active") else {
        return Ok(None);
    };
    let e = Environment::get(db, s.agent_id)?;
    let status = Page::default().state(app, db, &s, &e, true)?.activity;
    Ok((status != Activity::Unknown).then_some(status))
}
