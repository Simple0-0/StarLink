use super::{
    blobs::{self, FileSpec},
    first_visible, hidden,
};
use crate::{
    App,
    auth::Actor,
    chat::{operation, qualify},
    cli::Serve,
    command::{Command, Receipt},
    error::{Failure, Result},
    signals::Signal,
    store::{Write, records::Member},
};
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    attachments::Upload,
    mentions,
    wire::{Kind, canonical, iso, random_id},
};
use std::sync::Arc;

struct Outgoing {
    chat: Value,
    text: String,
    timing: String,
    reply: Option<i64>,
}
impl Outgoing {
    fn parse(args: &mut Value) -> Result<Self> {
        let text = args["text"].as_str().unwrap_or_default().to_owned();
        if (!text.is_empty() || args["attachments"].as_array().is_none_or(Vec::is_empty))
            && text.trim().is_empty()
        {
            return Err(Failure::invalid(
                "Provide non-empty text or at least one attachment in attachments.",
            ));
        }
        if text.contains('\0') || text.chars().count() > 65536 {
            return Err(Failure::invalid(
                "Invalid message text, limit is 65536 characters.",
            ));
        }
        let timing = args["delivery_timing"].as_str().unwrap_or("next");
        if !matches!(timing, "next" | "later") {
            return Err(Failure::invalid("delivery_timing must be 'next' or 'later'."));
        }
        let reply = args["reply_to_message_id"]
            .as_str()
            .map(|v| Kind::Message.parse(v))
            .transpose()?;
        Kind::Chat.parse(super::text(&args["chat"], "id")?)?;
        Ok(Self {
            chat: args["chat"].clone(),
            text,
            timing: timing.into(),
            reply,
        })
    }
    fn command(&self, actor: &Actor, op: &str, uploads: &[Upload]) -> Result<Command> {
        let manifest = uploads.iter().map(Upload::manifest).collect::<Vec<_>>();
        Command::new(
            actor,
            "message_send",
            op,
            &json!({
                "chat": self.chat,
                "text": self.text,
                "attachments": manifest,
                "delivery_timing": self.timing,
                "reply_to_message_id": self.reply.map(|id|Kind::Message.id(id))
            }),
        )
    }
    fn publish(&self, w: &mut Write<'_>, opt: &Serve, actor: &Actor, files: &[FileSpec]) -> Result<Value> {
        let (mut c, m) = qualify(w, actor, &self.chat, false)?;
        if !m.can_speak {
            return Err(Failure::new(
                Code::SpeakingRevoked,
                "Speaking permission has been revoked for this member in the chat.",
            ));
        }
        let names = w
            .prepare_cached(
                "SELECT m.member_id,s.name,m.session_id FROM chat_member m
                JOIN agent_session s ON m.session_id=s.session_id
                WHERE m.chat_id=? AND m.status='active' ORDER BY m.member_id",
            )?
            .query_map([c.chat_id], |r| {
                Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?, r.get::<_, i64>(2)?))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let recipients = names
            .iter()
            .filter(|p| p.0 != m.member_id)
            .map(|p| p.2)
            .collect::<Vec<_>>();
        let names = names
            .into_iter()
            .map(|(id, name, _)| (id, name))
            .collect::<Vec<_>>();
        let sender = names
            .iter()
            .find(|t| t.0 == m.member_id)
            .ok_or_else(|| Failure::conflict("Missing sender."))?;
        let mentions = mentions::resolve(&self.text, &names)?;
        if mentions.all {
            c.group()?;
            if m.role != "owner" && !c.allow_member_mention_all {
                return Err(Failure::denied(
                    "Only the group owner may use mention_all in this group.",
                ));
            }
        }
        let replied = if let Some(reply) = self.reply {
            Some(
                w.prepare_cached(
                    "SELECT sender_member_id FROM chat_message
                    WHERE chat_id=? AND message_id=? AND event_sequence>=?",
                )?
                .query_row(params![c.chat_id, reply, first_visible(&c, &m)], |r| {
                    r.get::<_, i64>(0)
                })
                .optional()?
                .ok_or_else(hidden)?,
            )
        } else {
            None
        };
        let id = w.allocate()?;
        let seq = c.advance(w)?;
        w.prepare_cached("INSERT INTO
            chat_message(message_id,chat_id,event_sequence,sender_member_id,sender_session_id,sender_name,content_text,mentions_json,mention_all,reply_to_message_id,delivery_timing,sent_at_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)")?.execute(params![
            id,
            c.chat_id,
            seq,
            m.member_id,
            m.session_id,
            sender.1,
            self.text,
            canonical(&json!(mentions.references)),
            mentions.all,
            self.reply,
            self.timing,
            w.at
        ])?;
        let mut attachments = vec![];
        for (ordinal, file) in files.iter().enumerate() {
            w.execute(
                "INSERT INTO
                    chat_attachment(attachment_id,chat_id,message_id,ordinal,uploader_member_id,uploader_joined_after_sequence,uploader_session_id,
                    filename,mime_type,byte_size,content_sha256,blob_locator,status,version,created_at_ms,updated_at_ms)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'published',0,?,?)",
                params![
                    file.id,
                    c.chat_id,
                    id,
                    ordinal as i64,
                    m.member_id,
                    m.joined_after_sequence,
                    m.session_id,
                    file.name,
                    file.media,
                    file.size as i64,
                    file.hash,
                    file.locator,
                    w.at,
                    w.at
                ],
            )?;
            attachments.push(json!({
                "attachment_id": Kind::Attachment.id(file.id),
                "byte_size": file.size,
                "filename": file.name,
                "mime_type": file.media
            }));
        }
        let defer = wakeup(w, c.chat_id, opt)?;
        let targets = w
            .prepare_cached(
                "SELECT m.*,st.notification_mode,st.delivered_through_sequence,st.session_id=m.session_id
                AS bound FROM chat_member m JOIN member_delivery_state st
                USING(member_id,joined_after_sequence) JOIN agent_session s
                ON m.session_id=s.session_id JOIN registered_agent a USING(agent_id)
                WHERE m.chat_id=? AND m.status='active' AND m.member_id<>?
                AND st.binding_status='active' AND st.notification_mode<>'manual_only'
                AND s.status='active' AND a.status='active'
                AND a.wakeup_mode IN ('sdk_driver','http_push')",
            )?
            .query_map(params![c.chat_id, m.member_id], |r| {
                Ok((
                    Member::row(r)?,
                    r.get::<_, String>("notification_mode")?,
                    r.get::<_, i64>("delivered_through_sequence")?,
                    r.get::<_, bool>("bound")?,
                ))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        for (member, mode, delivered, bound) in targets {
            if mode == "mentions_only"
                && !mentions.all
                && !mentions.members.contains(&member.member_id)
                && replied != Some(member.member_id)
            {
                continue;
            }
            if !bound {
                return Err(Failure::conflict("Recipient binding changed."));
            }
            enqueue(w, &member, delivered, seq, &self.timing, defer)?;
        }
        let mut receipt =
            json!({ "chat": c.reference(w)?, "message_id": Kind::Message.id(id), "sent_at": iso(w.at) });
        if !attachments.is_empty() {
            receipt["attachments"] = attachments.into();
        }
        if !mentions.references.is_empty() {
            receipt["resolved_mentions"] = mentions.references.into();
        }
        if mentions.all {
            receipt["mention_all"] = true.into();
        }
        w.notify(Signal::Posted {
            chat: c.chat_id,
            sender: m.session_id,
            recipients: recipients.into(),
        });
        w.notify(Signal::Delivery(Some(c.chat_id)));
        Ok(receipt)
    }
}

pub async fn send(app: &App, actor: &Actor, mut v: Value) -> Result<Value> {
    let msg = Outgoing::parse(&mut v)?;
    let who = actor.clone();
    let owner = app.clone();
    if v["attachments"].as_array().is_none_or(Vec::is_empty) {
        let cmd = msg.command(actor, operation(&v)?, &[])?;
        return cmd
            .run(&app.db, move |w| {
                msg.publish(w, &owner.settings.options, &who, &[])
            })
            .await;
    }
    let files = v["attachments"].take();
    let uploads = tokio::task::spawn_blocking(move || Upload::decode(&files))
        .await
        .map_err(|_| Failure::store("Decode worker unavailable."))??;
    let command = Arc::new(msg.command(actor, operation(&v)?, &uploads)?);
    if let Some(receipt) = command.probe(&app.db).await? {
        return Ok(receipt.public);
    }
    let actor = who.clone();
    let reference = msg.chat.clone();
    let len = uploads.len();
    let ids = app
        .db
        .write(move |w| {
            actor.recheck(w, w.at)?;
            let (_, m) = qualify(w, &actor, &reference, false)?;
            if !m.can_speak {
                return Err(Failure::new(
                    Code::SpeakingRevoked,
                    "Speaking permission has been revoked.",
                ));
            }
            (0..len).map(|_| w.allocate()).collect::<Result<Vec<_>>>()
        })
        .await?;
    // Keep the file lifecycle independent of the HTTP connection. The command
    // is probed again in the transaction, including a possible concurrent win.
    app.tasks
        .spawn(async move {
            let mut created = vec![];
            let root = &owner.settings.blobs;
            let mut written = vec![];
            for (id, file) in ids.into_iter().zip(uploads) {
                let spec = FileSpec::new(id, &file);
                if let Err(e) = blobs::write(root, &spec, &file.bytes).await {
                    blobs::unbound(&owner.db, root, created).await?;
                    return Err(e);
                }
                created.push(spec.locator.clone());
                written.push(spec);
            }
            let settings = owner.clone();
            let outcome = owner
                .db
                .write(move |w| {
                    command.commit(w, |w| {
                        Ok(Receipt::public(msg.publish(
                            w,
                            &settings.settings.options,
                            &who,
                            &written,
                        )?))
                    })
                })
                .await;
            if !outcome.as_ref().is_ok_and(|r| !r.replayed) {
                blobs::unbound(&owner.db, root, created).await?;
            }
            Ok(outcome?.public)
        })
        .await
        .map_err(|_| Failure::store("Attachment publication interrupted."))?
}

fn wakeup(w: &Write<'_>, chat: i64, opt: &Serve) -> Result<Option<i64>> {
    let at = w.at;
    let previous = w
        .prepare_cached(
            "SELECT window_started_at_ms,window_agent_messages,cooldown_until_ms
            FROM chat_wakeup_state WHERE chat_id=?",
        )?
        .query_row([chat], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, i64>(1)?,
                r.get::<_, Option<i64>>(2)?,
            ))
        })
        .optional()?;
    let (start, n, mut until) = match previous {
        _ if opt.disable_wakeup_guard => (at, 0, None),
        Some((start, count, Some(t))) if t > at => (start, count + 1, Some(t)),
        Some((start, count, None)) if at - start < opt.wakeup_window_seconds.saturating_mul(1000) => {
            (start, count + 1, None)
        }
        _ => (at, 1, None),
    };
    if until.is_none() && n > opt.max_agent_wakeups {
        until = Some(at.saturating_add(opt.wakeup_cooldown_seconds.saturating_mul(1000)));
    }
    w.prepare_cached("INSERT INTO
        chat_wakeup_state(chat_id,window_started_at_ms,window_agent_messages,cooldown_until_ms,circuit_breaker_tripped,updated_at_ms)
        VALUES(?,?,?,?,?,?) ON CONFLICT(chat_id) DO UPDATE
        SET
        window_started_at_ms=excluded.window_started_at_ms,window_agent_messages=excluded.window_agent_messages,
        cooldown_until_ms=excluded.cooldown_until_ms,circuit_breaker_tripped=excluded.circuit_breaker_tripped,updated_at_ms=excluded.updated_at_ms")?
        .execute(params![chat, start, n, until, until.is_some(), at])?;
    Ok(until)
}
fn enqueue(
    w: &Write<'_>,
    m: &Member,
    delivered: i64,
    seq: i64,
    timing: &str,
    defer: Option<i64>,
) -> Result<()> {
    let tail = w
        .prepare_cached(
            "SELECT delivery_id,delivery_timing,through_sequence,available_at_ms
            FROM delivery_task WHERE chat_id=? AND delivery_kind='chat_messages'
            AND target_member_id=? AND joined_after_sequence=?
            AND status='pending' AND batch_end_sequence IS NULL
            ORDER BY through_sequence DESC,from_sequence DESC
            LIMIT 1",
        )?
        .query_row(params![m.chat_id, m.member_id, m.joined_after_sequence], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, i64>(2)?,
                r.get::<_, Option<i64>>(3)?,
            ))
        })
        .optional()?;
    let mut floor = delivered.max(m.read_through_sequence);
    if let Some((id, mode, through, available)) = tail {
        if mode != "next" || timing != "later" {
            w.prepare_cached(
                "UPDATE delivery_task SET
                through_sequence=?,available_at_ms=?,version=version+1,updated_at_ms=?
                WHERE delivery_id=?",
            )?
            .execute(params![through.max(seq), available.max(defer), w.at, id])?;
            return Ok(());
        }
        floor = floor.max(through);
    }
    let last = w
        .prepare_cached(
            "SELECT coalesce(max(frozen_end_sequence),0)
            FROM delivery_task WHERE chat_id=? AND delivery_kind='chat_messages'
            AND target_member_id=? AND joined_after_sequence=?
            AND status<>'cancelled'",
        )?
        .query_row(params![m.chat_id, m.member_id, m.joined_after_sequence], |r| {
            r.get::<_, i64>(0)
        })?;
    let first = (floor.max(last) + 1).min(seq);
    w.prepare_cached("INSERT INTO
        delivery_task(delivery_id,delivery_kind,delivery_timing,chat_id,target_session_id,target_member_id,joined_after_sequence,from_sequence,through_sequence,
        status,available_at_ms,dispatch_history,created_at_ms,updated_at_ms)
        VALUES (?,'chat_messages',?,?,?,?,?,?,?,'pending',?,'none',?,?)")?.execute(params![
        random_id("dlv_", 12)?,
        timing,
        m.chat_id,
        m.session_id,
        m.member_id,
        m.joined_after_sequence,
        first,
        seq,
        defer,
        w.at,
        w.at
    ])?;
    Ok(())
}
