pub mod invitations;
use crate::{
    auth::Actor,
    command::Command,
    error::{Failure, Result},
    projects::{self, Delta, Item},
    signals::Signal,
    store::{
        Db, Write,
        records::{Chat, Environment, Member, Session},
    },
};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    wire::{Kind, SessionId, canonical, name, prompt, sha},
};

pub fn text<'a>(obj: &'a Value, key: &str) -> Result<&'a str> {
    obj[key]
        .as_str()
        .ok_or_else(|| Failure::invalid(format!("{key} must be a string.")))
}
pub fn operation(args: &Value) -> Result<&str> {
    text(args, "operation_id")
}
pub fn session_ref(agent: &Value) -> Result<Value> {
    let sid = Kind::Agent.parse(text(agent, "id")?)?;
    Ok(Kind::Session.reference(sid, text(agent, "name")?))
}
pub fn collaborator(db: &Connection, internal: &Value, caller: SessionId) -> Result<(Session, Environment)> {
    let id = Kind::Session.parse(text(internal, "id")?)?;
    let s = Session::find(db, id)?
        .ok_or_else(|| Failure::missing("The requested collaborator was not found."))?;
    let matches = s.name.trim() == text(internal, "name")?.trim();
    if !s.discoverable && caller.0 != id {
        if !matches {
            return Err(Failure::missing("The requested collaborator was not found."));
        }
        return Err(Failure::new(
            Code::SessionNotDiscoverable,
            "This collaborator is not published for discovery.",
        ));
    }
    if !matches {
        return Err(Failure::new(
            Code::NameIdMismatch,
            format!(
                "Collaborator name does not match the supplied ID (current name: '{}').",
                s.name
            ),
        ));
    }
    if s.status != "active" {
        return Err(Failure::denied("The collaborator is closed."));
    }
    let e = Environment::get(db, s.agent_id)?;
    if e.status != "active" {
        return Err(Failure::denied("The collaborator is disabled."));
    }
    Ok((s, e))
}

pub fn direct_title(a: &str, b: &str) -> String {
    let title = format!("Direct: {a} <-> {b}");
    if title.chars().count() <= 255 {
        return title;
    }
    format!(
        "Direct: {}… <-> {}…",
        a.chars().take(119).collect::<String>(),
        b.chars().take(119).collect::<String>()
    )
}
impl Chat {
    pub fn title(&self, db: &Connection) -> Result<String> {
        if let Some(t) = &self.title {
            return Ok(t.clone());
        }
        let names = db
            .prepare_cached(
                "SELECT coalesce(s.name,'已删除') FROM chat_member m
                LEFT JOIN agent_session s USING(session_id)
                WHERE m.chat_id=? ORDER BY m.member_id",
            )?
            .query_map([self.chat_id], |r| r.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let [a, b] = names.as_slice() else {
            return Err(Failure::store("Direct chat requires two identities."));
        };
        Ok(direct_title(a, b))
    }
    pub fn reference(&self, db: &Connection) -> Result<Value> {
        Ok(Kind::Chat.reference(self.chat_id, &self.title(db)?))
    }
    pub fn group(&self) -> Result<()> {
        if self.chat_kind != "group" {
            return Err(Failure::new(
                Code::DirectChatOperationNotAllowed,
                "This operation requires a group chat.",
            ));
        }
        Ok(())
    }
    pub fn active(&self, closed_ok: bool) -> Result<()> {
        match self.status.as_str() {
            "active" => Ok(()),
            "closed" if closed_ok => Ok(()),
            "deleted" => Err(Failure::missing("Chat not found.")),
            _ => Err(Failure::denied("Chat is closed or being deleted.")),
        }
    }
    pub fn member(&self, db: &Connection, sid: SessionId) -> Result<Member> {
        Member::for_session(db, self.chat_id, sid)?
            .filter(|m| m.status == "active")
            .ok_or_else(|| Failure::denied("Caller is not an active member of this chat."))
    }
    pub fn match_ref(&self, db: &Connection, reference: &Value) -> Result<()> {
        let title = self.title(db)?;
        if text(reference, "name")?.trim() != title.trim() {
            return Err(Failure::new(
                Code::NameIdMismatch,
                format!(
                    "Chat name does not match id '{}' (authoritative name: '{title}').",
                    Kind::Chat.id(self.chat_id)
                ),
            ));
        }
        Ok(())
    }
    pub fn advance(&mut self, w: &Write<'_>) -> Result<i64> {
        let next = self
            .event_sequence
            .checked_add(1)
            .ok_or_else(|| Failure::store("Chat event sequence exhausted."))?;
        if w.execute(
            "UPDATE chat SET event_sequence=?1,version=version+1,updated_at_ms=max(updated_at_ms,?2)
            WHERE chat_id=?3 AND version=?4",
            params![next, w.at, self.chat_id, self.version],
        )? != 1
        {
            return Err(Failure::conflict("Chat changed."));
        }
        self.event_sequence = next;
        self.version += 1;
        Ok(next)
    }
    pub fn event(
        &mut self,
        w: &Write<'_>,
        kind: &str,
        actor: &str,
        member: Option<i64>,
        payload: Value,
    ) -> Result<i64> {
        let seq = self.advance(w)?;
        audit(w, self.chat_id, seq, kind, actor, member, payload)?;
        Ok(seq)
    }
}
fn audit(
    w: &Write<'_>,
    id: i64,
    seq: i64,
    kind: &str,
    actor: &str,
    member: Option<i64>,
    payload: Value,
) -> Result<()> {
    let data = canonical(&payload);
    w.execute(
        "INSERT INTO
            chat_event(chat_id,event_sequence,event_type,actor_key,actor_member_id,payload_json,payload_sha256,created_at_ms)
            VALUES(?,?,?,?,?,?,?,?)",
        params![id, seq, kind, actor, member, data, sha(&data), w.at],
    )?;
    Ok(())
}
impl Member {
    pub fn for_session(db: &Connection, chat: i64, id: SessionId) -> Result<Option<Self>> {
        Ok(db
            .prepare_cached("SELECT * FROM chat_member WHERE chat_id=? AND session_id=?")?
            .query_row(params![chat, id.0], Member::row)
            .optional()?)
    }
    pub fn display(&self, db: &Connection) -> Result<String> {
        db.prepare_cached("SELECT name FROM agent_session WHERE session_id=?")?
            .query_row([self.session_id], |r| r.get(0))
            .optional()?
            .ok_or_else(|| Failure::missing("Member identity no longer exists."))
    }
    pub fn reference(&self, db: &Connection) -> Result<Value> {
        Ok(Kind::Member.reference(self.member_id, &self.display(db)?))
    }
    pub fn owner(&self) -> Result<()> {
        if self.role != "owner" {
            return Err(Failure::denied(
                "Only the group owner may perform this operation.",
            ));
        }
        Ok(())
    }
    pub fn join(w: &Write<'_>, id: i64, chat: &Chat, sid: i64, role: &str, mode: &str) -> Result<Self> {
        if !matches!(mode, "mentions_only" | "all_messages" | "manual_only") {
            return Err(Failure::invalid("Invalid notification_mode."));
        }
        let m = w.query_row(
            "INSERT INTO
                chat_member(member_id,chat_id,session_id,role,can_speak,status,joined_after_sequence,read_through_sequence,joined_at_ms)
                VALUES(?1,?2,?3,?4,1,'active',?5,?5,?6) ON CONFLICT(member_id) DO UPDATE
                SET
                role=excluded.role,can_speak=1,status='active',joined_after_sequence=?5,read_through_sequence=?5,joined_at_ms=?6,
                left_at_ms=NULL,version=version+1 WHERE status!='active'
                AND chat_id=?2 AND session_id=?3 RETURNING *",
            params![id, chat.chat_id, sid, role, chat.event_sequence, w.at],
            Self::row,
        )?;
        w.execute(
            "INSERT INTO
                member_delivery_state(member_id,joined_after_sequence,chat_id,session_id,binding_status,notification_mode,delivered_through_sequence,created_at_ms,updated_at_ms)
                VALUES(?1,?2,?3,?4,'active',?5,?2,?6,?6)",
            params![id, chat.event_sequence, chat.chat_id, sid, mode, w.at],
        )?;
        Ok(m)
    }
}

pub fn qualify(db: &Connection, actor: &Actor, reference: &Value, closed: bool) -> Result<(Chat, Member)> {
    let id = Kind::Chat.parse(text(reference, "id")?)?;
    let c = Chat::find(db, id)?
        .filter(|c| c.status != "deleted")
        .ok_or_else(|| Failure::missing("Chat not found."))?;
    let m = c.member(db, actor.session()?)?;
    c.match_ref(db, reference)?;
    c.active(closed)?;
    Ok((c, m))
}

fn initial_member(v: &Value) -> Result<Value> {
    let member_prompt = prompt(v["member_prompt"].as_str().unwrap_or(""))?;
    let note = prompt(v["invite_message"].as_str().unwrap_or(""))?;
    Ok(json!({
        "session": session_ref(&v["agent"])?,
        "notification_mode": v["notification_mode"],
        "member_prompt": member_prompt,
        "invite_message": note
    }))
}
pub async fn create(db: &Db, actor: &Actor, args: &Value) -> Result<Value> {
    let kind = text(args, "chat_kind")?.to_owned();
    if !matches!(kind.as_str(), "direct" | "group") {
        return Err(Failure::invalid("Unknown chat_kind."));
    }
    let direct = kind == "direct";
    let members = args["initial_members"]
        .as_array()
        .into_iter()
        .flatten()
        .map(initial_member)
        .collect::<Result<Vec<_>>>()?;
    let groups = projects::ids(&args["project_ids"])?;
    let title = args["title"]
        .as_str()
        .filter(|t| !t.is_empty())
        .map(|s| s.trim().to_owned());
    let desc = args["description"].as_str().unwrap_or_default().to_owned();
    if desc.contains('\0') {
        return Err(Failure::invalid("Invalid chat description."));
    }
    let invites = args["allow_member_invites"].as_bool().unwrap_or(false);
    let mention_all = args["allow_member_mention_all"].as_bool().unwrap_or(false);
    let public = groups.iter().map(|&id| Kind::Project.id(id)).collect::<Vec<_>>();
    let mut fp = json!({
        "allow_member_invites": invites,
        "allow_member_mention_all": mention_all,
        "chat_kind": kind,
        "creator_notification_mode": args["creator_notification_mode"],
        "description": desc,
        "history_visibility": args["history_visibility"],
        "initial_members": members,
        "title": title
    });
    if !groups.is_empty() {
        fp["project_ids"] = json!(public);
    }
    let cmd = Command::new(actor, "chat_manage:create", operation(args)?, &fp)?;
    let actor = actor.clone();
    cmd.run(db, move |w| {
        let creator = Session::get(w, actor.session()?.0)?;
        let delta = Delta {
            add: groups,
            remove: vec![],
        };
        let default_mode = if direct {
            "all_messages"
        } else {
            "mentions_only"
        };
        let mut pair = None;
        let mut peer = None;
        if direct {
            let [other] = members.as_slice() else {
                return Err(Failure::invalid("DirectChat requires exactly 1 peer."));
            };
            let (s, _) = collaborator(w, &other["session"], creator.id())?;
            if s.session_id == creator.session_id {
                return Err(Failure::invalid("DirectChat requires two distinct participants."));
            }
            let mut keys = [creator.id().principal(), s.id().principal()];
            keys.sort();
            let key = keys.join("|");
            if let Some(c) = w.query_row("SELECT * FROM chat WHERE active_direct_pair_key=?", [&key], Chat::row).optional()? {
                let current = w.prepare("SELECT * FROM chat_member WHERE chat_id=?
                    AND status='active' ORDER BY member_id")?.query_map([c.chat_id], Member::row)?.collect::<rusqlite::Result<Vec<_>>>()?;
                if current.len() != 2 || current.iter().any(|m| ![creator.session_id, s.session_id].contains(&m.session_id)) {
                    return Err(Failure::conflict("Active direct chat membership changed."));
                }
                delta.apply(w, Item::Chat, &[c.chat_id])?;
                let view = current.iter().map(|m| Ok(json!({ "member": m.reference(w)?, "role": m.role }))).collect::<Result<Vec<_>>>()?;
                return Ok(json!({
                    "chat": c.reference(w)?,
                    "chat_kind": "direct",
                    "members": view,
                    "reused": true,
                    "applied_project_ids": public
                }));
            }
            pair = Some(key);
            peer = Some(s);
        }
        let visibility = fp["history_visibility"].as_str().unwrap_or(if direct {
            "all"
        } else {
            "since_join"
        });
        if direct && visibility != "all" {
            return Err(Failure::invalid("DirectChat only supports history_visibility='all'."));
        }
        let title = title.filter(|s| !s.is_empty());
        if let Some(ref t) = title {
            name(t, "chat.title", 255)?;
        } else if !direct {
            return Err(Failure::invalid("title is required when creating a GroupChat."));
        }
        let id = w.allocate()?;
        w.execute("INSERT INTO
            chat(chat_id,chat_kind,title,description,status,history_visibility,allow_member_invites,allow_member_mention_all,pair_participants_key,active_direct_pair_key,event_sequence,version,created_at_ms,updated_at_ms)
            VALUES (?1,?2,?3,?4,'active',?5,?6,?7,?8,?8,1,0,?9,?9)", params![id, kind, title, desc, visibility, !direct && invites, !direct && mention_all, pair, w.at])?;
        let mut c = Chat::get(w, id)?;
        delta.apply(w, Item::Chat, &[id])?;
        let owner_id = w.allocate()?;
        let mode = fp["creator_notification_mode"].as_str().unwrap_or(default_mode);
        let owner = Member::join(
            w,
            owner_id,
            &c,
            creator.session_id,
            if direct {
                "peer"
            } else {
                "owner"
            },
            mode,
        )?;
        let mut active = vec![json!({"member":owner.reference(w)?,"role":owner.role,"notification_mode":mode})];
        if let Some(s) = peer {
            let other = w.allocate()?;
            let notif = members[0]["notification_mode"].as_str().unwrap_or(default_mode);
            let peer = Member::join(w, other, &c, s.session_id, "peer", notif)?;
            active.push(json!({ "member": peer.reference(w)?, "role": peer.role, "notification_mode": notif }));
        }
        let reference = c.reference(w)?;
        audit(w, id, 1, "chat_created", &actor.key(), Some(owner_id), json!({
            "chat_kind": kind,
            "member_ids": active.iter().map(|m|&m["member"]["id"]).collect::<Vec<_>>(),
            "title": reference["name"]
        }))?;
        let mut out = json!({
            "chat": reference,
            "chat_kind": kind,
            "members": active,
            "reused": false,
            "applied_project_ids": public
        });
        if !direct {
            w.notify(Signal::ChatDirectory(id));
            let mut invitations = vec![];
            for item in members {
                invitations.push(invitations::invite(w, &mut c, &owner, &item)?);
            }
            out["invitations"] = invitations.into();
        }
        w.notify(Signal::Chat(id));
        Ok(out)
    })
    .await
}
pub mod governance;
