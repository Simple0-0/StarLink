//! Stateless Streamable HTTP. Keep raw arguments intact through authentication:
//! rmcp's CallToolRequestParams would decode them as an object before that gate.
use crate::{
    App,
    auth::{self, Actor},
    error::Result,
};
use axum::{
    Json,
    body::to_bytes,
    extract::{Request, State},
    http::{HeaderMap, Method, StatusCode},
    response::{IntoResponse, Response},
};
use rmcp::model::{JsonRpcNotification, JsonRpcRequest, JsonRpcResponse};
use serde::Deserialize;
use serde_json::{Value, json};
use starlink_domain::{
    catalog::CATALOG,
    wire::{canonical, sha},
};
use std::sync::atomic::{AtomicU64, Ordering};
use std::{collections::HashMap, sync::Mutex};
use tokio_util::sync::CancellationToken;

#[derive(Deserialize)]
struct Envelope {
    method: String,
    #[serde(default)]
    params: Value,
}

#[derive(Default)]
pub struct Calls {
    next: AtomicU64,
    requests: Mutex<HashMap<(String, String), HashMap<u64, CancellationToken>>>,
}
struct Pending<'a> {
    calls: &'a Calls,
    key: (String, String),
    seq: u64,
    token: CancellationToken,
}
impl Calls {
    fn insert(&self, auth: &str, id: &Value) -> Pending<'_> {
        let seq = self.next.fetch_add(1, Ordering::Relaxed);
        let key = (sha(auth), id.to_string());
        let token = CancellationToken::new();
        self.requests
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .entry(key.clone())
            .or_default()
            .insert(seq, token.clone());
        Pending {
            calls: self,
            key,
            seq,
            token,
        }
    }
    fn cancel(&self, auth: &str, id: &Value) {
        if let Some(group) = self
            .requests
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .get(&(sha(auth), id.to_string()))
            && group.len() == 1
            && let Some(token) = group.values().next()
        {
            token.cancel();
        }
    }
}
impl Drop for Pending<'_> {
    fn drop(&mut self) {
        let mut active = self.calls.requests.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(group) = active.get_mut(&self.key) {
            group.remove(&self.seq);
            if group.is_empty() {
                active.remove(&self.key);
            }
        }
    }
}
fn header<'a>(headers: &'a HeaderMap, key: &str) -> Option<&'a str> {
    headers.get(key)?.to_str().ok()
}
fn rpc_error(id: &Value, code: i64, message: &str, status: StatusCode, data: Option<Value>) -> Response {
    let mut err = json!({ "code": code, "message": message });
    if let Some(data) = data {
        err["data"] = data;
    }
    (status, Json(json!({ "id": id, "jsonrpc": "2.0", "error": err }))).into_response()
}
fn tool_result(result: Result<Value>, gate: bool, before_auth: bool) -> Value {
    let error = result.as_ref().err().map(|e| e.code);
    let body = result.unwrap_or_else(|e| e.body());
    let mut v = json!({ "isError": error.is_some(), "content": [{"type":"text","text":canonical(&body)}] });
    if gate {
        v["resultType"] = "complete".into();
    }
    if before_auth && let Some(code) = error {
        v["_meta"] = json!({ "starlink/pre_dispatch_error": code.as_str() });
    }
    v
}
fn allowed(app: &App, headers: &HeaderMap) -> bool {
    let Some(host) = header(headers, "host") else {
        return false;
    };
    let host = host.to_ascii_lowercase();
    app.settings.hosts.iter().any(|h| {
        h == &host
            || h.strip_suffix(":*").is_some_and(|s| {
                host.rsplit_once(':')
                    .is_some_and(|(name, port)| s == name && port.parse::<u16>().is_ok())
            })
    })
}
const HANDSHAKES: [&str; 4] = ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"];
pub async fn endpoint(State(app): State<App>, request: Request) -> Response {
    let (meta, body) = request.into_parts();
    let headers = &meta.headers;
    // Drain a bounded frame before replying on persistent HTTP/1.1. In
    // particular a rejected header must not reset the next request on Windows.
    let Ok(bytes) = to_bytes(body, 4 * 1024 * 1024).await else {
        return (StatusCode::PAYLOAD_TOO_LARGE, "Request body too large").into_response();
    };
    if meta.method == Method::POST
        && !header(headers, "content-type").is_some_and(|s| {
            s.split(';')
                .next()
                .unwrap_or_default()
                .trim()
                .eq_ignore_ascii_case("application/json")
        })
    {
        return (StatusCode::BAD_REQUEST, "Invalid Content-Type header").into_response();
    }
    if !allowed(&app, headers) {
        return (StatusCode::MISDIRECTED_REQUEST, "Invalid Host header").into_response();
    }
    if headers.contains_key("origin") {
        return (StatusCode::FORBIDDEN, "Invalid Origin header").into_response();
    }
    if meta.method != Method::POST {
        return rpc_error(
            &Value::Null,
            -32600,
            "Method Not Allowed",
            StatusCode::METHOD_NOT_ALLOWED,
            None,
        );
    }
    if !header(headers, "accept").unwrap_or("*/*").split(',').any(|v| {
        matches!(
            v.split(';').next().unwrap_or_default().trim(),
            "*/*" | "application/*" | "application/json"
        )
    }) {
        return rpc_error(
            &Value::Null,
            -32600,
            "Not Acceptable: Client must accept application/json",
            StatusCode::NOT_ACCEPTABLE,
            None,
        );
    }
    let Ok(value) = serde_json::from_slice::<Value>(&bytes) else {
        return rpc_error(&Value::Null, -32700, "Parse error", StatusCode::BAD_REQUEST, None);
    };
    let auth = header(headers, "authorization");
    if value.get("id").is_none() {
        let Ok(notification) = serde_json::from_value::<JsonRpcNotification<Envelope>>(value) else {
            return rpc_error(
                &Value::Null,
                -32600,
                "Invalid Request",
                StatusCode::BAD_REQUEST,
                None,
            );
        };
        let n = notification.notification;
        if n.method == "notifications/cancelled"
            && let Some(auth) = auth
        {
            app.requests.cancel(auth, &n.params["requestId"]);
        }
        return StatusCode::ACCEPTED.into_response();
    }
    let Ok(rpc) = serde_json::from_value::<JsonRpcRequest<Envelope>>(value) else {
        return rpc_error(
            &Value::Null,
            -32600,
            "Invalid Request",
            StatusCode::BAD_REQUEST,
            None,
        );
    };
    let id = rpc.id.clone().into_json_value();
    let Envelope { method, mut params } = rpc.request;
    let version = header(headers, "mcp-protocol-version").unwrap_or("2025-03-26");
    let modern = !HANDSHAKES.contains(&version);
    if modern {
        let env = &params["_meta"];
        if !env["io.modelcontextprotocol/clientCapabilities"].is_object()
            || !env["io.modelcontextprotocol/protocolVersion"].is_string()
        {
            return rpc_error(
                &id,
                -32602,
                "params._meta must be an object carrying the required 'io.modelcontextprotocol/protocolVersion' and 'io.modelcontextprotocol/clientCapabilities' envelope keys",
                StatusCode::BAD_REQUEST,
                None,
            );
        }
        if env["io.modelcontextprotocol/protocolVersion"] != version {
            return rpc_error(
                &id,
                -32020,
                "mcp-protocol-version header does not match the request envelope's protocol version",
                StatusCode::BAD_REQUEST,
                None,
            );
        }
        if version != "2026-07-28" {
            return rpc_error(
                &id,
                -32022,
                "Unsupported protocol version",
                StatusCode::BAD_REQUEST,
                Some(json!({ "supported": ["2026-07-28"], "requested": version })),
            );
        }
        if header(headers, "mcp-method") != Some(&method) {
            return rpc_error(
                &id,
                -32020,
                "mcp-method header does not match the request body's method",
                StatusCode::BAD_REQUEST,
                None,
            );
        }
        let routed_name = match method.as_str() {
            "tools/call" | "prompts/get" => params["name"].as_str(),
            "resources/read" => params["uri"].as_str(),
            _ => None,
        };
        if routed_name != header(headers, "mcp-name") {
            return rpc_error(
                &id,
                -32020,
                "mcp-name header does not match the request body",
                StatusCode::BAD_REQUEST,
                None,
            );
        }
    }
    let mut result = match method.as_str() {
        "server/discover" if modern => {
            json!({
                "cacheScope": "private",
                "ttlMs": 0,
                "instructions": CATALOG.instructions,
                "supportedVersions": ["2026-07-28"],
                "capabilities": {"prompts":{"listChanged":true},"resources":{"listChanged":true,"subscribe":true},"tools":{"listChanged":true}}
            })
        }
        "initialize" if !modern => {
            if !params["clientInfo"]["name"].is_string()
                || !params["clientInfo"]["version"].is_string()
                || !params["capabilities"].is_object()
            {
                return rpc_error(
                    &id,
                    -32602,
                    "Invalid request parameters",
                    StatusCode::OK,
                    Some(json!("")),
                );
            }
            let Some(requested) = params["protocolVersion"].as_str() else {
                return rpc_error(&id, -32602, "Invalid params", StatusCode::OK, None);
            };
            let selected = if HANDSHAKES.contains(&requested) {
                requested
            } else {
                "2025-11-25"
            };
            json!({
                "protocolVersion": selected,
                "capabilities": {"tools":{"listChanged":false},"prompts":{"listChanged":false},
                "resources":{"subscribe":false,"listChanged":false}},
                "serverInfo": {"name":"multi_agent_mcp","version":""},
                "instructions": CATALOG.instructions
            })
        }
        "ping" if !modern => json!({}),
        "prompts/get" if params["name"].is_string() => {
            return rpc_error(
                &id,
                -32602,
                &format!("Unknown prompt: {}", params["name"].as_str().unwrap_or_default()),
                StatusCode::OK,
                None,
            );
        }
        "resources/read" if params["uri"].is_string() => {
            return rpc_error(
                &id,
                -32602,
                &format!("Unknown resource: {}", params["uri"].as_str().unwrap_or_default()),
                StatusCode::OK,
                Some(json!({ "uri": params["uri"] })),
            );
        }
        "resources/read" | "prompts/get" | "completion/complete" => {
            return rpc_error(
                &id,
                -32602,
                "Invalid request parameters",
                StatusCode::OK,
                Some(json!("")),
            );
        }
        "resources/list" => json!({ "resources": [] }),
        "resources/templates/list" => json!({ "resourceTemplates": [] }),
        "prompts/list" => json!({ "prompts": [] }),
        "tools/list" => {
            let actor = authenticate(&app, auth).await;
            if actor.is_ok() {
                json!({ "tools": CATALOG.tools })
            } else {
                json!({ "tools": [], "ttlMs": 0, "cacheScope": "private", "resultType": "complete" })
            }
        }
        "tools/call" => {
            let name = params["name"].as_str().unwrap_or_default().to_owned();
            let args = if params["arguments"].is_null() {
                json!({})
            } else {
                params["arguments"].take()
            };
            match authenticate(&app, auth).await {
                Err(e) => tool_result(Err(e), true, true),
                Ok(actor) => {
                    if let Err(e) = CATALOG.validate(&name, &args) {
                        tool_result(Err(e.into()), true, false)
                    } else {
                        let pending = app.requests.insert(auth.unwrap_or_default(), &id);
                        tokio::select! {
                            _ = pending.token.cancelled() => return rpc_error(&id, -32800, "Request cancelled", StatusCode::OK, None),
                            v = crate::collaboration::dispatch(&app, &actor, &name, args) => tool_result(v, false, false),
                        }
                    }
                }
            }
        }
        _ => {
            return rpc_error(
                &id,
                -32601,
                "Method not found",
                if modern {
                    StatusCode::NOT_FOUND
                } else {
                    StatusCode::OK
                },
                Some(method.into()),
            );
        }
    };
    if modern && result.get("resultType").is_none() {
        if method.ends_with("/list") {
            result["ttlMs"] = 0.into();
            result["cacheScope"] = "private".into();
        }
        result["resultType"] = "complete".into();
        result["_meta"] =
            json!({ "io.modelcontextprotocol/serverInfo": {"name":"multi_agent_mcp","version":""} });
    }
    Json(JsonRpcResponse {
        jsonrpc: rpc.jsonrpc,
        id: rpc.id,
        result,
    })
    .into_response()
}
async fn authenticate(app: &App, header: Option<&str>) -> Result<Actor> {
    auth::collaboration(&app.db, auth::bearer(header)?).await
}
