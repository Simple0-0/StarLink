use crate::{
    error::{Failure, Result},
    signals::Signal,
    store::{Write, records::Member},
};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::json;

pub const NEW_FOR_MEMBER: &str = "x.chat_id=m.chat_id AND x.event_sequence>m.read_through_sequence
  AND x.sender_member_id<>m.member_id AND NOT EXISTS(SELECT 1 FROM chat_member_read_ahead r
  WHERE r.member_id=m.member_id AND r.joined_after_sequence=m.joined_after_sequence AND r.message_id=x.message_id)";

pub fn unread(db: &Connection, m: &Member, ids: &[i64]) -> Result<Vec<(i64, i64)>> {
    if ids.is_empty() {
        return Ok(vec![]);
    }
    let sql = format!(
        "SELECT x.message_id,x.event_sequence FROM chat_member m
        JOIN chat_message x ON {NEW_FOR_MEMBER} WHERE m.member_id=?
        AND m.chat_id=? AND m.joined_after_sequence=?
        AND m.status='active' AND x.message_id IN (SELECT value
        FROM json_each(?)) ORDER BY x.event_sequence"
    );
    Ok(db
        .prepare_cached(&sql)?
        .query_map(
            params![m.member_id, m.chat_id, m.joined_after_sequence, json!(ids)],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?
        .collect::<rusqlite::Result<_>>()?)
}

pub fn record(w: &mut Write<'_>, member: &Member, ids: &[i64]) -> Result<bool> {
    let fresh = unread(w, member, ids)?;
    if fresh.is_empty() {
        return Ok(false);
    }
    let sql = format!(
        "SELECT x.event_sequence FROM chat_member m
        JOIN chat_message x ON {NEW_FOR_MEMBER} WHERE m.member_id=?
        AND x.message_id NOT IN (SELECT value FROM json_each(?))
        ORDER BY x.event_sequence LIMIT 1"
    );
    let gap = w
        .prepare_cached(&sql)?
        .query_row(params![member.member_id, json!(ids)], |r| r.get::<_, i64>(0))
        .optional()?
        .unwrap_or(i64::MAX);
    let previous = member.read_through_sequence;
    let end = w
        .prepare_cached(
            "SELECT max(event_sequence) FROM chat_message
            WHERE chat_id=? AND sender_member_id<>? AND event_sequence>?
            AND event_sequence<?",
        )?
        .query_row(params![member.chat_id, member.member_id, previous, gap], |r| {
            r.get::<_, Option<i64>>(0)
        })?
        .unwrap_or(previous);
    if w.prepare_cached(
        "UPDATE chat_member SET read_through_sequence=?,version=version+1
        WHERE member_id=? AND joined_after_sequence=?
        AND version=? AND status='active'",
    )?
    .execute(params![
        end,
        member.member_id,
        member.joined_after_sequence,
        member.version
    ])? != 1
    {
        return Err(Failure::conflict("Read scope changed."));
    }
    if end > previous {
        w.prepare_cached(
            "DELETE FROM chat_member_read_ahead WHERE member_id=?
            AND joined_after_sequence=? AND message_id IN (SELECT message_id
            FROM chat_message WHERE chat_id=? AND event_sequence>?
            AND event_sequence<=?)",
        )?
        .execute(params![
            member.member_id,
            member.joined_after_sequence,
            member.chat_id,
            previous,
            end
        ])?;
    }
    for (id, seq) in fresh {
        if seq > end {
            w.prepare_cached(
                "INSERT INTO chat_member_read_ahead(member_id,joined_after_sequence,message_id)
                VALUES(?,?,?)",
            )?
            .execute(params![member.member_id, member.joined_after_sequence, id])?;
        }
    }
    w.notify(Signal::Read(member.chat_id, member.session_id));
    Ok(true)
}
