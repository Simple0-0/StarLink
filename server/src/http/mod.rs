mod access;
mod collaborative;
mod enrollment;
mod events;

use crate::{
    App, auth,
    error::{Failure, Result},
    mcp,
    registry::maintenance,
};
use crate::{
    chat::text,
    registry::{credentials, deletion, environments, sessions},
};
use axum::{
    Json, Router,
    body::to_bytes,
    extract::{MatchedPath, Path, Request, State},
    http::{HeaderMap, StatusCode, header},
    response::{Html, IntoResponse, Redirect, Response},
    routing::{any, get},
};
use serde_json::{Value, json};
use starlink_domain::wire::Kind;
use std::{collections::HashMap, sync::LazyLock};

static OPENAPI: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../protocol/openapi.json")).expect("wire contract")
});

pub async fn network_only(mut req: Request, next: axum::middleware::Next) -> Response {
    req.headers_mut().remove("x-starlink-parent-challenge");
    if req
        .headers()
        .get(header::AUTHORIZATION)
        .is_some_and(|s| s.as_bytes().windows(5).any(|part| part == b"mac1."))
    {
        return (StatusCode::UNAUTHORIZED,Json(json!({"ok":false,"error":{"code":"operator_credential_invalid","message":"Local authority cannot be used here."}}))).into_response();
    }
    next.run(req).await
}
pub fn mcp_routes() -> Router<App> {
    Router::new()
        .route("/mcp", any(|| async { Redirect::temporary("/mcp/") }))
        .route("/mcp/", any(mcp::endpoint))
}
pub fn router(app: App) -> Router {
    let mut api = mcp_routes()
        .route(
            "/openapi.json",
            get(|| async {
                (
                    [(header::CONTENT_TYPE, "application/json")],
                    include_str!("../../protocol/openapi.json"),
                )
            }),
        )
        .route(
            "/docs",
            get(|| async { Html(include_str!("../../protocol/docs.html")) }),
        )
        .route(
            "/docs/oauth2-redirect",
            get(|| async { Html(include_str!("../../protocol/oauth.html")) }),
        )
        .route(
            "/redoc",
            get(|| async { Html(include_str!("../../protocol/redoc.html")) }),
        );
    for path in OPENAPI["paths"].as_object().unwrap().keys() {
        api = api.route(path, any(dispatch));
    }
    api.with_state(app)
}

fn invalid(at: &[&str], why: &str, kind: &str) -> Response {
    (StatusCode::UNPROCESSABLE_ENTITY, Json(json!({
        "ok": false,
        "error": {"code":"invalid_argument","message":"Invalid request payload.","details":{"errors":[{"loc":at,"msg":why,"type":kind}]}}
    }))).into_response()
}
fn schema(s: &Value) -> &Value {
    if let Some(key) = s["$ref"].as_str().and_then(|x| x.strip_prefix('#')) {
        return OPENAPI.pointer(key).expect("published schema reference");
    }
    s
}
fn matches_body(value: &Value, s: &Value) -> bool {
    let s = schema(s);
    if let Some(one) = s["anyOf"].as_array() {
        return one.iter().any(|t| matches_body(value, t));
    }
    if let Some(expected) = s.get("const")
        && expected != value
    {
        return false;
    }
    if let Some(options) = s["enum"].as_array()
        && !options.contains(value)
    {
        return false;
    }
    match s["type"].as_str() {
        Some("integer") => value.as_i64().is_some_and(|i| {
            i >= s["minimum"].as_i64().unwrap_or(i64::MIN) && i <= s["maximum"].as_i64().unwrap_or(i64::MAX)
        }),
        Some("number") => value.is_number(),
        Some("boolean") => value.is_boolean(),
        Some("null") => value.is_null(),
        Some("string") => value.as_str().is_some_and(|x| {
            if s.get("minLength").is_none() && s.get("maxLength").is_none() {
                return true;
            }
            let size = x.chars().count() as u64;
            size >= s["minLength"].as_u64().unwrap_or(0)
                && size <= s["maxLength"].as_u64().unwrap_or(u64::MAX)
        }),
        Some("array") => value
            .as_array()
            .is_some_and(|a| a.iter().all(|x| matches_body(x, &s["items"]))),
        Some("object") => value.as_object().is_some_and(|o| {
            !s["required"]
                .as_array()
                .is_some_and(|r| r.iter().any(|k| !o.contains_key(k.as_str().unwrap_or(""))))
                && o.iter().all(|(k, val)| {
                    s["properties"].get(k).map_or_else(
                        || s["additionalProperties"] != false,
                        |rule| matches_body(val, rule),
                    )
                })
        }),
        None => true,
        _ => false,
    }
}

fn validate_payload(op: &Value, body: &Value) -> Option<Response> {
    let rule = &op["requestBody"];
    if rule.is_null() {
        return None;
    }
    let shape = schema(&rule["content"]["application/json"]["schema"]);
    if body.is_null() && rule["required"] != true {
        return None;
    }
    let Some(obj) = body.as_object() else {
        return Some(invalid(
            &["body"],
            "Input should be an object",
            "model_attributes_type",
        ));
    };
    for key in shape["required"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|v| v.as_str())
    {
        if !obj.contains_key(key) {
            return Some(invalid(&["body", key], "Field required", "missing"));
        }
    }
    for (key, val) in obj {
        if let Some(s) = shape["properties"].get(key) {
            if !matches_body(val, s) {
                return Some(invalid(&["body", key], "Invalid value", "value_error"));
            }
        } else if shape["additionalProperties"] == false {
            return Some(invalid(
                &["body", key],
                "Extra inputs are not permitted",
                "extra_forbidden",
            ));
        }
    }
    None
}
fn query_params(op: &Value, raw: &str) -> std::result::Result<Value, Box<Response>> {
    let mut out = json!({});
    let pairs = url::form_urlencoded::parse(raw.as_bytes()).collect::<HashMap<_, _>>();
    for p in op["parameters"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|p| p["in"] == "query")
    {
        let k = p["name"].as_str().expect("named parameter");
        let s = &p["schema"];
        if let Some(v) = pairs.get(k) {
            let ty = s["type"].as_str().or_else(|| s["anyOf"][0]["type"].as_str());
            let val = match ty {
                Some("integer") => v.parse::<i64>().ok().map(Value::from),
                Some("boolean") => match v.to_ascii_lowercase().as_str() {
                    "true" | "yes" | "on" | "1" | "t" | "y" => Some(true.into()),
                    "false" | "no" | "off" | "0" | "f" | "n" => Some(false.into()),
                    _ => None,
                },
                _ => Some(Value::from(v.as_ref())),
            };
            let Some(value) = val.filter(|x| matches_body(x, s)) else {
                return Err(Box::new(invalid(&["query", k], "Invalid value", "value_error")));
            };
            out[k] = value;
        } else if p["required"] == true {
            return Err(Box::new(invalid(&["query", k], "Field required", "missing")));
        } else if let Some(default) = s.get("default") {
            out[k] = default.clone();
        }
    }
    Ok(out)
}
async fn dispatch(
    State(app): State<App>,
    matched: MatchedPath,
    Path(path): Path<HashMap<String, String>>,
    req: Request,
) -> Response {
    let (parts, stream) = req.into_parts();
    let route = matched.as_str();
    let method = parts.method.as_str().to_ascii_lowercase();
    let Some(operation) = OPENAPI["paths"][route].get(&method) else {
        return (
            StatusCode::METHOD_NOT_ALLOWED,
            Json(json!({ "detail": "Method Not Allowed" })),
        )
            .into_response();
    };
    if route == "/healthz" {
        return health(&app, &parts.headers);
    }
    let query = match query_params(operation, parts.uri.query().unwrap_or_default()) {
        Ok(v) => v,
        Err(e) => return *e,
    };
    if let Some(raw) = parts.uri.query().filter(|s| !s.is_empty()) {
        let keys: Vec<_> = url::form_urlencoded::parse(raw.as_bytes()).map(|x| x.0).collect();
        let invalid = match route {
            "/api/v1/control/groups"
                if keys.iter().any(|k| {
                    !matches!(
                        k.as_ref(),
                        "chat_kind"
                            | "status"
                            | "keyword"
                            | "before_id"
                            | "project_scope"
                            | "project_id"
                            | "limit"
                    )
                }) =>
            {
                Some("Unsupported chat directory parameter.")
            }
            "/api/v1/messages/read" => Some("Supply reading options in the request body."),
            "/api/v1/messages/{message_id}/attachments/{attachment_id}"
                if keys.iter().any(|k| k != "mode") =>
            {
                Some("Attachment accepts mode only.")
            }
            "/api/v1/collaboration/requests"
                if query["request_id"].is_string() && keys.iter().any(|k| k != "request_id") =>
            {
                Some("A request_id lookup does not accept listing filters.")
            }
            _ => None,
        };
        if let Some(msg) = invalid {
            return (StatusCode::BAD_REQUEST, Json(Failure::invalid(msg).body())).into_response();
        }
    }
    let body = if operation.get("requestBody").is_some() {
        let Ok(bytes) = to_bytes(stream, 64 * 1024 * 1024).await else {
            return StatusCode::PAYLOAD_TOO_LARGE.into_response();
        };
        if bytes.is_empty() {
            Value::Null
        } else {
            match serde_json::from_slice(&bytes) {
                Ok(v) => v,
                Err(_) => return invalid(&["body"], "JSON decode error", "json_invalid"),
            }
        }
    } else {
        Value::Null
    };
    if let Some(response) = validate_payload(operation, &body) {
        return response;
    }
    let route = route.strip_prefix("/api/v1/").unwrap_or(route);
    let auth_header = parts
        .headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok());
    let r = match auth::bearer(auth_header) {
        Ok(auth) => handle(&app, route, &method, auth, json!(path), query, body).await,
        Err(e) => Err(e),
    };
    match r {
        Ok(v) => v,
        Err(e) => {
            let status = if route.starts_with("control/runtime-interactions")
                && e.code == starlink_domain::Code::InvalidArgument
            {
                422
            } else {
                e.code.http_status()
            };
            let mut body = e.body();
            let detail = starlink_domain::diagnostic::sanitize(&e.message, &app.settings.secrets);
            body["error"]["message"] = detail.into();
            (
                StatusCode::from_u16(status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
                Json(body),
            )
                .into_response()
        }
    }
}
fn health(app: &App, headers: &HeaderMap) -> Response {
    use hmac::{Hmac, Mac};
    let mut reply = Json(json!({ "ok": true, "service": "multi-agent-mcp" })).into_response();
    if let (Some(console), Some(nonce)) = (&app.settings.console, headers.get("x-starlink-parent-challenge"))
        && (32..=128).contains(&nonce.as_bytes().len())
        && let Ok(mut hmac) = Hmac::<sha2::Sha256>::new_from_slice(console.as_bytes())
    {
        hmac.update(b"starlink-parent-v1\0");
        hmac.update(nonce.as_bytes());
        if let Ok(value) = format!("{:x}", hmac.finalize().into_bytes()).parse() {
            reply.headers_mut().insert("x-starlink-parent-proof", value);
        }
    }
    reply
}
async fn handle(
    app: &App,
    route: &str,
    method: &str,
    token: &str,
    path: Value,
    query: Value,
    body: Value,
) -> Result<Response> {
    if let Some(action) = route.strip_prefix("agent-auth/") {
        return enrollment::route(app, action, token, body).await;
    }
    if route == "auth/me" {
        return Ok(Json(access::me(app, token).await?).into_response());
    }
    if collaborative::owns(route) {
        return collaborative::handle(app, route, method, token, path, query, body).await;
    }
    let actor = auth::control(&app.db, token, app.settings.console.as_deref()).await?;
    if route == "control/events/stream" {
        return Ok(events::stream(app, actor));
    }
    let op = body["operation_id"].as_str().unwrap_or_default();
    let mut output = match (method, route) {
        ("get", "control/approvals") => crate::approval::list(&app.db, &actor, &query).await?,
        ("get", "control/approvals/{request_id}") => {
            crate::approval::detail(app, &actor, text(&path, "request_id")?).await?
        }
        ("post", "control/approvals/{request_id}/approve" | "control/approvals/{request_id}/reject") => {
            crate::approval::control_decision(
                app,
                &actor,
                text(&path, "request_id")?,
                &body,
                route.ends_with("/approve"),
            )
            .await?
        }
        ("get", "delivery/tasks")
        | (
            "get",
            "control/groups"
            | "control/groups/{chat_id}"
            | "control/groups/{chat_id}/messages"
            | "control/groups/{chat_id}/messages/{message_id}/attachments/{attachment_id}",
        )
        | ("post", "control/groups/{chat_id}/wakeup-guard/reset") => {
            crate::observation::inspect(app, &actor, route, path, query).await?
        }
        (
            _,
            "control/runtime-interactions"
            | "control/runtime-interactions/{interaction_id}"
            | "control/runtime-interactions/{interaction_id}/responses",
        ) => {
            let data = app.interactions.control(&actor, &path, &query, &body)?;
            return Ok((
                if method == "post" {
                    StatusCode::ACCEPTED
                } else {
                    StatusCode::OK
                },
                [(header::CACHE_CONTROL, "no-store")],
                Json(data),
            )
                .into_response());
        }
        (
            _,
            "agents/{agent_id}/conversations"
            | "agents/{agent_id}/probe"
            | "agents/{agent_id}/models/refresh"
            | "sessions/{session_id}/probe"
            | "sessions/import"
            | "sessions/{session_id}/native-connection"
            | "sessions/{session_id}/private-history"
            | "control/approvals/{request_id}/probe-draft",
        ) => crate::inspection::inspect(app, &actor, method, route, path, query, body).await?,
        ("get", "system/info") => access::info(app),
        ("get", "control/operators" | "tickets" | "enrollment-tokens") => {
            credentials::list(&app.db, &actor, route, &query).await?
        }
        ("post", "control/operators/{credential_id}/revoke") => {
            credentials::operator_revoke(&app.db, &actor, text(&path, "credential_id")?, op).await?
        }
        ("post", "tickets/{ticket_id}/revoke") | ("delete", "tickets/{ticket_id}") => {
            credentials::ticket(&app.db, &actor, text(&path, "ticket_id")?, op, method == "delete").await?
        }
        ("post", "agents/{agent_id}/enrollment-tokens") => {
            credentials::issue(&app.db, &actor, text(&path, "agent_id")?, &body).await?
        }
        (
            _,
            "enrollment-tokens/{enrollment_id}"
            | "enrollment-tokens/{enrollment_id}/rotate"
            | "enrollment-tokens/{enrollment_id}/revoke",
        ) => {
            let action = if method == "post" {
                route.rsplit('/').next().unwrap_or_default()
            } else {
                method
            };
            credentials::modify(&app.db, &actor, action, text(&path, "enrollment_id")?, &body).await?
        }
        ("post", "agents") => environments::create(app, &actor, body).await?,
        ("get", "agents") => environments::list(app, &actor, query).await?,
        ("patch", "agents/{agent_id}") => {
            environments::edit(app, &actor, text(&path, "agent_id")?, &body).await?
        }
        ("post", "agents/{agent_id}/status") => {
            environments::status(app, &actor, text(&path, "agent_id")?, &body).await?
        }
        ("delete", "agents/{agent_id}") => {
            deletion::delete(&app.db, &actor, Kind::Agent, text(&path, "agent_id")?, &body).await?
        }
        ("post", "sessions") => sessions::create(app, &actor, &body).await?,
        ("patch", "sessions/{session_id}") => {
            sessions::edit(app, &actor, text(&path, "session_id")?, &body).await?
        }
        ("delete", "sessions/{session_id}") => {
            deletion::delete(&app.db, &actor, Kind::Session, text(&path, "session_id")?, &body).await?
        }
        ("post", "sessions/{session_id}/verify-resume") => {
            let id = Kind::Session.parse(text(&path, "session_id")?)?;
            app.db
                .read(move |db| {
                    actor.recheck(db, starlink_domain::wire::now())?;
                    crate::lease::verify(db, None, id, &body)
                })
                .await?
        }
        ("post", "control/groups/{chat_id}/emergency-transfer-owner") => {
            crate::chat::governance::emergency_transfer(
                &app.db,
                &actor,
                Kind::Chat.parse(text(&path, "chat_id")?)?,
                &body,
            )
            .await?
        }
        ("post", "control/groups/{chat_id}/emergency-dissolve") => {
            crate::chat::governance::delete(
                app,
                &actor,
                &body,
                Some(Kind::Chat.parse(text(&path, "chat_id")?)?),
            )
            .await?
        }
        (_, r) if r.starts_with("control/projects") => {
            crate::projects::control(app, &actor, method, route, &path, &body).await?
        }
        ("get", "sessions") => {
            crate::directory::sessions(app, &actor, &query, false, crate::directory::limit(&query)?).await?
        }
        ("post", "control/operators") => {
            maintenance::create_operator(&app.db, &actor, op, body["name"].as_str().unwrap_or_default())
                .await?
        }
        ("post", "tickets") => {
            maintenance::manual_ticket(
                &app.db,
                &actor,
                op,
                &body["target_session"],
                body["ttl_seconds"].as_i64(),
            )
            .await?
        }
        ("post", "sessions/{session_id}/reset-resume-secret") => {
            let mut v = maintenance::reset(
                &app.db,
                &actor,
                op,
                path["session_id"].as_str().unwrap_or_default(),
                &body,
            )
            .await?;
            v.as_object_mut().unwrap().remove("evicted_lease_ids");
            v
        }
        _ => return Err(Failure::missing("Endpoint not found.")),
    };
    output["ok"] = true.into();
    Ok(Json(output).into_response())
}
