//! Native runtime requests live only as long as their exact process owner.
//! A submitted answer and an answer written to the native transport are different facts.
use crate::{Call, RuntimeIdentity};
use serde::{Deserialize, Serialize};
use starlink_domain::{Code, Fault, Result};
use std::collections::BTreeSet;

#[derive(Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(untagged)]
pub enum RpcId {
    Integer(i64),
    Text(String),
}
#[derive(Clone, PartialEq, Eq, Hash)]
pub struct RequestKey {
    pub runtime: RuntimeIdentity,
    pub id: RpcId,
}
pub enum Blocking {
    Nonblocking,
    Inputs(BTreeSet<String>),
    Runtime,
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Decision {
    Allow,
    Deny,
    Cancel,
}
#[derive(Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Scope {
    Once,
    Turn,
    Session,
    PersistentRule,
}
#[derive(Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum TurnEffect {
    ContinueAllowed,
    AbortTurn,
    Unknown,
}
#[derive(Serialize)]
pub struct PermissionOption {
    #[serde(rename = "option_key")]
    pub key: String,
    pub label: String,
    pub decision: Decision,
    pub scope: Scope,
    pub turn_effect: TurnEffect,
    pub description: String,
    pub detail: String,
    pub human_only: bool,
}
#[derive(Serialize)]
pub struct Grant {
    #[serde(rename = "grant_key")]
    pub key: String,
    pub category: String,
    pub label: String,
    pub detail: String,
}
pub struct Permission {
    pub action: String,
    pub target: String,
    pub summary: String,
    pub reason: String,
    pub approval_id: Option<String>,
    pub human_only: bool,
    pub can_allow: bool,
    pub truncated: bool,
    pub options: Vec<PermissionOption>,
    pub grants: Vec<Grant>,
    pub scope_choices: Vec<(String, String)>,
    pub allow_empty_grants: bool,
    pub details: Vec<String>,
}
#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
#[derive(PartialEq, Eq, Clone, Copy)]
pub enum QuestionType {
    SingleSelect,
    MultiSelect,
    FreeText,
}
#[derive(Serialize)]
pub struct Choice {
    #[serde(rename = "option_key")]
    pub key: String,
    pub label: String,
    pub description: String,
}
#[derive(Serialize)]
pub struct Question {
    #[serde(rename = "question_key")]
    pub key: String,
    pub title: String,
    pub description: String,
    #[serde(rename = "input_type")]
    pub kind: QuestionType,
    #[serde(rename = "options")]
    pub choices: Vec<Choice>,
    pub required: bool,
    pub allow_other: bool,
    #[serde(rename = "is_secret")]
    pub secret: bool,
}
pub struct Form {
    pub title: String,
    pub summary: String,
    pub questions: Vec<Question>,
    pub supports_decline: bool,
    pub supports_cancel: bool,
    pub allow_empty: bool,
}
pub enum Request {
    Permission(Permission),
    UserInput(Form),
}
pub struct NativeInteraction {
    pub key: RequestKey,
    pub method: String,
    pub external_id: Option<String>,
    pub turn_id: Option<String>,
    pub item_id: Option<String>,
    pub tool_name: Option<String>,
    pub tool_call_id: Option<String>,
    pub blocking: Blocking,
    pub deadline_ms: Option<i64>,
    pub request: Request,
}
pub struct Answer {
    pub key: String,
    pub options: Vec<String>,
    pub text: Option<String>,
}
pub enum Response {
    Option(String),
    Subset { grants: Vec<String>, scope: String },
    Accept(Vec<Answer>),
    Decline,
    Cancel,
}
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum End {
    NativeResolved,
    NativeCancelled,
    UserCancelled,
    Expired,
    AuthorityRevoked,
    RuntimeClosed,
    ChannelUnavailable,
    Unsupported,
    Superseded,
}
pub enum Reply {
    Answered(Response),
    Ended(End),
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Purpose {
    HumanResponse,
    ProtocolCleanup,
}
#[derive(Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Written {
    Written,
    NotWritten,
    Unknown,
}
#[derive(Debug, PartialEq, Eq)]
pub enum Permit {
    Granted,
    Denied { reason: End, cleanup_permitted: bool },
}

pub trait Handle: Send + Sync {
    fn id(&self) -> &str;
    fn wait_response(&self) -> Call<'_, Result<Reply>>;
    fn withdraw<'a>(&'a self, reason: End, detail: &'a str) -> Call<'a, Result<()>>;
    fn begin_write(&self) -> Call<'_, Result<Permit>>;
    fn finish_write<'a>(
        &'a self,
        purpose: Purpose,
        outcome: Written,
        detail: &'a str,
    ) -> Call<'a, Result<()>>;
}
pub trait InteractionPort: Send + Sync {
    fn open(&self, request: NativeInteraction) -> Call<'_, Result<std::sync::Arc<dyn Handle>>>;
}

#[derive(Default)]
pub enum WriteState {
    #[default]
    Pending,
    Accepted,
    Writing(Purpose),
    Ended(End),
    Finished(Purpose, Written),
}
fn stale() -> Fault {
    Fault::new(Code::InteractionNotPending, "Interaction is no longer pending.")
}
impl WriteState {
    pub fn accept(&mut self) -> Result<()> {
        if !matches!(self, Self::Pending) {
            return Err(stale());
        }
        *self = Self::Accepted;
        Ok(())
    }
    pub fn end(&mut self, reason: End) -> Result<()> {
        if !matches!(self, Self::Pending | Self::Accepted) {
            return Err(stale());
        }
        *self = Self::Ended(reason);
        Ok(())
    }
    pub fn begin(&mut self, invalid: Option<End>, cleanup_allowed: bool) -> Result<Permit> {
        if let Some(reason) = invalid
            && matches!(self, Self::Accepted | Self::Pending)
        {
            self.end(reason)?;
        }
        match *self {
            Self::Accepted => {
                *self = Self::Writing(Purpose::HumanResponse);
                Ok(Permit::Granted)
            }
            Self::Ended(reason) => {
                let cleanup_permitted = cleanup_allowed
                    && matches!(reason, End::Expired | End::AuthorityRevoked | End::UserCancelled);
                if cleanup_permitted {
                    *self = Self::Writing(Purpose::ProtocolCleanup);
                }
                Ok(Permit::Denied {
                    reason,
                    cleanup_permitted,
                })
            }
            _ => Err(stale()),
        }
    }
    pub fn finish(&mut self, purpose: Purpose, outcome: Written) -> Result<()> {
        if !matches!(self,Self::Writing(p) if *p==purpose) {
            return Err(stale());
        }
        *self = Self::Finished(purpose, outcome);
        Ok(())
    }
}
use crate::InteractionKind;
use serde_json::{Value, json};

fn warning(v: &str) -> bool {
    v.chars().any(|c|matches!(c,'\0'..='\x08'|'\x0b'|'\x0c'|'\x0e'..='\x1f'|'\x7f'|'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}'))
}
fn distinct<'a>(xs: impl Iterator<Item = &'a str>, max: usize) -> bool {
    let mut used = BTreeSet::new();
    xs.into_iter()
        .all(|x| !x.trim().is_empty() && x.chars().count() <= max && !warning(x) && used.insert(x))
}
impl Permission {
    fn warning(&self) -> bool {
        [&self.target, &self.action, &self.summary, &self.reason]
            .into_iter()
            .chain(&self.details)
            .chain(self.options.iter().flat_map(|x| [&x.label, &x.detail]))
            .chain(self.grants.iter().flat_map(|x| [&x.label, &x.detail]))
            .any(|t| warning(t))
    }
    pub fn allows(&self) -> bool {
        self.can_allow && !self.truncated && !self.warning() && !self.target.trim().is_empty()
    }
}
impl NativeInteraction {
    pub fn kind(&self) -> InteractionKind {
        match self.request {
            Request::Permission(_) => InteractionKind::Permission,
            Request::UserInput(_) => InteractionKind::UserInput,
        }
    }
    pub fn public(&self) -> Value {
        let mut detail = match &self.request {
            Request::Permission(p) => json!({
                "action":p.action,"allow_empty_grants":p.allow_empty_grants,"approval_id":p.approval_id,
                "can_allow":p.allows(),"control_char_warning":p.warning(),"grant_items":p.grants,"human_only":p.human_only,
                "mode":if p.scope_choices.is_empty(){"discrete"}else{"subset"},"options":p.options,"reason":p.reason,
                "scope_choices":p.scope_choices.iter().map(|(key,label)|json!({"scope_key":key,"label":label})).collect::<Vec<_>>(),
                "summary":p.summary,"target":p.target,"target_details":p.details,"truncated":p.truncated
            }),
            Request::UserInput(f) => json!({"title":f.title,"summary":f.summary,"questions":f.questions,
                "supports_decline":f.supports_decline,"supports_cancel":f.supports_cancel,"allow_empty_submit":f.allow_empty,
                "control_char_warning":warning(&f.title)||warning(&f.summary)||f.questions.iter().any(|q|warning(&q.title)||warning(&q.description)||q.choices.iter().any(|c|warning(&c.label)||warning(&c.description)))}),
        };
        detail["tool_name"] = json!(self.tool_name);
        detail["tool_call_id"] = json!(self.tool_call_id);
        let scope = match &self.blocking {
            Blocking::Nonblocking => json!({"kind":"nonblocking","input_ids":[]}),
            Blocking::Inputs(ids) => json!({"kind":"blocked_inputs","input_ids":ids}),
            Blocking::Runtime => json!({"kind":"blocked_runtime","input_ids":[]}),
        };
        let mut out = json!({"native_method":self.method,"external_session_id":self.external_id,"blocking_scope":scope,"permission":null,"user_input":null});
        out[match self.request {
            Request::Permission(_) => "permission",
            Request::UserInput(_) => "user_input",
        }] = detail;
        out
    }
}
#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum WireResponse {
    Permission {
        option_key: Option<String>,
        grant_keys: Option<Vec<String>>,
        scope_key: Option<String>,
    },
    UserInput {
        answers: Vec<WireAnswer>,
    },
    Decline {},
    Cancel {},
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct WireAnswer {
    question_key: String,
    option_keys: Option<Vec<String>>,
    text: Option<String>,
}
impl Request {
    pub fn validate(&self) -> Result<()> {
        let valid = match self {
            Self::Permission(p) => {
                p.target.chars().count() <= 16384
                    && p.options.len() <= 64
                    && (p.options.is_empty() != p.scope_choices.is_empty())
                    && distinct(p.options.iter().map(|o| o.key.as_str()), 64)
                    && distinct(p.grants.iter().map(|g| g.key.as_str()), 64)
                    && distinct(p.scope_choices.iter().map(|g| g.0.as_str()), 64)
            }
            Self::UserInput(f) => {
                f.questions.len() <= 32
                    && (!f.questions.is_empty() || f.allow_empty)
                    && distinct(f.questions.iter().map(|q| q.key.as_str()), 128)
                    && f.questions.iter().all(|q| {
                        !q.title.trim().is_empty()
                            && q.choices.len() <= 64
                            && (q.choices.is_empty() == (q.kind == QuestionType::FreeText))
                            && distinct(q.choices.iter().map(|o| o.key.as_str()), 128)
                    })
            }
        };
        if !valid {
            return Err(Fault::new(
                Code::InteractionUnsupported,
                "Invalid or unsupported native interaction schema.",
            ));
        }
        Ok(())
    }
    pub fn response(&self, value: &Value) -> Result<Response> {
        let bad = || Fault::invalid("Invalid fields, choices or action for this interaction.");
        let wire: WireResponse = serde_json::from_value(value.clone()).map_err(|_| bad())?;
        match (self, wire) {
            (
                Self::Permission(p),
                WireResponse::Permission {
                    option_key: Some(k),
                    grant_keys: None,
                    scope_key: None,
                },
            ) if p.scope_choices.is_empty() => {
                let opt = p.options.iter().find(|o| o.key == k).ok_or_else(bad)?;
                if opt.decision == Decision::Allow && !p.allows() {
                    return Err(Fault::invalid("Incomplete permission target. Allow is blocked."));
                }
                Ok(Response::Option(k))
            }
            (
                Self::Permission(p),
                WireResponse::Permission {
                    option_key: None,
                    grant_keys: Some(g),
                    scope_key: Some(k),
                },
            ) => {
                if !p.scope_choices.iter().any(|s| s.0 == k)
                    || !distinct(g.iter().map(String::as_str), 64)
                    || !g.iter().all(|key| p.grants.iter().any(|x| &x.key == key))
                    || if g.is_empty() {
                        !p.allow_empty_grants
                    } else {
                        !p.allows()
                    }
                {
                    return Err(bad());
                }
                Ok(Response::Subset { grants: g, scope: k })
            }
            (Self::UserInput(f), WireResponse::Decline {}) if f.supports_decline => Ok(Response::Decline),
            (Self::UserInput(f), WireResponse::Cancel {}) if f.supports_cancel => Ok(Response::Cancel),
            (Self::UserInput(f), WireResponse::UserInput { answers }) => {
                if answers.is_empty() && !f.allow_empty
                    || !distinct(answers.iter().map(|a| a.question_key.as_str()), 128)
                {
                    return Err(bad());
                }
                let mut accepted = vec![];
                for a in answers {
                    let q = f
                        .questions
                        .iter()
                        .find(|q| q.key == a.question_key)
                        .ok_or_else(bad)?;
                    let options = a.option_keys.unwrap_or_default();
                    let text = a.text.filter(|t| !t.is_empty());
                    if !distinct(options.iter().map(String::as_str), 128)
                        || !options.iter().all(|k| q.choices.iter().any(|o| &o.key == k))
                        || (q.kind == QuestionType::SingleSelect && options.len() > 1)
                        || text.as_ref().is_some_and(|x| {
                            x.contains('\0')
                                || x.chars().count() > 16384
                                || q.kind != QuestionType::FreeText && !q.allow_other
                        })
                    {
                        return Err(bad());
                    }
                    if text.is_some() || !options.is_empty() {
                        accepted.push(Answer {
                            key: a.question_key,
                            options,
                            text,
                        });
                    }
                }
                for q in &f.questions {
                    if q.required && !accepted.iter().any(|a| a.key == q.key) {
                        return Err(Fault::invalid(format!("Missing answer for '{}'.", q.key)));
                    }
                }
                if accepted.is_empty() && !f.allow_empty {
                    return Err(bad());
                }
                Ok(Response::Accept(accepted))
            }
            _ => Err(bad()),
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exclusive_cleanup() {
        let mut state = WriteState::default();
        state.accept().unwrap();
        assert_eq!(
            state.begin(Some(End::Expired), true).unwrap(),
            Permit::Denied {
                reason: End::Expired,
                cleanup_permitted: true
            }
        );
        assert!(state.begin(None, true).is_err());
        assert!(state.finish(Purpose::HumanResponse, Written::Written).is_err());
        state.finish(Purpose::ProtocolCleanup, Written::Unknown).unwrap();
        assert!(state.begin(None, true).is_err());
    }
    #[test]
    fn independent_permission_and_write() {
        let mut state = WriteState::default();
        state.accept().unwrap();
        assert_eq!(state.begin(None, true).unwrap(), Permit::Granted);
        assert!(state.end(End::NativeCancelled).is_err());
        state.finish(Purpose::HumanResponse, Written::Written).unwrap();
        assert!(state.accept().is_err());
        assert!(serde_json::from_str::<RpcId>("true").is_err());
        assert!(
            serde_json::from_str::<RpcId>("7").unwrap() != serde_json::from_str::<RpcId>("\"7\"").unwrap()
        );
    }
}
