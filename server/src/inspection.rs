//! Control-plane inspection has no authority to start a native driver.
//! Keep a private external binding keyed to the actual enrolled lease.
use crate::{
    App,
    approval::decisions,
    auth::Actor,
    chat::text,
    error::{Failure, Result},
    registry::{environments, sessions},
    signals::Signal,
    store::records::{Approval, Environment, Session},
};
use rusqlite::params;
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    environment::{Definition, empty_catalog},
    wire::{Kind, canonical, fingerprint, now, random_id},
};
use std::collections::HashMap;
use std::sync::Mutex;
use tokio::sync::broadcast;

pub struct NativeAccess {
    connections: Mutex<HashMap<i64, Connection>>,
}
#[derive(Clone, PartialEq)]
pub struct Connection {
    pub lease: String,
    pub external: String,
    pub port: u16,
    pub secret: String,
}
impl NativeAccess {
    pub fn new() -> Result<Self> {
        Ok(Self {
            connections: Mutex::default(),
        })
    }
    pub fn links(&self) -> Vec<i64> {
        self.connections
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .keys()
            .copied()
            .collect()
    }
    pub fn connection(&self, s: &Session, at: i64) -> Option<Connection> {
        let lock = self.connections.lock().unwrap_or_else(|e| e.into_inner());
        lock.get(&s.session_id)
            .filter(|c| {
                s.active_lease_id.as_ref() == Some(&c.lease)
                    && s.active_lease_expires_at_ms.is_some_and(|t| t > at)
                    && s.external_session_id.as_ref() == Some(&c.external)
            })
            .cloned()
    }
    fn forget(&self, lease: &str) {
        self.connections
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .retain(|_, c| c.lease != lease);
    }
}

fn source_hash(app: &App, e: &Environment) -> String {
    let mut values = json!({});
    if let Some(key) = e.transport["credential_ref"].as_str()
        && let Some(v) = app.settings.secrets.get(key)
    {
        values[format!("__ssh_cred__:{key}")] = json!(v);
    }
    if let Some(map) = e
        .launch_spec
        .as_ref()
        .and_then(|l| l["env_secret_refs"].as_object())
    {
        for (k, reference) in map {
            if let Some(v) = reference.as_str().and_then(|k| app.settings.secrets.get(k)) {
                values[k] = json!(v);
            }
        }
    }
    fingerprint(&json!({
        "driver_kind": e.driver_kind,
        "driver_config": e.driver_config,
        "launch_spec": e.launch_spec,
        "transport": e.transport,
        "secret_env_sha256": (values!=json!({})).then(||fingerprint(&values))
    }))
}
async fn refresh(app: &App, id: i64, actor: Option<Actor>) -> Result<Value> {
    let owner = app.clone();
    let authority = actor.clone();
    let (e, hash) = app
        .db
        .read(move |db| {
            if let Some(a) = authority {
                a.recheck(db, now())?;
            }
            let e = Environment::get(db, id)?;
            let hash = source_hash(&owner, &e);
            Ok((e, hash))
        })
        .await?;
    let mut catalog = empty_catalog();
    catalog["source_agent_version"] = e.version.into();
    catalog["source_env_fingerprint"] = hash.clone().into();
    catalog["fetched_at_ms"] = now().into();
    catalog["refresh_id"] = random_id("mc_", 8)?.into();
    catalog["status"] = "unsupported".into();
    catalog["error"] = if e.wakeup_mode == "sdk_driver" {
        format!(
            "Driver '{}' does not support model catalog probing.",
            e.driver_kind
        )
    } else {
        format!(
            "wakeup_mode='{}' does not support model catalog probing.",
            e.wakeup_mode
        )
    }
    .into();
    if e.wakeup_mode == "sdk_driver"
        && e.available(&app.drivers)
            .is_some_and(|c| c.supports_model_listing)
    {
        let result = async {
            let host = crate::registry::native::Host::open(app, &e)?;
            tokio::select! {
                _=app.stop.cancelled()=>Err(Failure::closing()),
                result=host.driver.list_models(host.target())=>result.map_err(Failure::from),
            }
        }
        .await;
        use starlink_runtime::native::{Efforts, Models};
        match result {
            Ok(found @ (Models::Authoritative(..) | Models::Hint(..))) => {
                let (completeness, items, version) = match found {
                    Models::Hint(m, v) => ("hint", m, v),
                    Models::Authoritative(m, v) => ("authoritative", m, v),
                    Models::Unsupported => return Err(Failure::invalid("Model support changed.")),
                };
                catalog["status"] = "ok".into();
                catalog["completeness"] = completeness.into();
                catalog["error"] = Value::Null;
                catalog["probe_protocol_version"] = version.into();
                catalog["models"]=items.into_iter().map(|m|{
                    let (support,efforts)=match m.efforts{
                        Efforts::Known(e)=>("known_set",e),Efforts::Unsupported=>("unsupported",vec![]),Efforts::Unknown=>("unknown",vec![])
                    };
                    json!({"default_effort":m.default_effort,"display_name":m.name,"effort_support":support,
                    "is_default":m.is_default,"model_id":m.id,"resolved_model":m.resolved_model,"supported_efforts":efforts})
                }).collect::<Vec<_>>().into();
            }
            Ok(Models::Unsupported) => {}
            Err(e) if e.code == Code::ServiceShuttingDown => return Err(e),
            Err(e) => {
                catalog["status"] = "probe_failed".into();
                catalog["error"] =
                    starlink_domain::diagnostic::sanitize(&e.message, &app.settings.secrets).into();
            }
        }
        catalog["fetched_at_ms"] = now().into();
    }
    let owner = app.clone();
    app.db
        .write(move |w| {
            if let Some(a) = actor {
                a.recheck(w, w.at)?;
            }
            let current = Environment::get(w, id)?;
            if source_hash(&owner, &current) != hash
                || w.execute(
                    "UPDATE registered_agent SET model_catalog_json=?
                    WHERE agent_id=? AND version=?",
                    params![canonical(&catalog), id, current.version],
                )? != 1
            {
                return Err(Failure::conflict(
                    "Execution environment changed during model catalog probe.",
                ));
            }
            w.notify(Signal::Directory);
            Ok(json!({ "agent": Kind::Agent.reference(id,&current.name), "model_catalog": catalog }))
        })
        .await
}

pub fn refresh_listener(app: &App) {
    let mut events = app.db.subscribe();
    let service = app.clone();
    app.tasks.spawn(async move {
        loop {
            tokio::select! {
                _ = service.stop.cancelled() => break,
                event = events.recv() => match event {
                    Ok(Signal::RefreshModels(id)) => {
                        let owner=service.clone();
                        service.tasks.spawn(async move{
                            if let Err(e)=refresh(&owner,id,None).await{eprintln!("Approval catalog refresh failed: {}",e.code.as_str())}
                        });
                    }
                    Ok(Signal::Evict(lease, _)) => service.native.forget(&lease),
                    Err(broadcast::error::RecvError::Closed) => break,
                    _ => {}
                }
            }
        }
    });
}

fn connection_checks(
    app: &App,
    mode: &str,
    transport: &Value,
    driver: &str,
    launch: Option<&Value>,
    spec: impl FnOnce() -> Result<Definition>,
    include_folders: bool,
) -> Result<Probe> {
    let tk = text(transport, "kind")?;
    let mut checks = vec![
        json!({"detail":format!("wakeup_mode={mode}, transport={tk}, driver={driver}"),"ok":true,"step":"config_valid"}),
    ];
    if mode == "pull_only" {
        return Ok(Probe::Static(json!({
            "checks": checks,
            "probe_mode": "config_verified_only",
            "reachable": null,
            "summary": "Pull-only agent configuration is valid; live client connectivity is initiated by the external MCP client."
        })));
    }
    let http = mode == "http_push";
    let mut missing = vec![];
    for reference in [
        transport["signing_secret_ref"].as_str(),
        transport["credential_ref"].as_str(),
    ]
    .into_iter()
    .flatten()
    .chain(
        launch
            .and_then(|l| l["env_secret_refs"].as_object())
            .into_iter()
            .flat_map(|m| m.values().filter_map(Value::as_str)),
    ) {
        if !app.settings.secrets.contains_key(reference) && !missing.contains(&reference) {
            missing.push(reference);
        }
    }
    let complete = missing.is_empty();
    let detail = if !complete {
        format!("Missing MAM_SECRET_* reference(s): {}", missing.join(", "))
    } else if http {
        "All referenced signing secrets are loaded.".into()
    } else {
        "All referenced credentials and env_secret_refs are loaded.".into()
    };
    checks.push(json!({ "detail": detail, "ok": complete, "step": "secret_refs_present" }));
    if http {
        return Ok(Probe::Static(json!({
            "checks": checks,
            "probe_mode": "config_verified_only",
            "reachable": null,
            "summary": if complete{"HTTP Push configuration and signing secret references verified (live callback POST is not invoked during probe)."}
            else{"HTTP Push configuration is missing required signing secret reference(s)."}
        })));
    }
    if !complete {
        return Ok(Probe::Static(json!({
            "checks": checks,
            "probe_mode": "live_transport_probe",
            "reachable": false,
            "summary": format!("Missing required secret reference(s): {}.",missing.join(", "))
        })));
    }
    if !app.settings.options.managed() {
        return Ok(Probe::Static(transport_unavailable(
            tk,
            "live_transport_probe",
            checks,
        )));
    }
    let spec = spec()?;
    environments::policy(&app.settings.options, &spec)?;
    let dirs = if include_folders {
        spec.workspaces
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|v| v["path"].as_str().map(str::to_owned))
            .collect()
    } else {
        vec![]
    };
    Ok(Probe::Live {
        spec: Box::new(spec),
        dirs,
        checks,
        connection: true,
    })
}
fn transport_unavailable(tk: &str, mode: &str, mut checks: Vec<Value>) -> Value {
    checks.push(json!({
        "detail": format!("Managed runtime transport '{tk}' is not enabled in this server mode."),
        "ok": false,
        "step": "transport_registered"
    }));
    json!({
        "checks": checks,
        "probe_mode": mode,
        "reachable": false,
        "summary": format!("Transport '{tk}' is not enabled.")
    })
}

enum Probe {
    Static(Value),
    Live {
        spec: Box<Definition>,
        dirs: Vec<String>,
        checks: Vec<Value>,
        connection: bool,
    },
}
fn definition(e: &Environment) -> Result<Definition> {
    let mut v = e.detail(None);
    v["name"] = json!(e.name);
    Ok(Definition::parse(&v)?)
}
fn folders(app: &App, e: &Environment, dirs: Vec<String>, mut checks: Vec<Value>) -> Result<Probe> {
    if let Some(key) = e.transport["credential_ref"].as_str()
        && !app.settings.secrets.contains_key(key)
    {
        checks.push(json!({"step":"secret_refs_present","ok":false,"detail":format!("Missing MAM_SECRET_{key} SSH credential reference.")}));
        return Ok(Probe::Static(
            json!({"checks":checks,"probe_mode":"live_workspace_probe","reachable":false,"summary":"Missing required SSH credential reference."}),
        ));
    }
    if !app.settings.options.managed() {
        return Ok(Probe::Static(transport_unavailable(
            &e.transport_kind,
            "live_workspace_probe",
            checks,
        )));
    }
    let spec = definition(e)?;
    environments::policy(&app.settings.options, &spec)?;
    Ok(Probe::Live {
        spec: Box::new(spec),
        dirs,
        checks,
        connection: false,
    })
}
impl Probe {
    async fn execute(self, app: &App) -> Value {
        let (spec, dirs, mut checks, connection) = match self {
            Self::Static(v) => return v,
            Self::Live {
                spec,
                dirs,
                checks,
                connection,
            } => (spec, dirs, checks, connection),
        };
        let task = async {
            let env = starlink_runtime::native::Environment {
                id: 0,
                version: 0,
                host: &spec.driver,
                definition: &spec,
            };
            if connection {
                let added =
                    starlink_runtime::probe(env, &app.settings.secrets, app.settings.callback_port).await?;
                checks.extend(added.into_iter().map(|c| json!(c)));
            }
            if !dirs.is_empty() {
                let kind = serde_json::from_value(json!(spec.driver))?;
                let driver = app
                    .drivers
                    .native(kind)
                    .ok_or_else(|| Failure::invalid("Native transport unavailable."))?;
                let added = driver.probe_directories(env, &dirs).await?;
                checks.extend(added.into_iter().map(|c| json!(c)));
            }
            Ok::<(), Failure>(())
        };
        let result = tokio::select! {
            _=app.stop.cancelled()=>Err(Failure::closing()),
            result=task=>result
        };
        if let Err(err) = result {
            checks.push(
                json!({"step":if connection{"transport_probe"}else{"workspace_probe"},"ok":false,
            "detail":starlink_domain::diagnostic::sanitize(&err.message,&app.settings.secrets)}),
            );
        }
        let ok = checks.iter().all(|c| c["ok"] == true);
        json!({"checks":checks,"reachable":ok,"probe_mode":if connection{"live_transport_probe"}else{"live_workspace_probe"},
        "summary":match (connection,ok){
            (true,true)=>"All runtime connectivity and isolation checks passed.",
            (true,false)=>"One or more runtime probe checks failed.",
            (false,true)=>"All workspace directories exist on the target host.",
            (false,false)=>"One or more workspace directories are unavailable."
        }})
    }
}
fn session_probe(app: &App, s: &Session, e: &Environment) -> Result<Probe> {
    if e.wakeup_mode != "sdk_driver" {
        return Ok(Probe::Static(json!({
            "checks":[{"ok":true,"step":"workspace_not_applicable","detail":format!("wakeup_mode={} does not manage host workspace directories.",e.wakeup_mode)}],
            "probe_mode":"config_verified_only","reachable":null,"summary":"Non-sdk_driver sessions do not bind managed workspace directories."
        })));
    }
    match sessions::validate_folders(
        &app.settings.options,
        e,
        s.workspace_root.as_deref(),
        &s.additional_workspaces,
    ) {
        Ok((root, extra)) => folders(
            app,
            e,
            root.into_iter().chain(extra).collect(),
            vec![
                json!({"ok":true,"step":"workspace_policy_allowed","detail":"Primary and additional workspaces satisfy format and allowed_workspace_roots policy."}),
            ],
        ),
        Err(err) => Ok(Probe::Static(
            json!({"checks":[{"ok":false,"step":"workspace_policy_allowed","detail":err.message}],
            "probe_mode":"live_workspace_probe","reachable":false,"summary":"Session workspace configuration violated path or allowlist policy."}),
        )),
    }
}
fn draft(app: &App, db: &rusqlite::Connection, id: &str, raw: &Value) -> Result<(String, Probe)> {
    let req = Approval::get(db, id)?;
    let options = &app.settings.options;
    let (payload, probe) = match req.kind.as_str() {
        "register_agent" => {
            let v = decisions::final_register(raw)?;
            let e = Definition::parse(&v)?;
            environments::policy(options, &e)?;
            let view = connection_checks(
                app,
                &e.mode,
                &e.transport,
                &e.driver,
                e.launch.as_ref(),
                || Definition::parse(&v).map_err(Failure::from),
                true,
            )?;
            (v, view)
        }
        _ => {
            let e = Environment::get(
                db,
                req.target_agent_id
                    .ok_or_else(|| Failure::missing("Target environment no longer exists."))?,
            )?;
            let ssh = e.transport_kind == "ssh_process";
            let v = if req.original_payload["session_creation"].is_object() {
                if req.status != "pending"
                    || e.status != "active"
                    || req.expires_at_ms <= now()
                    || Some(e.version) != req.target_agent_version_at_submit
                {
                    return Err(Failure::conflict("Target changed since submission."));
                }
                if fingerprint(raw) != req.original_payload_sha256 {
                    return Err(Failure::invalid("Cannot modify a session creation request."));
                }
                for item in raw["session_creation"]["workspaces"]
                    .as_array()
                    .into_iter()
                    .flatten()
                {
                    environments::allowed_path(options, text(item, "path")?, ssh)?;
                }
                raw.clone()
            } else {
                let v = decisions::final_workspace(&e, raw)?;
                environments::allowed_path(options, text(&v, "workspace_path")?, ssh)?;
                v
            };
            let dirs = if let Some(entries) = v["session_creation"]["workspaces"].as_array() {
                entries
                    .iter()
                    .filter_map(|x| x["path"].as_str().map(str::to_owned))
                    .collect()
            } else {
                vec![text(&v, "workspace_path")?.to_owned()]
            };
            (v, folders(app, &e, dirs, vec![])?)
        }
    };
    Ok((fingerprint(&payload), probe))
}

pub async fn inspect(
    app: &App,
    actor: &Actor,
    method: &str,
    route: &str,
    path: Value,
    q: Value,
    body: Value,
) -> Result<Value> {
    actor.control()?;
    let actor = actor.clone();
    if route.ends_with("models/refresh") {
        return refresh(app, Kind::Agent.parse(text(&path, "agent_id")?)?, Some(actor)).await;
    }
    if route == "sessions/import" {
        return crate::registry::native::direct_import(app, &actor, &body).await;
    }
    if route == "agents/{agent_id}/conversations" {
        let id = Kind::Agent.parse(text(&path, "agent_id")?)?;
        let e = app.db.read(move |db| Environment::get(db, id)).await?;
        return crate::registry::native::inspect(app, &actor, e, &q).await;
    }
    if route.ends_with("/probe-draft") {
        let request_id = text(&path, "request_id")?.to_owned();
        let caller = actor.clone();
        let import = app
            .db
            .read(move |db| {
                caller.recheck(db, now())?;
                let req = Approval::get(db, &request_id)?;
                if req.kind != "import_conversation" {
                    return Ok(None);
                }
                if req.status != "pending" || req.expires_at_ms <= now() {
                    return Err(Failure::conflict("Only live import requests can be reviewed."));
                }
                let env = decisions::import_environment(db, &req)?;
                Ok(Some((env, req.original_payload["external_session_id"].clone())))
            })
            .await?;
        if let Some((env, external)) = import {
            if body["draft_payload"].as_object().is_none_or(|o| !o.is_empty()) {
                return Err(Failure::invalid(
                    "Import lookup uses the immutable requested conversation ID only.",
                ));
            }
            let data = crate::registry::native::inspect(
                app,
                &actor,
                env,
                &json!({ "external_session_id": external }),
            )
            .await?;
            let item = data["conversations"]
                .get(0)
                .ok_or_else(|| Failure::missing("Native conversation unavailable under workspace policy."))?;
            return Ok(json!({
                "request_id": path["request_id"],
                "draft_sha256": item["workspace_revision"],
                "probe": {"reachable":true,"summary":"已核实原生对话记录。批准时会复核目录及当前身份。","conversation":item}
            }));
        }
    }
    if route.ends_with("/private-history") {
        let sid = Kind::Session.parse(text(&path, "session_id")?)?;
        let hide = app.settings.options.hide_direct_chats_in_control_plane;
        let check = move |db: &rusqlite::Connection| -> Result<(Session, Environment)> {
            actor.recheck(db, now())?;
            let s = Session::get(db, sid)?;
            if hide
                && db.query_row(
                    "SELECT EXISTS(SELECT 1 FROM chat_member m
                JOIN chat c USING(chat_id) WHERE m.session_id=?
                AND c.chat_kind='direct')",
                    [sid],
                    |r| r.get::<_, bool>(0),
                )?
            {
                return Err(Failure::new(
                    Code::DirectChatPrivacyProtected,
                    "Private execution history is protected because this AgentSession participates (or has participated) in a private DirectChat.",
                ));
            }
            let e = Environment::get(db, s.agent_id)?;
            Ok((s, e))
        };
        let (s, e) = app.db.read(check.clone()).await?;
        let reference = Kind::Session.reference(sid, &s.name);
        let Some(id) = s.external_session_id.as_deref() else {
            return Ok(json!({ "messages": [], "session": reference }));
        };
        let host = crate::registry::native::Host::open(app, &e)?;
        let limit = q["limit"].as_u64().unwrap_or(100) as usize;
        let list = host
            .driver
            .read_private_history(host.target(), id, s.workspace_root.as_deref(), limit)
            .await?;
        let (latest, env) = app.db.read(check).await?;
        if env.version != e.version || latest.version != s.version || latest.agent_id != s.agent_id {
            return Err(Failure::conflict("Native binding changed during inspection."));
        }
        return Ok(json!({ "messages": list, "session": reference }));
    }
    if route.ends_with("probe-draft") {
        let owner = app.clone();
        let request_id = text(&path, "request_id")?.to_owned();
        let check = actor.clone();
        let (digest, probe) = app
            .db
            .read(move |db| {
                check.recheck(db, now())?;
                draft(&owner, db, &request_id, &body["draft_payload"])
            })
            .await?;
        let view = probe.execute(app).await;
        app.db.read(move |db| actor.recheck(db, now())).await?;
        return Ok(json!({"probe":view,"request_id":path["request_id"],"draft_sha256":digest}));
    }
    if route.ends_with("/probe") {
        let owner = app.clone();
        let check = actor.clone();
        let (env, session, probe) = app
            .db
            .read(move |db| {
                check.recheck(db, now())?;
                if let Some(id) = path["session_id"].as_str() {
                    let s = Session::get(db, Kind::Session.parse(id)?)?;
                    let e = Environment::get(db, s.agent_id)?;
                    let active = session_probe(&owner, &s, &e)?;
                    Ok((e, Some(s), active))
                } else {
                    let e = Environment::get(db, Kind::Agent.parse(text(&path, "agent_id")?)?)?;
                    let active = connection_checks(
                        &owner,
                        &e.wakeup_mode,
                        &e.transport,
                        &e.driver_kind,
                        e.launch_spec.as_ref(),
                        || definition(&e),
                        false,
                    )?;
                    Ok((e, None, active))
                }
            })
            .await?;
        let mut view = probe.execute(app).await;
        app.db
            .read(move |db| {
                actor.recheck(db, now())?;
                if Environment::get(db, env.agent_id)?.version != env.version {
                    return Err(Failure::conflict("Probe environment changed."));
                }
                view["agent"] = Kind::Agent.reference(env.agent_id, &env.name);
                if let Some(s) = session {
                    if Session::get(db, s.session_id)?.version != s.version {
                        return Err(Failure::conflict("Session changed while probing."));
                    }
                    view["session"] = Kind::Session.reference(s.session_id, &s.name)
                }
                Ok(view)
            })
            .await
    } else {
        let app = app.clone();
        let route = route.to_owned();
        let put = method == "put";
        app.db
            .clone()
            .write(move |db| {
                actor.recheck(db, now())?;
                match route.as_str() {
                    "sessions/{session_id}/native-connection" => {
                        let id = Kind::Session.parse(text(&path, "session_id")?)?;
                        if !put {
                            app.native
                                .connections
                                .lock()
                                .map_err(|_| Failure::closing())?
                                .remove(&id);
                            return Ok(json!({}));
                        }
                        if !app.settings.options.managed() {
                            return Err(Failure::conflict("Delivery is disabled."));
                        }
                        let s = Session::find(db, id)?
                            .filter(|s| s.status == "active")
                            .ok_or_else(|| Failure::conflict("Select an active conversation."))?;
                        let e = Environment::get(db, s.agent_id)?;
                        if e.status != "active"
                            || e.transport_kind != "local_process"
                            || !matches!(e.driver_kind.as_str(), "codex" | "opencode")
                            || s.external_session_id.is_none()
                            || s.active_lease_id.is_none()
                            || s.active_lease_expires_at_ms.is_none_or(|x| x <= now())
                        {
                            return Err(Failure::conflict(
                                "An enrolled, online local Codex or OpenCode conversation is required.",
                            ));
                        }
                        if db.query_row(
                            "SELECT EXISTS(SELECT 1 FROM session_runtime_lease
                        WHERE session_id=?)",
                            [id],
                            |r| r.get::<_, bool>(0),
                        )? {
                            return Err(Failure::conflict("Cannot replace an in-flight connection."));
                        }
                        let conn = Connection {
                            lease: s.active_lease_id.unwrap(),
                            external: s.external_session_id.unwrap(),
                            port: body["port"]
                                .as_u64()
                                .filter(|n| (1..=65535).contains(n))
                                .ok_or_else(|| Failure::invalid("Invalid connection port."))?
                                as u16,
                            secret: text(&body, "secret")?.into(),
                        };
                        let mut active = app.native.connections.lock().map_err(|_| Failure::closing())?;
                        if active.get(&id).is_none_or(|old| {
                            old.lease != conn.lease
                                || old.external != conn.external
                                || old.port != conn.port
                                || !crate::auth::same(&old.secret, &conn.secret)
                        }) {
                            active.insert(id, conn);
                        }
                        Ok(json!({}))
                    }
                    _ => Err(Failure::missing("Unknown inspection method.")),
                }
            })
            .await
    }
}
