use crate::{
    auth::Actor,
    chat::{operation, text},
    command::Command,
    error::{Failure, Result},
    signals::Signal,
    store::{
        Db, Write,
        records::{Chat, Environment, Session},
    },
};
use rusqlite::params;
use serde_json::{Value, json};
use starlink_domain::{Code, wire::Kind};
use std::collections::BTreeSet;

fn detachable(w: &Write<'_>, s: &Session) -> Result<()> {
    let n: i64 = w.query_row(
        "SELECT count(*) FROM chat_member m JOIN chat c USING(chat_id)
        WHERE m.session_id=? AND m.status='active'
        AND c.status='active'",
        [s.session_id],
        |r| r.get(0),
    )?;
    if n != 0 {
        return Err(Failure::conflict(format!(
            "无法删除会话「{}」：它仍在 {n} 个活跃聊天中。请先将其移出活跃聊天或关闭/删除对应聊天后再删除。",
            s.name
        )));
    }
    if w.query_row(
        "SELECT EXISTS(SELECT 1 FROM session_runtime_lease
        WHERE session_id=? AND lease_expires_at_ms>?)",
        params![s.session_id, w.at],
        |r| r.get::<_, bool>(0),
    )? {
        return Err(Failure::conflict(
            "Close the active runtime before removing its conversation binding.",
        ));
    }
    Ok(())
}

fn detach(
    w: &mut Write<'_>,
    s: &Session,
    actor: &str,
    reason: &str,
    affected: &mut BTreeSet<i64>,
) -> Result<Vec<String>> {
    let pending = w
        .prepare_cached(
            "SELECT invitation_id,chat_id FROM chat_invitation
            WHERE target_session_id=? AND status='pending'
            ORDER BY invitation_id",
        )?
        .query_map([s.session_id], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for (id, cid) in pending {
        let mut c = Chat::get(w, cid)?;
        let seq = c.event(
            w,
            "invitation_cancelled",
            actor,
            None,
            json!({
                "invitation_id": Kind::Invitation.id(id),
                "reason": reason,
                "target_principal": s.id().principal()
            }),
        )?;
        w.execute("UPDATE chat_invitation SET
            status='cancelled',pending_target_key=NULL,decision_reason=?,settled_event_sequence=?,version=version+1,updated_at_ms=?
            WHERE invitation_id=?", params![reason, seq, w.at, id])?;
        affected.insert(cid);
        w.notify(Signal::Invitation(cid, s.session_id));
        w.notify(Signal::Chat(cid));
    }
    w.execute(
        "UPDATE member_delivery_state SET
        session_id=NULL,binding_status='released',released_at_ms=coalesce(released_at_ms,?1),
        updated_at_ms=?1,version=version+1 WHERE session_id=?2",
        params![w.at, s.session_id],
    )?;
    w.execute(
        "DELETE FROM delivery_task WHERE target_session_id=?",
        [s.session_id],
    )?;
    let removed = w
        .prepare(
            "DELETE FROM access_ticket WHERE session_id=?
            RETURNING ticket_id",
        )?
        .query_map([s.session_id], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    w.execute("DELETE FROM agent_session WHERE session_id=?", [s.session_id])?;
    if let Some(id) = &s.active_lease_id {
        w.notify(Signal::Evict(id.clone(), "session_deleted"));
        w.notify(Signal::Lease);
    }
    Ok(removed)
}

pub async fn delete(db: &Db, actor: &Actor, entity: Kind, id: &str, v: &Value) -> Result<Value> {
    actor.control()?;
    let reference = json!({ "name": text(v,"name")?, "id": id });
    let target = entity.parse(id)?;
    let (cmd, fp) = match entity {
        Kind::Session => ("session_delete", json!({ "session": reference })),
        Kind::Agent => ("agent_delete", json!({ "agent": reference })),
        _ => return Err(Failure::invalid("Invalid registry subject.")),
    };
    let key = actor.key();
    Command::new(actor, cmd, operation(v)?, &fp)?
        .run(db, move |w| {
            let mut chats = BTreeSet::new();
            let mut out = if entity == Kind::Session {
                let s = Session::get(w, target)?;
                if text(&reference, "name")?.trim() != s.name {
                    return Err(Failure::new(Code::NameIdMismatch, "Session name mismatch."));
                }
                detachable(w, &s)?;
                let tickets = detach(w, &s, &key, "target_session_deleted", &mut chats)?;
                json!({
                    "deleted_session": Kind::Session.reference(target,&s.name),
                    "deleted_ticket_ids": tickets
                })
            } else {
                let e = Environment::qualify(w, &reference, Kind::Agent, false)?;
                let sessions = w
                    .prepare(
                        "SELECT * FROM agent_session WHERE agent_id=?
                    ORDER BY session_id",
                    )?
                    .query_map([target], Session::row)?
                    .collect::<rusqlite::Result<Vec<_>>>()?;
                for s in &sessions {
                    detachable(w, s)?;
                }
                let rejected = crate::approval::reject_environment(w, target, &key)?;
                let mut tickets = vec![];
                for s in &sessions {
                    tickets.extend(detach(w, s, &key, "parent_agent_deleted", &mut chats)?);
                }
                let credentials = w
                    .prepare(
                        "SELECT enrollment_id FROM agent_enrollment_token
                    WHERE agent_id=?",
                    )?
                    .query_map([target], |r| r.get::<_, String>(0))?
                    .collect::<rusqlite::Result<Vec<_>>>()?;
                for id in &credentials {
                    super::credentials::evict(w, id, "enrollment_token_deleted")?;
                }
                w.execute("DELETE FROM agent_enrollment_token WHERE agent_id=?", [target])?;
                w.execute("DELETE FROM registered_agent WHERE agent_id=?", [target])?;
                json!({
                    "deleted_agent": Kind::Agent.reference(target,&e.name),
                    "deleted_ticket_ids": tickets,
                    "deleted_session_count": sessions.len(),
                    "deleted_enrollment_ids": credentials,
                    "rejected_approval_request_ids": rejected
                })
            };
            out["cancelled_invitation_chat_ids"] =
                json!(chats.into_iter().map(|x| Kind::Chat.id(x)).collect::<Vec<_>>());
            w.notify(Signal::Invalidate);
            w.notify(Signal::Directory);
            Ok(out)
        })
        .await
}
