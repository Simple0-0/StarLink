use super::{operation, qualify, text};
use crate::{
    App,
    auth::Actor,
    command::{Command, Receipt},
    error::{Failure, Result},
    messages::blobs,
    signals::Signal,
    store::{
        Db, Write,
        records::{Chat, Member},
    },
};
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    wire::{Kind, name},
};

pub fn retire(w: &Write<'_>, chat: i64, target: Option<&Member>, reason: &str) -> Result<()> {
    let epoch = target.map(|m| m.joined_after_sequence);
    let id = target.map(|m| m.member_id);
    w.execute(
        "UPDATE member_delivery_state SET
        binding_status='released',version=version+1,updated_at_ms=?1,released_at_ms=?1
        WHERE chat_id=?2 AND binding_status='active'
        AND (?3 IS NULL OR (member_id=?3 AND joined_after_sequence=?4))",
        params![w.at, chat, id, epoch],
    )?;
    w.execute(
        "UPDATE delivery_task SET
        status='cancelled',claimed_by_worker_id=NULL,lease_expires_at_ms=NULL,available_at_ms=NULL,
        last_error=?1,version=version+1,updated_at_ms=?2
        WHERE chat_id=?3 AND status IN ('pending','retry_wait')
        AND (?4 IS NULL OR (target_member_id=?4 AND joined_after_sequence=?5))",
        params![reason, w.at, chat, id, epoch],
    )?;
    Ok(())
}

fn leave(w: &mut Write<'_>, mut c: Chat, m: Member, key: &str, removed: bool) -> Result<Value> {
    if m.role == "owner" {
        let others = w.query_row(
            "SELECT EXISTS(SELECT 1 FROM chat_member WHERE chat_id=?
            AND status='active' AND member_id<>?)",
            params![c.chat_id, m.member_id],
            |r| r.get::<_, bool>(0),
        )?;
        return Err(Failure::conflict(if others {
            "Group owner must transfer ownership before leaving while other active members remain."
        } else {
            "Sole group owner cannot leave; use chat_manage(action='delete') to dissolve the group."
        }));
    }
    let status = if removed { "removed" } else { "left" };
    w.execute(
        "UPDATE chat_member SET status=?,left_at_ms=?,version=version+1
            WHERE member_id=? AND status='active' AND joined_after_sequence=?",
        params![status, w.at, m.member_id, m.joined_after_sequence],
    )?;
    let actor_id = if removed {
        w.query_row(
            "SELECT member_id FROM chat_member WHERE chat_id=?
            AND role='owner' AND status='active'",
            [c.chat_id],
            |r| r.get(0),
        )?
    } else {
        m.member_id
    };
    let direct = c.chat_kind == "direct";
    let reason = if direct {
        "direct_chat_closed"
    } else if removed {
        "member_removed"
    } else {
        "member_left"
    };
    let mut payload = json!({});
    payload[if direct { "left_member_id" } else { "member_id" }] = Kind::Member.id(m.member_id).into();
    if direct {
        w.execute(
            "UPDATE chat SET status='closed',active_direct_pair_key=NULL
            WHERE chat_id=?",
            [c.chat_id],
        )?;
        c.status = "closed".into();
    }
    c.event(w, reason, key, Some(actor_id), payload)?;
    retire(w, c.chat_id, if direct { None } else { Some(&m) }, reason)?;
    w.notify(Signal::Chat(c.chat_id));
    if !direct {
        w.notify(Signal::ChatDirectory(c.chat_id));
    }
    let member = m.reference(w)?;
    if removed {
        Ok(json!({ "chat": c.reference(w)?, "removed_member": member }))
    } else {
        Ok(json!({ "chat": c.reference(w)?, "chat_status": c.status, "left_member": member }))
    }
}

fn transfer(
    w: &Write<'_>,
    c: &mut Chat,
    actor: &Actor,
    owner: Option<i64>,
    target: &Member,
    emergency: bool,
) -> Result<Value> {
    if owner == Some(target.member_id) {
        return Err(Failure::conflict("Target member is already the group owner."));
    }
    if let Some(id) = owner {
        w.execute(
            "UPDATE chat_member SET role='member',version=version+1
            WHERE member_id=?",
            [id],
        )?;
    }
    w.execute(
        "UPDATE chat_member SET role='owner',can_speak=1,version=version+1
        WHERE member_id=?",
        [target.member_id],
    )?;
    let mut payload = json!({
        "from_member_id": owner.map(|id|Kind::Member.id(id)),
        "to_member_id": Kind::Member.id(target.member_id),
        "restored_can_speak": !target.can_speak
    });
    if emergency {
        payload["emergency_control_plane_actor"] = actor.key().into();
    }
    c.event(
        w,
        if emergency {
            "emergency_owner_transferred"
        } else {
            "owner_transferred"
        },
        &actor.key(),
        if emergency { None } else { owner },
        payload,
    )?;
    let next = target.reference(w)?;
    let mut out = json!({ "chat": c.reference(w)?, "new_owner": next, "can_speak": true });
    if !emergency {
        out["member"] = next;
        out["role"] = "owner".into();
    }
    Ok(out)
}

fn dissolve(w: &mut Write<'_>, mut c: Chat, key: &str, member: Option<i64>) -> Result<Value> {
    let cid = c.chat_id;
    c.group()?;
    c.active(false)?;
    let mut info = json!({ "chat_id": Kind::Chat.id(cid) });
    if member.is_none() {
        info["emergency_control_plane_actor"] = key.into();
    }
    w.execute("UPDATE chat SET status='deleting' WHERE chat_id=?", [cid])?;
    let seq = c.event(w, "chat_deleting", key, member, info.clone())?;
    w.execute("UPDATE chat_invitation SET
        status='cancelled',pending_target_key=NULL,decision_reason='chat_deleted',settled_event_sequence=?,updated_at_ms=?,version=version+1
        WHERE chat_id=? AND status='pending'", params![seq, w.at, cid])?;
    retire(w, cid, None, "chat_deleted")?;
    let files = w
        .prepare(
            "UPDATE chat_attachment SET status='deleted',version=version+1,updated_at_ms=?
            WHERE chat_id=? AND status<>'deleted' RETURNING blob_locator",
        )?
        .query_map(params![w.at, cid], |r| r.get(0))?
        .collect::<rusqlite::Result<Vec<String>>>()?;
    for locator in files {
        blobs::enqueue(w, &locator, "chat_deleted")?;
    }
    w.execute("UPDATE chat SET status='deleted' WHERE chat_id=?", [cid])?;
    c.event(
        w,
        if member.is_some() {
            "chat_deleted"
        } else {
            "emergency_dissolved"
        },
        key,
        member,
        info,
    )?;
    w.notify(Signal::Chat(cid));
    w.notify(Signal::ChatDirectory(cid));
    w.notify(Signal::Projects);
    Ok(json!({ "chat": c.reference(w)?, "status": "deleted" }))
}
pub async fn delete(app: &App, actor: &Actor, v: &Value, emergency: Option<i64>) -> Result<Value> {
    let (name, fp) = if let Some(id) = emergency {
        actor.control()?;
        (
            "control_group_emergency_dissolve",
            json!({ "chat_id": Kind::Chat.id(id) }),
        )
    } else {
        actor.session()?;
        ("chat_manage:delete", json!({ "chat": v["chat"] }))
    };
    let cmd = Command::new(actor, name, operation(v)?, &fp)?;
    let caller = actor.clone();
    let receipt = cmd
        .issue(&app.db, move |w| {
            let (c, m) = if let Some(id) = emergency {
                let chat = Chat::find(w, id)?
                    .filter(|c| c.chat_kind == "group")
                    .ok_or_else(|| Failure::missing("GroupChat not found."))?;
                (chat, None)
            } else {
                let (c, m) = qualify(w, &caller, &fp["chat"], false)?;
                c.group()?;
                m.owner()?;
                (c, Some(m.member_id))
            };
            Ok(Receipt::public(dissolve(w, c, &caller.key(), m)?))
        })
        .await?;
    if !receipt.replayed && blobs::reconcile(&app.db, &app.settings.blobs).await.is_err() {
        eprintln!("Pending attachment cleanup retained for retry");
    }
    Ok(receipt.public)
}
pub async fn emergency_transfer(db: &Db, actor: &Actor, cid: i64, v: &Value) -> Result<Value> {
    actor.control()?;
    let target = Kind::Member.parse(text(v, "target_member_id")?)?;
    let fp = json!({ "chat_id": Kind::Chat.id(cid), "target_member_id": Kind::Member.id(target) });
    let cmd = Command::new(
        actor,
        "control_group_emergency_transfer_owner",
        operation(v)?,
        &fp,
    )?;
    let caller = actor.clone();
    cmd.run(db, move |w| {
        let mut c = Chat::find(w, cid)?
            .filter(|c| c.chat_kind == "group" && c.status != "deleted")
            .ok_or_else(|| Failure::missing("GroupChat not found."))?;
        c.active(false)?;
        let member = Member::find(w, target)?
            .filter(|m| m.chat_id == cid && m.status == "active")
            .ok_or_else(|| Failure::missing("Member not found."))?;
        let owner = w
            .query_row(
                "SELECT member_id FROM chat_member WHERE chat_id=?
            AND status='active' AND role='owner'",
                [cid],
                |r| r.get(0),
            )
            .optional()?;
        w.notify(Signal::Chat(cid));
        transfer(w, &mut c, &caller, owner, &member, true)
    })
    .await
}

pub async fn member(db: &Db, actor: &Actor, v: &Value) -> Result<Value> {
    let remove = v["action"] == "remove";
    let mut fp = json!({ "chat": v["chat"], "member": v["member"] });
    let op = if remove {
        "group_membership:remove"
    } else {
        if !v["role"].is_null() && v["role"] != "owner" || v["role"].is_null() == v["can_speak"].is_null() {
            return Err(Failure::invalid("Specify role='owner' or can_speak, separately."));
        }
        fp["role"] = v["role"].clone();
        fp["can_speak"] = v["can_speak"].clone();
        "group_membership:update_member"
    };
    let cmd = Command::new(actor, op, operation(v)?, &fp)?;
    let actor = actor.clone();
    cmd.run(db, move |w| {
        let (mut c, me) = qualify(w, &actor, &fp["chat"], false)?;
        let target = Kind::Member.parse(text(&fp["member"], "id")?)?;
        let m = Member::find(w, target)?
            .filter(|m| m.chat_id == c.chat_id)
            .ok_or_else(|| Failure::missing("Member not found."))?;
        if m.display(w)?.trim() != text(&fp["member"], "name")?.trim() {
            return Err(Failure::new(
                Code::NameIdMismatch,
                "Member name does not match its ID.",
            ));
        }
        c.group()?;
        me.owner()?;
        if m.status != "active" {
            return Err(Failure::denied("Target member is not active."));
        }
        if remove {
            if target == me.member_id || m.role == "owner" {
                return Err(Failure::denied("Cannot remove the group owner."));
            }
            return leave(w, c, m, &actor.key(), true);
        }
        w.notify(Signal::Chat(c.chat_id));
        if fp["role"] == "owner" {
            return transfer(w, &mut c, &actor, Some(me.member_id), &m, false);
        }
        let speaks = fp["can_speak"]
            .as_bool()
            .ok_or_else(|| Failure::invalid("Expected boolean can_speak."))?;
        if target == me.member_id || m.role == "owner" {
            return Err(Failure::denied("Group owner always has speaking permission."));
        }
        w.execute(
            "UPDATE chat_member SET can_speak=?,version=version+1
            WHERE member_id=?",
            params![speaks, target],
        )?;
        c.event(
            w,
            "member_speaking_permission_updated",
            &actor.key(),
            Some(me.member_id),
            json!({ "member_id": Kind::Member.id(target), "can_speak": speaks }),
        )?;
        Ok(json!({
            "chat": c.reference(w)?,
            "member": m.reference(w)?,
            "can_speak": speaks,
            "role": m.role
        }))
    })
    .await
}

pub async fn manage(db: &Db, actor: &Actor, v: &Value) -> Result<Value> {
    let mut fp = json!({ "chat": v["chat"] });
    let op = match text(v, "action")? {
        "leave" => "chat_manage:leave",
        "update_my_settings" => {
            fp["notification_mode"] = text(v, "notification_mode")?.into();
            "chat_manage:update_my_settings"
        }
        "update" => {
            fp["title"] = json!(v["title"].as_str().map(|t| name(t, "title", 255)).transpose()?);
            for k in [
                "description",
                "allow_member_invites",
                "allow_member_mention_all",
                "history_visibility",
            ] {
                fp[k] = v[k].clone();
            }
            "chat_manage:update"
        }
        _ => return Err(Failure::invalid("Invalid action.")),
    };
    let cmd = Command::new(actor, op, operation(v)?, &fp)?;
    let actor = actor.clone();
    cmd.run(db, move |w| {
        let (mut c, m) = qualify(w, &actor, &fp["chat"], false)?;
        if op == "chat_manage:leave" {
            return leave(w, c, m, &actor.key(), false);
        }
        w.notify(Signal::Chat(c.chat_id));
        if op == "chat_manage:update_my_settings" {
            let mode = text(&fp, "notification_mode")?;
            let changed = w.execute(
                "UPDATE member_delivery_state SET notification_mode=?,updated_at_ms=?,version=version+1
                WHERE member_id=? AND joined_after_sequence=?",
                params![mode, w.at, m.member_id, m.joined_after_sequence],
            )?;
            let mode = (changed != 0).then_some(mode);
            c.event(
                w,
                "member_self_updated",
                &actor.key(),
                Some(m.member_id),
                json!({ "member_id": Kind::Member.id(m.member_id), "notification_mode": mode }),
            )?;
            return Ok(
                json!({ "member": m.reference(w)?, "chat": c.reference(w)?, "notification_mode": mode }),
            );
        }
        c.group()?;
        m.owner()?;
        let title = fp["title"].as_str().map(str::to_owned).unwrap_or(c.title(w)?);
        let description = fp["description"].as_str().unwrap_or(&c.description).to_owned();
        if description.contains('\0') {
            return Err(Failure::invalid("Invalid chat description."));
        }
        let visibility = fp["history_visibility"]
            .as_str()
            .unwrap_or(&c.history_visibility)
            .to_owned();
        let invites = fp["allow_member_invites"]
            .as_bool()
            .unwrap_or(c.allow_member_invites);
        let mentions = fp["allow_member_mention_all"]
            .as_bool()
            .unwrap_or(c.allow_member_mention_all);
        w.execute(
            "UPDATE chat SET
            title=?,description=?,history_visibility=?,allow_member_invites=?,allow_member_mention_all=?
            WHERE chat_id=?",
            params![title, description, visibility, invites, mentions, c.chat_id],
        )?;
        let settings = json!({
            "allow_member_invites": invites,
            "allow_member_mention_all": mentions,
            "history_visibility": visibility
        });
        let mut payload = settings.clone();
        payload["title"] = json!(title);
        payload["description"] = json!(description);
        c.event(w, "chat_updated", &actor.key(), Some(m.member_id), payload)?;
        Ok(json!({
            "chat": Kind::Chat.reference(c.chat_id,&title),
            "profile": {"title":title,"description":description},
            "settings": settings
        }))
    })
    .await
}
