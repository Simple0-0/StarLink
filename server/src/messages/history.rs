use super::{
    first_visible, hidden, locate, read, views,
    window::{Window, page_size},
};
use crate::{
    auth::Actor,
    chat,
    error::{Failure, Result},
    profile,
    store::{
        Db,
        records::{Chat, Environment, Member, Message, Session},
    },
};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use starlink_domain::{
    catalog::validate_read,
    wire::{Kind, now},
};
use std::sync::Arc;

fn timeline(db: &Connection, c: &Chat, m: &Member, args: &Value) -> Result<(Vec<Message>, Value)> {
    let limit = page_size(args)?;
    let minimum = first_visible(c, m);
    let anchor = |key: &str| -> Result<Option<i64>> {
        let Some(value) = args[key].as_str() else {
            return Ok(None);
        };
        let id = Kind::Message.parse(value)?;
        db.prepare_cached(
            "SELECT event_sequence FROM chat_message WHERE message_id=?
            AND chat_id=? AND event_sequence>=?",
        )?
        .query_row(params![id, c.chat_id, minimum], |r| r.get(0))
        .optional()?
        .map(Some)
        .ok_or_else(hidden)
    };
    let before = anchor("before_message_id")?;
    let mut after = anchor("after_message_id")?;
    let mut filter = Window::new(c.chat_id, minimum);
    let unread = args["scope"] == "unread";
    if unread {
        after = Some(after.unwrap_or(0).max(m.read_through_sequence));
        filter.for_recipient(m, true, &[]);
    }
    if let Some(through) = anchor("through_message_id")? {
        filter.condition("event_sequence<=?", through);
    }
    filter.filter(args)?;
    let (rows, more) = filter.page(db, before, after, limit)?;
    let mut page = json!({});
    if let (Some(first), Some(last)) = (rows.first(), rows.last()) {
        let (older, newer) = if after.is_some() && before.is_none() {
            (filter.exists(db, Some(first.event_sequence), None)?, more)
        } else {
            (more, filter.exists(db, None, Some(last.event_sequence))?)
        };
        if older {
            page["next_before_message_id"] = Kind::Message.id(first.message_id).into();
        }
        if newer {
            page["next_after_message_id"] = Kind::Message.id(last.message_id).into();
        }
        if !unread && (older || newer) {
            let total = filter.count(db, None)?;
            let following = if newer {
                filter.count(db, Some(last.event_sequence))?
            } else {
                0
            };
            if total > limit && following % limit == 0 && rows.len() == limit.min(total - following) {
                let pages = total.div_ceil(limit);
                page["page"] = format!("{}/{pages}", pages - following / limit).into();
            }
        }
    }
    Ok((rows, page))
}

struct Viewed {
    chat: Chat,
    member: Member,
    result: Value,
    ids: Vec<i64>,
    commit: bool,
}
fn preview(db: &Connection, actor: &Actor, args: &Value) -> Result<Viewed> {
    actor.recheck(db, now())?;
    let exact = args["message_id"].as_str();
    let (c, m, rows, mut out) = if let Some(key) = exact {
        let (c, m, row) = locate(db, actor, Kind::Message.parse(key)?, args.get("chat"))?;
        (c, m, vec![row], json!({}))
    } else {
        let (c, m) = chat::qualify(db, actor, &args["chat"], true)?;
        let (rows, info) = timeline(db, &c, &m, args)?;
        (c, m, rows, info)
    };
    out["chat"] = c.reference(db)?;
    out["messages"] = views(db, &rows, first_visible(&c, &m), exact.is_some())?.into();
    let incoming = rows
        .iter()
        .filter(|r| r.sender_member_id != m.member_id)
        .collect::<Vec<_>>();
    let ids = incoming
        .iter()
        .filter(|r| r.event_sequence > m.read_through_sequence)
        .map(|r| r.message_id)
        .collect::<Vec<_>>();
    let mut commit = !read::unread(db, &m, &ids)?.is_empty();
    if !commit && !incoming.is_empty() {
        let s = Session::get(db, m.session_id)?;
        let env = Environment::get(db, s.agent_id)?;
        commit = env.wakeup_mode == "pull_only" && profile::pending(&s, &env).is_some();
    }
    Ok(Viewed {
        chat: c,
        member: m,
        result: out,
        ids,
        commit,
    })
}
pub async fn get(db: &Db, actor: &Actor, v: Value) -> Result<Value> {
    validate_read(&v)?;
    let args = Arc::new(v);
    let mut original = None;
    for _ in 0..4 {
        let caller = actor.clone();
        let args = args.clone();
        let mut batch = db.read(move |db| preview(db, &caller, &args)).await?;
        let m = &batch.member;
        let epoch = (m.chat_id, m.member_id, m.joined_after_sequence);
        if *original.get_or_insert(epoch) != epoch {
            return Err(Failure::conflict("Chat participation changed during the read."));
        }
        if !batch.commit {
            return Ok(batch.result);
        }
        let caller = actor.clone();
        if let Some(result) = db
            .write(move |w| {
                caller.recheck(w, w.at)?;
                let Some(live) = Member::find(w, batch.member.member_id)? else {
                    return Ok(None);
                };
                let Some(chat) = Chat::find(w, live.chat_id)? else {
                    return Ok(None);
                };
                if live != batch.member
                    || chat.status != batch.chat.status
                    || chat.history_visibility != batch.chat.history_visibility
                    || chat.reference(w)? != batch.result["chat"]
                {
                    return Ok(None);
                }
                read::record(w, &live, &batch.ids)?;
                let s = Session::get(w, live.session_id)?;
                let e = Environment::get(w, s.agent_id)?;
                profile::present(w, &s, &e, &mut batch.result)?;
                Ok(Some(batch.result))
            })
            .await?
        {
            return Ok(result);
        }
    }
    Err(Failure::conflict("Chat changed concurrently. Retry the read."))
}
