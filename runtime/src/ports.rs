use serde::{Deserialize, Serialize};
use serde_json::Value;
use starlink_domain::{Fault, Result, wire::SessionId};
use std::{
    collections::{BTreeSet, HashMap},
    future::Future,
    pin::Pin,
    sync::Arc,
    time::Instant,
};

pub type Call<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

#[derive(Clone, Copy, Eq, PartialEq, Hash, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DriverKind {
    ClaudeCode,
    AntigravityCli,
    Codex,
    Opencode,
    GrokBuild,
    DeepseekHarness,
    HttpPush,
}
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Activity {
    Unknown,
    Idle,
    Running,
    WaitingApproval,
    WaitingInput,
    WaitingInteraction,
}
#[derive(Clone, Copy, Eq, PartialEq, Ord, PartialOrd, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum InteractionKind {
    Permission,
    UserInput,
}
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Evidence {
    Written,
    Accepted,
    AwaitingConfirmation,
    ClaudeAssistant,
    CodexUserMessage,
    AcpTurn,
    NativeResult,
}
impl Evidence {
    pub fn confirms(self) -> bool {
        matches!(
            self,
            Self::ClaudeAssistant | Self::CodexUserMessage | Self::AcpTurn | Self::NativeResult
        )
    }
}
#[derive(Clone, Copy, Eq, PartialEq, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Guarantee {
    SessionQueueAccepted,
    ProcessStdinDispatched,
    InvitationDispatched,
    ApprovalResultDispatched,
}
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Timing {
    Next,
    Later,
}
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct RuntimeIdentity {
    pub session: SessionId,
    pub instance: String,
    pub worker: String,
    pub generation: i64,
    pub fingerprint: String,
}
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct Input {
    pub subject: SessionId,
    pub runtime: Option<RuntimeIdentity>,
    pub delivery_id: String,
    pub input_id: String,
}
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Source<'a> {
    Messages(i64),
    Invitation(i64),
    Approval(&'a str),
}
impl Source<'_> {
    pub fn kind(self) -> &'static str {
        match self {
            Self::Messages(_) => "chat_messages",
            Self::Invitation(_) => "group_invitation",
            Self::Approval(_) => "approval_result",
        }
    }
    pub fn chat(self) -> Option<i64> {
        match self {
            Self::Messages(c) | Self::Invitation(c) => Some(c),
            Self::Approval(_) => None,
        }
    }
    pub fn guarantee(self, default: Guarantee) -> Guarantee {
        match self {
            Self::Messages(_) => default,
            Self::Invitation(_) => Guarantee::InvitationDispatched,
            Self::Approval(_) => Guarantee::ApprovalResultDispatched,
        }
    }
}

pub struct Capabilities {
    pub supports_mid_turn_input: bool,
    pub supports_warm_process: bool,
    pub max_in_flight_inputs: usize,
    pub supports_concurrent_executors: bool,
    pub delivery_guarantee: Guarantee,
    pub supports_model_listing: bool,
    pub supports_managed_execution: bool,
    pub interaction_kinds: BTreeSet<InteractionKind>,
}
impl Capabilities {
    pub fn public(&self) -> Value {
        serde_json::json!({"interaction_kinds":self.interaction_kinds,
        "supports_managed_execution":self.supports_managed_execution,"supports_mid_turn_input":self.supports_mid_turn_input,
        "supports_model_listing":self.supports_model_listing})
    }
}
#[derive(Clone)]
pub struct Snapshot {
    pub identity: RuntimeIdentity,
    pub environment: i64,
    pub native_session: Option<String>,
    pub inputs: BTreeSet<String>,
    pub turn_active: bool,
    pub can_append_now: bool,
    pub last_activity: Instant,
    pub starting: bool,
    pub has_pending_request: bool,
    pub blocking: BTreeSet<InteractionKind>,
    pub supported: BTreeSet<InteractionKind>,
    pub pending_count: usize,
}
impl Snapshot {
    pub fn busy(&self) -> bool {
        self.turn_active || self.starting || self.has_pending_request
    }
}

pub struct Submission<'a> {
    pub input: &'a Input,
    pub source: Source<'a>,
    pub timing: Timing,
    pub external_session_id: Option<&'a str>,
    pub envelope: &'a Value,
    pub text: &'a str,
}
#[derive(Debug, Clone)]
pub struct DriverFailure {
    pub stage: &'static str,
    pub message: String,
    pub retryable: bool,
}
impl DriverFailure {
    pub fn new(stage: &'static str, message: impl Into<String>, retryable: bool) -> Self {
        Self {
            stage,
            message: message.into(),
            retryable,
        }
    }
}
#[derive(Debug)]
pub struct Outcome {
    pub subject: SessionId,
    pub runtime: Option<RuntimeIdentity>,
    pub settled_input_ids: BTreeSet<String>,
    pub guarantee: Guarantee,
    pub external_session_id: Option<String>,
    pub ack: Value,
    pub error: Option<Fault>,
    pub fatal_runtime_closed: bool,
}
#[derive(Debug)]
pub struct SubmitAck {
    pub runtime: Option<RuntimeIdentity>,
    pub accepted_mid_turn: bool,
    pub dispatch_started_at_ms: i64,
    pub guarantee: Guarantee,
    pub immediate_outcome: Option<Outcome>,
}
#[derive(Debug)]
pub enum SubmitError {
    Barrier(Fault),
    Driver(DriverFailure),
}
impl From<DriverFailure> for SubmitError {
    fn from(v: DriverFailure) -> Self {
        Self::Driver(v)
    }
}

pub enum StreamEvent {
    Bound(String),
    Text(String),
    Thinking(String),
    ToolStart(String),
    ToolResult(String),
    Finished,
    Error(Fault),
}
pub trait DispatchCallbacks: Send + Sync {
    fn before_external_dispatch<'a>(&'a self, input: &'a Input) -> Call<'a, Result<i64>>;
    fn on_session_bound<'a>(&'a self, input: &'a Input, native: &'a str) -> Call<'a, Result<()>>;
    fn on_stream_event<'a>(&'a self, input: &'a Input, event: StreamEvent) -> Call<'a, Result<()>>;
    fn on_input_receipt<'a>(&'a self, input: &'a Input, evidence: Evidence) -> Call<'a, Result<bool>>;
    fn on_execution_outcome<'a>(&'a self, outcome: Outcome) -> Call<'a, Result<BTreeSet<String>>>;
    fn on_runtime_closed<'a>(&'a self, runtime: &'a RuntimeIdentity, reason: &'a str)
    -> Call<'a, Result<()>>;
}

pub trait Driver: Send + Sync {
    fn kind(&self) -> DriverKind;
    fn capabilities(&self) -> &Capabilities;
    fn submit_input<'a>(
        &'a self,
        submission: Submission<'a>,
        target: Target<'a>,
        events: Arc<dyn DispatchCallbacks>,
    ) -> Call<'a, std::result::Result<SubmitAck, SubmitError>>;
}
pub enum Target<'a> {
    Http(&'a crate::http_push::Endpoint),
    Managed(&'a crate::native::Launch<'a>),
}

#[derive(Clone)]
pub enum Registration {
    Webhook(Arc<crate::HttpPush>),
    Native(Arc<dyn crate::native::NativeDriver>),
}
impl Registration {
    fn driver(&self) -> &dyn Driver {
        match self {
            Self::Webhook(d) => d.as_ref(),
            Self::Native(d) => d.as_ref(),
        }
    }
}
#[derive(Clone, Default)]
pub struct Registry(HashMap<DriverKind, Registration>);
impl Registry {
    pub fn assemble(drivers: impl IntoIterator<Item = Registration>) -> Result<Self> {
        let mut items = HashMap::new();
        for item in drivers {
            let d = item.driver();
            if matches!(item, Registration::Native(_)) != (d.kind() != DriverKind::HttpPush)
                || d.capabilities().supports_managed_execution != (d.kind() != DriverKind::HttpPush)
            {
                return Err(Fault::invalid("Capability mismatch for registered driver."));
            }
            if items.insert(d.kind(), item).is_some() {
                return Err(Fault::invalid("Duplicate driver."));
            }
        }
        Ok(Self(items))
    }
    pub fn get(&self, kind: DriverKind) -> Option<&dyn Driver> {
        self.0.get(&kind).map(Registration::driver)
    }
    pub fn native(&self, kind: DriverKind) -> Option<&dyn crate::native::NativeDriver> {
        match self.0.get(&kind)? {
            Registration::Native(d) => Some(d.as_ref()),
            Registration::Webhook(_) => None,
        }
    }
    pub fn kinds(&self) -> impl Iterator<Item = DriverKind> + '_ {
        self.0.keys().copied()
    }
}
