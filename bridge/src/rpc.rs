//! MCP forwarding. Only an explicit pre-dispatch expiry permits replay.
use crate::{
    Res,
    identity::Identity,
    lease::{Auth, Handle, Pool},
    profile,
};
use reqwest::{Client, header};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    sync::{Arc, Mutex, Weak},
    time::Duration,
};
use tokio::{sync::Mutex as Lane, time::timeout};

pub struct Bridge {
    pub auth: Auth,
    pub pool: Pool,
    rpc: Client,
    lanes: Mutex<HashMap<Option<String>, Weak<Lane<()>>>>,
    hooks: Lane<()>,
}
pub fn is_wait(r: &Value) -> bool {
    r["method"] == "tools/call"
        && r["params"]["name"] == "message_read"
        && r["params"]["arguments"]["action"] == "incoming"
        && r["params"]["arguments"]["wait"] == true
}
pub fn error(id: &Value, code: i32, message: &str) -> Value {
    json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":message}})
}
fn parse(raw: &[u8], events: bool) -> Vec<Value> {
    if events {
        let Ok(text) = std::str::from_utf8(raw) else {
            return vec![];
        };
        let mut frames = vec![];
        for data in text
            .trim()
            .lines()
            .filter_map(|l| l.strip_prefix("data:"))
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            let Ok(v) = serde_json::from_str::<Value>(data) else {
                return vec![];
            };
            if v.is_object() {
                frames.push(v)
            }
        }
        return frames;
    }
    match serde_json::from_slice::<Value>(raw) {
        Ok(v @ Value::Object(_)) => vec![v],
        Ok(Value::Array(v)) => v.into_iter().filter(Value::is_object).collect(),
        _ => vec![],
    }
}
impl Bridge {
    pub fn new(auth: Auth, rpc: Client) -> Self {
        Self {
            auth,
            rpc,
            pool: Pool::default(),
            lanes: Mutex::default(),
            hooks: Lane::new(()),
        }
    }
    fn lane(&self, key: Option<String>) -> Arc<Lane<()>> {
        let mut lanes = self.lanes.lock().unwrap();
        if lanes.len() >= 128 {
            lanes.retain(|_, p| p.strong_count() > 0);
        }
        if let Some(active) = lanes.get(&key).and_then(Weak::upgrade) {
            return active;
        }
        let lane = Arc::new(Lane::new(()));
        lanes.insert(key, Arc::downgrade(&lane));
        lane
    }
    pub async fn forward(&self, r: &Value, waiting: bool) -> Vec<Value> {
        let id = &r["id"];
        let result = self.try_forward(r, waiting).await;
        if id.is_null() {
            return vec![];
        }
        match result {
            Ok(v) => v,
            Err(e) if e.profile_error || e.code == "session_name_required" => {
                let text =
                    json!({"ok":false,"error":{"code":e.code,"message":e.message}}).to_string();
                vec![
                    json!({"jsonrpc":"2.0","id":id,"result":{"isError":true,"content":[{"type":"text","text":text}]}}),
                ]
            }
            Err(e) if e.code == "invalid_key" => {
                vec![error(id, -32001, "Invalid native conversation identity.")]
            }
            Err(e) => {
                let mut frame = error(
                    id,
                    if r["method"] == "tools/list" {
                        -32001
                    } else {
                        -32002
                    },
                    &e.message,
                );
                frame["error"]["data"] = json!({"code":e.code,"details":e.details});
                vec![frame]
            }
        }
    }
    async fn try_forward(&self, r: &Value, waiting: bool) -> Res<Vec<Value>> {
        let cfg = &self.auth.cfg;
        let ordinary = cfg.enrollment.is_none().then_some(cfg.token.as_str());
        if r["method"] == "tools/list" && cfg.enrollment.is_some() {
            if r["id"].is_null() {
                return Ok(vec![]);
            }
            let tools = self.auth.discover().await?;
            return Ok(vec![
                json!({"jsonrpc":"2.0","id":r["id"],"result":{"tools":tools}}),
            ]);
        }
        if r["method"] == "ping" {
            return self.post(r, ordinary, None, false).await;
        }
        let key = if r["method"] == "tools/call"
            && let Some(enrollment) = &cfg.enrollment
        {
            let _gate = if matches!(enrollment.identity, Identity::ClaudeHook(_)) {
                Some(self.hooks.lock().await)
            } else {
                None
            };
            Some(enrollment.key(r).await?)
        } else {
            None
        };
        let fields = if key.is_some() {
            profile::profile(r)?
        } else {
            Value::Null
        };
        let lane = self.lane(key.clone()).lock_owned().await;
        let pinned = if let Some(k) = key {
            Some(self.pool.pin(&self.auth, &k, &fields).await?)
        } else {
            None
        };
        let token = pinned.as_ref().map(|p| p.0.token()).transpose()?;
        if waiting {
            drop(lane);
        }
        self.post(
            r,
            token.as_deref().or(ordinary),
            pinned.as_ref().map(|p| p.0.as_ref()),
            waiting,
        )
        .await
    }
    async fn post(
        &self,
        r: &Value,
        token: Option<&str>,
        handle: Option<&Handle>,
        waiting: bool,
    ) -> Res<Vec<Value>> {
        let id = &r["id"];
        let cfg = &self.auth.cfg;
        let mut bearer = token.map(str::to_owned);
        let read = if waiting {
            r["params"]["arguments"]["timeout_seconds"]
                .as_u64()
                .filter(|s| *s > 0 && *s <= 9007199254740991)
                .map(|t| Duration::from_secs(t).saturating_add(cfg.timeout))
        } else {
            Some(cfg.timeout)
        };
        let payload = serde_json::to_vec(r).expect("valid JSON request");
        for attempt in 0..2 {
            let mut request = self
                .rpc
                .post(&cfg.url)
                .header(header::ACCEPT, "application/json, text/event-stream")
                .header(header::CONTENT_TYPE, "application/json")
                .body(payload.clone());
            if let Some(t) = &bearer {
                request = request.bearer_auth(t);
            }
            let response = within(read, request.send()).await;
            let mut response = match response {
                Ok(v) => v,
                Err(kind) => return Ok(vec![error(id, -32000, kind)]),
            };
            let status = response.status().as_u16();
            // Redirects that reached this point were not followed by the same-origin
            // policy. Their bodies cannot establish a successful JSON-RPC result.
            if response.status().is_redirection() {
                return Ok(vec![error(id, -32001, "MCP endpoint redirect refused.")]);
            }
            let events = response
                .headers()
                .get(header::CONTENT_TYPE)
                .and_then(|s| s.to_str().ok())
                .is_some_and(|s| s.to_lowercase().contains("text/event-stream"));
            let mut buf = Vec::new();
            loop {
                match within(read, response.chunk()).await {
                    Ok(Some(chunk)) => buf.extend_from_slice(&chunk),
                    Ok(None) => break,
                    Err(kind) => return Ok(vec![error(id, -32000, kind)]),
                }
            }
            if id.is_null() || status == 202 {
                return Ok(vec![]);
            }
            let frames = parse(&buf, events);
            if status >= 400 {
                if frames.first().is_some_and(|v| v.get("jsonrpc").is_some()) {
                    return Ok(frames);
                }
                return Ok(vec![error(
                    id,
                    -32001,
                    &format!("Multi-Agent MCP server returned HTTP {status}"),
                )]);
            }
            let Some(first) = frames.first() else {
                return Ok(vec![error(id, -32002, "Invalid or empty MCP response.")]);
            };
            if !waiting
                && attempt == 0
                && let Some(h) = handle
                && first["id"] == *id
                && first["result"]["isError"] == true
                && first["result"]["_meta"]["starlink/pre_dispatch_error"] == "ticket_expired"
            {
                bearer = Some(h.rotate().await?);
                continue;
            }
            return Ok(frames);
        }
        unreachable!()
    }
}
async fn within<T>(
    read: Option<Duration>,
    request: impl Future<Output = Result<T, reqwest::Error>>,
) -> Result<T, &'static str> {
    let r = if let Some(dur) = read {
        timeout(dur, request)
            .await
            .map_err(|_| "MCP transport error: ReadTimeout")?
    } else {
        request.await
    };
    r.map_err(|e| {
        if e.is_connect() {
            "MCP transport error: ConnectError"
        } else if e.is_timeout() {
            "MCP transport error: ReadTimeout"
        } else {
            "MCP transport error: RemoteProtocolError"
        }
    })
}
