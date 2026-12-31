//! A worker owns an execution generation, never the user's native process.
//! One authority check is shared by dispatch, lease maintenance and native answers.
use crate::{
    error::{Failure, Result},
    store::records::{Environment, Session, Ticket},
};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use starlink_domain::wire::{fingerprint, now};
use starlink_runtime::RuntimeIdentity;
use std::sync::Arc;

pub fn environment_key(env: &Environment) -> String {
    fingerprint(&json!([
        env.agent_id,
        env.wakeup_mode,
        env.driver_kind,
        env.transport,
        env.launch_spec,
        env.driver_config,
        env.mcp_callback
    ]))
}
pub struct Authority {
    pub runtime: RuntimeIdentity,
    pub ticket: String,
    pub agent_id: i64,
    pub agent_name: String,
    pub driver: String,
    pub session_name: String,
    pub workspace: Option<String>,
    pub extras: Value,
    pub host: String,
    environment: String,
}
impl Authority {
    pub fn capture(runtime: &RuntimeIdentity, ticket: &str, e: &Environment, s: &Session) -> Arc<Self> {
        let t = &e.transport;
        let host = if e.transport_kind == "ssh_process" {
            format!(
                "ssh://{}@{}:{}",
                t["username"].as_str().unwrap_or_default(),
                t["host"].as_str().unwrap_or_default(),
                t["port"]
            )
        } else {
            "local".into()
        };
        Arc::new(Self {
            runtime: runtime.clone(),
            ticket: ticket.into(),
            agent_id: e.agent_id,
            agent_name: e.name.clone(),
            driver: e.driver_kind.clone(),
            session_name: s.name.clone(),
            workspace: s.workspace_root.clone(),
            extras: s.additional_workspaces.clone(),
            host,
            environment: environment_key(e),
        })
    }
    pub fn check(&self, db: &Connection) -> Result<()> {
        let sid = self.runtime.session.0;
        let s = Session::get(db, sid)?;
        let e = Environment::get(db, self.agent_id)?;
        let tk = Ticket::get(db, &self.ticket)?;
        let at = now();
        let permitted = s.status == "active"
            && e.status == "active"
            && s.agent_id == self.agent_id
            && self.environment == environment_key(&e)
            && self.workspace == s.workspace_root
            && self.extras.as_array().into_iter().flatten().all(|v| {
                s.additional_workspaces
                    .as_array()
                    .is_some_and(|dirs| dirs.contains(v))
            })
            && tk.status == "active"
            && tk.ticket_origin == "managed_runtime"
            && tk.session_id == sid
            && tk.issued_by_runtime_id.as_ref() == Some(&self.runtime.instance)
            && tk.expires_at_ms.is_some_and(|expires| expires > at)
            && owned(db, &self.runtime, at)?;
        if !permitted {
            return Err(Failure::denied("Runtime authority is no longer valid."));
        }
        Ok(())
    }
}
pub fn owned(db: &Connection, r: &RuntimeIdentity, at: i64) -> Result<bool> {
    Ok(db.query_row("SELECT EXISTS(SELECT 1 FROM session_runtime_lease WHERE session_id=? AND runtime_instance_id=? AND owner_worker_id=? AND generation=? AND runtime_fingerprint=? AND lease_expires_at_ms>? AND state!='closing')",
    params![r.session.0,r.instance,r.worker,r.generation,r.fingerprint,at],|row|row.get(0))?)
}
