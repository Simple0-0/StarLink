//! Contracts for the native drivers. No process is launched in the HTTP-only
//! or pull-only modes. An observed process is not an owned child process.
use crate::{interaction::InteractionPort, ports::*};
use serde_json::{Value, json};
use starlink_domain::{
    Code, Fault, Result,
    wire::{SessionId, fingerprint, native_id, workspace, workspace_key},
};
use std::{
    collections::{BTreeMap, HashMap},
    time::Duration,
};

#[derive(Clone, Copy)]
pub struct Environment<'a> {
    pub id: i64,
    pub version: i64,
    pub host: &'a str,
    pub definition: &'a starlink_domain::environment::Definition,
}
pub struct ExistingConnection<'a> {
    pub active_lease_id: &'a str,
    pub native_id: &'a str,
    pub port: u16,
    pub secret: &'a str,
}
pub struct Launch<'a> {
    pub environment: Environment<'a>,
    pub workspace: &'a str,
    pub additional_workspaces: &'a [String],
    pub model: Option<&'a str>,
    pub runtime_config: &'a Value,
    pub endpoint: &'a str,
    pub ticket: &'a str,
    pub connection: Option<ExistingConnection<'a>>,
    pub interactions: std::sync::Arc<dyn InteractionPort>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum WorkspaceEvidence {
    Unknown,
    Verified(String),
    Conflict(Vec<String>),
}
impl WorkspaceEvidence {
    pub fn collect<'a>(paths: impl IntoIterator<Item = &'a str>, ssh: bool) -> Self {
        let mut unique = BTreeMap::new();
        for path in paths {
            if let Ok(path) = workspace(path, ssh) {
                unique.entry(workspace_key(&path, ssh)).or_insert(path);
            }
        }
        let mut candidates: Vec<_> = unique.into_values().collect();
        match candidates.len() {
            0 => Self::Unknown,
            1 => Self::Verified(candidates.swap_remove(0)),
            _ => Self::Conflict(candidates),
        }
    }
    pub fn paths(&self) -> &[String] {
        match self {
            Self::Unknown => &[],
            Self::Verified(s) => std::slice::from_ref(s),
            Self::Conflict(v) => v,
        }
    }
    pub fn revision(&self, environment: i64, version: i64, native: &str, ssh: bool) -> String {
        fingerprint(&json!([
            environment,
            version,
            native,
            self.paths()
                .iter()
                .map(|p| workspace_key(p, ssh))
                .collect::<Vec<_>>()
        ]))
    }
}

pub struct Conversation {
    pub native_id: String,
    pub title: String,
    pub updated_at_ms: i64,
    pub workspace: WorkspaceEvidence,
}
impl Conversation {
    pub fn exact<'a>(all: &'a [Self], host: &str, id: &str) -> Result<&'a Self> {
        let target = native_id(host, id);
        let mut matches = all.iter().filter(|c| native_id(host, &c.native_id) == target);
        let hit = matches
            .next()
            .ok_or_else(|| Fault::new(Code::NotFound, "Native conversation not found."))?;
        if matches.next().is_some() {
            return Err(Fault::new(
                Code::Conflict,
                "Multiple native records share this conversation ID.",
            ));
        }
        Ok(hit)
    }
}

#[derive(serde::Serialize)]
pub struct HistoryBlock {
    pub kind: String,
    pub content: String,
    pub tool_name: Option<String>,
    pub tool_call_id: Option<String>,
}
#[derive(serde::Serialize)]
pub struct HistoryMessage {
    pub message_id: String,
    pub role: String,
    pub blocks: Vec<HistoryBlock>,
    pub created_at_ms: Option<i64>,
}
pub struct Model {
    pub id: String,
    pub name: String,
    pub efforts: Efforts,
    pub is_default: bool,
    pub default_effort: Option<String>,
    pub resolved_model: Option<String>,
}
pub enum Efforts {
    Unknown,
    Unsupported,
    Known(Vec<String>),
}
pub enum Models {
    Unsupported,
    Hint(Vec<Model>, String),
    Authoritative(Vec<Model>, String),
}
pub struct Observation<'a> {
    pub native_id: &'a str,
    pub workspace: Option<&'a str>,
    pub connection: Option<ExistingConnection<'a>>,
}

pub trait NativeDriver: Driver {
    fn check_ownership<'a>(&'a self, env: Environment<'a>, id: &'a str, cwd: &'a str)
    -> Call<'a, Result<()>>;

    fn probe_directories<'a>(
        &'a self,
        env: Environment<'a>,
        dirs: &'a [String],
    ) -> Call<'a, Result<Vec<Check>>>;
    fn list_models<'a>(&'a self, env: Environment<'a>) -> Call<'a, Result<Models>>;
    fn list_conversations<'a>(
        &'a self,
        env: Environment<'a>,
        root: Option<&'a str>,
    ) -> Call<'a, Result<Vec<Conversation>>>;
    fn resolve_conversation_workspace<'a>(
        &'a self,
        env: Environment<'a>,
        id: &'a str,
    ) -> Call<'a, Result<Conversation>>;
    fn read_private_history<'a>(
        &'a self,
        env: Environment<'a>,
        id: &'a str,
        root: Option<&'a str>,
        limit: usize,
    ) -> Call<'a, Result<Vec<HistoryMessage>>>;
    fn observe_execution<'a>(
        &'a self,
        env: Environment<'a>,
        targets: &'a [Observation<'a>],
    ) -> Call<'a, Result<HashMap<String, Activity>>>;
    fn snapshots(&self, environment: Option<i64>) -> Vec<Snapshot>;
    fn active_runtime(&self, session: SessionId) -> Option<Snapshot>;
    fn close_runtime<'a>(&'a self, identity: &'a RuntimeIdentity, why: &'a str) -> Call<'a, Result<()>>;
    fn close_environment<'a>(&'a self, environment: i64, why: &'a str) -> Call<'a, Result<()>>;
    fn reap_idle<'a>(&'a self, idle: Duration) -> Call<'a, Result<usize>>;
    fn close(&self) -> Call<'_, Result<()>>;
}

#[derive(Clone, serde::Serialize)]
pub struct Check {
    pub step: String,
    pub ok: bool,
    pub detail: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub role: Option<&'static str>,
}
