use crate::{
    App,
    auth::Actor,
    chat::{operation, text},
    command::Command,
    error::{Failure, Result},
    projects,
    registry::{environments, native_owner},
    signals::Signal,
    store::{
        Write,
        records::{Approval, Environment, Session},
    },
};
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    environment::{self, Definition},
    wire::{
        Kind, bounded, canonical, description, fingerprint, fold, name, native_id, prompt, random_id, token,
        workspace,
    },
};
use std::collections::HashSet;

fn ref_internal(v: &Value) -> Result<Value> {
    let id = Kind::Environment.parse(text(v, "id")?)?;
    Ok(Kind::Agent.reference(id, text(v, "name")?))
}

fn dedup(label: &str) -> String {
    fold(&label.split_whitespace().collect::<Vec<_>>().join(" "))
}
fn reason(v: &Value) -> Result<&str> {
    Ok(bounded(text(v, "reason")?, "reason", 2000)?)
}

pub fn workspace_draft(v: &Value, ssh: bool) -> Result<Value> {
    if !v.as_object().is_some_and(|o| {
        o.keys()
            .all(|k| matches!(k.as_str(), "name" | "description" | "path"))
    }) {
        return Err(Failure::invalid("Unknown workspace draft fields."));
    }
    let n = name(text(v, "name")?, "workspace.name", 64)?;
    let desc = description(v["description"].as_str().unwrap_or_default())?;
    if desc.chars().count() > 500 {
        return Err(Failure::invalid("Workspace description exceeds 500 characters."));
    }
    if !v["path"].is_null() && !v["path"].is_string() {
        return Err(Failure::invalid("workspace.path must be a string."));
    }
    let path = v["path"]
        .as_str()
        .filter(|p| !p.trim().is_empty())
        .map(|p| workspace(p, ssh))
        .transpose()?;
    Ok(json!({ "name": n, "description": desc, "path": path }))
}
pub(super) fn normalized_definition(spec: Definition) -> Value {
    json!({
        "driver_kind": spec.driver,
        "driver_config": spec.config,
        "description": spec.description,
        "name": spec.name,
        "transport": spec.transport,
        "allowed_permission_modes": spec.modes,
        "default_model": spec.model,
        "launch_spec": spec.launch,
        "max_live_sessions": spec.max_live,
        "mcp_callback": spec.callback,
        "wakeup_mode": spec.mode,
        "workspaces": spec.workspaces
    })
}
fn register_payload(app: &App, v: &Value) -> Result<Value> {
    let driver = text(v, "driver_kind")?;
    if matches!(driver, "none" | "http_push") {
        return Err(Failure::invalid("Request a managed environment."));
    }
    let ssh = match text(v, "transport_kind")? {
        "ssh_process" => true,
        "local_process" => false,
        _ => return Err(Failure::invalid("Select a local or SSH process.")),
    };
    let transport = if ssh {
        json!({
            "kind": "ssh_process",
            "host": v["ssh_host"],
            "username": v["ssh_username"],
            "port": v.get("ssh_port").cloned().unwrap_or(json!(22))
        })
    } else {
        if ["ssh_host", "ssh_username", "ssh_port"]
            .iter()
            .any(|k| !v[*k].is_null())
        {
            return Err(Failure::invalid("SSH options cannot be used with local_process."));
        }
        json!({ "kind": "local_process" })
    };
    let mut env = json!({});
    if let Some(entries) = v["env"].as_array() {
        for entry in entries {
            let key = environment::env_key(text(entry, "key")?)?;
            if env.get(key).is_some() {
                return Err(Failure::invalid("Duplicate env key."));
            }
            env[key] = entry["value"].clone();
        }
    } else if !v["env"].is_null() {
        env = v["env"].clone();
    }
    let mut names = HashSet::new();
    let mut workspaces = vec![];
    if !v["workspaces"].is_null() && !v["workspaces"].is_array() {
        return Err(Failure::invalid("Expected workspace list."));
    }
    for item in v["workspaces"].as_array().into_iter().flatten() {
        let draft = workspace_draft(item, ssh)?;
        if !names.insert(fold(text(&draft, "name")?)) || names.len() > 64 {
            return Err(Failure::invalid("Invalid workspace count or duplicate name."));
        }
        if let Some(path) = draft["path"].as_str() {
            environments::allowed_path(&app.settings.options, path, ssh)?;
        }
        workspaces.push(draft);
    }
    let mut required = vec![];
    if !v["required_secret_names"].is_null() && !v["required_secret_names"].is_array() {
        return Err(Failure::invalid("Expected required_secret_names list."));
    }
    for e in v["required_secret_names"].as_array().into_iter().flatten() {
        let key = token(e.as_str().unwrap_or_default(), "required_secret_names", 128)?;
        if !required.contains(&key) {
            required.push(key);
        }
    }
    let mode = v["mcp_callback_mode"].as_str().unwrap_or(if ssh {
        "ssh_reverse_tunnel"
    } else {
        "service_default"
    });
    let cfg = json!({
        "driver_kind": driver,
        "wakeup_mode": "sdk_driver",
        "name": v["name"],
        "description": description(v["description"].as_str().unwrap_or(""))?,
        "transport": transport,
        "launch_spec": {"command":v["command"],"extra_args":v["extra_args"],"env":env},
        "mcp_callback": {"mode":mode,"direct_url":v["mcp_direct_url"]},
        "default_model": v["default_model"],
        "max_live_sessions": v["max_live_agents"],
        "allowed_permission_modes": v["allowed_permission_modes"]
    });
    let spec = Definition::parse(&cfg)?;
    environments::policy(&app.settings.options, &spec)?;
    let mut payload = normalized_definition(spec);
    payload["reason"] = reason(v)?.into();
    payload["required_secret_names"] = json!(required);
    payload["workspaces"] = workspaces.into();
    Ok(payload)
}

pub(super) struct Submission {
    pub kind: &'static str,
    pub display: String,
    pub dedup: String,
    pub payload: Value,
}
impl Submission {
    fn duplicate(&self, w: &Write<'_>, caller: i64, target: Option<i64>) -> Result<Option<Approval>> {
        Ok(w.query_row(
            "SELECT * FROM approval_request WHERE kind=?
                AND requester_session_id=? AND target_agent_id IS ?
                AND dedup_key=? AND status='pending'",
            params![self.kind, caller, target, self.dedup],
            Approval::row,
        )
        .optional()?)
    }
    pub(super) fn commit(
        self,
        w: &mut Write<'_>,
        caller: i64,
        target: Option<&Environment>,
        ttl_hours: i64,
    ) -> Result<Approval> {
        let id = random_id("apr_", 10)?;
        let s = Session::get(w, caller)?;
        let e = Environment::get(w, s.agent_id)?;
        let row = w.query_row(
            "INSERT INTO
                approval_request(request_id,kind,requester_session_id,requester_session_name_snapshot,requester_agent_id,requester_agent_name_snapshot,
                target_agent_id,target_agent_version_at_submit,dedup_key,display_name,original_payload_json,original_payload_sha256,status,created_at_ms,expires_at_ms,updated_at_ms)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?)
                RETURNING *",
            params![
                id,
                self.kind,
                caller,
                s.name,
                e.agent_id,
                e.name,
                target.map(|v| v.agent_id),
                target.map(|v| v.version),
                self.dedup,
                self.display,
                canonical(&self.payload),
                fingerprint(&self.payload),
                w.at,
                w.at + ttl_hours * 3_600_000,
                w.at
            ],
            Approval::row,
        )?;
        w.notify(Signal::Approval(id));
        Ok(row)
    }
}
pub async fn submit_http(app: &App, actor: &Actor, v: Value) -> Result<Value> {
    let mut raw = v["payload"].clone();
    if !raw.is_object() {
        return Err(Failure::invalid("Expected approval payload."));
    }
    let kind = text(&v, "kind")?;
    let allowed: &[&str] = match kind {
        "register_agent" => &[
            "name",
            "description",
            "reason",
            "driver_kind",
            "transport_kind",
            "command",
            "env",
            "extra_args",
            "ssh_host",
            "ssh_username",
            "ssh_port",
            "required_secret_names",
            "mcp_callback_mode",
            "mcp_direct_url",
            "workspaces",
            "allowed_permission_modes",
            "default_model",
            "max_live_agents",
        ],
        "import_conversation" => &["name", "external_session_id", "reason", "project_ids"],
        "add_workspace" => &["workspace", "reason"],
        _ => return Err(Failure::invalid("Invalid approval kind.")),
    };
    if !raw
        .as_object()
        .unwrap()
        .keys()
        .all(|k| allowed.contains(&k.as_str()))
    {
        return Err(Failure::invalid("Unknown or restricted approval field."));
    }
    if (kind == "register_agent") != v["environment"].is_null() {
        return Err(Failure::invalid("Unexpected or missing environment."));
    }
    raw["environment"] = v["environment"].clone();
    raw["operation_id"] = v["operation_id"].clone();
    if kind == "import_conversation" {
        raw["action"] = "import".into();
        return add_agent(app, actor, &raw).await;
    }
    raw["action"] = if kind == "register_agent" {
        "register"
    } else {
        "add_workspace"
    }
    .into();
    environment_request(app, actor, &raw).await
}

pub async fn environment_request(app: &App, actor: &Actor, v: &Value) -> Result<Value> {
    let me = actor.session()?.0;
    let (command, request, reference, mut fp) = if v["action"] == "register" {
        let canon = register_payload(app, v)?;
        let label = text(&canon, "name")?.to_owned();
        let new = Submission {
            kind: "register_agent",
            dedup: dedup(&label),
            display: label,
            payload: canon,
        };
        ("agent_request:register", new, None, json!({}))
    } else {
        let reference = ref_internal(&v["environment"])?;
        let target = reference.clone();
        let e = app
            .db
            .read(move |db| Environment::qualify(db, &target, Kind::Agent, true))
            .await?;
        if e.wakeup_mode != "sdk_driver" {
            return Err(Failure::invalid("add_workspace requires a managed environment."));
        }
        let ssh = e.transport_kind == "ssh_process";
        let ws = workspace_draft(&v["workspace"], ssh)?;
        if let Some(path) = ws["path"].as_str() {
            environments::allowed_path(&app.settings.options, path, ssh)?;
        }
        let label = text(&ws, "name")?.to_owned();
        let payload = json!({
            "workspace_name": label,
            "workspace_path": ws["path"],
            "workspace_description": ws["description"],
            "reason": reason(v)?
        });
        let new = Submission {
            kind: "add_workspace",
            dedup: dedup(&label),
            display: label,
            payload,
        };
        (
            "agent_request:add_workspace",
            new,
            Some(reference.clone()),
            json!({ "agent": reference }),
        )
    };
    fp["kind"] = request.kind.into();
    fp["payload"] = request.payload.clone();
    let cmd = Command::new(actor, command, operation(v)?, &fp)?;
    super::decisions::sweep(&app.db).await?;
    let ttl = app.settings.options.approval_ttl_hours;
    let mut result = cmd
        .run(&app.db, move |w| {
            let target = reference
                .as_ref()
                .map(|r| Environment::qualify(w, r, Kind::Agent, true))
                .transpose()?;
            if let Some(e) = &target {
                if e.wakeup_mode != "sdk_driver" {
                    return Err(Failure::invalid("add_workspace requires a managed environment."));
                }
                if e.workspaces.as_array().into_iter().flatten().any(|entry| {
                    entry["name"]
                        .as_str()
                        .is_some_and(|s| fold(s) == fold(&request.display))
                }) {
                    return Err(Failure::conflict("Workspace name already registered."));
                }
            }
            if let Some(previous) = request.duplicate(w, me, target.as_ref().map(|e| e.agent_id))? {
                return Err(Failure::new(
                    Code::DuplicatePendingApproval,
                    "A matching request is already pending.",
                )
                .details(json!({ "existing_request_id": previous.request_id })));
            }
            let req = request.commit(w, me, target.as_ref(), ttl)?;
            Ok(json!({ "request": req.requester()? }))
        })
        .await?;
    let mut request = result["request"].take();
    request["status"] = "pending_approval".into();
    Ok(request)
}

pub async fn add_agent(app: &App, actor: &Actor, v: &Value) -> Result<Value> {
    let reference = ref_internal(&v["environment"])?;
    let projects = projects::ids(&v["project_ids"])?;
    let label = name(text(v, "name")?, "name", 128)?.to_owned();
    let me = actor.session()?.0;
    if v["action"] == "create" {
        let model = token(text(v, "model")?, "model", 128)?;
        let initial = prompt(v["initial_prompt"].as_str().unwrap_or_default())?;
        if v["sandbox"] == false {
            return Err(Failure::invalid(
                "sandbox may only be set to true to tighten isolation.",
            ));
        }
        if v["expected_workspaces_version"].as_i64().is_some_and(|i| i < 0) {
            return Err(Failure::invalid(
                "expected_workspaces_version must be nonnegative.",
            ));
        }
        let selection = |x: &Value| -> Result<Value> {
            let kind = text(x, "kind")?;
            let len = match kind {
                "name" => 64,
                "path" => 1024,
                _ => return Err(Failure::invalid("Invalid workspace kind.")),
            };
            Ok(json!({ "kind": kind, "value": name(text(x,"value")?,"workspace.value",len)? }))
        };
        let extras = v["additional_workspaces"]
            .as_array()
            .into_iter()
            .flatten()
            .map(selection)
            .collect::<Result<Vec<_>>>()?;
        let mut fp = json!({
            "name": label,
            "agent": reference,
            "description": description(v["role_description"].as_str().unwrap_or(""))?,
            "workspace": selection(&v["workspace"])?,
            "additional_workspaces": extras,
            "model": model,
            "sandbox": v["sandbox"],
            "expected_workspaces_version": v["expected_workspaces_version"]
        });
        for k in ["permission_mode", "effort"] {
            fp[k] = json!(v[k].as_str().map(|s| token(s, k, 64)).transpose()?);
        }
        if !initial.is_empty() {
            fp["initial_prompt"] = initial.into();
        }
        projects::attach_ids(&mut fp, &projects);
        let owner = app.clone();
        return Command::new(actor, "agent_instantiate", operation(v)?, &fp)?
            .run(&app.db, move |w| {
                let agent = Environment::qualify(w, &reference, Kind::Agent, true)?;
                if agent.wakeup_mode != "sdk_driver" {
                    return Err(Failure::invalid("Only managed environments can be instantiated."));
                }
                super::creation::request(w, &owner, me, &agent, &fp)
            })
            .await;
    }
    let raw = token(text(v, "external_session_id")?, "external_session_id", 255)?;
    if raw.contains(['/', '\\', '='])
        || matches!(raw, "." | "..")
        || ["agt_", "env_", "cht_"].iter().any(|p| raw.starts_with(p))
    {
        return Err(Failure::invalid(
            "Pass the native conversation ID only, without a path, prefix or conversation=.",
        ));
    }
    let why = reason(v)?;
    let mut fp =
        json!({ "name": label, "environment": reference, "external_session_id": raw, "reason": why });
    projects::attach_ids(&mut fp, &projects);
    let cmd = Command::new(actor, "agent_request:import_conversation", operation(v)?, &fp)?;
    let ttl = app.settings.options.approval_ttl_hours;
    super::decisions::sweep(&app.db).await?;
    cmd.run(&app.db, move |w| {
        let e = Environment::qualify(w, &reference, Kind::Agent, true)?;
        let host = e.host().ok_or_else(|| Failure::invalid("Choose a managed environment from collab_query(environments)."))?;
        let key = native_id(&e.driver_kind, text(&fp, "external_session_id")?);
        let namespace = e.namespace()?;
        let dedup = fingerprint(&json!([namespace, key]));
        projects::require_projects(w, projects.iter().copied())?;
        let owner = native_owner(w, &host, &key, w.at)?;
        if let Some(s) = &owner
            && s.external_session_id.is_some()
            && s.discoverable
            && s.agent_id == e.agent_id
        {
            if !projects.is_empty() {
                return Err(Failure::conflict("This conversation already belongs to an Agent. Omit project_ids to retrieve it."));
            }
            return Ok(json!({ "status": "existing", "agent": Kind::Agent.reference(s.session_id,&s.name) }));
        }
        let binding = match &owner {
            None => "new",
            Some(s) if s.external_session_id.is_some() => "managed",
            Some(_) => "enrolled",
        };
        let mut payload = json!({
            "external_session_id": key,
            "name": label,
            "reason": fp["reason"],
            "binding": {"binding":binding,"session":owner.map(|s|Kind::Session.reference(s.session_id,&s.name))}
        });
        projects::attach_ids(&mut payload, &projects);
        let request = Submission {
            kind: "import_conversation",
            display: label,
            dedup,
            payload,
        };
        let req = if let Some(previous) = request.duplicate(w, me, Some(e.agent_id))? {
            if previous.requested_projects()? != projects {
                return Err(Failure::conflict("Pending import has different projects. Cancel it before resubmitting."));
            }
            previous
        } else {
            request.commit(w, me, Some(&e), ttl)?
        };
        Ok(json!({
            "request_id": req.request_id,
            "status": "pending_approval",
            "requested_project_ids": projects::public(&projects)
        }))
    })
    .await
}
