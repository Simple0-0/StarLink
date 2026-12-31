//! Resolve immutable configuration once. Only the host can identify a conversation.
use crate::{Fault, Res, hook, storage};
use clap::{Parser, Subcommand, ValueEnum};
use serde_json::Value;
use std::{env, fs, path::PathBuf, time::Duration};
use unicode_general_category::{GeneralCategory, get_general_category};
use unicode_normalization::UnicodeNormalization;

#[derive(Parser)]
#[command(
    version,
    about = "StarLink MCP standard I/O client. Use a credential file or environment variable."
)]
pub struct Launch {
    #[command(subcommand)]
    pub command: Option<Command>,
    /// MCP HTTP endpoint of the workspace.
    #[arg(long, default_value = "http://127.0.0.1:8765/mcp/")]
    url: String,
    /// UTF-8 credential file. Takes precedence over the environment.
    #[arg(long)]
    token_file: Option<PathBuf>,
    #[arg(long, default_value = "MAM_ACCESS_TOKEN")]
    token_env: String,
    /// Required for enrollment. A ticket is already bound to a session.
    #[arg(long, value_enum)]
    session_mode: Option<Mode>,
    /// A named --conversation-id-env also explicitly selects the environment source.
    #[arg(long, value_enum)]
    conversation_source: Option<ConversationSource>,
    #[arg(long)]
    host_namespace: Option<String>,
    #[arg(long)]
    conversation_id: Option<String>,
    #[arg(long)]
    conversation_id_env: Option<String>,
    /// Required for an explicitly shared persistent identity.
    #[arg(long)]
    identity_key: Option<String>,
    /// Optional initial name. Otherwise a new identity must first call self_profile.
    #[arg(long)]
    session_name: Option<String>,
    #[arg(long, default_value = "")]
    role_description: String,
    #[arg(long)]
    initial_prompt_file: Option<PathBuf>,
    #[arg(long)]
    workspace_root: Option<String>,
    #[arg(long)]
    model: Option<String>,
    #[arg(long)]
    state_dir: Option<PathBuf>,
    #[arg(long, global = true)]
    pub correlation_dir: Option<PathBuf>,
    /// Release idle handles. Zero disables eviction.
    #[arg(long, default_value = "300")]
    handle_idle_release_seconds: f64,
    #[arg(long, default_value = "1000")]
    lease_wait_ms: u64,
    /// Ordinary HTTP timeout in seconds. Incoming waits have their own read budget.
    #[arg(long, default_value = "60")]
    timeout: f64,
}

#[derive(Subcommand)]
pub enum Command {
    /// Bind the current Claude PreToolUse event to the tool request, without changing its input.
    ClaudeToolHook,
}

#[derive(ValueEnum, Clone, Copy)]
enum Mode {
    Ephemeral,
    Workspace,
    Persistent,
    Conversation,
}

#[derive(ValueEnum, Clone, Copy)]
enum ConversationSource {
    Explicit,
    Env,
    MetaThreadId,
    ClaudeToolHook,
}

pub struct Config {
    pub url: String,
    pub base: String,
    pub token: String,
    pub enrollment: Option<Enrollment>,
    pub session_name: Option<String>,
    pub role_description: String,
    pub initial_prompt: String,
    pub workspace_root: Option<String>,
    pub model: Option<String>,
    pub idle: Duration,
    pub lease_wait_ms: u64,
    pub timeout: Duration,
}

pub struct Enrollment {
    pub id: String,
    pub identity: Identity,
    pub namespace: String,
    pub state_dir: PathBuf,
}
pub enum Identity {
    Ephemeral,
    Workspace(String),
    Persistent(String),
    Conversation(String),
    CodexThread,
    ClaudeHook(PathBuf),
}

fn present(s: &str) -> Option<&str> {
    let t = s.trim();
    (!t.is_empty()).then_some(t)
}

pub fn control(c: char) -> bool {
    matches!(
        get_general_category(c),
        GeneralCategory::Control
            | GeneralCategory::Format
            | GeneralCategory::LineSeparator
            | GeneralCategory::ParagraphSeparator
            | GeneralCategory::Surrogate
    )
}

fn workspace_key() -> Result<String, &'static str> {
    let path = env::current_dir()
        .and_then(|p| p.canonicalize())
        .map_err(|_| "Cannot resolve current workspace")?;
    let path = path.to_str().ok_or("Workspace name must be UTF-8")?;
    #[cfg(windows)]
    if let Some(raw) = path.strip_prefix("\\\\?\\") {
        return Ok(match raw.strip_prefix("UNC\\") {
            Some(share) => format!("\\\\{share}"),
            None => raw.to_owned(),
        });
    }
    Ok(path.to_owned())
}

impl Launch {
    fn enrollment(&self, token: &str) -> Result<Option<Enrollment>, &'static str> {
        let Some(raw) = token.strip_prefix("mae1.") else {
            return Ok(None);
        };
        let (id, secret) = raw.split_once('.').ok_or("Invalid enrollment token")?;
        if id.trim().is_empty() || id.len() > 64 || secret.is_empty() {
            return Err("Invalid enrollment token");
        }
        let (identity, default_ns) = match self
            .session_mode
            .ok_or("An enrollment token requires --session-mode")?
        {
            Mode::Ephemeral => (Identity::Ephemeral, ""),
            Mode::Workspace => (Identity::Workspace(workspace_key()?), "workspace"),
            Mode::Persistent => {
                let key = self
                    .identity_key
                    .as_deref()
                    .and_then(present)
                    .ok_or("Persistent mode requires --identity-key")?;
                (Identity::Persistent(key.to_owned()), "client")
            }
            Mode::Conversation => match self.conversation_source.unwrap_or(
                if self.conversation_id.is_none() && self.conversation_id_env.is_some() {
                    ConversationSource::Env
                } else {
                    ConversationSource::Explicit
                },
            ) {
                ConversationSource::Explicit => {
                    let id = self
                        .conversation_id
                        .as_deref()
                        .and_then(present)
                        .ok_or("Missing --conversation-id")?;
                    (Identity::Conversation(id.to_owned()), "client")
                }
                ConversationSource::Env => {
                    let name = self
                        .conversation_id_env
                        .as_deref()
                        .and_then(present)
                        .ok_or("Missing --conversation-id-env")?;
                    let id = env::var(name)
                        .ok()
                        .filter(|v| !v.trim().is_empty())
                        .ok_or("Missing native conversation ID")?;
                    (
                        Identity::Conversation(id),
                        if name == "CLAUDE_CODE_SESSION_ID" {
                            "claude_code"
                        } else {
                            "client"
                        },
                    )
                }
                ConversationSource::MetaThreadId => (Identity::CodexThread, "codex"),
                ConversationSource::ClaudeToolHook => (
                    Identity::ClaudeHook(storage::directory(
                        self.correlation_dir.clone(),
                        "tool_use_correlations",
                    )?),
                    "claude_code",
                ),
            },
        };
        let ns = self
            .host_namespace
            .as_deref()
            .and_then(present)
            .unwrap_or(default_ns);
        if !matches!(identity, Identity::Ephemeral)
            && (ns.is_empty()
                || ns.len() > 32
                || !ns.bytes().enumerate().all(|(i, b)| {
                    b.is_ascii_lowercase()
                        || b.is_ascii_digit()
                        || i > 0 && (b == b'-' || b == b'_')
                }))
        {
            return Err("Invalid --host-namespace");
        }
        let state_dir = if matches!(identity, Identity::Ephemeral) {
            PathBuf::new()
        } else {
            storage::directory(self.state_dir.clone(), "bridge_sessions")?
        };
        Ok(Some(Enrollment {
            id: id.to_owned(),
            identity,
            namespace: ns.to_owned(),
            state_dir,
        }))
    }

    pub fn resolve(self) -> Result<Config, &'static str> {
        let mut url = self.url.trim().to_owned();
        let parsed = reqwest::Url::parse(&url).map_err(|_| "Invalid MCP URL")?;
        if !matches!(parsed.scheme(), "http" | "https")
            || parsed.host_str().is_none()
            || !parsed.username().is_empty()
            || parsed.password().is_some()
            || parsed.fragment().is_some()
        {
            return Err("Expected an HTTP(S) endpoint without URL credentials or fragment");
        }
        let token = match &self.token_file {
            Some(path) => {
                fs::read_to_string(path).map_err(|_| "Cannot read the credential file")?
            }
            None => env::var(&self.token_env)
                .map_err(|_| "Supply --token-file or set the credential environment variable")?,
        };
        let token = token.trim().to_owned();
        if token.is_empty() || token.chars().any(char::is_control) {
            return Err("Empty or invalid credential");
        }
        let enrollment = self.enrollment(&token)?;
        if enrollment.is_some() && parsed.query().is_some() {
            return Err("Use an enrollment endpoint without query parameters");
        }
        if url.ends_with("/mcp") {
            url.push('/')
        }
        // Preserve the original authority spelling: the local v2 store keys include this string.
        let root = url.trim_end_matches('/');
        let base = root.strip_suffix("/mcp").unwrap_or(root).to_owned();
        let timeout = Duration::try_from_secs_f64(self.timeout).map_err(|_| "Invalid timeout")?;
        if timeout.is_zero() {
            return Err("Timeout must be positive");
        }
        let idle = Duration::try_from_secs_f64(self.handle_idle_release_seconds)
            .map_err(|_| "Invalid idle release interval")?;
        let initial_prompt = match self.initial_prompt_file {
            Some(p) => fs::read_to_string(p)
                .map_err(|_| "Cannot read initial prompt")?
                .replace("\r\n", "\n")
                .replace('\r', "\n"),
            None => String::new(),
        };
        Ok(Config {
            url,
            base,
            token,
            enrollment,
            session_name: self.session_name,
            role_description: self.role_description,
            initial_prompt,
            workspace_root: self.workspace_root,
            model: self.model,
            idle,
            lease_wait_ms: self.lease_wait_ms,
            timeout,
        })
    }
}

impl Identity {
    pub fn mode(&self) -> &'static str {
        match self {
            Self::Ephemeral => "ephemeral",
            Self::Workspace(_) => "workspace",
            Self::Persistent(_) => "persistent",
            _ => "conversation",
        }
    }
}

impl Enrollment {
    pub async fn key(&self, request: &Value) -> Res<String> {
        let meta = &request["params"]["_meta"];
        let value = match &self.identity {
            Identity::Ephemeral => return Ok(String::new()),
            Identity::Workspace(k) | Identity::Persistent(k) | Identity::Conversation(k) => {
                k.clone()
            }
            Identity::CodexThread => meta["threadId"]
                .as_str()
                .and_then(present)
                .ok_or_else(|| {
                    Fault::host("Missing native `params._meta.threadId` on tools/call.")
                })?
                .to_owned(),
            Identity::ClaudeHook(dir) => {
                let id = meta["claudecode/toolUseId"]
                    .as_str()
                    .and_then(present)
                    .ok_or_else(|| {
                        Fault::host("Missing native `claudecode/toolUseId` on tools/call.")
                    })?;
                let name = request["params"]["name"]
                    .as_str()
                    .unwrap_or_default()
                    .trim();
                hook::consume(dir, &self.namespace, id, name).await?
            }
        };
        let k = value.trim().nfc().collect::<String>();
        if k.is_empty() || k.chars().count() > 512 || k.chars().any(control) {
            return Err(Fault::invalid_key());
        }
        Ok(k)
    }
}
