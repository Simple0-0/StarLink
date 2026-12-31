pub mod blobs;
pub mod publish;
pub mod read;
use crate::{
    auth::Actor,
    chat::text,
    error::{Failure, Result},
    store::records::{Attachment, Chat, Member, Message},
};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use starlink_domain::wire::{Kind, iso};
use std::collections::HashMap;

pub fn first_visible(chat: &Chat, m: &Member) -> i64 {
    if chat.history_visibility == "all" {
        1
    } else {
        m.joined_after_sequence.saturating_add(1)
    }
}

pub fn hidden() -> Failure {
    Failure::missing("Message not found or not accessible.")
}
pub fn locate(
    db: &Connection,
    actor: &Actor,
    id: i64,
    reference: Option<&Value>,
) -> Result<(Chat, Member, Message)> {
    let message = Message::find(db, id)?.ok_or_else(hidden)?;
    let chat = Chat::find(db, message.chat_id)?
        .filter(|c| matches!(c.status.as_str(), "active" | "closed"))
        .ok_or_else(hidden)?;
    let member = Member::for_session(db, message.chat_id, actor.session()?)?
        .filter(|m| m.status == "active")
        .ok_or_else(hidden)?;
    if let Some(v) = reference.filter(|v| !v.is_null())
        && (Kind::Chat.parse(text(v, "id")?)? != chat.chat_id
            || text(v, "name")?.trim() != chat.title(db)?.trim())
    {
        return Err(hidden());
    }
    if message.event_sequence < first_visible(&chat, &member) {
        return Err(hidden());
    }
    Ok((chat, member, message))
}

impl Attachment {
    pub fn summary(&self) -> Value {
        json!({
            "attachment_id": Kind::Attachment.id(self.id),
            "byte_size": self.byte_size,
            "filename": self.filename,
            "mime_type": self.mime_type
        })
    }
}

pub fn views(
    db: &Connection,
    messages: &[Message],
    minimum: i64,
    include_mentions: bool,
) -> Result<Vec<Value>> {
    if messages.is_empty() {
        return Ok(vec![]);
    }
    let ids = json!(messages.iter().map(|m| m.message_id).collect::<Vec<_>>());
    let mut files: HashMap<i64, Vec<Value>> = HashMap::new();
    let mut st = db.prepare_cached(
        "SELECT * FROM chat_attachment WHERE message_id IN (SELECT value
        FROM json_each(?)) AND status='published'
        ORDER BY message_id,ordinal",
    )?;
    for row in st.query_map([&ids], Attachment::row)? {
        let a = row?;
        files.entry(a.message_id).or_default().push(a.summary());
    }
    let mut references = HashMap::new();
    let replies = messages
        .iter()
        .filter_map(|m| m.reply_to_message_id)
        .collect::<Vec<_>>();
    if !replies.is_empty() {
        let mut st = db.prepare_cached(
            "SELECT message_id,chat_id,sender_member_id,sender_name
            FROM chat_message WHERE message_id IN (SELECT value
            FROM json_each(?)) AND event_sequence>=?",
        )?;
        for row in st.query_map(params![json!(replies), minimum], |r| {
            Ok((
                (r.get::<_, i64>(0)?, r.get::<_, i64>(1)?),
                Kind::Member.reference(r.get(2)?, &r.get::<_, String>(3)?),
            ))
        })? {
            let (key, sender) = row?;
            references.insert(key, sender);
        }
    }
    let mut out = Vec::with_capacity(messages.len());
    for m in messages {
        let mut v = json!({
            "content": m.content_text,
            "message_id": Kind::Message.id(m.message_id),
            "sender": Kind::Member.reference(m.sender_member_id,&m.sender_name),
            "sent_at": iso(m.sent_at_ms)
        });
        if let Some(id) = m.reply_to_message_id {
            let sender = references.get(&(id, m.chat_id));
            v["reply_to"] = json!({ "message_id": Kind::Message.id(id), "readable": sender.is_some() });
            if let Some(s) = sender {
                v["reply_to"]["sender"] = s.clone();
            }
        }
        if let Some(refs) = files.remove(&m.message_id) {
            v["attachments"] = refs.into();
        }
        if include_mentions {
            if m.mention_all != 0 {
                v["mention_all"] = true.into();
            }
            if m.mentions.as_array().is_some_and(|v| !v.is_empty()) {
                v["resolved_mentions"] = m.mentions.clone();
            }
        }
        out.push(v);
    }
    Ok(out)
}
pub mod history;
pub mod inbox;
pub mod window;
