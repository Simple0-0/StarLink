use crate::{
    App,
    auth::{Actor, revoke_tickets},
    chat::{operation, text},
    cli::Serve,
    command::Command,
    directory::limit,
    error::{Failure, Result},
    signals::Signal,
    store::{Write, records::Environment},
};
use rusqlite::params;
use serde_json::{Value, json};
use starlink_domain::{
    environment::{self, Definition},
    wire::{Kind, canonical, fold, now, workspace, workspace_key},
};

pub fn allowed_path(opt: &Serve, folder: &str, ssh: bool) -> Result<()> {
    let key = workspace_key(folder, ssh);
    let ok = opt
        .allowed_workspace_root
        .iter()
        .filter_map(|r| workspace(r, ssh).ok())
        .map(|root| workspace_key(&root, ssh))
        .any(|root| key == root || key.starts_with(&(root.trim_end_matches('/').to_string() + "/")));
    if !ok && !opt.allowed_workspace_root.is_empty() {
        return Err(Failure::denied("Workspace is outside allowed_workspace_roots."));
    }
    Ok(())
}

pub fn policy(opt: &Serve, spec: &Definition) -> Result<()> {
    let ssh = spec.transport["kind"] == "ssh_process";
    if let Some(l) = &spec.launch
        && !opt.allowed_launch_executable.is_empty()
    {
        let exe = l["command"][0]
            .as_str()
            .unwrap_or_default()
            .replace('\\', "/")
            .to_lowercase();
        let basename = exe.rsplit('/').next().unwrap_or_default();
        if !opt.allowed_launch_executable.iter().any(|s| {
            let s = s.replace('\\', "/").to_lowercase();
            s == basename || s == exe
        }) {
            return Err(Failure::denied(
                "Launch executable not permitted by allowed_launch_executables.",
            ));
        }
    }
    if ssh && !opt.allowed_ssh_host.is_empty() {
        let host = text(&spec.transport, "host")?;
        if !opt
            .allowed_ssh_host
            .iter()
            .any(|h| h.trim().eq_ignore_ascii_case(host))
        {
            return Err(Failure::denied("SSH host is outside allowed_ssh_hosts."));
        }
    }
    for entry in spec.workspaces.as_array().into_iter().flatten() {
        allowed_path(opt, text(entry, "path")?, ssh)?;
    }
    if let Some(s) = spec.callback.as_ref().and_then(|cb| cb["direct_url"].as_str()) {
        let url = url::Url::parse(s).map_err(|_| Failure::invalid("Invalid direct callback URL."))?;
        if url.scheme() != "https" && !environment::loopback(&url) {
            return Err(Failure::denied("Non-loopback direct URLs require HTTPS."));
        }
        if !opt.allowed_mcp_callback_url.is_empty()
            && !opt.allowed_mcp_callback_url.iter().any(|p| {
                let root = p.trim_end_matches('/');
                s.trim_end_matches('/') == root || s.starts_with(&(root.to_owned() + "/"))
            })
        {
            return Err(Failure::denied("Callback URL is not allowed."));
        }
    }
    Ok(())
}

pub fn register(w: &mut Write<'_>, options: &Serve, v: &Value) -> Result<Environment> {
    let spec = Definition::parse(v)?;
    policy(options, &spec)?;
    let id = w.allocate()?;
    let env = w.query_row(
        "INSERT INTO
            registered_agent(agent_id,name,description,status,wakeup_mode,driver_kind,transport_kind,transport_json,driver_config_json,
            launch_spec_json,mcp_callback_json,workspaces_json,workspaces_version,allowed_permission_modes_json,default_model,max_live_sessions,model_catalog_json,version,created_at_ms,updated_at_ms)
            VALUES(?,?,?,'active',?,?,?,?,?,?,?,?,0,?,?,?,?,0,?,?)
            RETURNING *",
        params![
            id,
            spec.name,
            spec.description,
            spec.mode,
            spec.driver,
            text(&spec.transport, "kind")?,
            canonical(&spec.transport),
            canonical(&spec.config),
            spec.launch.as_ref().map(canonical),
            spec.callback.as_ref().map(canonical),
            canonical(&spec.workspaces),
            canonical(&spec.modes),
            spec.model,
            spec.max_live,
            canonical(&environment::empty_catalog()),
            w.at,
            w.at
        ],
        Environment::row,
    )?;
    w.notify(Signal::Directory);
    Ok(env)
}
pub fn append(w: &mut Write<'_>, opt: &Serve, env: &Environment, entries: &[Value]) -> Result<Environment> {
    if env.wakeup_mode != "sdk_driver" {
        return Err(Failure::invalid(
            "Only managed sdk_driver agents support named workspaces.",
        ));
    }
    if entries.is_empty() {
        return Ok(env.clone());
    }
    let mut items = env
        .workspaces
        .as_array()
        .ok_or_else(|| Failure::store("Missing workspace list."))?
        .clone();
    for entry in entries {
        let label = fold(text(entry, "name")?.trim());
        if items
            .iter()
            .any(|e| fold(e["name"].as_str().unwrap_or("")) == label)
        {
            return Err(Failure::conflict("Workspace name is already in use."));
        }
        items.push(entry.clone());
    }
    let ssh = env.transport_kind == "ssh_process";
    let folders = environment::workspaces(&Value::Array(items), ssh)?;
    for ws in folders.as_array().into_iter().flatten() {
        allowed_path(opt, text(ws, "path")?, ssh)?;
    }
    if w.execute(
        "UPDATE registered_agent SET
            workspaces_json=?,workspaces_version=workspaces_version+1,version=version+1,updated_at_ms=?
            WHERE agent_id=? AND version=?",
        params![canonical(&folders), w.at, env.agent_id, env.version],
    )? != 1
    {
        return Err(Failure::conflict("Environment changed."));
    }
    w.notify(Signal::Directory);
    Environment::get(w, env.agent_id)
}
fn modes(v: &Value) -> Value {
    if let Some(m) = v.as_array() {
        let mut list = m.clone();
        list.sort_by(|a, b| a.as_str().cmp(&b.as_str()));
        list.into()
    } else {
        Value::Null
    }
}
fn normalized(v: &Value) -> Value {
    json!({
        "allowed_permission_modes": modes(&v["allowed_permission_modes"]),
        "default_model": v["default_model"],
        "description": v["description"],
        "driver_config": v["driver_config"],
        "launch_spec": v["launch_spec"],
        "max_live_sessions": v["max_live_sessions"],
        "mcp_callback": v["mcp_callback"],
        "transport": v["transport"],
        "workspaces": v["workspaces"]
    })
}
pub async fn create(app: &App, actor: &Actor, v: Value) -> Result<Value> {
    actor.control()?;
    let mut fp = normalized(&v);
    fp["name"] = text(&v, "name")?.trim().into();
    fp["wakeup_mode"] = v["wakeup_mode"].as_str().unwrap_or("pull_only").into();
    fp["driver_kind"] = v["driver_kind"].clone();
    fp["description"] = v["description"].as_str().unwrap_or("").into();
    fp["default_model"] = json!(
        v["default_model"]
            .as_str()
            .filter(|s| !s.is_empty())
            .map(str::trim)
    );
    let app = app.clone();
    Command::new(actor, "control_agent_register", operation(&v)?, &fp)?
        .run(&app.db.clone(), move |w| {
            let env = register(w, &app.settings.options, &fp)?;
            Ok(json!({ "agent_detail": env.detail(Some(0)) }))
        })
        .await
}

pub async fn edit(app: &App, actor: &Actor, id: &str, v: &Value) -> Result<Value> {
    actor.control()?;
    let mut fp = normalized(v);
    fp["agent"] = json!({ "name": v["name"], "id": id });
    fp["name"] = v["new_name"].clone();
    fp["clear_default_model"] = v["clear_default_model"].as_bool().unwrap_or(false).into();
    let owner = app.clone();
    Command::new(actor, "control_agent_update", operation(v)?, &fp)?
        .run(&app.db, move |w| {
            let e = Environment::qualify(w, &fp["agent"], Kind::Agent, false)?;
            let mut updated = e.detail(None);
            updated["name"] = json!(e.name);
            for k in [
                "name",
                "description",
                "transport",
                "driver_config",
                "launch_spec",
                "mcp_callback",
                "workspaces",
                "allowed_permission_modes",
                "max_live_sessions",
                "default_model",
            ] {
                if !fp[k].is_null() {
                    updated[k] = fp[k].clone();
                }
            }
            if fp["clear_default_model"] == true {
                updated["default_model"] = Value::Null;
            }
            let spec = Definition::parse(&updated)?;
            policy(&owner.settings.options, &spec)?;
            let catalog_changed = spec.transport != e.transport
                || spec.config != e.driver_config
                || spec.launch != e.launch_spec;
            let catalog = if catalog_changed {
                environment::empty_catalog()
            } else {
                e.model_catalog.clone()
            };
            let before = e.host();
            let saved = w.query_row(
                "UPDATE registered_agent SET
                    name=?,description=?,driver_kind=?,transport_kind=?,transport_json=?,
                    driver_config_json=?,launch_spec_json=?,mcp_callback_json=?,workspaces_json=?,workspaces_version=workspaces_version+?,
                    allowed_permission_modes_json=?,default_model=?,max_live_sessions=?,model_catalog_json=?,version=version+1,updated_at_ms=?
                    WHERE agent_id=? AND version=? RETURNING *",
                params![
                    spec.name,
                    spec.description,
                    spec.driver,
                    text(&spec.transport, "kind")?,
                    canonical(&spec.transport),
                    canonical(&spec.config),
                    spec.launch.as_ref().map(canonical),
                    spec.callback.as_ref().map(canonical),
                    canonical(&spec.workspaces),
                    i64::from(spec.workspaces != e.workspaces),
                    canonical(&spec.modes),
                    spec.model,
                    spec.max_live,
                    canonical(&catalog),
                    w.at,
                    e.agent_id,
                    e.version
                ],
                Environment::row,
            )?;
            let home = |v: &Option<Value>| {
                v.as_ref()
                    .and_then(|s| s["env"]["DSH_HOME"].as_str())
                    .map(str::to_string)
            };
            if before != saved.host()
                || saved.driver_config != e.driver_config
                || saved.transport_kind != e.transport_kind
                || saved.driver_kind == "deepseek_harness" && home(&saved.launch_spec) != home(&e.launch_spec)
            {
                let mut st = w.prepare("SELECT binding_status,workspace_root,additional_workspaces_json
                    FROM agent_session WHERE agent_id=? AND status='active'")?;
                let mut rows = st.query([e.agent_id])?;
                while let Some(row) = rows.next()? {
                    if row.get::<_, String>(0)? == "bound" {
                        return Err(Failure::conflict("Active native conversations are bound to this execution environment."));
                    }
                    super::sessions::validate_folders(
                        &owner.settings.options,
                        &saved,
                        row.get::<_, Option<String>>(1)?.as_deref(),
                        &row.get::<_, Value>(2)?,
                    )?;
                }
            }
            w.notify(Signal::Directory);
            Ok(json!({ "agent_detail": saved.detail(None) }))
        })
        .await
}

pub async fn status(app: &App, actor: &Actor, id: &str, v: &Value) -> Result<Value> {
    actor.control()?;
    let state = text(v, "status")?;
    if !matches!(state, "active" | "disabled") {
        return Err(Failure::invalid("Invalid agent status."));
    }
    let fp = json!({ "agent": {"name":v["name"],"id":id}, "status": state });
    Command::new(actor, "control_agent_set_status", operation(v)?, &fp)?
        .run(&app.db, move |w| {
            let env = Environment::qualify(w, &fp["agent"], Kind::Agent, false)?;
            let saved = w.query_row(
                "UPDATE registered_agent SET status=?,version=version+1,updated_at_ms=?
                    WHERE agent_id=? RETURNING *",
                params![text(&fp, "status")?, w.at, env.agent_id],
                Environment::row,
            )?;
            if saved.status == "disabled" {
                let at = w.at;
                w.execute("UPDATE delivery_task SET
                    status='cancelled',claimed_by_worker_id=NULL,lease_expires_at_ms=NULL,available_at_ms=NULL,last_error='agent_disabled',
                    version=version+1,updated_at_ms=? WHERE target_session_id IN(SELECT session_id
                    FROM agent_session WHERE agent_id=?) AND status IN ('pending','retry_wait')", params![at, env.agent_id])?;
                revoke_tickets(w, "ticket_origin='managed_runtime' AND session_id IN(SELECT session_id FROM agent_session WHERE agent_id=?2)", params![at, env.agent_id])?;
                let leases = w
                    .prepare("SELECT s.session_id,s.active_lease_id FROM agent_session s
                        LEFT JOIN agent_enrollment_token e USING(enrollment_id)
                        WHERE s.active_lease_id IS NOT NULL AND (s.agent_id=?1 OR e.agent_id=?1)")?
                    .query_map([env.agent_id], |row| {
                        Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?))
                    })?
                    .collect::<rusqlite::Result<Vec<_>>>()?;
                for (sid, lease) in leases {
                    crate::lease::release(w, sid, &lease, false)?;
                    w.notify(Signal::Evict(lease, "agent_disabled"));
                }
                w.notify(Signal::Invalidate);
            }
            w.notify(Signal::Directory);
            Ok(json!({ "agent_detail": saved.detail(None) }))
        })
        .await
}

pub async fn list(app: &App, actor: &Actor, v: Value) -> Result<Value> {
    actor.control()?;
    let limit = limit(&v)?;
    let after = v["after_id"]
        .as_str()
        .map(|s| Kind::Agent.parse(s))
        .transpose()?
        .unwrap_or_default();
    let like = format!("%{}%", v["keyword"].as_str().unwrap_or_default().trim());
    let actor = actor.clone();
    let drivers = app.drivers.clone();
    app.db
        .read(move |db| {
            actor.recheck(db, now())?;
            let mut items = vec![];
            let mut st = db.prepare(
                "SELECT * FROM registered_agent WHERE agent_id>?
                AND (? OR status='active') AND (name LIKE ?3 OR description LIKE ?3)
                ORDER BY agent_id LIMIT ?4",
            )?;
            for row in st.query_map(
                params![after, v["include_disabled"] == true, like, limit as i64],
                Environment::row,
            )? {
                let e = row?;
                let live = match e.wakeup_mode.as_str() {
                    "sdk_driver" => db.query_row(
                        "SELECT count(*) FROM session_runtime_lease
                        JOIN agent_session USING(session_id) WHERE agent_id=?
                        AND lease_expires_at_ms>?",
                        params![e.agent_id, now()],
                        |r| r.get(0),
                    )?,
                    "http_push" => 0,
                    _ => e.count_leases(db, now(), None)?,
                };
                let mut item = e.detail(Some(live));
                if let Some(caps) = e.available(&drivers) {
                    item.as_object_mut()
                        .unwrap()
                        .extend(caps.public().as_object().unwrap().clone());
                }
                items.push(item);
            }
            let next = items
                .last()
                .filter(|_| items.len() == limit)
                .map(|v| &v["agent"]["id"]);
            Ok(json!({ "agents": items, "next_after_id": next }))
        })
        .await
}
