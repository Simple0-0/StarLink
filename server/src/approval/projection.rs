use crate::{
    App,
    auth::Actor,
    directory::limit,
    error::{Failure, Result},
    projects,
    store::{
        Db,
        records::{Approval, Environment},
    },
};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use starlink_domain::wire::{Kind, now, token};

impl Approval {
    pub fn requested_projects(&self) -> Result<Vec<i64>> {
        let src = if self.kind == "import_conversation" {
            &self.original_payload
        } else {
            &self.original_payload["session_creation"]
        };
        projects::ids(&src["project_ids"])
    }
    fn summary(&self) -> Option<Value> {
        let v = self.final_payload.as_ref()?;
        if self.kind == "import_conversation" {
            return None;
        }
        if self.kind == "register_agent" {
            let workspaces = v["workspaces"]
                .as_array()?
                .iter()
                .map(|w| json!({ "name": w["name"], "description": w["description"] }))
                .collect::<Vec<_>>();
            return Some(json!({
                "name": v["name"],
                "description": v["description"],
                "workspaces": workspaces,
                "allowed_permission_modes": v["allowed_permission_modes"],
                "default_model": v["default_model"],
                "max_live_agents": v["max_live_sessions"],
                "driver_kind": v["driver_kind"]
            }));
        }
        let intent = &self.original_payload["session_creation"];
        if let Some(items) = intent["workspaces"].as_array() {
            return Some(json!({
                "workspace": items.first()?["name"],
                "additional_workspaces": items[1..].iter().map(|w|&w["name"]).collect::<Vec<_>>(),
                "model": intent["model"]
            }));
        }
        Some(json!({
            "workspace_description": v["workspace_description"],
            "workspace_name": v["workspace_name"]
        }))
    }
    fn public_fields(&self) -> Value {
        let mut v = json!({
            "created_at_ms": self.created_at_ms,
            "decided_at_ms": self.decided_at_ms,
            "decision_reason": self.decision_reason,
            "display_name": self.display_name,
            "expires_at_ms": self.expires_at_ms,
            "kind": self.kind,
            "request_id": self.request_id,
            "status": self.status
        });
        if let Some(n) = &self.resulting_workspace_name {
            v["resulting_workspace_name"] = n.clone().into();
        }
        v
    }
    pub fn requester(&self) -> Result<Value> {
        let mut v = self.public_fields();
        if let Some(id) = self.target_agent_id {
            v["target_environment_id"] = Kind::Environment.id(id).into();
        }
        if let (Some(id), Some(n)) = (self.resulting_agent_id, &self.resulting_agent_name_snapshot) {
            v["resulting_environment"] = Kind::Environment.reference(id, n);
        }
        let intent = &self.original_payload["session_creation"];
        if self.kind == "import_conversation" || intent.is_object() {
            let selected = projects::public(&self.requested_projects()?);
            v["requested_project_ids"] = selected.clone();
            if self.resulting_session_id.is_some()
                && self
                    .final_payload
                    .as_ref()
                    .is_none_or(|f| f["adopt_session_id"].is_null())
            {
                v["applied_project_ids"] = selected;
                if let Some(source) = intent.get("workspace_source") {
                    v["workspace_source"] = source.clone();
                }
            }
        }
        if let (Some(id), Some(n)) = (self.resulting_session_id, &self.resulting_session_name_snapshot) {
            v["resulting_agent"] = Kind::Agent.reference(id, n);
        }
        if let Some(info) = self.summary() {
            v["final_summary"] = info;
        }
        Ok(v)
    }
    pub fn operator(&self, db: &Connection) -> Result<Value> {
        let mut v = self.public_fields();
        let status = db
            .prepare_cached("SELECT status FROM agent_session WHERE session_id=?")?
            .query_row([self.requester_session_id], |r| r.get::<_, String>(0))
            .optional()?
            .unwrap_or_else(|| "deleted".into());
        v["requester"] = json!({
            "agent_id": Kind::Agent.id(self.requester_agent_id),
            "agent_name": self.requester_agent_name_snapshot,
            "session_id": Kind::Session.id(self.requester_session_id),
            "session_name": self.requester_session_name_snapshot,
            "status": status
        });
        v["target_agent_id"] = json!(self.target_agent_id.map(|i| Kind::Agent.id(i)));
        v["target_agent_version_at_submit"] = json!(self.target_agent_version_at_submit);
        v["original_payload"] = self.original_payload.clone();
        v["original_payload_sha256"] = self.original_payload_sha256.clone().into();
        v["final_payload"] = json!(self.final_payload);
        v["final_payload_sha256"] = json!(self.final_payload_sha256);
        v["decided_by_actor"] = json!(self.decided_by_actor);
        v["updated_at_ms"] = self.updated_at_ms.into();
        v["version"] = self.version.into();
        if let (Some(id), Some(n)) = (self.resulting_agent_id, &self.resulting_agent_name_snapshot) {
            v["resulting_agent"] = Kind::Agent.reference(id, n);
        }
        if let (Some(id), Some(n)) = (self.resulting_session_id, &self.resulting_session_name_snapshot) {
            v["resulting_session"] = Kind::Session.reference(id, n);
        }
        Ok(v)
    }
}

pub async fn list(db: &Db, actor: &Actor, args: &Value) -> Result<Value> {
    let n = limit(args)?;
    let actor = actor.clone();
    let args = args.clone();
    db.read(move |db| {
        actor.recheck(db, now())?;
        let control = actor.ticket().is_none();
        let owner = if control { None } else { Some(actor.session()?.0) };
        let after = args["after_id"].as_str().map(str::trim).filter(|s| !s.is_empty());
        let time = if let Some(key) = after {
            Some(
                db.query_row(
                    "SELECT created_at_ms FROM approval_request
                WHERE request_id=?1 AND (?2 IS NULL OR requester_session_id=?2)",
                    params![key, owner],
                    |r| r.get::<_, i64>(0),
                )
                .optional()?
                .ok_or_else(|| Failure::missing("Approval cursor not found."))?,
            )
        } else {
            None
        };
        let mut rs = db
            .prepare_cached(
                "SELECT * FROM approval_request WHERE (?1 IS NULL OR requester_session_id=?1)
            AND (?2 IS NULL OR status=?2) AND (?3 IS NULL OR kind=?3)
            AND (?4 IS NULL OR created_at_ms<?4 OR (created_at_ms=?4
            AND request_id>?5)) ORDER BY created_at_ms DESC,request_id ASC
            LIMIT ?6",
            )?
            .query_map(
                params![
                    owner,
                    args["status"].as_str(),
                    args["kind"].as_str(),
                    time,
                    after,
                    n as i64 + 1
                ],
                Approval::row,
            )?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let more = if control { rs.len() >= n } else { rs.len() > n };
        rs.truncate(n);
        let next = rs.last().filter(|_| more).map(|r| &r.request_id);
        if control {
            let pending: i64 = db.query_row(
                "SELECT count(*) FROM approval_request WHERE status='pending'",
                [],
                |r| r.get(0),
            )?;
            Ok(json!({
                "approvals": rs.iter().map(|r|r.operator(db)).collect::<Result<Vec<_>>>()?,
                "pending_count": pending,
                "next_after_id": next
            }))
        } else {
            Ok(json!({
                "requests": rs.iter().map(Approval::requester).collect::<Result<Vec<_>>>()?,
                "next_after_id": next
            }))
        }
    })
    .await
}
pub async fn detail(app: &App, actor: &Actor, id: &str) -> Result<Value> {
    actor.control()?;
    let actor = actor.clone();
    let id = token(id, "request_id", 64)?.to_owned();
    let mut secrets: Vec<_> = app.settings.secrets.keys().cloned().collect();
    secrets.sort();
    app.db
        .read(move |db| {
            actor.recheck(db, now())?;
            let req = Approval::get(db, &id)?;
            let mut requested = vec![];
            for pid in req.requested_projects()? {
                let label = db.query_row("SELECT name FROM control_project WHERE project_id=?", [pid], |r| r.get::<_, String>(0)).optional()?;
                requested.push(json!({ "id": Kind::Project.id(pid), "name": label }));
            }
            let env = if let Some(eid) = req.target_agent_id {
                Environment::find(db, eid)?
            } else {
                None
            };
            let drift = env.as_ref().is_some_and(|e| req.target_agent_version_at_submit.is_some_and(|v| v != e.version));
            Ok(json!({
                "approval": req.operator(db)?,
                "available_secret_refs": secrets,
                "requested_projects": requested,
                "scope_notice": if req.kind=="import_conversation"{"导入后协作者将公开可见，可被其他协作者邀请或私聊。不会公开原生对话记录。已有隐藏身份不会因申请而公开。"}else{"Approved environments and workspaces become shared resources across this instance (requester receives no exclusive privilege)."},
                "target_agent": env.map(|e|e.detail(None)),
                "target_agent_version_drifted": drift
            }))
        })
        .await
}
