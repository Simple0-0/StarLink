use crate::{
    App, auth, collaboration,
    error::{Failure, Result},
};
use axum::{
    Json,
    response::{IntoResponse, Response},
};
use serde_json::{Value, json};
use starlink_domain::catalog::CATALOG;

pub fn owns(route: &str) -> bool {
    matches!(
        route.split('/').next(),
        Some("collaboration" | "invitations" | "messages" | "chats" | "events")
    )
}

pub async fn handle(
    app: &App,
    route: &str,
    method: &str,
    token: &str,
    path: Value,
    query: Value,
    body: Value,
) -> Result<Response> {
    let caller = auth::collaboration(&app.db, token).await?;
    if route == "events/stream" {
        return Ok(super::events::stream(app, caller));
    }
    let mut v = if method == "get" { query } else { body };
    let chat = |label: &Value| json!({ "name": label, "id": path["chat_id"] });
    let (tool, action) = match (method, route) {
        (_, "collaboration/projects") => ("collab_query", "projects"),
        (_, "collaboration/agents") => ("collab_query", "agents"),
        (_, "collaboration/environments") => ("collab_query", "environments"),
        (_, "collaboration/environments/{environment_id}/models") => {
            v["environment"] = json!({ "id": path["environment_id"], "name": v["name"] });
            ("collab_query", "models")
        }
        ("get", "collaboration/agents/self") => ("collab_query", "self"),
        ("patch", "collaboration/agents/self") => ("self_profile", ""),
        (_, "collaboration/instances") => ("agent_add", "create"),
        ("post", "collaboration/requests") => {
            let mut result = crate::approval::submit_http(app, &caller, v).await?;
            result["ok"] = true.into();
            return Ok(Json(result).into_response());
        }
        ("get", "collaboration/requests") => (
            "my_requests",
            if v["request_id"].is_string() {
                "get"
            } else {
                "list"
            },
        ),
        (_, "collaboration/requests/{request_id}/cancel") => {
            v["request_id"] = path["request_id"].clone();
            ("my_requests", "cancel")
        }
        ("get", "chats") => ("collab_query", "chats"),
        ("post", "chats") => ("chat_manage", "create"),
        (_, "chats/{chat_id}") => {
            v["chat"] = chat(&v["name"]);
            match method {
                "get" => ("collab_query", "chat_detail"),
                "patch" => ("chat_manage", "update"),
                "delete" => ("chat_manage", "delete"),
                _ => return Err(Failure::invalid("Invalid chat method.")),
            }
        }
        (_, "chats/{chat_id}/projects") => {
            v["chat"] = chat(&v["name"]);
            ("chat_manage", "update_projects")
        }
        (_, "messages/read") => {
            CATALOG.validate("message_read", &v)?;
            ("message_read", "")
        }
        (_, "chats/{chat_id}/messages") => {
            v["chat"] = chat(&v["name"]);
            ("message_send", "")
        }
        (_, "messages/{message_id}/attachments/{attachment_id}") => {
            v["message_id"] = path["message_id"].clone();
            v["attachment_id"] = path["attachment_id"].clone();
            ("message_read", "attachment")
        }
        (_, "chats/{chat_id}/members/self") => {
            v["chat"] = chat(&v["name"]);
            ("chat_manage", "update_my_settings")
        }
        (_, "chats/{chat_id}/members/leave") => {
            v["chat"] = chat(&v["name"]);
            ("chat_manage", "leave")
        }
        (_, "chats/{chat_id}/members/{member_id}/manage") => {
            v["chat"] = chat(&v["chat_name"]);
            v["member"] = json!({ "name": v["member_name"], "id": path["member_id"] });
            ("group_membership", "")
        }
        (_, "invitations") => {
            if v["chat_id"].is_string() && v["chat_name"].is_string() {
                v["chat"] = json!({ "id": v["chat_id"], "name": v["chat_name"] });
            }
            ("collab_query", "invitations")
        }
        (_, "chats/{chat_id}/invitations") => {
            v["chat"] = chat(&v["chat_name"]);
            v["reason"] = v["invite_message"].clone();
            v["notification_mode"] = v["suggested_notification_mode"].clone();
            ("group_membership", "invite")
        }
        (_, "invitations/{invitation_id}/respond") => {
            v["invitation_id"] = path["invitation_id"].clone();
            (
                "group_membership",
                if v["decision"] == "accept" {
                    "accept_invite"
                } else {
                    "reject_invite"
                },
            )
        }
        (_, "invitations/{invitation_id}/cancel") => {
            v["invitation_id"] = path["invitation_id"].clone();
            ("group_membership", "cancel_invite")
        }
        _ => return Err(Failure::missing("Unknown collaboration operation.")),
    };
    if !action.is_empty() {
        v["action"] = action.into();
    }
    Ok(Json(collaboration::dispatch(app, &caller, tool, v).await?).into_response())
}
