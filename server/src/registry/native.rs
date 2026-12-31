//! Import is split at the device boundary. The caller receives no write
//! transaction during read-only native discovery and directory verification.
use super::{
    environments::allowed_path,
    native_owner,
    sessions::{SessionDraft, validate_folders},
};
use crate::{
    App,
    auth::Actor,
    chat::{operation, text},
    command::Command,
    error::{Failure, Result},
    projects::{self, Delta, Item},
    signals::Signal,
    store::{
        Write,
        records::{Environment, Session},
    },
};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use starlink_domain::{
    environment::Definition,
    wire::{Kind, canonical, native_id, now, token, workspace, workspace_key},
};
use starlink_runtime::native::{Conversation, Environment as Target, NativeDriver, WorkspaceEvidence};
use std::sync::Arc;

pub struct Host<'a> {
    pub driver: &'a dyn NativeDriver,
    pub env: &'a Environment,
    pub definition: Definition,
    pub namespace: String,
}
impl<'a> Host<'a> {
    pub fn open(app: &'a App, env: &'a Environment) -> Result<Self> {
        let kind = env
            .driver_kind_id()
            .ok_or_else(|| crate::approval::driver_missing(env))?;
        let driver = app
            .drivers
            .get(kind)
            .ok_or_else(|| crate::approval::driver_missing(env))?;
        if !driver.capabilities().supports_managed_execution {
            return Err(Failure::invalid(format!(
                "Driver '{}' does not currently support managed conversation inspection.",
                env.driver_kind
            )));
        }
        let mut material = env.detail(None);
        material["name"] = json!(env.name);
        let definition = Definition::parse(&material)?;
        super::environments::policy(&app.settings.options, &definition)?;
        Ok(Self {
            driver: app
                .drivers
                .native(kind)
                .ok_or_else(|| crate::approval::driver_missing(env))?,
            env,
            definition,
            namespace: env.namespace()?,
        })
    }
    pub fn target(&self) -> Target<'_> {
        Target {
            id: self.env.agent_id,
            version: self.env.version,
            host: &self.namespace,
            definition: &self.definition,
        }
    }
}
pub fn binding(db: &Connection, env: &Environment, id: &str, at: i64) -> Result<Value> {
    let host = env
        .host()
        .ok_or_else(|| Failure::invalid("Import requires a managed environment."))?;
    let s = native_owner(db, &host, id, at)?;
    let status = match s.as_ref() {
        None => "new",
        Some(s) if s.external_session_id.is_some() => "managed",
        Some(_) => "enrolled",
    };
    Ok(json!({
        "binding": status,
        "session": s.map(|s|Kind::Session.reference(s.session_id,&s.name))
    }))
}
fn key(env: &Environment, raw: &str) -> Result<String> {
    let id = token(raw, "external_session_id", 255)?;
    Ok(native_id(&env.driver_kind, id))
}

fn visible(app: &App, item: &Conversation, ssh: bool) -> bool {
    let policy = &app.settings.options;
    policy.allowed_workspace_root.is_empty()
        || !item.workspace.paths().is_empty()
            && item
                .workspace
                .paths()
                .iter()
                .all(|p| allowed_path(policy, p, ssh).is_ok())
}
pub async fn inspect(app: &App, actor: &Actor, env: Environment, args: &Value) -> Result<Value> {
    actor.control()?;
    let ssh = env.transport_kind == "ssh_process";
    let filter = args["workspace_root"]
        .as_str()
        .filter(|p| !p.trim().is_empty())
        .map(|p| workspace(p, ssh))
        .transpose()?;
    if let Some(root) = &filter {
        allowed_path(&app.settings.options, root, ssh)?;
    }
    let host = Host::open(app, &env)?;
    let rows = if let Some(input) = args["external_session_id"].as_str() {
        if filter.is_some() {
            return Err(Failure::invalid("Choose either an exact ID or a workspace."));
        }
        let id = key(&env, input)?;
        let record = host
            .driver
            .resolve_conversation_workspace(host.target(), &id)
            .await?;
        if key(&env, &record.native_id)? != id {
            return Err(Failure::conflict(
                "The driver returned a different native conversation.",
            ));
        }
        vec![record]
    } else {
        host.driver
            .list_conversations(host.target(), filter.as_deref())
            .await?
    };
    let caller = actor.clone();
    let owner = app.clone();
    app.db
        .read(move |db| {
            caller.recheck(db, now())?;
            let live = Environment::get(db, env.agent_id)?;
            if live.version != env.version {
                return Err(Failure::conflict(
                    "Execution environment changed during native lookup.",
                ));
            }
            let mut items = vec![];
            let mut count = 0;
            for row in rows {
                if !visible(&owner, &row, ssh) {
                    count += 1;
                    continue;
                }
                let id = key(&env, &row.native_id)?;
                let mut item = binding(db, &env, &id, now())?;
                let (status, root, candidates) = match &row.workspace {
                    WorkspaceEvidence::Unknown => ("unknown", None, &[][..]),
                    WorkspaceEvidence::Verified(s) => ("verified", Some(s), &[][..]),
                    WorkspaceEvidence::Conflict(paths) => ("conflict", None, paths.as_slice()),
                };
                item["external_session_id"] = row.native_id.into();
                item["title"] = row.title.into();
                item["updated_at_ms"] = row.updated_at_ms.into();
                item["workspace_root"] = json!(root);
                item["workspace_root_source"] = status.into();
                item["workspace_candidates"] = json!(candidates);
                item["workspace_revision"] =
                    row.workspace.revision(env.agent_id, env.version, &id, ssh).into();
                items.push(item);
            }
            Ok(json!({
                "agent": Kind::Agent.reference(env.agent_id,&env.name),
                "conversations": items,
                "filtered_unverified_count": count
            }))
        })
        .await
}
pub struct Verified {
    agent: i64,
    version: i64,
    native_id: String,
    folder: String,
    extra: Vec<String>,
}
pub async fn verify(app: &App, actor: &Actor, e: &Environment, raw: &str, v: &Value) -> Result<Verified> {
    actor.control()?;
    if e.wakeup_mode != "sdk_driver" {
        return Err(Failure::invalid("Import requires a managed environment."));
    }
    let ssh = e.transport_kind == "ssh_process";
    let id = key(e, raw)?;
    let mut primary = v["workspace_root"].as_str();
    if let Some(label) = v["workspace_name"].as_str() {
        if primary.is_some() {
            return Err(Failure::invalid("Choose only one workspace."));
        }
        let label = starlink_domain::wire::fold(label.trim());
        primary = Some(
            e.workspaces
                .as_array()
                .into_iter()
                .flatten()
                .find(|w| starlink_domain::wire::fold(w["name"].as_str().unwrap_or_default()) == label)
                .and_then(|w| w["path"].as_str())
                .ok_or_else(|| Failure::invalid("Unknown workspace."))?,
        );
    }
    let host = Host::open(app, e)?;
    let record = host
        .driver
        .resolve_conversation_workspace(host.target(), &id)
        .await?;
    if key(e, &record.native_id)? != id {
        return Err(Failure::conflict(
            "Driver returned a different native conversation.",
        ));
    }
    if !visible(app, &record, ssh) {
        return Err(Failure::missing(
            "Native conversation unavailable under workspace policy.",
        ));
    }
    let evidence = record.workspace;
    if let Some(revision) = v["workspace_revision"].as_str()
        && revision != evidence.revision(e.agent_id, e.version, &id, ssh)
    {
        return Err(Failure::conflict("原生工作目录证据已变化，请重新核验并确认。"));
    }
    if primary.is_none()
        && let WorkspaceEvidence::Verified(path) = &evidence
    {
        primary = Some(path);
    }
    let (root, extra) = validate_folders(&app.settings.options, e, primary, &v["additional_workspaces"])?;
    let folder =
        root.ok_or_else(|| Failure::invalid("无法唯一识别主工作目录，请选择候选目录或手动填写。"))?;
    if !evidence.paths().is_empty()
        && !evidence
            .paths()
            .iter()
            .any(|p| workspace_key(p, ssh) == workspace_key(&folder, ssh))
    {
        return Err(Failure::invalid("所选目录与当前原生对话记录不符，请重新核验。"));
    }
    let dirs = std::iter::once(&folder)
        .chain(extra.iter())
        .cloned()
        .collect::<Vec<_>>();
    let checks = host.driver.probe_directories(host.target(), &dirs).await?;
    if checks.is_empty() || checks.iter().any(|c| !c.ok) {
        return Err(Failure::invalid("Native workspace is unavailable."));
    }
    Ok(Verified {
        agent: e.agent_id,
        version: e.version,
        native_id: id,
        folder,
        extra,
    })
}
impl Verified {
    pub fn publish(
        self,
        w: &mut Write<'_>,
        app: &App,
        e: &Environment,
        raw: &Value,
        ids: Vec<i64>,
    ) -> Result<(Session, &'static str)> {
        if self.agent != e.agent_id || self.version != e.version {
            return Err(Failure::conflict(
                "Execution environment changed during native import.",
            ));
        }
        let host = e
            .host()
            .ok_or_else(|| Failure::invalid("Missing native namespace."))?;
        let owner = native_owner(w, &host, &self.native_id, w.at)?;
        let expected = raw["adopt_session_id"]
            .as_str()
            .map(|id| Kind::Session.parse(id))
            .transpose()?;
        if !ids.is_empty() && (owner.is_some() || expected.is_some()) {
            return Err(Failure::conflict(
                "Only a new conversation can be assigned initial projects.",
            ));
        }
        if let Some(existing) = &owner
            && existing.external_session_id.is_some()
        {
            if existing.agent_id != e.agent_id || expected.is_some() {
                return Err(Failure::conflict("Conversation already managed."));
            }
            return Ok((existing.clone(), "existing"));
        }
        if owner.as_ref().map(|s| s.session_id) != expected {
            return Err(Failure::conflict("Confirm the exact enrolled identity."));
        }
        let mut intent = raw.clone();
        intent["workspace_root"] = self.folder.into();
        intent["additional_workspaces"] = json!(self.extra);
        intent["workspace_name"] = Value::Null;
        let binding = format!("{}:{}", e.namespace()?, self.native_id);
        let (id, status) = if let Some(s) = owner {
            if Environment::get(w, s.agent_id)?.wakeup_mode != "pull_only" {
                return Err(Failure::conflict("Only a pull-only enrollment can be adopted."));
            }
            if intent["initial_prompt"].as_str().is_some_and(|v| !v.is_empty()) {
                return Err(Failure::invalid("Adoption retains the existing introduction."));
            }
            intent["name"] = json!(s.name);
            intent["description"] = json!(s.description);
            intent["discoverable"] = s.discoverable.into();
            let draft = SessionDraft::prepare(&app.settings.options, e, &intent, false)?;
            w.execute(
                "UPDATE agent_session SET
                    agent_id=?,workspace_root=?,additional_workspaces_json=?,model=?,model_catalog_match=?,model_verified_refresh_id=?,runtime_config_json=?,
                    config_version=config_version+1,version=version+1,updated_at_ms=?
                    WHERE session_id=?",
                params![
                    e.agent_id,
                    draft.workspace,
                    canonical(&json!(draft.extra)),
                    draft.model,
                    draft.match_status,
                    draft.verified_refresh,
                    canonical(&draft.config),
                    w.at,
                    s.session_id
                ],
            )?;
            (s.session_id, "adopted")
        } else {
            let id = w.allocate()?;
            SessionDraft::prepare(&app.settings.options, e, &intent, false)?.insert(w, e.agent_id, id)?;
            Delta {
                add: ids,
                remove: vec![],
            }
            .apply(w, Item::Session, &[id])?;
            (id, "imported")
        };
        w.execute(
            "UPDATE agent_session SET
            binding_status='bound',external_session_id=?,active_external_binding_key=?
            WHERE session_id=?",
            params![self.native_id, binding, id],
        )?;
        w.notify(Signal::Directory);
        Ok((Session::get(w, id)?, status))
    }
}
pub async fn direct_import(app: &App, actor: &Actor, v: &Value) -> Result<Value> {
    actor.control()?;
    let ids = projects::ids(&v["project_ids"])?;
    if !ids.is_empty() && !v["adopt_session_id"].is_null() {
        return Err(Failure::invalid(
            "An adopted session keeps its existing projects.",
        ));
    }
    let mut fp = json!({
        "description": v["description"].as_str().unwrap_or_default(),
        "initial_prompt": v["initial_prompt"].as_str().unwrap_or_default(),
        "discoverable": v["discoverable"]==true
    });
    for k in [
        "agent",
        "external_session_id",
        "name",
        "workspace_name",
        "workspace_root",
        "workspace_revision",
        "additional_workspaces",
        "model",
        "runtime_config",
        "adopt_session_id",
    ] {
        fp[k] = v[k].clone();
    }
    projects::attach_ids(&mut fp, &ids);
    let cmd = Arc::new(Command::new(
        actor,
        "control_conversation_import",
        operation(v)?,
        &fp,
    )?);
    if let Some(previous) = cmd.probe(&app.db).await? {
        return Ok(previous.public);
    }
    let target = fp["agent"].clone();
    let env = app
        .db
        .read(move |db| Environment::qualify(db, &target, Kind::Agent, true))
        .await?;
    let verified = verify(app, actor, &env, text(v, "external_session_id")?, v).await?;
    let owner = app.clone();
    app.db
        .write(move |w| {
            cmd.commit(w, |w| {
                let current = Environment::qualify(w, &fp["agent"], Kind::Agent, true)?;
                let (s, status) = verified.publish(w, &owner, &current, &fp, ids)?;
                Ok(crate::command::Receipt::public(
                    json!({ "session_detail": s.detail(&current,false), "result": status }),
                ))
            })
        })
        .await
        .map(|r| r.public)
}
