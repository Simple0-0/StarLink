//! Read-only collaboration audit. The controller never borrows a member's
//! credentials and may not advance a member's read or delivery position.
use crate::{
    App,
    auth::Actor,
    chat::text,
    directory::{escaped, limit, people, project_scope},
    error::{Failure, Result},
    messages::{self, blobs, read::NEW_FOR_MEMBER, window::Window},
    projects::{self, Item},
    signals::Signal,
    store::records::{Chat, Dispatch, Invitation},
};
use rusqlite::{Connection, OptionalExtension, params, params_from_iter, types::Value as Sql};
use serde_json::{Value, json};
use starlink_domain::{
    diagnostic::sanitize,
    wire::{Kind, SessionId, iso, now},
};
use std::collections::HashMap;

fn observable(db: &Connection, id: i64, direct: bool) -> Result<Chat> {
    Chat::find(db, id)?
        .filter(|c| c.status != "deleted" && (direct || c.chat_kind == "group"))
        .ok_or_else(|| Failure::missing("GroupChat not found."))
}
struct Identity {
    session: Value,
    agent: Value,
    mode: Value,
}
fn identities(db: &Connection, ids: &[i64]) -> Result<HashMap<i64, Identity>> {
    let sql = "SELECT s.session_id,s.name,a.agent_id,a.name,a.wakeup_mode
        FROM agent_session s JOIN registered_agent a USING(agent_id)
        WHERE s.session_id IN(SELECT value FROM json_each(?))";
    Ok(db
        .prepare_cached(sql)?
        .query_map([json!(ids)], |r| {
            let sid = r.get::<_, i64>(0)?;
            Ok((
                sid,
                Identity {
                    session: Kind::Session.reference(sid, &r.get::<_, String>(1)?),
                    agent: Kind::Agent.reference(r.get(2)?, &r.get::<_, String>(3)?),
                    mode: if r.get::<_, String>(4)? == "pull_only" {
                        "active_fetch"
                    } else {
                        "auto_receive"
                    }
                    .into(),
                },
            ))
        })?
        .collect::<rusqlite::Result<_>>()?)
}

fn list(db: &Connection, direct: bool, v: &Value) -> Result<Value> {
    let n = limit(v)?;
    let mut query = "WITH page AS(SELECT * FROM chat c WHERE c.status IN ('active','closed')".to_owned();
    let mut args: Vec<Sql> = vec![];
    project_scope(db, v, Item::Chat, true, &mut query, &mut args)?;
    if let Some(before) = v["before_id"].as_str() {
        query.push_str(" AND c.chat_id<?");
        args.push(projects::canonical_id(Kind::Chat, before)?.into());
    }
    if let Some(status) = v["status"].as_str() {
        if !matches!(status, "closed" | "active") {
            return Err(Failure::invalid("Chat status must be active or closed."));
        }
        query.push_str(" AND c.status=?");
        args.push(status.to_owned().into());
    }
    if !direct {
        query.push_str(" AND c.chat_kind='group'");
    }
    if let Some(kind) = v["chat_kind"].as_str().filter(|&k| k != "all") {
        query.push_str(" AND c.chat_kind=?");
        args.push(kind.to_owned().into());
    }
    if let Some(key) = v["keyword"].as_str().map(str::trim).filter(|k| !k.is_empty()) {
        let like = Sql::Text(escaped(key));
        query.push_str(" AND (c.title LIKE ? ESCAPE '!' OR c.description LIKE ? ESCAPE '!' OR 'cht_'||c.chat_id=? OR EXISTS(
            SELECT 1 FROM chat_member m JOIN agent_session s USING(session_id) WHERE m.chat_id=c.chat_id AND (c.chat_kind='direct' OR m.status='active') AND s.name LIKE ? ESCAPE '!'))");
        args.extend([like.clone(), like.clone(), key.to_string().into(), like]);
    }
    query.push_str(" ORDER BY c.chat_id DESC LIMIT ?) SELECT p.*,w.cooldown_until_ms,
       (SELECT count(*) FROM chat_message WHERE chat_id=p.chat_id) AS messages,
       (SELECT count(*) FROM (SELECT 1 FROM chat_invitation WHERE chat_id=p.chat_id AND status='pending' LIMIT 200)) AS pending,
       m.sent_at_ms AS latest_ms, substr(m.content_text,1,120) AS preview
       FROM page p LEFT JOIN chat_wakeup_state w ON w.chat_id=p.chat_id
       LEFT JOIN chat_message m ON m.message_id=(SELECT message_id FROM chat_message WHERE chat_id=p.chat_id ORDER BY event_sequence DESC LIMIT 1)
       ORDER BY p.chat_id DESC");
    args.push((n as i64 + 1).into());
    let mut rows = db
        .prepare_cached(&query)?
        .query_map(params_from_iter(args), |r| {
            let chat = Chat::row(r)?;
            Ok((
                chat,
                json!({
                    "in_wakeup_cooldown": r.get::<_,
                    Option<i64>>("cooldown_until_ms")?.is_some_and(|v|v>now()),
                    "last_message_at_ms": r.get::<_,
                    Option<i64>>("latest_ms")?,
                    "last_message_preview": r.get::<_,
                    Option<String>>("preview")?,
                    "message_count": r.get::<_,
                    i64>("messages")?,
                    "pending_invitation_count": r.get::<_,
                    i64>("pending")?
                }),
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let more = rows.len() > n;
    rows.truncate(n);
    let next = rows.last().filter(|_| more).map(|p| Kind::Chat.id(p.0.chat_id));
    let mut members = people(db, &rows.iter().map(|p| p.0.chat_id).collect::<Vec<_>>(), false)?;
    let identities = identities(
        db,
        &members
            .values()
            .flatten()
            .map(|m| m.member.session_id)
            .collect::<Vec<_>>(),
    )?;
    let mut groups = vec![];
    for (c, mut info) in rows {
        let mut entries = vec![];
        let mut count = 0;
        let mut names = vec![];
        let mut owner = None;
        for p in members.remove(&c.chat_id).unwrap_or_default() {
            let m = &p.member;
            if m.status != "active" && c.chat_kind != "direct" {
                continue;
            }
            if m.status == "active" {
                count += 1;
                if let Some(n) = &p.name {
                    names.push(n.clone());
                }
                if m.role == "owner" {
                    owner = Some(p.member_ref());
                }
            }
            let s = identities.get(&m.session_id);
            entries.push(json!({
                "agent": s.map(|s|&s.agent),
                "session": s.map(|s|&s.session),
                "session_deleted": s.is_none(),
                "principal": SessionId(m.session_id).principal(),
                "principal_kind": "agent_session",
                "member": p.member_ref(),
                "role": m.role,
                "status": m.status
            }));
        }
        let item = json!({
            "chat": c.reference(db)?,
            "chat_kind": c.chat_kind,
            "projects": projects::affiliations(db,Item::Chat,c.chat_id)?,
            "created_at_ms": c.created_at_ms,
            "updated_at_ms": c.updated_at_ms,
            "status": c.status,
            "description": c.description,
            "member_count": count,
            "member_names": names,
            "owner": owner,
            "participants": entries
        });
        info.as_object_mut()
            .unwrap()
            .extend(item.as_object().unwrap().clone());
        groups.push(info);
    }
    Ok(json!({ "groups": groups, "next_before_id": next }))
}
fn detail(db: &Connection, c: Chat) -> Result<Value> {
    let cid = c.chat_id;
    let sql = format!(
        "SELECT m.*,d.notification_mode,d.delivered_through_sequence, (SELECT count(*)
        FROM chat_message x WHERE {NEW_FOR_MEMBER}) AS unread, (SELECT max(t.frozen_end_sequence)
        FROM delivery_task t WHERE t.chat_id=m.chat_id
        AND t.target_member_id=m.member_id AND t.joined_after_sequence=m.joined_after_sequence
        AND t.status='delivered' AND t.delivery_kind='chat_messages') AS confirmed
        FROM chat_member m LEFT JOIN member_delivery_state d
        USING(member_id,joined_after_sequence) WHERE m.chat_id=?
        AND (m.status='active' OR ?) ORDER BY m.member_id"
    );
    let records = db
        .prepare_cached(&sql)?
        .query_map(params![cid, c.chat_kind == "direct"], |r| {
            let sid = r.get::<_, i64>("session_id")?;
            Ok((
                sid,
                json!({
                    "member": {"id":Kind::Member.id(r.get("member_id")?)},
                    "can_speak": r.get::<_,
                    bool>("can_speak")?,
                    "role": r.get::<_,
                    String>("role")?,
                    "status": r.get::<_,
                    String>("status")?,
                    "principal": SessionId(sid).principal(),
                    "principal_kind": "agent_session",
                    "joined_after_sequence": r.get::<_,
                    i64>("joined_after_sequence")?,
                    "read_through_sequence": r.get::<_,
                    i64>("read_through_sequence")?,
                    "notification_mode": r.get::<_,
                    Option<String>>("notification_mode")?,
                    "unread_count": r.get::<_,
                    i64>("unread")?,
                    "latest_delivered_sequence": r.get::<_,
                    Option<i64>>("confirmed")?,
                    "delivered_through_sequence": r.get::<_,
                    Option<i64>>("delivered_through_sequence")?.unwrap_or(0)
                }),
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let invites = db
        .prepare_cached(
            "SELECT * FROM chat_invitation WHERE chat_id=?
            ORDER BY invitation_id LIMIT 200",
        )?
        .query_map([cid], Invitation::row)?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let ids = records
        .iter()
        .map(|m| m.0)
        .chain(invites.iter().map(|i| i.target_session_id))
        .collect::<Vec<_>>();
    let identities = identities(db, &ids)?;
    let mut members = vec![];
    for (sid, mut record) in records {
        let identity = identities.get(&sid);
        record["session"] = json!(identity.map(|i| &i.session));
        record["member"]["name"] = record["session"]["name"].clone();
        record["agent"] = json!(identity.map(|i| &i.agent));
        record["delivery_mode"] = json!(identity.map(|i| &i.mode));
        record["session_deleted"] = identity.is_none().into();
        members.push(record);
    }
    let mut invitations = vec![];
    for i in invites {
        let target = identities.get(&i.target_session_id);
        invitations.push(json!({
            "invitation_id": Kind::Invitation.id(i.invitation_id),
            "created_at_ms": i.created_at_ms,
            "decision_reason": i.decision_reason,
            "invite_message": i.invite_message,
            "inviter_name": i.inviter_name,
            "status": i.status,
            "suggested_notification_mode": i.suggested_notification_mode,
            "target_agent": target.map(|s|&s.agent),
            "target_principal": SessionId(i.target_session_id).principal(),
            "target_session": target.map(|s|&s.session),
            "target_session_deleted": target.is_none(),
            "updated_at_ms": i.updated_at_ms
        }));
    }
    let wake = db
        .query_row(
            "SELECT window_started_at_ms,window_agent_messages,cooldown_until_ms,updated_at_ms
            FROM chat_wakeup_state WHERE chat_id=?",
            [cid],
            |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, i64>(1)?,
                    r.get::<_, Option<i64>>(2)?,
                    Some(r.get::<_, i64>(3)?),
                ))
            },
        )
        .optional()?
        .unwrap_or_default();
    let cool = wake.2.is_some_and(|t| t > now());
    let title = c.title(db)?;
    Ok(json!({
        "chat": Kind::Chat.reference(cid,&title),
        "chat_kind": c.chat_kind,
        "projects": projects::affiliations(db,Item::Chat,cid)?,
        "event_sequence": c.event_sequence,
        "invitations": invitations,
        "members": members,
        "profile": {"title":title,"description":c.description},
        "settings": {"history_visibility":c.history_visibility,"allow_member_invites":c.allow_member_invites,"allow_member_mention_all":c.allow_member_mention_all},
        "status": c.status,
        "wakeup_state": {"circuit_breaker_tripped":cool,"cooldown_until_ms":wake.2,"in_cooldown":cool,"updated_at_ms":wake.3,
    "window_agent_messages":wake.1,"window_started_at_ms":wake.0}
    }))
}

fn message_page(db: &Connection, c: Chat, v: &Value) -> Result<Value> {
    let n = limit(v)?;
    let lookup = |key: &str| -> Result<Option<i64>> {
        if let Some(id) = v[key].as_str() {
            return db
                .query_row(
                    "SELECT event_sequence FROM chat_message WHERE chat_id=?
                    AND message_id=?",
                    params![c.chat_id, Kind::Message.parse(id)?],
                    |r| r.get(0),
                )
                .optional()?
                .map(Some)
                .ok_or_else(|| Failure::missing("Anchor message not found."));
        }
        Ok(None)
    };
    if v["before_message_id"].is_string() && v["after_message_id"].is_string() {
        return Err(Failure::invalid("Specify at most one message cursor."));
    }
    let (before, after) = (lookup("before_message_id")?, lookup("after_message_id")?);
    let mut window = Window::new(c.chat_id, 1);
    window.filter(v)?;
    let (messages, more) = window.page(db, before, after, n)?;
    let (older, newer) = match (messages.first(), messages.last()) {
        (Some(first), Some(_)) if after.is_some() => {
            (window.exists(db, Some(first.event_sequence), None)?, more)
        }
        (Some(_), Some(last)) => (more, window.exists(db, None, Some(last.event_sequence))?),
        _ => (false, false),
    };
    let mut output = messages::views(db, &messages, 1, true)?;
    let names = identities(
        db,
        &messages
            .iter()
            .filter_map(|m| m.sender_session_id)
            .collect::<Vec<_>>(),
    )?;
    for (m, view) in messages.into_iter().zip(&mut output) {
        let current = m.sender_session_id.and_then(|sid| names.get(&sid));
        view["sender_principal"] = json!(m.sender_session_id.map(|sid| SessionId(sid).principal()));
        view["sender_session"] = json!(current.map(|s| &s.session));
        view["sender_session_deleted"] = current.is_none().into();
        view["sender_agent"] = json!(current.map(|s| &s.agent));
    }
    Ok(json!({
        "chat": c.reference(db)?,
        "messages": output,
        "has_more_after": newer,
        "has_more_before": older,
        "read_only": true,
        "total_count": window.count(db,None)?
    }))
}

fn tasks(app: &App, db: &Connection, v: &Value, direct: bool) -> Result<Value> {
    let chat = v["chat_id"].as_str().map(|id| Kind::Chat.parse(id)).transpose()?;
    if let Some(id) = chat
        && Chat::find(db, id)?.is_none_or(|c| !direct && c.chat_kind == "direct")
    {
        return Err(Failure::missing("Chat not found."));
    }
    let filter = v["status"].as_str();
    if filter.is_some_and(|s| {
        !matches!(
            s,
            "pending" | "claimed" | "retry_wait" | "delivered" | "cancelled" | "dead_letter"
        )
    }) {
        return Err(Failure::invalid("Unknown delivery status."));
    }
    let mut st = db.prepare(
        "SELECT d.* FROM delivery_task d LEFT JOIN chat c
        ON d.chat_id=c.chat_id WHERE (?1 OR d.delivery_kind='approval_result' OR
        c.chat_kind='group') AND (?2 IS NULL OR d.chat_id=?2)
        AND (?3 IS NULL OR d.status=?3) ORDER BY d.created_at_ms DESC
        LIMIT ?4",
    )?;
    let mut items = vec![];
    for row in st.query_map(
        params![direct, chat, filter, v["limit"].as_i64().unwrap_or(100)],
        Dispatch::row,
    )? {
        let d = row?;
        let outcome = if d.status != "dead_letter" {
            None
        } else {
            Some(match d.dispatch_history.as_str() {
                "none" => "not_delivered",
                "intent_recorded" => "outcome_unknown",
                _ => "evidence_insufficient",
            })
        };
        let diagnostic = d.last_error.as_deref().filter(|s| !s.is_empty()).map(|raw| {
            if let Ok(mut v) = serde_json::from_str::<Value>(raw)
                && v["summary"].is_string()
                && v.get("code").is_some()
            {
                v["summary"] =
                    sanitize(v["summary"].as_str().unwrap_or_default(), &app.settings.secrets).into();
                v
            } else {
                json!({
                    "stage": "delivery",
                    "diagnostic_id": null,
                    "code": "delivery_error",
                    "retryable": false,
                    "summary": sanitize(raw,&app.settings.secrets)
                })
            }
        });
        items.push(json!({
            "delivery_id": d.delivery_id,
            "delivery_kind": d.delivery_kind,
            "delivery_timing": d.delivery_timing,
            "approval_request_id": d.approval_request_id,
            "chat_id": d.chat_id.map(|i|Kind::Chat.id(i)),
            "target_session_id": Kind::Session.id(d.target_session_id),
            "target_member_id": d.target_member_id.map(|i|Kind::Member.id(i)),
            "status": d.status,
            "attempts": d.attempts,
            "max_attempts": d.max_attempts,
            "created_at_ms": d.created_at_ms,
            "updated_at_ms": d.updated_at_ms,
            "claimed_by_runtime_id": d.claimed_by_runtime_id,
            "input_uuid": d.input_uuid,
            "available_at_ms": d.available_at_ms,
            "delivery_guarantee": d.delivery_guarantee,
            "ack_payload": d.public_ack(),
            "dispatch_phase": d.dispatch_phase,
            "dispatch_history": d.dispatch_history,
            "dispatch_started_at_ms": d.dispatch_started_at_ms,
            "diagnostic": diagnostic,
            "failure_outcome": outcome,
            "joined_after_sequence": d.joined_after_sequence,
            "from_sequence": d.from_sequence,
            "through_sequence": d.through_sequence,
            "frozen_end_sequence": d.frozen_end_sequence,
            "frozen_has_more_pages": d.frozen_has_more_pages
        }));
    }
    Ok(json!({ "tasks": items }))
}

pub async fn inspect(app: &App, actor: &Actor, route: &str, path: Value, v: Value) -> Result<Value> {
    actor.control()?;
    let caller = actor.clone();
    let direct = !app.settings.options.hide_direct_chats_in_control_plane;
    if route == "delivery/tasks" {
        let service = app.clone();
        return app
            .db
            .read(move |db| {
                caller.recheck(db, now())?;
                tasks(&service, db, &v, direct)
            })
            .await;
    }
    if route == "control/groups" {
        return app
            .db
            .read(move |db| {
                caller.recheck(db, now())?;
                list(db, direct, &v)
            })
            .await;
    }
    let chat = Kind::Chat.parse(text(&path, "chat_id")?)?;
    if route.ends_with("wakeup-guard/reset") {
        return app
            .db
            .write(move |w| {
                caller.recheck(w, w.at)?;
                observable(w, chat, direct)?;
                w.execute("INSERT INTO
                    chat_wakeup_state(chat_id,window_started_at_ms,window_agent_messages,cooldown_until_ms,circuit_breaker_tripped,updated_at_ms)
                    VALUES (?1,?2,0,NULL,0,?2) ON CONFLICT(chat_id) DO UPDATE
                    SET
                    window_started_at_ms=?2,window_agent_messages=0,cooldown_until_ms=NULL,circuit_breaker_tripped=0,updated_at_ms=?2", params![chat, w.at])?;
                let released = w.execute("UPDATE delivery_task SET available_at_ms=NULL,version=version+1,updated_at_ms=?
                    WHERE chat_id=? AND status='pending' AND available_at_ms IS NOT NULL", params![w.at, chat])?;
                w.notify(Signal::Delivery(Some(chat)));
                w.notify(Signal::Observe(chat));
                Ok(json!({
                    "chat_id": Kind::Chat.id(chat),
                    "circuit_breaker_tripped": false,
                    "cooldown_until_ms": null,
                    "released_deferred_tasks": released
                }))
            })
            .await;
    }
    if route.ends_with("{attachment_id}") {
        let id = Kind::Attachment.parse(text(&path, "attachment_id")?)?;
        let msg = Kind::Message.parse(text(&path, "message_id")?)?;
        let (row, chat) = app
            .db
            .read(move |db| {
                caller.recheck(db, now())?;
                let c = observable(db, chat, direct)?;
                Ok((blobs::attachment(db, chat, msg, id)?, c.reference(db)?))
            })
            .await?;
        let mut meta = row.summary();
        meta["sha256"] = row.hash.clone().into();
        meta["uploaded_at"] = iso(row.created_at_ms).into();
        let mode = v["mode"].as_str().unwrap_or("metadata");
        let out = json!({ "chat": chat, "attachment": meta, "mode": mode });
        if mode == "metadata" {
            return Ok(out);
        }
        if row.byte_size > 1_048_576 {
            return Err(Failure::invalid("Attachment exceeds max_bytes (1048576)."));
        }
        let mut view = blobs::content(
            &app.settings.blobs,
            &row,
            if mode == "text" { "audit_text" } else { "base64" },
            out,
        )
        .await?;
        view.as_object_mut().unwrap().remove("encoding");
        return Ok(view);
    }
    let messages = route.ends_with("/messages");
    app.db
        .read(move |db| {
            caller.recheck(db, now())?;
            let c = observable(db, chat, direct)?;
            if messages {
                message_page(db, c, &v)
            } else {
                detail(db, c)
            }
        })
        .await
}
