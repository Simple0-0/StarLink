use super::environments::allowed_path;
use crate::{
    App,
    auth::{Actor, revoke_tickets},
    chat::{operation, text},
    cli::Serve,
    command::Command,
    error::{Failure, Result},
    projects::{self, Delta, Item},
    signals::Signal,
    store::{
        Write,
        records::{Environment, Session},
    },
};
use rusqlite::params;
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    environment::DRIVERS,
    wire::{Kind, canonical, description, fold, name, prompt, token, workspace, workspace_key},
};
use std::collections::HashSet;

pub fn validate_folders(
    opt: &Serve,
    env: &Environment,
    folder: Option<&str>,
    extras: &Value,
) -> Result<(Option<String>, Vec<String>)> {
    let dirs = extras.as_array().map(Vec::as_slice).unwrap_or_default();
    if env.wakeup_mode != "sdk_driver" {
        if !dirs.is_empty() {
            return Err(Failure::invalid(
                "Only sdk_driver sessions may specify additional_workspaces.",
            ));
        }
        if env.wakeup_mode == "http_push" && folder.is_some() {
            return Err(Failure::invalid(
                "http_push sessions must not specify workspace_root.",
            ));
        }
        return Ok((
            folder
                .filter(|v| !v.trim().is_empty())
                .map(|v| workspace(v, false))
                .transpose()?,
            vec![],
        ));
    }
    let ssh = env.transport_kind == "ssh_process";
    let primary = workspace(
        folder
            .ok_or_else(|| Failure::invalid("A managed AgentSession requires an absolute workspace_root."))?,
        ssh,
    )?;
    allowed_path(opt, &primary, ssh)?;
    if !dirs.is_empty() && DRIVERS[&env.driver_kind]["extras"] != true {
        return Err(Failure::invalid("Driver does not support additional_workspaces."));
    }
    if dirs.len() > 16 {
        return Err(Failure::invalid(
            "additional_workspaces cannot exceed 16 directories.",
        ));
    }
    let mut keys = HashSet::from([workspace_key(&primary, ssh)]);
    let mut extra = Vec::new();
    for path in dirs {
        let normalized = workspace(path.as_str().unwrap_or(""), ssh)?;
        if !keys.insert(workspace_key(&normalized, ssh)) {
            return Err(Failure::invalid("Duplicate workspace directory."));
        }
        allowed_path(opt, &normalized, ssh)?;
        extra.push(normalized);
    }
    Ok((Some(primary), extra))
}

pub fn runtime_config(e: &Environment, raw: &Value) -> Result<Value> {
    let driver = e.driver_kind.as_str();
    let mut config = DRIVERS[driver]["runtime"].clone();
    if config.is_null() {
        return Err(Failure::store("Unsupported driver configuration."));
    }
    if let Some(fields) = raw.as_object() {
        for (key, val) in fields {
            let dest = match (driver, key.as_str()) {
                ("codex", "permission_mode") => "approval_policy",
                ("antigravity_cli" | "opencode", "permission_mode") => "mode",
                _ => key,
            };
            if config.get(dest).is_none() || dest == "driver_kind" && val != driver {
                return Err(Failure::invalid(format!(
                    "Unknown {driver} runtime_config field or driver mismatch."
                )));
            }
            if !val.is_null() {
                if dest != key && raw.get(dest).is_some_and(|orig| !orig.is_null() && orig != val) {
                    return Err(Failure::invalid("Conflicting driver parameters."));
                }
                config[dest] = if dest == "sandbox" {
                    val.as_bool()
                        .ok_or_else(|| Failure::invalid("sandbox must be a boolean."))?
                        .into()
                } else {
                    let s = val
                        .as_str()
                        .ok_or_else(|| Failure::invalid("Expected string driver setting."))?
                        .trim();
                    if s.is_empty() {
                        Value::Null
                    } else {
                        token(s, dest, if dest == "effort" { 64 } else { 255 })?.into()
                    }
                };
            }
        }
    }
    if e.wakeup_mode == "sdk_driver" {
        let mode = ["approval_policy", "permission_mode", "mode"]
            .iter()
            .find_map(|&k| config[k].as_str());
        if let Some(m) = mode {
            if !DRIVERS[driver]["modes"]
                .as_array()
                .unwrap()
                .iter()
                .any(|v| v == m)
            {
                return Err(Failure::invalid("Unsupported permission mode."));
            }
            if e.allowed_permission_modes
                .as_array()
                .is_some_and(|list| !list.is_empty() && !list.iter().any(|v| v == m))
            {
                return Err(Failure::denied(
                    "Permission mode is not permitted for this environment.",
                ));
            }
        } else if e.required_mode() {
            return Err(Failure::invalid("An explicit permission_mode is required."));
        }
        if let Some(s) = config["sandbox_mode"].as_str()
            && !matches!(s, "read-only" | "workspace-write" | "danger-full-access")
        {
            return Err(Failure::invalid("Invalid Codex sandbox_mode."));
        }
    }
    Ok(config)
}

pub fn model(
    e: &Environment,
    raw: Option<&str>,
    config: &Value,
    required: bool,
) -> Result<(Option<String>, String, Option<String>)> {
    let model = raw
        .map(str::trim)
        .filter(|m| !m.is_empty())
        .map(|m| token(m, "model", 128).map(str::to_owned))
        .transpose()?;
    let effort = config["effort"].as_str();
    if e.wakeup_mode == "http_push" && model.is_some() {
        return Err(Failure::invalid("http_push sessions must not specify model."));
    }
    if e.wakeup_mode != "sdk_driver" {
        return Ok((model, "not_applicable".into(), None));
    }
    let Some(label) = &model else {
        if required {
            return Err(Failure::invalid("A model must be selected explicitly."));
        }
        return Ok((None, "not_applicable".into(), None));
    };
    let catalog = &e.model_catalog;
    let entry = catalog["models"]
        .as_array()
        .and_then(|list| list.iter().find(|m| m["model_id"] == *label));
    if let Some(m) = entry
        && let Some(value) = effort
        && (m["effort_support"] == "unsupported"
            || m["effort_support"] == "known_set"
                && !m["supported_efforts"]
                    .as_array()
                    .is_some_and(|a| a.iter().any(|f| f == value)))
    {
        return Err(Failure::invalid("Model does not support the specified effort."));
    }
    if catalog["status"] == "ok" {
        if entry.is_some() {
            return Ok((
                model,
                "matched".into(),
                catalog["refresh_id"].as_str().map(str::to_owned),
            ));
        }
        if catalog["completeness"] == "authoritative" {
            return Err(Failure::invalid(
                "Model not present in the authoritative model catalog.",
            ));
        }
    }
    Ok((model, "unverified".into(), None))
}

pub struct SessionDraft {
    pub label: String,
    pub description: String,
    pub initial_prompt: String,
    pub discoverable: bool,
    pub workspace: Option<String>,
    pub extra: Vec<String>,
    pub config: Value,
    pub model: Option<String>,
    pub match_status: String,
    pub verified_refresh: Option<String>,
}
impl SessionDraft {
    pub fn prepare(opt: &Serve, env: &Environment, v: &Value, required: bool) -> Result<Self> {
        let n = name(text(v, "name")?, "session.name", 128)?;
        let desc = description(v["description"].as_str().unwrap_or_default())?;
        let initial = prompt(v["initial_prompt"].as_str().unwrap_or_default())?;
        let mut primary = v["workspace_root"].as_str();
        if let Some(label) = v["workspace_name"].as_str() {
            if primary.is_some() {
                return Err(Failure::invalid(
                    "Specify at most one of workspace_name or workspace_root.",
                ));
            }
            let key = fold(label.trim());
            primary = Some(
                env.workspaces
                    .as_array()
                    .into_iter()
                    .flatten()
                    .find(|ws| fold(ws["name"].as_str().unwrap_or("")) == key)
                    .and_then(|ws| ws["path"].as_str())
                    .ok_or_else(|| Failure::invalid("Workspace is not registered."))?,
            );
        } else if primary.is_none() && env.wakeup_mode == "sdk_driver" {
            primary = Some(
                env.default_workspace()
                    .and_then(|e| e["path"].as_str())
                    .ok_or_else(|| Failure::invalid("Select a workspace explicitly."))?,
            );
        }
        let (workspace, extra) = validate_folders(opt, env, primary, &v["additional_workspaces"])?;
        let config = runtime_config(env, &v["runtime_config"])?;
        let (model, matched, verified) = model(env, v["model"].as_str(), &config, required)?;
        Ok(Self {
            label: n.to_owned(),
            description: desc,
            initial_prompt: initial.to_owned(),
            discoverable: v["discoverable"] == true,
            workspace,
            extra,
            config,
            model,
            match_status: matched,
            verified_refresh: verified,
        })
    }
    pub fn insert(self, w: &mut Write<'_>, environment: i64, id: i64) -> Result<Session> {
        let row = w.query_row(
            "INSERT INTO
                agent_session(session_id,agent_id,name,description,initial_prompt,discoverable,status,binding_status,workspace_root,additional_workspaces_json,model,
                model_catalog_match,model_verified_refresh_id,runtime_config_json,created_at_ms,updated_at_ms)
                VALUES(?,?,?,?,?,?,'active','unbound',?,?,?,?,?,?,?,?)
                RETURNING *",
            params![
                id,
                environment,
                self.label,
                self.description,
                self.initial_prompt,
                self.discoverable,
                self.workspace,
                canonical(&json!(self.extra)),
                self.model,
                self.match_status,
                self.verified_refresh,
                canonical(&self.config),
                w.at,
                w.at
            ],
            Session::row,
        )?;
        w.notify(Signal::Directory);
        Ok(row)
    }
}
pub async fn create(app: &App, actor: &Actor, v: &Value) -> Result<Value> {
    actor.control()?;
    let ids = projects::ids(&v["project_ids"])?;
    let mut fp = json!({
        "name": text(v,"name")?.trim(),
        "description": v["description"].as_str().unwrap_or_default(),
        "discoverable": v["discoverable"]==true,
        "additional_workspaces": v["additional_workspaces"].as_array().cloned().unwrap_or_default(),
        "agent": v["agent"],
        "model": v["model"],
        "runtime_config": v["runtime_config"],
        "workspace_name": v["workspace_name"],
        "workspace_root": v["workspace_root"]
    });
    if let Some(p) = v["initial_prompt"].as_str().filter(|s| !s.is_empty()) {
        fp["initial_prompt"] = p.into();
    }
    projects::attach_ids(&mut fp, &ids);
    let owner = app.clone();
    Command::new(actor, "control_session_create", operation(v)?, &fp)?
        .run(&app.db, move |w| {
            let env = Environment::qualify(w, &fp["agent"], Kind::Agent, true)?;
            let id = w.allocate()?;
            let s = SessionDraft::prepare(&owner.settings.options, &env, &fp, false)?.insert(
                w,
                env.agent_id,
                id,
            )?;
            Delta {
                add: ids,
                remove: vec![],
            }
            .apply(w, Item::Session, &[s.session_id])?;
            Ok(json!({ "session_detail": s.detail(&env,false) }))
        })
        .await
}

pub fn ensure_not_owner(db: &rusqlite::Connection, id: i64) -> Result<()> {
    if db.query_row(
        "SELECT EXISTS(SELECT 1 FROM chat_member m
        JOIN chat c USING(chat_id) WHERE m.session_id=?
        AND m.role='owner' AND m.status='active' AND c.status='active')",
        [id],
        |r| r.get::<_, bool>(0),
    )? {
        return Err(Failure::conflict("请先转让群主或解散对应群聊。"));
    }
    Ok(())
}

pub async fn edit(app: &App, actor: &Actor, id: &str, v: &Value) -> Result<Value> {
    actor.control()?;
    let sid = Kind::Session.parse(id)?;
    let mut fp = json!({
        "session": {"id":id,"name":v["name"]},
        "name": v["new_name"],
        "clear_model": v["clear_model"]==true
    });
    for key in [
        "additional_workspaces",
        "description",
        "discoverable",
        "model",
        "runtime_config",
        "status",
        "workspace_root",
    ] {
        fp[key] = v[key].clone();
    }
    let owner = app.clone();
    Command::new(actor, "control_session_update", operation(v)?, &fp)?
        .run(&app.db, move |w| {
            let s = Session::get(w, sid)?;
            if s.name != text(&fp["session"], "name")?.trim() {
                return Err(Failure::new(Code::NameIdMismatch, "Collaborator name mismatch."));
            }
            let env = Environment::get(w, s.agent_id)?;
            let status = fp["status"].as_str().unwrap_or(&s.status);
            if !matches!(status, "active" | "closed") {
                return Err(Failure::invalid("Unknown session status."));
            }
            if s.status == "closed" && status != "closed" {
                return Err(Failure::new(
                    Code::InvalidStateTransition,
                    "Closed sessions cannot be reactivated.",
                ));
            }
            let close = status == "closed";
            let mut root = s.workspace_root.clone();
            let mut extra = s.additional_workspaces.clone();
            if !fp["workspace_root"].is_null() || !fp["additional_workspaces"].is_null() {
                if close || s.status == "closed" {
                    return Err(Failure::conflict("已关闭的 AgentSession 不允许修改主工作目录或附加工作目录。"));
                }
                let extras = if fp["additional_workspaces"].is_null() {
                    &extra
                } else {
                    &fp["additional_workspaces"]
                };
                let (primary, dirs) = validate_folders(
                    &owner.settings.options,
                    &env,
                    fp["workspace_root"].as_str().or(root.as_deref()),
                    extras,
                )?;
                if primary != root
                    && (s.binding_status == "bound"
                        || w.query_row("SELECT EXISTS(SELECT 1 FROM delivery_task
                            WHERE target_session_id=? AND status='claimed'
                            AND lease_expires_at_ms>?)", params![sid, w.at], |r| r.get::<_, bool>(0))?)
                {
                    return Err(Failure::conflict("The primary workspace cannot change during execution or after binding."));
                }
                root = primary;
                extra = json!(dirs);
            }
            let config = if fp["runtime_config"].is_null() {
                s.runtime_config.clone()
            } else {
                runtime_config(&env, &fp["runtime_config"])?
            };
            let (model, matched, refresh) =
                if fp["clear_model"] == true || !fp["model"].is_null() || !fp["runtime_config"].is_null() {
                    model(
                        &env,
                        if fp["clear_model"] == true {
                            None
                        } else {
                            fp["model"].as_str().or(s.model.as_deref())
                        },
                        &config,
                        false,
                    )?
                } else {
                    (
                        s.model.clone(),
                        s.model_catalog_match.clone(),
                        s.model_verified_refresh_id.clone(),
                    )
                };
            let changed = config != s.runtime_config
                || model != s.model
                || root != s.workspace_root
                || extra != s.additional_workspaces;
            let n = name(fp["name"].as_str().unwrap_or(&s.name), "session.name", 128)?;
            let desc = description(fp["description"].as_str().unwrap_or(&s.description))?;
            let discoverable = fp["discoverable"].as_bool().unwrap_or(s.discoverable);
            if close {
                ensure_not_owner(w, sid)?;
                let at = w.at;
                revoke_tickets(w, "session_id=?2 AND ticket_origin IN ('managed_runtime','enrollment_lease')", params![at, sid])?;
                w.execute("UPDATE delivery_task SET
                    status='cancelled',last_error='session_closed',version=version+1,available_at_ms=NULL,lease_expires_at_ms=NULL,claimed_by_worker_id=NULL,updated_at_ms=?
                    WHERE target_session_id=? AND status IN ('pending','retry_wait')", params![at, sid])?;
                w.execute("UPDATE agent_session SET
                    binding_status='closed',status='closed',active_external_binding_key=NULL,active_lease_id=NULL,
                    active_lease_expires_at_ms=NULL,active_bridge_instance_id=NULL,last_enroll_request_id=NULL,pending_enroll_claim_sha256=NULL,pending_enroll_claim_expires_at_ms=NULL
                    WHERE session_id=?", [sid])?;
                if let Some(id) = s.active_lease_id {
                    w.notify(Signal::Evict(id, "session_closed"));
                    w.notify(Signal::Lease);
                }
                w.notify(Signal::Invalidate);
            }
            let updated = w.query_row(
                "UPDATE agent_session SET
                    name=?,description=?,discoverable=?,workspace_root=?,additional_workspaces_json=?,runtime_config_json=?,
                    model=?,model_catalog_match=?,model_verified_refresh_id=?,config_version=config_version+?,version=version+1,updated_at_ms=?
                    WHERE session_id=? RETURNING *",
                params![
                    n,
                    desc,
                    discoverable,
                    root,
                    canonical(&extra),
                    canonical(&config),
                    model,
                    matched,
                    refresh,
                    i64::from(changed),
                    w.at,
                    sid
                ],
                Session::row,
            )?;
            let active = w.query_row("SELECT EXISTS(SELECT 1 FROM session_runtime_lease
                WHERE session_id=? AND state IN ('active','starting','idle')
                AND lease_expires_at_ms>?)", params![sid, w.at], |r| r.get(0))?;
            w.notify(Signal::Directory);
            Ok(json!({ "session_detail": updated.detail(&env,active) }))
        })
        .await
}
