use super::{collaborator, operation, qualify, session_ref, text};
use crate::{
    auth::Actor,
    command::Command,
    error::{Failure, Result},
    profile,
    signals::Signal,
    store::{
        Db, Write,
        records::{Chat, Environment, Invitation, Member, Session},
    },
};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    wire::{Kind, SessionId, now, prompt, random_id},
};

impl Invitation {
    pub fn public(&self, db: &Connection, title: &str) -> Result<Value> {
        let mut item = json!({
            "chat": Kind::Chat.reference(self.chat_id,title),
            "invitation_id": Kind::Invitation.id(self.invitation_id),
            "inviter": Kind::Member.reference(self.inviter_member_id,&self.inviter_name),
            "status": self.status,
            "suggested_notification_mode": self.suggested_notification_mode
        });
        if !self.invite_message.is_empty() {
            item["invite_message"] = json!(self.invite_message);
        }
        if self.status == "pending" && !self.member_prompt.is_empty() {
            item["member_prompt"] = json!(self.member_prompt);
        }
        if self.decision_reason.is_some() {
            item["decision_reason"] = json!(self.decision_reason);
        }
        if let Some(id) = self.result_member_id {
            item["result_member_id"] = Kind::Member.id(id).into();
        }
        if let Some(s) = Session::find(db, self.target_session_id)? {
            item["target_agent"] = Kind::Agent.reference(s.session_id, &s.name);
        }
        Ok(item)
    }
}

pub(super) fn invite(w: &mut Write<'_>, c: &mut Chat, creator: &Member, input: &Value) -> Result<Value> {
    c.group()?;
    if creator.role != "owner" && !c.allow_member_invites {
        return Err(Failure::denied("Only the group owner may invite new members."));
    }
    let (s, env) = collaborator(w, &input["session"], SessionId(creator.session_id))?;
    if Member::for_session(w, c.chat_id, s.id())?.is_some_and(|m| m.status == "active") {
        return Err(Failure::conflict(
            "Target participant is already an active member of this chat.",
        ));
    }
    let key = format!("{}:{}", c.chat_id, s.id().principal());
    if w.query_row(
        "SELECT EXISTS(SELECT 1 FROM chat_invitation
        WHERE pending_target_key=?)",
        [&key],
        |r| r.get::<_, bool>(0),
    )? {
        return Err(Failure::new(
            Code::InvitationAlreadyPending,
            "A pending invitation already exists for this target.",
        ));
    }
    let id = w.allocate()?;
    let who = creator.display(w)?;
    let seq = c.event(
        w,
        "invitation_created",
        &SessionId(creator.session_id).principal(),
        Some(creator.member_id),
        json!({ "invitation_id": Kind::Invitation.id(id), "target_principal": s.id().principal() }),
    )?;
    let mode = input["notification_mode"].as_str().unwrap_or("mentions_only");
    let member = prompt(input["member_prompt"].as_str().unwrap_or_default())?;
    let note = prompt(input["invite_message"].as_str().unwrap_or_default())?;
    let inv = w.query_row(
        "INSERT INTO
            chat_invitation(invitation_id,chat_id,inviter_member_id,inviter_name,target_session_id,suggested_notification_mode,
            member_prompt,invite_message,status,pending_target_key,created_event_sequence,created_at_ms,updated_at_ms)
            VALUES (?,?,?,?,?,?,?,?,'pending',?,?,?,?)
            RETURNING *",
        params![
            id,
            c.chat_id,
            creator.member_id,
            who,
            s.session_id,
            mode,
            member,
            note,
            key,
            seq,
            w.at,
            w.at
        ],
        Invitation::row,
    )?;
    if env.wakeup_mode != "pull_only" {
        w.execute(
            "INSERT INTO
                delivery_task(delivery_id,delivery_kind,delivery_timing,chat_id,target_session_id,target_invitation_id,from_sequence,through_sequence,status,dispatch_history,created_at_ms,updated_at_ms)
                VALUES (?1,'group_invitation','later',?2,?3,?4,?5,?5,'pending','none',?6,?6)",
            params![random_id("dlv_", 12)?, c.chat_id, s.session_id, id, seq, w.at],
        )?;
    }
    w.notify(Signal::Delivery(Some(c.chat_id)));
    w.notify(Signal::Invitation(c.chat_id, s.session_id));
    inv.public(w, &c.title(w)?)
}
pub async fn send(db: &Db, actor: &Actor, v: &Value) -> Result<Value> {
    let target = session_ref(&v["target_agent"])?;
    let note = v["reason"].as_str().unwrap_or_default();
    let member = v["member_prompt"].as_str().unwrap_or_default();
    let mode = v["notification_mode"].as_str().unwrap_or("mentions_only");
    let fp = json!({
        "chat": v["chat"],
        "invite_message": note,
        "member_prompt": member,
        "suggested_notification_mode": mode,
        "target_session": target
    });
    let input = json!({
        "invite_message": note,
        "member_prompt": member,
        "notification_mode": mode,
        "session": target
    });
    let cmd = Command::new(actor, "group_membership:invite", operation(v)?, &fp)?;
    let actor = actor.clone();
    cmd.run(db, move |w| {
        let (mut c, creator) = qualify(w, &actor, &fp["chat"], false)?;
        let invitation = invite(w, &mut c, &creator, &input)?;
        w.notify(Signal::Chat(c.chat_id));
        Ok(json!({"invitation":invitation}))
    })
    .await
}

pub async fn decide(db: &Db, actor: &Actor, v: &Value) -> Result<Value> {
    let id = Kind::Invitation.parse(text(v, "invitation_id")?)?;
    let chat_id = Kind::Chat.parse(text(&v["chat"], "id")?)?;
    let (name, decision) = match text(v, "action")? {
        "accept_invite" => ("group_membership:accept_invite", "accept"),
        "reject_invite" => ("group_membership:reject_invite", "reject"),
        "cancel_invite" => ("group_membership:cancel_invite", "cancel"),
        _ => return Err(Failure::invalid("Unknown invitation decision.")),
    };
    let mut fp =
        json!({ "chat": v["chat"], "invitation_id": Kind::Invitation.id(id), "reason": v["reason"] });
    if decision != "cancel" {
        fp["notification_mode"] = v["notification_mode"].clone();
        fp["decision"] = decision.into();
    }
    let cmd = Command::new(actor, name, operation(v)?, &fp)?;
    let sid = actor.session()?;
    cmd.run(db, move |w| {
        let mut c = Chat::get(w, chat_id)?;
        let caller = if decision == "cancel" {
            Some(c.member(w, sid)?)
        } else {
            None
        };
        c.active(false)?;
        c.match_ref(w, &fp["chat"])?;
        let inv = Invitation::find(w, id)?.filter(|i| i.chat_id == c.chat_id).ok_or_else(|| Failure::missing("Invitation not found in this chat."))?;
        if let Some(actor) = &caller {
            if actor.member_id != inv.inviter_member_id && actor.role != "owner" {
                return Err(Failure::denied("Only the inviter or group owner may cancel an invitation."));
            }
        } else if sid.0 != inv.target_session_id {
            return Err(Failure::denied("Only the invited session may respond to this invitation."));
        }
        if inv.status != "pending" {
            return Err(Failure::new(Code::InvalidStateTransition, "Invitation already settled."));
        }
        let mut out = json!({});
        let updated = if decision == "accept" {
            let prev = Member::for_session(w, chat_id, sid)?;
            let (kind, member_id) = match prev {
                Some(m) if m.status == "active" => return Err(Failure::conflict("Caller is already an active member of this chat.")),
                Some(m) => ("member_rejoined", m.member_id),
                None => ("member_joined", w.allocate()?),
            };
            let seq = c.event(w, kind, &sid.principal(), Some(member_id), json!({
                "invitation_id": fp["invitation_id"],
                "member_id": Kind::Member.id(member_id),
                "principal": sid.principal()
            }))?;
            let mode = fp["notification_mode"].as_str().unwrap_or(&inv.suggested_notification_mode);
            let m = Member::join(w, member_id, &c, sid.0, "member", mode)?;
            out["member"] = m.reference(w)?;
            out["notification_mode"] = mode.into();
            w.query_row("UPDATE chat_invitation SET
                status='accepted',pending_target_key=NULL,result_member_id=?1,result_joined_after_sequence=?2,settled_event_sequence=?2,
                updated_at_ms=?3,version=version+1 WHERE invitation_id=?4
                AND status='pending' RETURNING *", params![member_id, seq, w.at, id], Invitation::row)?
        } else {
            let cancel = decision == "cancel";
            let reason = fp["reason"].as_str().map(str::trim).filter(|v| !v.is_empty()).unwrap_or(if cancel {
                "cancelled"
            } else {
                "declined"
            });
            let mut payload = json!({ "invitation_id": fp["invitation_id"], "reason": reason });
            if !cancel {
                payload["target_principal"] = sid.principal().into();
            }
            let seq = c.event(
                w,
                if cancel {
                    "invitation_cancelled"
                } else {
                    "invitation_rejected"
                },
                &sid.principal(),
                caller.map(|m| m.member_id),
                payload,
            )?;
            w.query_row(
                "UPDATE chat_invitation SET
                    status=?,pending_target_key=NULL,decision_reason=?,settled_event_sequence=?,updated_at_ms=?,version=version+1
                    WHERE invitation_id=? AND status='pending'
                    RETURNING *",
                params![
                    if cancel {
                        "cancelled"
                    } else {
                        "rejected"
                    },
                    reason,
                    seq,
                    w.at,
                    id
                ],
                Invitation::row,
            )?
        };
        out["invitation"] = updated.public(w, &c.title(w)?)?;
        w.notify(Signal::Invitation(chat_id, inv.target_session_id));
        if decision == "accept" {
            w.notify(Signal::ChatDirectory(chat_id));
        }
        w.notify(Signal::Chat(chat_id));
        Ok(out)
    })
    .await
}
fn page(db: &Connection, actor: &Actor, v: &Value) -> Result<(Value, Option<(Session, Environment)>)> {
    actor.recheck(db, now())?;
    let sid = actor.session()?;
    let limit = v["limit"].as_i64().unwrap_or(50);
    if !(1..=200).contains(&limit) {
        return Err(Failure::invalid("limit must be between 1 and 200."));
    }
    let after = v["after_id"]
        .as_str()
        .map(|id| Kind::Invitation.parse(id))
        .transpose()?
        .unwrap_or(0);
    let mut who = Some(sid.0);
    let mut chat = None;
    if v["chat"].is_object() {
        let (c, m) = qualify(db, actor, &v["chat"], false)?;
        if m.role == "owner" {
            who = None;
        }
        chat = Some(c.chat_id);
    }
    let mut rows = db
        .prepare_cached(
            "SELECT * FROM chat_invitation WHERE (?1 IS NULL OR chat_id=?1)
            AND (?2 IS NULL OR target_session_id=?2) AND (?3 IS NULL OR status=?3)
            AND invitation_id>?4 ORDER BY invitation_id
            LIMIT ?5",
        )?
        .query_map(
            params![chat, who, v["status"].as_str(), after, limit + 1],
            Invitation::row,
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let more = rows.len() > limit as usize;
    rows.truncate(limit as usize);
    let mut list = vec![];
    for row in &rows {
        let title = Chat::get(db, row.chat_id)?.title(db)?;
        list.push(row.public(db, &title)?);
    }
    let next = rows
        .last()
        .filter(|_| more)
        .map(|r| Kind::Invitation.id(r.invitation_id));
    let mut intro = None;
    if chat.is_none() && rows.iter().any(|r| r.status == "pending") {
        let s = Session::get(db, sid.0)?;
        let e = Environment::get(db, s.agent_id)?;
        if e.wakeup_mode == "pull_only" && profile::pending(&s, &e).is_some() {
            intro = Some((s, e));
        }
    }
    Ok((json!({ "invitations": list, "next_after_id": next }), intro))
}
pub async fn list(db: &Db, actor: &Actor, v: Value) -> Result<Value> {
    let actor = actor.clone();
    let (preview, reader) = (v.clone(), actor.clone());
    let (view, intro) = db.read(move |db| page(db, &reader, &preview)).await?;
    if intro.is_none() {
        return Ok(view);
    }
    db.write(move |w| {
        let (mut out, intro) = page(w, &actor, &v)?;
        if let Some((s, e)) = intro {
            profile::present(w, &s, &e, &mut out)?;
        }
        Ok(out)
    })
    .await
}
