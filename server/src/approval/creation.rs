//! A session with unregistered directories is a single, immutable proposal.
//! Domain validation is identical at submission and at publication. No session
//! is published, and no registered directory is added, until the final commit.
use super::submit::Submission;
use crate::{
    App,
    chat::text,
    error::{Failure, Result},
    projects::{self, Delta, Item},
    registry::{environments, sessions::SessionDraft},
    store::{
        Write,
        records::{Approval, Environment, Session},
    },
};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    environment::DRIVERS,
    wire::{Kind, fingerprint, fold, workspace, workspace_key},
};
use std::collections::{HashMap, HashSet};

fn changed() -> Failure {
    Failure::new(
        Code::TargetAgentVersionConflict,
        "Execution environment changed. Cancel and resubmit the creation request.",
    )
}
fn environment_digest(env: &Environment) -> String {
    let catalog = fingerprint(&json!({
        "driver_config": env.driver_config,
        "driver_kind": env.driver_kind,
        "launch_spec": env.launch_spec,
        "secret_env_sha256": null,
        "transport": env.transport
    }));
    fingerprint(&json!({
        "agent": env.agent_id,
        "launch": catalog,
        "callback": env.mcp_callback,
        "permission_modes": env.allowed_permission_modes
    }))
}

fn available_name(path: &str, used: &HashSet<String>) -> String {
    let leaf = path
        .trim_end_matches(['\\', '/'])
        .rsplit(['\\', '/'])
        .next()
        .unwrap_or_default()
        .trim();
    let leaf = if leaf.is_empty() || leaf.ends_with(':') {
        "workspace"
    } else {
        leaf
    };
    let stem = leaf.chars().take(64).collect::<String>().trim().to_owned();
    let mut candidate = stem.clone();
    let mut count = 1;
    while used.contains(&fold(&candidate)) {
        count += 1;
        let suffix = format!("-{count}");
        candidate = stem
            .chars()
            .take(64 - suffix.len())
            .chain(suffix.chars())
            .collect();
    }
    candidate
}

fn resolve(env: &Environment, request: &Value) -> Result<Vec<Value>> {
    let ssh = env.transport_kind == "ssh_process";
    let mut names = HashSet::new();
    let mut paths = HashMap::new();
    let registered = env
        .workspaces
        .as_array()
        .ok_or_else(|| Failure::store("Invalid registered workspaces."))?;
    for entry in registered {
        names.insert(fold(text(entry, "name")?));
        let key = workspace_key(text(entry, "path")?, ssh);
        paths.entry(key).or_insert(entry.clone());
    }
    let mut list = vec![];
    let mut additions = 0;
    for choice in std::iter::once(&request["workspace"])
        .chain(request["additional_workspaces"].as_array().into_iter().flatten())
    {
        let value = text(choice, "value")?;
        if choice["kind"] == "name" {
            let key = fold(value);
            let entry = registered
                .iter()
                .find(|w| w["name"].as_str().is_some_and(|n| fold(n) == key))
                .ok_or_else(|| Failure::invalid("Unknown workspace name. Choose a registered name or request a new directory by path.").details(env.choices()))?;
            list.push(json!({ "name": entry["name"], "path": entry["path"], "add": false }));
        } else {
            let path = workspace(value, ssh)?;
            if ssh && path.starts_with("//") || !ssh && !std::path::Path::new(&path).is_absolute() {
                return Err(Failure::invalid(
                    "Expected an absolute path on the execution host.",
                ));
            }
            let key = workspace_key(&path, ssh);
            if let Some(entry) = paths.get(&key) {
                list.push(json!({ "name": entry["name"], "path": entry["path"], "add": false }));
            } else {
                let label = available_name(&path, &names);
                names.insert(fold(&label));
                let entry = json!({ "name": label, "path": path, "add": true });
                paths.insert(key, entry.clone());
                list.push(entry);
                additions += 1;
            }
        }
    }
    if additions + registered.len() > 64 {
        return Err(Failure::invalid(
            "Adding these directories exceeds the environment workspace limit.",
        ));
    }
    Ok(list)
}

fn reviewed(env: &Environment, rows: &[Value]) -> Result<Vec<Value>> {
    let ssh = env.transport_kind == "ssh_process";
    let mut add = vec![];
    for row in rows {
        let key = fold(text(row, "name")?);
        let path = workspace_key(text(row, "path")?, ssh);
        let entries = env.workspaces.as_array().ok_or_else(changed)?;
        if entries
            .iter()
            .any(|ws| ws["name"] == row["name"] && ws["path"] == row["path"])
        {
            continue;
        }
        if row["add"] != true
            || entries.iter().any(|w| {
                fold(w["name"].as_str().unwrap_or("")) == key
                    || workspace_key(w["path"].as_str().unwrap_or(""), ssh) == path
            })
        {
            return Err(Failure::conflict(
                "Workspace mapping changed. Cancel and resubmit the session request.",
            ));
        }
        add.push(json!({ "name": row["name"], "path": row["path"], "description": "" }));
    }
    Ok(add)
}

fn selection(driver: &str, request: &Value) -> Result<Value> {
    let mut config = json!({});
    if !request["permission_mode"].is_null() {
        let field = match driver {
            "codex" => "approval_policy",
            "claude_code" => "permission_mode",
            _ => "mode",
        };
        config[field] = request["permission_mode"].clone();
    }
    if !request["effort"].is_null() {
        config["effort"] = request["effort"].clone();
    }
    if request["sandbox"] == true {
        if DRIVERS[driver]["sandbox"] != true {
            return Err(Failure::invalid("Driver does not support sandbox."));
        }
        if driver == "codex" {
            config["sandbox_mode"] = "read-only".into();
        } else {
            config["sandbox"] = true.into();
        }
    }
    Ok(config)
}

fn prepare(app: &App, e: &Environment, intent: &Value, rows: &[Value]) -> Result<SessionDraft> {
    let first = rows.first().ok_or_else(changed)?;
    let v = json!({
        "name": intent["session"]["name"],
        "initial_prompt": intent["initial_prompt"],
        "description": intent["description"],
        "model": intent["model"],
        "discoverable": true,
        "workspace_root": first["path"],
        "additional_workspaces": rows.iter().skip(1).map(|w|&w["path"]).collect::<Vec<_>>(),
        "runtime_config": intent["runtime_config"]
    });
    SessionDraft::prepare(&app.settings.options, e, &v, true)
}

pub fn request(w: &mut Write<'_>, app: &App, caller: i64, e: &Environment, args: &Value) -> Result<Value> {
    if e.available(&app.drivers)
        .is_none_or(|cap| !cap.supports_managed_execution)
    {
        return Err(Failure::conflict(format!(
            "Agent '{}' does not currently support managed execution (managed_execution_not_available).",
            e.name
        )));
    }
    if args["expected_workspaces_version"]
        .as_i64()
        .is_some_and(|x| x != e.workspaces_version)
    {
        return Err(changed().details(e.choices()));
    }
    let rows = resolve(e, args)?;
    let id = w.allocate()?;
    let ids = projects::ids(&args["project_ids"])?;
    let source = if args["workspace"]["kind"] == "name" {
        "explicit_name"
    } else {
        "explicit_path"
    };
    let mut intent = json!({
        "session": Kind::Session.reference(id,text(args,"name")?),
        "description": args["description"],
        "initial_prompt": args["initial_prompt"].as_str().unwrap_or_default(),
        "model": args["model"],
        "runtime_config": selection(&e.driver_kind,args)?,
        "environment": environment_digest(e),
        "expected_workspaces_version": args["expected_workspaces_version"],
        "workspaces": rows,
        "workspace_source": source
    });
    let draft = prepare(app, e, &intent, &rows)?;
    if rows.iter().any(|r| r["add"] == true) {
        projects::require_projects(w, ids.iter().copied())?;
        projects::attach_ids(&mut intent, &ids);
        intent["runtime_config"] = draft.config;
        let new = Submission {
            kind: "add_workspace",
            display: draft.label,
            dedup: format!("instantiate:{id}"),
            payload: json!({ "session_creation": intent }),
        };
        let req = new.commit(w, caller, Some(e), app.settings.options.approval_ttl_hours)?;
        return Ok(json!({
            "status": "pending_approval",
            "request_id": req.request_id,
            "requested_project_ids": projects::public(&ids)
        }));
    }
    let row = draft.insert(w, e.agent_id, id)?;
    let applied = projects::public(&ids);
    Delta {
        add: ids,
        remove: vec![],
    }
    .apply(w, Item::Session, &[id])?;
    Ok(json!({
        "status": "created",
        "additional_workspaces": rows.iter().skip(1).map(|w|&w["name"]).collect::<Vec<_>>(),
        "environment": Kind::Environment.reference(e.agent_id,&e.name),
        "model": row.model,
        "model_catalog_match": row.model_catalog_match,
        "permission_mode": args["permission_mode"],
        "agent": Kind::Agent.reference(id,&row.name),
        "workspace": rows[0]["name"],
        "workspace_source": source,
        "applied_project_ids": applied
    }))
}

pub fn approve(
    w: &mut Write<'_>,
    app: &App,
    req: &Approval,
    e: &Environment,
) -> Result<(Environment, Session)> {
    let intent = &req.original_payload["session_creation"];
    if e.wakeup_mode != "sdk_driver"
        || e.available(&app.drivers)
            .is_none_or(|cap| !cap.supports_managed_execution)
        || intent["environment"] != environment_digest(e)
        || intent["expected_workspaces_version"]
            .as_i64()
            .is_some_and(|v| v != e.workspaces_version)
    {
        return Err(changed());
    }
    let ids = req.requested_projects()?;
    if let Err(err) = projects::require_projects(w, ids.iter().copied()) {
        return Err(if err.code == Code::NotFound {
            Failure::conflict("申请所选的项目已删除，请拒绝申请并重新提交。")
        } else {
            err
        });
    }
    let rows = intent["workspaces"].as_array().ok_or_else(changed)?;
    let draft = prepare(app, e, intent, rows)?;
    let additions = reviewed(e, rows)?;
    let env = environments::append(w, &app.settings.options, e, &additions)?;
    let id = Kind::Session.parse(text(&intent["session"], "id")?)?;
    let session = draft.insert(w, env.agent_id, id)?;
    Delta {
        add: ids,
        remove: vec![],
    }
    .apply(w, Item::Session, &[id])?;
    Ok((env, session))
}
