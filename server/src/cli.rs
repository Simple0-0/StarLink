use crate::{
    auth,
    registry::maintenance,
    store::{Db, Store},
};
use anyhow::{Context, Result, bail, ensure};
use clap::{Args, Parser, Subcommand};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    io::{BufRead, Write},
    net::SocketAddr,
    path::PathBuf,
    sync::Arc,
};
use tokio_util::sync::CancellationToken;

#[derive(Parser)]
#[command(
    name = "starlink-server",
    version,
    about = "StarLink standalone collaboration service"
)]
pub struct Cli {
    #[command(subcommand)]
    pub command: Action,
}
#[derive(Subcommand)]
pub enum Action {
    Serve(Box<Serve>),
    InitAdmin {
        #[command(flatten)]
        files: Files,
        #[arg(long, default_value = "root_operator")]
        name: String,
    },
    IssueTicket {
        #[command(flatten)]
        files: Files,
        #[command(flatten)]
        auth: Credential,
        #[arg(long)]
        operation_id: String,
        #[arg(long)]
        target_session_id: String,
        #[arg(long)]
        target_session_name: String,
        #[arg(long)]
        ttl_seconds: Option<i64>,
    },
    ResetResumeSecret {
        #[command(flatten)]
        files: Files,
        #[command(flatten)]
        auth: Credential,
        #[arg(long)]
        session_id: String,
        #[arg(long)]
        operation_id: String,
        #[arg(long)]
        verify_host_namespace: Option<String>,
        #[arg(long)]
        verify_identity_key: Option<String>,
    },
}
#[derive(Args)]
pub struct Files {
    #[arg(long, default_value = "./multi_agent_mcp.sqlite")]
    pub db: PathBuf,
    #[arg(long)]
    pub blobs: Option<PathBuf>,
}
#[derive(Args)]
#[group(required = true, multiple = false)]
pub struct Credential {
    #[arg(long)]
    admin_token_file: Option<PathBuf>,
    #[arg(long)]
    admin_token_env: Option<String>,
    #[arg(long)]
    admin_token_stdin: bool,
}
impl Credential {
    async fn authenticate(&self, db: &Db) -> Result<auth::Actor> {
        let raw = if let Some(path) = &self.admin_token_file {
            tokio::fs::read_to_string(path).await?
        } else if let Some(key) = &self.admin_token_env {
            std::env::var(key)?
        } else {
            let mut s = String::new();
            std::io::stdin().read_line(&mut s)?;
            s
        };
        Ok(auth::control(db, raw.trim(), None).await?)
    }
}
#[derive(Args)]
#[command(group=clap::ArgGroup::new("mode").required(false).args(["pull_only","no_managed_runtime"]))]
pub struct Serve {
    #[command(flatten)]
    pub files: Files,
    #[arg(long, default_value = "127.0.0.1")]
    pub host: String,
    #[arg(long, default_value_t = 8765)]
    pub port: u16,
    #[arg(long)]
    pub public_mcp_url: Option<String>,
    #[arg(long)]
    pub pull_only: bool,
    #[arg(long)]
    pub no_managed_runtime: bool,
    #[arg(long)]
    pub allowed_host: Vec<String>,
    #[arg(long)]
    pub allowed_workspace_root: Vec<String>,
    #[arg(long)]
    pub allowed_ssh_host: Vec<String>,
    #[arg(long)]
    pub allowed_launch_executable: Vec<String>,
    #[arg(long)]
    pub allowed_mcp_callback_url: Vec<String>,
    #[arg(long, default_value_t = 0, allow_hyphen_values = true)]
    pub mcp_only_port: i32,
    #[arg(long,default_value_t=72,value_parser=clap::value_parser!(i64).range(1..=720))]
    pub approval_ttl_hours: i64,
    #[arg(long)]
    pub disable_wakeup_guard: bool,
    #[arg(long,default_value_t=300,value_parser=clap::value_parser!(i64).range(10..=86400))]
    pub wakeup_window_seconds: i64,
    #[arg(long,default_value_t=12,value_parser=clap::value_parser!(i64).range(1..=1000))]
    pub max_agent_wakeups: i64,
    #[arg(long,default_value_t=60,value_parser=clap::value_parser!(i64).range(1..=3600))]
    pub wakeup_cooldown_seconds: i64,
    #[arg(long, default_value_t=1800,value_parser=clap::value_parser!(i64).range(1..=86400))]
    pub runtime_idle_ttl_seconds: i64,
    #[arg(long)]
    pub hide_direct_chats_in_control_plane: bool,
    #[arg(long)]
    pub allow_remote_operator_runtime_interactions: bool,
    #[arg(long, hide = true)]
    pub parent_channel: bool,
}

impl Serve {
    pub fn managed(&self) -> bool {
        !self.pull_only && !self.no_managed_runtime
    }
}
pub struct Settings {
    pub options: Serve,
    pub mcp_url: String,
    pub callback_port: Option<u16>,
    pub hosts: Vec<String>,
    pub console: Option<String>,
    pub secrets: Arc<HashMap<String, String>>,
    pub blobs: PathBuf,
}
impl Settings {
    pub fn new(options: Serve, addr: SocketAddr, private: Option<Private>) -> Result<Self> {
        let mcp_url = options
            .public_mcp_url
            .clone()
            .unwrap_or_else(|| format!("http://{addr}/mcp/"));
        let parsed = url::Url::parse(&mcp_url)?;
        ensure!(
            matches!(parsed.scheme(), "http" | "https")
                && parsed.username().is_empty()
                && parsed.password().is_none(),
            "Expected HTTP URL without credentials"
        );
        let mut hosts = vec![
            "127.0.0.1:*",
            "localhost:*",
            "[::1]:*",
            "127.0.0.1",
            "localhost",
            "testserver",
        ]
        .into_iter()
        .map(String::from)
        .collect::<Vec<_>>();
        hosts.extend(options.allowed_host.iter().map(|s| s.to_ascii_lowercase()));
        if let Some(host) = parsed.host_str() {
            hosts.push(host.to_owned());
            hosts.push(format!("{host}:*"));
        }
        let mut secrets: HashMap<_, _> = std::env::vars_os()
            .filter_map(|(k, v)| {
                Some((
                    k.to_str()?.strip_prefix("MAM_SECRET_")?.to_owned(),
                    v.into_string().ok()?,
                ))
            })
            .collect();
        let console = if let Some(p) = private {
            secrets.extend(p.references);
            Some(p.console)
        } else {
            None
        };
        let blobs = options.files.blobs.clone().unwrap_or_else(|| {
            let mut name = options.files.db.file_stem().unwrap_or_default().to_owned();
            name.push("_blobs");
            options.files.db.with_file_name(name)
        });
        Ok(Self {
            options,
            mcp_url,
            callback_port: None,
            hosts,
            console,
            secrets: Arc::new(secrets),
            blobs,
        })
    }
}

pub async fn offline(action: Action) -> Result<()> {
    let files = match &action {
        Action::Serve(_) => bail!("offline action expected"),
        Action::InitAdmin { files, .. }
        | Action::IssueTicket { files, .. }
        | Action::ResetResumeSecret { files, .. } => files,
    };
    let store = Store::open(&files.db)?;
    let db = &store.db;
    let result = async {
        let result = match action {
            Action::InitAdmin { name, .. } => maintenance::bootstrap(db, &name).await?,
            Action::IssueTicket {
                auth,
                operation_id,
                target_session_id,
                target_session_name,
                ttl_seconds,
                ..
            } => {
                let actor = auth.authenticate(db).await?;
                maintenance::manual_ticket(
                    db,
                    &actor,
                    &operation_id,
                    &json!({ "name": target_session_name, "id": target_session_id }),
                    ttl_seconds,
                )
                .await?
            }
            Action::ResetResumeSecret {
                auth,
                session_id,
                operation_id,
                verify_host_namespace,
                verify_identity_key,
                ..
            } => {
                let actor = auth.authenticate(db).await?;
                maintenance::reset(
                    db,
                    &actor,
                    &operation_id,
                    &session_id,
                    &json!({
                        "verify_host_namespace": verify_host_namespace,
                        "verify_client_identity_key": verify_identity_key
                    }),
                )
                .await?
            }
            Action::Serve(_) => bail!("offline action expected"),
        };
        Ok::<Value, anyhow::Error>(result)
    }
    .await;
    store.finish()?;
    println!("{}", serde_json::to_string_pretty(&result?)?);
    Ok(())
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Private {
    instance: String,
    console: String,
    #[serde(default)]
    references: HashMap<String, String>,
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Hello {
    instance: String,
}
fn next_line<T: serde::de::DeserializeOwned>() -> Result<T> {
    use std::io::Read;
    let mut line = String::new();
    let len = std::io::stdin().lock().take(1024 * 1024).read_line(&mut line)?;
    ensure!(len > 0 && line.ends_with('\n'), "Parent closed bootstrap pipe");
    serde_json::from_str(&line).map_err(|_| anyhow::anyhow!("Invalid bootstrap frame"))
}
pub fn report(event: &str, id: Option<&str>, addr: SocketAddr, metrics: Option<Value>) -> Result<()> {
    let mut out = std::io::stdout().lock();
    writeln!(
        out,
        "{}",
        json!({"event":event,"instance":id,"host":addr.ip().to_string(),"port":addr.port(),"metrics":metrics})
    )?;
    out.flush()?;
    Ok(())
}
pub fn handshake(addr: SocketAddr) -> Result<(String, Private)> {
    use std::io::IsTerminal;
    ensure!(
        addr.ip().is_loopback() && !std::io::stdin().is_terminal() && !std::io::stdout().is_terminal(),
        "Private loopback and redirected handles required."
    );
    let hello: Hello = next_line()?;
    ensure!(
        hello.instance.len() >= 24 && hello.instance.len() <= 128,
        "Invalid instance id"
    );
    report("bound", Some(&hello.instance), addr, None)?;
    let auth: Private = next_line()?;
    ensure!(
        auth.instance == hello.instance && auth.console.starts_with("mac1.") && auth.console.len() >= 32,
        "Parent proof mismatch"
    );
    Ok((hello.instance, auth))
}

pub fn shutdown_listener(id: Option<Arc<str>>, stop: CancellationToken) -> Result<()> {
    if let Some(instance) = id {
        let parent = stop.clone();
        std::thread::Builder::new()
            .name("parent-channel".into())
            .spawn(move || {
                // A malformed frame or EOF also means the sole supervising parent is gone.
                if let Ok(frame) = next_line::<Value>()
                    && (frame["event"] != "stop" || frame["instance"].as_str() != Some(&instance))
                {
                    eprintln!("Invalid parent frame; closing");
                }
                parent.cancel();
            })
            .context("Cannot start lifecycle listener")?;
    }
    tokio::spawn(async move {
        #[cfg(unix)]
        {
            if let Ok(mut term) = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
                tokio::select! { _ = tokio::signal::ctrl_c() => {}, _ = term.recv() => {} }
            } else {
                let _ = tokio::signal::ctrl_c().await;
            }
        }
        #[cfg(windows)]
        {
            if let Ok(mut ctrl_break) = tokio::signal::windows::ctrl_break() {
                tokio::select! { _ = tokio::signal::ctrl_c() => {}, _ = ctrl_break.recv() => {} }
            } else {
                let _ = tokio::signal::ctrl_c().await;
            }
        }
        stop.cancel();
    });
    Ok(())
}
