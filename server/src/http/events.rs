use crate::{App, auth::Actor, error::Result, signals::Signal};
use axum::{
    body::Body,
    http::header,
    response::{IntoResponse, Response},
};
use serde_json::{Value, json};
use starlink_domain::wire::{canonical, now};
use std::{convert::Infallible, time::Duration};
use tokio::sync::broadcast;

async fn authorized(app: &App, actor: Actor, event: Option<Signal>) -> Result<Option<Value>> {
    let interactions = app.interactions.allowed(&actor);
    let hide = app.settings.options.hide_direct_chats_in_control_plane;
    app.db
        .read(move |db| {
            actor.recheck(db, now())?;
            let Some(event) = event else {
                return Ok(None);
            };
            let chat = event.chat();
            if actor.ticket().is_none() {
                if let Some(id) = chat
                    && hide
                    && !db.query_row(
                        "SELECT EXISTS(SELECT 1 FROM chat WHERE chat_id=?
                        AND chat_kind='group')",
                        [id],
                        |r| r.get::<_, bool>(0),
                    )?
                {
                    return Ok(None);
                }
                return match event {
                    Signal::Chat(id) | Signal::Read(id, _) | Signal::Posted { chat: id, .. } => {
                        Ok(Some(json!({
                            "ts_ms": now(),
                            "type": "workspace_group_updated",
                            "chat_id": starlink_domain::wire::Kind::Chat.id(id)
                        })))
                    }
                    Signal::Interaction if !interactions => Ok(None),
                    Signal::Invitation(..) => Ok(None),
                    _ => Ok(event.wire()),
                };
            }
            let sid = actor.session()?;
            let visible = match event {
                Signal::Directory => true,
                Signal::Invitation(_, target) if target == sid.0 => true,
                Signal::Chat(c)
                | Signal::ChatDirectory(c)
                | Signal::Invitation(c, _)
                | Signal::Posted { chat: c, .. } => db.query_row(
                    "SELECT EXISTS(SELECT 1 FROM chat_member WHERE chat_id=?
                    AND session_id=? AND status='active')",
                    [c, sid.0],
                    |r| r.get::<_, bool>(0),
                )?,
                _ => false,
            };
            Ok(if visible { event.wire() } else { None })
        })
        .await
}

pub fn stream(app: &App, actor: Actor) -> Response {
    let app = app.clone();
    let mut events = app.db.subscribe();
    let body = async_stream::stream! {
        let connected = if actor.ticket().is_some() {
            r#"{"ok": true}"#
        } else {
            r#"{"ok": true, "channel": "control"}"#
        };
        yield Ok::<_, Infallible>(format!("event: connected\ndata: {connected}\n\n"));
        let interval = Duration::from_secs(10);
        let mut keepalive = tokio::time::interval_at(tokio::time::Instant::now() + interval, interval);
        keepalive.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        loop {
            let event = tokio::select! {
                _ = app.stop.cancelled() => break,
                _ = keepalive.tick() => None,
                signal = events.recv() => match signal {
                    Ok(Signal::Lease | Signal::Evict(..) | Signal::RefreshModels(_)) => continue,
                    Ok(Signal::TicketsRevoked(ids)) if !actor.ticket().is_some_and(|id| ids.iter().any(|k| k == id)) => continue,
                    Ok(Signal::OperatorRevoked(id)) if actor.operator() != Some(&id) => continue,
                    Ok(change) => Some(change),
                    Err(broadcast::error::RecvError::Lagged(_)) => continue,
                    Err(broadcast::error::RecvError::Closed) => break,
                }
            };
            let tick = event.is_none();
            match authorized(&app, actor.clone(), event).await {
                Ok(Some(payload)) => {
                    let name = payload["type"].as_str().unwrap_or_default();
                    yield Ok(format!("event: {name}\ndata: {}\n\n", canonical(&payload)));
                }
                Ok(None) if tick => yield Ok(String::from(": keepalive\n\n")),
                Ok(None) => {}
                Err(e) if e.code == starlink_domain::Code::RuntimeBusy => break,
                Err(_) => {
                    yield Ok(String::from("event: session_invalidated\ndata: {\"type\":\"session_invalidated\"}\n\n"));
                    break;
                }
            }
        }
    };
    (
        [
            (header::CONTENT_TYPE, "text/event-stream; charset=utf-8"),
            (header::CACHE_CONTROL, "no-cache"),
            (header::HeaderName::from_static("x-accel-buffering"), "no"),
        ],
        Body::from_stream(body),
    )
        .into_response()
}
