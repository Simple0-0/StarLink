//! A connection is a lease-bound input channel, not a process handle. Never
//! resume, terminate, answer requests or reconfigure the user's own client.
use crate::{native::ExistingConnection, *};
use futures_util::{SinkExt, StreamExt};
use serde_json::{Value, json};
use starlink_domain::{Code, Fault, Result, wire::workspace_key};
use std::{collections::BTreeSet, sync::Arc, time::Duration};
use tokio::net::TcpStream;
use tokio_tungstenite::{
    MaybeTlsStream, WebSocketStream, connect_async,
    tungstenite::{Message, client::IntoClientRequest},
};

fn unavailable() -> Fault {
    Fault::new(
        Code::DispatchYielded,
        "Waiting for the authorized native input channel.",
    )
}
fn check(id: &str, root: &str, sid: &Value, path: &Value) -> Result<()> {
    if id != sid
        || root.is_empty()
        || !path
            .as_str()
            .is_some_and(|d| workspace_key(root, false) == workspace_key(d, false))
    {
        return Err(unavailable());
    }
    Ok(())
}
pub fn waiting(auth: bool, question: bool) -> Activity {
    match (auth, question) {
        (true, true) => Activity::WaitingInteraction,
        (true, false) => Activity::WaitingApproval,
        (false, true) => Activity::WaitingInput,
        _ => Activity::Running,
    }
}
struct Codex {
    socket: WebSocketStream<MaybeTlsStream<TcpStream>>,
    id: i64,
}
impl Codex {
    async fn call(&mut self, method: &str, params: Value) -> Result<Value> {
        self.id += 1;
        self.socket
            .send(Message::text(
                json!({"id":self.id,"method":method,"params":params}).to_string(),
            ))
            .await
            .map_err(|_| unavailable())?;
        while let Some(Ok(msg)) = self.socket.next().await {
            if !msg.is_text() {
                continue;
            }
            let obj: Value = serde_json::from_slice(&msg.into_data()).map_err(|_| unavailable())?;
            if obj["id"] == self.id && obj.get("method").is_none() {
                return obj.get("result").cloned().ok_or_else(unavailable);
            }
        }
        Err(unavailable())
    }
    async fn load(link: &ExistingConnection<'_>, root: &str) -> Result<(Self, Activity)> {
        let mut request = format!("ws://127.0.0.1:{}", link.port)
            .into_client_request()
            .map_err(|_| unavailable())?;
        request.headers_mut().insert(
            "Authorization",
            format!("Bearer {}", link.secret)
                .parse()
                .map_err(|_| unavailable())?,
        );
        let (socket, _) = connect_async(request).await.map_err(|_| unavailable())?;
        let mut c = Self { socket, id: 0 };
        c.call(
            "initialize",
            json!({"clientInfo":{"name":"multi_agent_mcp","version":"1.0"}}),
        )
        .await?;
        c.socket
            .send(Message::text(
                json!({"method":"initialized","params":{}}).to_string(),
            ))
            .await
            .map_err(|_| unavailable())?;
        let mut cursor = Value::Null;
        let mut seen = BTreeSet::new();
        loop {
            let page = c
                .call("thread/loaded/list", json!({"cursor":cursor,"limit":100}))
                .await?;
            if page["data"]
                .as_array()
                .is_some_and(|v| v.iter().any(|s| s == link.native_id))
            {
                break;
            }
            let next = page["nextCursor"]
                .as_str()
                .filter(|s| !s.is_empty())
                .ok_or_else(unavailable)?;
            if !seen.insert(next.to_owned()) {
                return Err(unavailable());
            }
            cursor = next.into();
        }
        let resp = c
            .call(
                "thread/read",
                json!({"threadId":link.native_id,"includeTurns":false}),
            )
            .await?;
        let thread = &resp["thread"];
        check(link.native_id, root, &thread["id"], &thread["cwd"])?;
        let status = &thread["status"];
        let active = match status["type"].as_str() {
            Some("idle") => Activity::Idle,
            Some("active") => {
                let flags = status["activeFlags"].as_array().ok_or_else(unavailable)?;
                if flags
                    .iter()
                    .any(|f| f != "waitingOnApproval" && f != "waitingOnUserInput")
                {
                    Activity::Unknown
                } else {
                    waiting(
                        flags.iter().any(|f| f == "waitingOnApproval"),
                        flags.iter().any(|f| f == "waitingOnUserInput"),
                    )
                }
            }
            _ => Activity::Unknown,
        };
        Ok((c, active))
    }
}
struct OpenCode {
    client: reqwest::Client,
    url: String,
    dir: String,
    password: String,
    path: String,
}
impl OpenCode {
    fn request(&self, method: reqwest::Method, path: &str) -> reqwest::RequestBuilder {
        self.client
            .request(method, format!("{}{path}", self.url))
            .basic_auth("opencode", Some(&self.password))
            .header("x-opencode-directory", &self.dir)
    }
    async fn get(&self, path: &str) -> Result<Value> {
        self.request(reqwest::Method::GET, path)
            .send()
            .await
            .and_then(|r| r.error_for_status())
            .map_err(|_| unavailable())?
            .json()
            .await
            .map_err(|_| unavailable())
    }
    async fn load(link: &ExistingConnection<'_>, root: &str) -> Result<(Self, Value)> {
        let client = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(5))
            .build()
            .map_err(|_| unavailable())?;
        let dir = root
            .bytes()
            .map(|c| {
                if c.is_ascii_alphanumeric() || b"/:\\.-_~".contains(&c) {
                    char::from(c).to_string()
                } else {
                    format!("%{c:02X}")
                }
            })
            .collect();
        let path = format!(
            "/session/{}",
            url::form_urlencoded::byte_serialize(link.native_id.as_bytes())
                .collect::<String>()
                .replace('+', "%20")
        );
        let conn = Self {
            client,
            url: format!("http://127.0.0.1:{}", link.port),
            password: link.secret.into(),
            dir,
            path,
        };
        let session = conn.get(&conn.path).await?;
        check(link.native_id, root, &session["id"], &session["directory"])?;
        let statuses = conn.get("/session/status").await?;
        if !statuses.is_object() {
            return Err(unavailable());
        }
        Ok((conn, statuses))
    }
    async fn pending(&self, path: &str, sid: &str) -> Result<bool> {
        Ok(self
            .get(path)
            .await?
            .as_array()
            .ok_or_else(unavailable)?
            .iter()
            .any(|v| v["sessionID"] == sid))
    }
}
pub async fn activity(kind: DriverKind, link: &ExistingConnection<'_>, root: &str) -> Activity {
    let req = async {
        match kind {
            DriverKind::Codex => Codex::load(link, root).await.map(|(_, s)| s),
            DriverKind::Opencode => {
                let (c, statuses) = OpenCode::load(link, root).await?;
                let id = link.native_id;
                let (a, q) = tokio::try_join!(c.pending("/permission", id), c.pending("/question", id))?;
                if a || q {
                    return Ok(waiting(a, q));
                }
                Ok(match statuses[id]["type"].as_str() {
                    Some("busy" | "retry") => Activity::Running,
                    Some("idle") => Activity::Idle,
                    _ => Activity::Unknown,
                })
            }
            _ => Err(unavailable()),
        }
    };
    tokio::time::timeout(Duration::from_secs(6), req)
        .await
        .ok()
        .and_then(Result::ok)
        .unwrap_or(Activity::Unknown)
}
pub async fn submit(
    kind: DriverKind,
    link: &ExistingConnection<'_>,
    root: &str,
    s: Submission<'_>,
    events: Arc<dyn DispatchCallbacks>,
) -> std::result::Result<SubmitAck, SubmitError> {
    if s.external_session_id != Some(link.native_id) || link.active_lease_id.is_empty() {
        return Err(SubmitError::Barrier(unavailable()));
    }
    let mut sent = None;
    let op = async {
        let mut ack = json!({"external_session_id":link.native_id});
        match kind {
            DriverKind::Codex => {
                let (mut c, status) = Codex::load(link, root).await?;
                if status != Activity::Idle {
                    return Err(unavailable());
                }
                sent = Some(events.before_external_dispatch(s.input).await?);
                let result = c
                    .call(
                        "turn/start",
                        json!({"threadId":link.native_id,"input":[{"type":"text","text":s.text}]}),
                    )
                    .await?;
                let turn = &result["turn"];
                if !matches!(turn["status"].as_str(), Some("inProgress" | "completed")) {
                    return Err(unavailable());
                }
                ack["turn_id"] = turn["id"]
                    .as_str()
                    .filter(|id| !id.is_empty())
                    .ok_or_else(unavailable)?
                    .into();
            }
            DriverKind::Opencode => {
                let (c, status) = OpenCode::load(link, root).await?;
                if status.get(link.native_id).is_some_and(|v| v["type"] != "idle") {
                    return Err(unavailable());
                }
                sent = Some(events.before_external_dispatch(s.input).await?);
                let result = c
                    .request(reqwest::Method::POST, &format!("{}/prompt_async", c.path))
                    .json(&json!({"parts":[{"type":"text","text":s.text}]}))
                    .send()
                    .await
                    .map_err(|_| unavailable())?;
                if result.status() != 204 {
                    return Err(unavailable());
                }
                ack["accepted"] = "prompt_async".into();
            }
            _ => return Err(unavailable()),
        }
        Ok(ack)
    };
    let result = tokio::time::timeout(Duration::from_secs(18), op).await;
    let at = sent.ok_or_else(|| SubmitError::Barrier(unavailable()))?;
    let ack = result.ok().and_then(Result::ok).ok_or_else(|| {
        SubmitError::Barrier(Fault::new(
            Code::DeliveryOutcomeUnknown,
            "Connection ended before native queue confirmation.",
        ))
    })?;
    let guarantee = Guarantee::SessionQueueAccepted;
    Ok(SubmitAck {
        runtime: s.input.runtime.clone(),
        accepted_mid_turn: false,
        dispatch_started_at_ms: at,
        guarantee,
        immediate_outcome: Some(Outcome {
            subject: s.input.subject,
            runtime: s.input.runtime.clone(),
            settled_input_ids: [s.input.input_id.clone()].into(),
            guarantee,
            external_session_id: Some(link.native_id.into()),
            ack,
            error: None,
            fatal_runtime_closed: false,
        }),
    })
}
