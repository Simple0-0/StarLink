//! Native standard-stream client. The MCP service alone owns collaboration rules.
mod error;
mod hook;
mod identity;
mod lease;
mod profile;
mod rpc;
mod stdio;
mod storage;
mod store;
mod transport;

use clap::Parser;
use error::{Fault, Res};
use identity::{Command, Launch};
use lease::Auth;
use rpc::Bridge;
use std::{io::Read, sync::Arc, time::Duration};

fn run() -> Result<(), &'static str> {
    let args = Launch::parse();
    if let Some(Command::ClaudeToolHook) = args.command {
        let dir = storage::directory(args.correlation_dir, "tool_use_correlations")?;
        let mut event = String::new();
        std::io::stdin()
            .read_to_string(&mut event)
            .map_err(|_| "Cannot read Hook input")?;
        if !event.trim().is_empty() {
            let v = serde_json::from_str(&event).map_err(|_| "Invalid Hook input")?;
            hook::record(&dir, &v).map_err(|_| "Cannot record Claude tool correlation")?;
        }
        println!("{{}}");
        return Ok(());
    }
    let cfg = Arc::new(args.resolve()?);
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|_| "Cannot start the async I/O runtime")?;
    let result = runtime.block_on(async {
        let auth = Auth {
            cfg: cfg.clone(),
            client: transport::client(&cfg.url, Duration::from_secs(10))?,
        };
        let bridge = Bridge::new(auth, transport::client(&cfg.url, cfg.timeout)?);
        stdio::serve(&bridge)
            .await
            .map_err(|_| "Standard I/O connection closed unexpectedly")
    });
    runtime.shutdown_timeout(Duration::from_secs(2));
    result
}

fn main() {
    if let Err(message) = run() {
        eprintln!("starlink-bridge: {message}");
        std::process::exit(1);
    }
}
