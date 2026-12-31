use crate::{
    error::{Failure, Result},
    store::records::{Environment, Session, Ticket},
};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use starlink_domain::environment::DRIVERS;
use starlink_domain::{
    Code,
    wire::{Kind, SessionId, identity_key, native_id, now, sha},
};
pub mod environments;

impl Environment {
    pub fn driver_kind_id(&self) -> Option<starlink_runtime::DriverKind> {
        serde_json::from_value(Value::String(self.driver_kind.clone())).ok()
    }
    pub fn available<'a>(
        &self,
        drivers: &'a starlink_runtime::Registry,
    ) -> Option<&'a starlink_runtime::Capabilities> {
        drivers.get(self.driver_kind_id()?).map(|d| d.capabilities())
    }
    pub fn namespace(&self) -> Result<String> {
        if self.wakeup_mode != "sdk_driver" {
            return Ok(format!(
                "{}:{}",
                if self.wakeup_mode == "pull_only" {
                    "pull"
                } else {
                    "http"
                },
                self.agent_id
            ));
        }
        if self.transport_kind == "ssh_process" {
            return Ok(format!(
                "ssh:{}:{}@{}:{}",
                self.driver_kind,
                crate::chat::text(&self.transport, "username")?,
                crate::chat::text(&self.transport, "host")?.trim().to_lowercase(),
                self.transport["port"]
                    .as_u64()
                    .ok_or_else(|| Failure::store("Invalid SSH port."))?
            ));
        }
        Ok(format!("local:{}", self.driver_kind))
    }
    pub fn host(&self) -> Option<String> {
        if self.wakeup_mode != "sdk_driver" {
            return None;
        }
        if self.transport_kind == "ssh_process" {
            let ns = self.namespace().ok()?;
            return Some(format!("remote_{}", &sha(ns)[..24]));
        }
        Some(self.driver_kind.clone())
    }
    pub fn count_leases(&self, db: &Connection, at: i64, exclude: Option<i64>) -> Result<i64> {
        Ok(db.query_row(
            "SELECT count(*) FROM agent_session WHERE agent_id=?
            AND status='active' AND active_lease_id IS NOT NULL
            AND active_lease_expires_at_ms>? AND session_id IS NOT ?",
            params![self.agent_id, at, exclude],
            |r| r.get(0),
        )?)
    }
    pub fn capacity(&self, db: &Connection, at: i64, exclude: Option<i64>) -> Result<()> {
        if let Some(cap) = self.max_live_sessions {
            let live = self.count_leases(db, at, exclude)?;
            if live >= cap {
                return Err(Failure::new(
                    Code::AgentLiveSessionsFull,
                    format!("Agent '{}' has reached max_live_sessions ({}).", self.name, cap),
                )
                .details(json!({
                    "agent_id": Kind::Agent.id(self.agent_id),
                    "live_sessions": live,
                    "max_live_sessions": cap
                })));
            }
        }
        Ok(())
    }
    pub fn delivery_mode(&self) -> &'static str {
        if self.wakeup_mode == "pull_only" {
            "active_fetch"
        } else {
            "auto_receive"
        }
    }
    pub fn required_mode(&self) -> bool {
        self.allowed_permission_modes.as_array().is_some_and(|v| {
            !v.is_empty()
                && !DRIVERS[&self.driver_kind]["baseline"].is_null()
                && !v.contains(&DRIVERS[&self.driver_kind]["baseline"])
        })
    }
    pub fn detail(&self, live: Option<i64>) -> Value {
        let default = self.default_workspace().map(|w| &w["name"]);
        let mut out = json!({
            "agent": Kind::Agent.reference(self.agent_id,&self.name),
            "allowed_permission_modes": self.allowed_permission_modes,
            "allows_native_default_permission_mode": !self.required_mode(),
            "created_at_ms": self.created_at_ms,
            "default_model": self.default_model,
            "default_workspace": default,
            "description": self.description,
            "driver_config": self.driver_config,
            "driver_kind": self.driver_kind,
            "native_host_namespace": self.host(),
            "launch_spec": self.launch_spec,
            "max_live_sessions": self.max_live_sessions,
            "mcp_callback": self.mcp_callback,
            "model_catalog": self.model_catalog,
            "permission_mode_required": self.required_mode(),
            "status": self.status,
            "transport": self.transport,
            "transport_kind": self.transport_kind,
            "updated_at_ms": self.updated_at_ms,
            "version": self.version,
            "wakeup_mode": self.wakeup_mode,
            "workspaces": self.workspaces,
            "workspaces_version": self.workspaces_version
        });
        if let Some(live) = live {
            out["live_sessions"] = live.into();
        }
        out
    }
}
impl Session {
    pub fn id(&self) -> SessionId {
        SessionId(self.session_id)
    }
    pub fn detail(&self, env: &Environment, running: bool) -> Value {
        let live =
            self.active_lease_id.is_some() && self.active_lease_expires_at_ms.is_some_and(|t| t > now());
        let reachable = match (env.status.as_str(), env.wakeup_mode.as_str()) {
            ("active", "http_push") => "http_push",
            ("active", "sdk_driver") if running => "managed_running",
            ("active", "sdk_driver") => "managed_on_demand",
            _ if live => "pull_connected",
            _ => "pull_offline",
        };
        json!({
            "session": Kind::Session.reference(self.session_id,&self.name),
            "agent_id": Kind::Agent.id(self.agent_id),
            "description": self.description,
            "discoverable": self.discoverable,
            "model": self.model,
            "reachability": reachable,
            "status": self.status,
            "agent": Kind::Agent.reference(env.agent_id,&env.name),
            "driver_kind": env.driver_kind,
            "wakeup_mode": env.wakeup_mode,
            "active_lease_expires_at_ms": self.active_lease_expires_at_ms,
            "additional_workspaces": self.additional_workspaces,
            "binding_status": self.binding_status,
            "config_version": self.config_version,
            "created_at_ms": self.created_at_ms,
            "enrollment_id": self.enrollment_id,
            "enrollment_identity_kind": self.enrollment_identity_kind,
            "external_session_id": self.external_session_id,
            "native_host_namespace": env.host(),
            "has_conversation_key": self.enrollment_conversation_key_sha256.is_some(),
            "is_auto_enrolled": self.enrollment_id.is_some(),
            "lease_active": live,
            "model_catalog_match": self.model_catalog_match,
            "model_verified_refresh_id": self.model_verified_refresh_id,
            "runtime_config": self.runtime_config,
            "updated_at_ms": self.updated_at_ms,
            "version": self.version,
            "workspace_root": self.workspace_root
        })
    }
}
impl Ticket {
    pub fn metadata(&self) -> Value {
        json!({
            "ticket_id": self.ticket_id,
            "session_id": SessionId(self.session_id).internal(),
            "ticket_origin": self.ticket_origin,
            "principal": SessionId(self.session_id).principal(),
            "status": self.status,
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
            "expires_at_ms": self.expires_at_ms,
            "issued_by_actor": self.issued_by_actor,
            "issued_by_enrollment_id": self.issued_by_enrollment_id,
            "issued_by_lease_id": self.issued_by_lease_id,
            "issued_by_runtime_id": self.issued_by_runtime_id,
            "version": self.version
        })
    }
}

pub fn native_owner(db: &Connection, host: &str, key: &str, at: i64) -> Result<Option<Session>> {
    if host.starts_with("remote_") {
        let mut st =
            db.prepare_cached("SELECT * FROM registered_agent WHERE transport_kind='ssh_process'")?;
        if !st
            .query_map([], Environment::row)?
            .collect::<rusqlite::Result<Vec<_>>>()?
            .iter()
            .any(|env| env.host().as_deref() == Some(host))
        {
            return Ok(None);
        }
    } else if matches!(host, "http_push" | "none") || DRIVERS.get(host).is_none() {
        return Ok(None);
    }
    let mut owner = None;
    let mut hashes = std::collections::HashMap::new();
    let mut stmt = db.prepare_cached(
        "SELECT s.* FROM agent_session s WHERE (s.external_session_id=? COLLATE NOCASE
        AND (s.status='active' OR EXISTS (SELECT 1
        FROM session_runtime_lease r WHERE r.session_id=s.session_id
        AND r.lease_expires_at_ms>?))) OR (s.status='active'
        AND s.enrollment_identity_kind='conversation'
        AND s.external_session_id IS NULL)",
    )?;
    for candidate in stmt.query_map(params![key, at], Session::row)? {
        let s = candidate?;
        let matches = if let Some(id) = &s.external_session_id {
            Environment::get(db, s.agent_id)?.host().as_deref() == Some(host) && native_id(host, id) == key
        } else if let Some(enr) = &s.enrollment_id {
            if !hashes.contains_key(enr) {
                hashes.insert(enr.clone(), identity_key(enr, "conversation", host, key)?.0);
            }
            s.enrollment_conversation_key_sha256.as_ref() == hashes.get(enr)
        } else {
            false
        };
        if matches {
            if owner.is_some() {
                return Err(Failure::conflict(
                    "Multiple AgentSessions claim this conversation. Resolve the conflict before import.",
                ));
            }
            if s.status == "closed" {
                return Err(Failure::conflict(
                    "The previous runtime is still closing. Retry after it exits.",
                ));
            }
            owner = Some(s);
        }
    }
    Ok(owner)
}
pub mod maintenance;

impl Environment {
    pub fn default_workspace(&self) -> Option<&Value> {
        let choices = self.workspaces.as_array()?;
        if choices.len() == 1 {
            choices.first()
        } else {
            choices.iter().find(|v| v["is_default"] == true)
        }
    }
    pub fn choices(&self) -> Value {
        let default = self.default_workspace();
        let mode = match default {
            Some(w) if w["is_default"] == true => "explicit_default",
            Some(_) => "sole_workspace",
            None if self.workspaces.as_array().is_none_or(|v| v.is_empty()) => "no_registered",
            None => "needs_selection",
        };
        let style = if self.transport_kind == "ssh_process" || cfg!(unix) {
            "posix"
        } else {
            "windows"
        };
        json!({
            "host_path_style": style,
            "workspace_selection_mode": mode,
            "workspaces_version": self.workspaces_version,
            "default_workspace": default.map(|w|&w["name"]),
            "workspaces": self.workspaces.as_array().into_iter().flatten().map(|w|json!({"name":w["name"],"description":w["description"]})).collect::<Vec<_>>()
        })
    }
    pub fn qualify(db: &Connection, reference: &Value, kind: Kind, active: bool) -> Result<Self> {
        let id = kind.parse(crate::chat::text(reference, "id")?)?;
        let e = Environment::get(db, id)?;
        if e.name.trim() != crate::chat::text(reference, "name")?.trim() {
            return Err(Failure::new(
                Code::NameIdMismatch,
                "Environment name does not match its ID.",
            ));
        }
        if active && e.status != "active" {
            return Err(Failure::denied("Environment disabled."));
        }
        Ok(e)
    }
}
pub mod credentials;
pub mod deletion;
pub mod native;
pub mod sessions;
