//! The bootstrap client is used for control I/O only. Model turns have no
//! business timeout. After initialization the session loop owns the reader.
use crate::{
    DriverKind as Kind,
    host::{Host, PrivateDirectory, Secrets},
    interaction::RpcId,
    process::{Process, driver},
    prompt,
};
use serde_json::{Value, json};
use starlink_domain::{Code, Fault, Result};
use std::{sync::Arc, time::Duration};
pub struct Rpc {
    pub process: Arc<Process>,
    pub work: PrivateDirectory,
    pub kind: Kind,
    serial: i64,
    pub version: Option<String>,
}
pub fn frame(v: &Value) -> Result<Vec<u8>> {
    let mut data = serde_json::to_vec(v).map_err(|_| driver("Invalid native frame."))?;
    data.push(b'\n');
    Ok(data)
}
pub async fn send(process: &Process, v: &Value) -> Result<()> {
    process.slot().await?.send(&frame(v)?).await
}
pub async fn read(process: &Process) -> Result<Value> {
    loop {
        let bytes = process
            .next()
            .await?
            .ok_or_else(|| driver("Native process closed its output."))?;
        if let Ok(v @ Value::Object(_)) = serde_json::from_slice::<Value>(&bytes) {
            return Ok(v);
        }
    }
}
impl Rpc {
    pub async fn start(
        kind: Kind,
        host: &Host,
        cwd: &str,
        args: &[String],
        env: &Secrets,
        work: PrivateDirectory,
    ) -> Result<Self> {
        let process = Arc::new(host.start(cwd, args, env, &work).await?);
        Ok(Self {
            process,
            work,
            kind,
            serial: 0,
            version: None,
        })
    }
    pub fn request(&mut self, method: &str, params: Value) -> (i64, Value) {
        self.serial += 1;
        (
            self.serial,
            json!({"jsonrpc":"2.0","id":self.serial,"method":method,"params":params}),
        )
    }
    pub async fn call(&mut self, method: &str, params: Value) -> Result<Value> {
        let (id, msg) = self.request(method, params);
        send(&self.process, &msg).await?;
        // CLI bootstrap handshakes and single-frame writes have separate deadlines.
        // The actor never runs a model turn through this bounded control path.
        let deadline = match (self.kind, method) {
            (Kind::Codex, "mcpServerStatus/list") => Duration::from_secs(15),
            (Kind::Codex, _) => Duration::from_secs(30),
            _ => Duration::from_secs(60),
        };
        let rpc = async {
            loop {
                let v = read(&self.process).await?;
                if let Some(method) = v["method"].as_str() {
                    if let Ok(id) = serde_json::from_value::<RpcId>(v["id"].clone()) {
                        send(&self.process, &prompt::reject(&id, method, None)).await?;
                    }
                    continue;
                }
                if v["id"] != id {
                    continue;
                }
                if let Some(error) = v.get("error").filter(|v| !v.is_null()) {
                    let details = error.to_string();
                    let code = error["code"].as_i64().unwrap_or_default();
                    if self.kind == Kind::Codex
                        && method == "thread/resume"
                        && details.to_lowercase().contains("already has an active writer")
                    {
                        return Err(Fault::new(
                            Code::DispatchYielded,
                            "Native thread has an active writer.",
                        ));
                    }
                    if self.kind == Kind::DeepseekHarness
                        && method == "session/resume"
                        && (code == -32603 && details.contains("already owned by an active write handle")
                            || code == -32602 && details.contains("session is already active:"))
                    {
                        return Err(Fault::new(
                            Code::DispatchYielded,
                            "The original session is open in another process.",
                        ));
                    }
                    return Err(driver(format!("Native host rejected {method} ({code})."))
                        .with_details(json!({"native_status":code})));
                }
                return v
                    .get("result")
                    .cloned()
                    .ok_or_else(|| driver("Missing native result."));
            }
        };
        tokio::time::timeout(deadline, rpc)
            .await
            .map_err(|_| driver(format!("Native control request {method} timed out.")))?
    }
    pub async fn initialize(&mut self) -> Result<Value> {
        let client = json!({"name":"multi-agent-mcp","version":"0.1.0"});
        if self.kind == Kind::Codex {
            let v = self
                .call(
                    "initialize",
                    json!({"capabilities":{"experimentalApi":false},"clientInfo":client}),
                )
                .await?;
            self.version = v["userAgent"]
                .as_str()
                .and_then(|s| s.split_whitespace().next())
                .map(str::to_owned);
            send(
                &self.process,
                &json!({"jsonrpc":"2.0","method":"initialized","params":{}}),
            )
            .await?;
            Ok(v)
        } else {
            let caps = if self.kind == Kind::AntigravityCli {
                json!({"elicitation":{"form":{}}})
            } else {
                json!({})
            };
            let v = self
                .call(
                    "initialize",
                    json!({"protocolVersion":1,"clientCapabilities":caps,"clientInfo":client}),
                )
                .await?;
            if self.kind == Kind::DeepseekHarness {
                let caps = &v["agentCapabilities"];
                if v["protocolVersion"] != 1
                    || v["agentInfo"]["name"] != "deepseek-harness-acp"
                    || caps["mcpCapabilities"]["http"] != true
                    || ["list", "resume", "close"]
                        .iter()
                        .any(|k| !caps["sessionCapabilities"][*k].is_object())
                {
                    return Err(driver(
                        "DeepSeek Harness profile lacks the required ACP session and MCP capabilities.",
                    ));
                }
            }
            Ok(v)
        }
    }
    pub async fn close(self) {
        if self.process.close().await.is_err() {
            eprintln!("Owned process did not confirm termination.")
        }
        if self.work.close().await.is_err() {
            eprintln!("Private runtime directory cleanup unconfirmed.")
        }
    }
    pub async fn release_dsh(&mut self, id: &str) {
        if self.kind == Kind::DeepseekHarness && self.process.alive() {
            let _ = tokio::time::timeout(
                Duration::from_secs(5),
                self.call("session/close", json!({"sessionId":id})),
            )
            .await;
        }
    }
}
