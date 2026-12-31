//! Shared application entry points. REST and MCP authenticate and validate
//! their envelope before delegating the same operation here.
use crate::{
    App,
    auth::Actor,
    error::{Failure, Result},
    profile,
};
use serde_json::Value;
use starlink_domain::Code;

pub async fn dispatch(app: &App, actor: &Actor, tool: &str, args: Value) -> Result<Value> {
    let action = args["action"].as_str().unwrap_or_default();
    let mut body = match (tool, action) {
        ("collab_query", "self") => {
            let caller = actor.clone();
            app.db.read(move |db| profile::get(db, &caller)).await?
        }
        ("my_requests", _) => crate::approval::mine(app, actor, &args).await?,
        ("agent_add", _) => crate::approval::add_agent(app, actor, &args).await?,
        ("environment_request", _) => crate::approval::environment_request(app, actor, &args).await?,
        ("message_send", _) => crate::messages::publish::send(app, actor, args).await?,
        ("message_read", "incoming") => crate::messages::inbox::incoming(app, actor, args).await?,
        ("message_read", "history") => crate::messages::history::get(&app.db, actor, args).await?,
        ("message_read", "attachment") => crate::messages::blobs::get(app, actor, args).await?,
        ("chat_manage", "update_projects") => crate::projects::update_chat(&app.db, actor, &args).await?,
        ("collab_query", "projects") => crate::projects::list(&app.db, actor, &args).await?,
        ("chat_manage", "delete") => crate::chat::governance::delete(app, actor, &args, None).await?,
        ("chat_manage", "leave" | "update" | "update_my_settings") => {
            crate::chat::governance::manage(&app.db, actor, &args).await?
        }
        ("group_membership", "update_member" | "remove") => {
            crate::chat::governance::member(&app.db, actor, &args).await?
        }
        ("chat_manage", "create") => crate::chat::create(&app.db, actor, &args).await?,
        ("group_membership", "invite") => crate::chat::invitations::send(&app.db, actor, &args).await?,
        ("group_membership", "accept_invite" | "reject_invite" | "cancel_invite") => {
            crate::chat::invitations::decide(&app.db, actor, &args).await?
        }
        ("collab_query", "invitations") => crate::chat::invitations::list(&app.db, actor, args).await?,
        ("collab_query", _) => crate::directory::query(app, actor, args).await?,
        ("self_profile", _) => profile::update(&app.db, actor, &args).await?,
        _ => {
            return Err(Failure::new(
                Code::ToolNotAuthorized,
                "Unknown collaboration operation.",
            ));
        }
    };
    if !matches!(tool, "message_send" | "message_read") {
        body["ok"] = true.into();
    }
    Ok(body)
}
