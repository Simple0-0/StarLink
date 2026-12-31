//! SQL predicates are assembled from fixed fragments only. After/before are
//! relative positions; the visibility floor and the through bound are absolute.
use crate::{
    error::{Failure, Result},
    store::records::{Member, Message},
};
use rusqlite::{Connection, params_from_iter, types::Value as Sql};
use serde_json::{Value, json};

pub struct Window {
    terms: String,
    params: Vec<Sql>,
}
impl Window {
    pub fn new(chat: i64, floor: i64) -> Self {
        Self {
            terms: "chat_id=? AND event_sequence>=?".to_owned(),
            params: vec![chat.into(), floor.into()],
        }
    }
    pub fn condition(&mut self, sql: &'static str, v: impl Into<Sql>) {
        self.terms.push_str(" AND ");
        self.terms.push_str(sql);
        self.params.push(v.into());
    }
    pub fn for_recipient(&mut self, member: &Member, unread: bool, senders: &[i64]) {
        self.condition("sender_member_id<>?", member.member_id);
        if unread {
            self.condition("event_sequence>?", member.read_through_sequence);
            self.terms.push_str(" AND NOT EXISTS(SELECT 1 FROM chat_member_read_ahead r WHERE r.member_id=? AND r.joined_after_sequence=? AND r.message_id=chat_message.message_id)");
            self.params.extend([
                Sql::Integer(member.member_id),
                Sql::Integer(member.joined_after_sequence),
            ]);
        }
        if !senders.is_empty() {
            self.condition(
                "sender_member_id IN (SELECT value FROM json_each(?))",
                json!(senders).to_string(),
            );
        }
    }
    pub fn filter(&mut self, args: &Value) -> Result<()> {
        for key in ["sender_name", "keyword"] {
            if let Some(value) = args[key].as_str() {
                let s = value.trim();
                if s.is_empty() {
                    return Err(Failure::invalid("Message filters cannot be blank."));
                }
                if key == "sender_name" {
                    self.condition("sender_name=?", s.to_owned());
                } else {
                    self.condition("content_text LIKE ?", format!("%{s}%"));
                }
            }
        }
        Ok(())
    }
    fn select(&self, projection: &str, before: Option<i64>, after: Option<i64>) -> (String, Vec<Sql>) {
        let mut query = format!("SELECT {projection} FROM chat_message WHERE {}", self.terms);
        let mut binds = self.params.clone();
        if let Some(seq) = before {
            query.push_str(" AND event_sequence<?");
            binds.push(seq.into());
        }
        if let Some(seq) = after {
            query.push_str(" AND event_sequence>?");
            binds.push(seq.into());
        }
        (query, binds)
    }
    pub fn page(
        &self,
        db: &Connection,
        before: Option<i64>,
        after: Option<i64>,
        limit: usize,
    ) -> Result<(Vec<Message>, bool)> {
        let forward = after.is_some() && before.is_none();
        let (mut sql, mut values) = self.select("*", before, after);
        sql.push_str(if forward {
            " ORDER BY event_sequence LIMIT ?"
        } else {
            " ORDER BY event_sequence DESC LIMIT ?"
        });
        values.push(Sql::Integer(limit as i64 + 1));
        let mut rows = db
            .prepare_cached(&sql)?
            .query_map(params_from_iter(values), Message::row)?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let more = rows.len() > limit;
        rows.truncate(limit);
        if !forward {
            rows.reverse();
        }
        Ok((rows, more))
    }
    pub fn exists(&self, db: &Connection, before: Option<i64>, after: Option<i64>) -> Result<bool> {
        let (terms, values) = self.select("1", before, after);
        Ok(db
            .prepare_cached(&format!("SELECT EXISTS({terms})"))?
            .query_row(params_from_iter(values), |r| r.get(0))?)
    }
    pub fn count(&self, db: &Connection, after: Option<i64>) -> Result<usize> {
        let (terms, values) = self.select("count(*)", None, after);
        Ok(db
            .prepare_cached(&terms)?
            .query_row(params_from_iter(values), |r| r.get::<_, i64>(0))? as usize)
    }
}
pub fn page_size(v: &Value) -> Result<usize> {
    let n = v["limit"].as_i64().unwrap_or(20);
    if !(1..=100).contains(&n) {
        return Err(Failure::invalid("limit must be between 1 and 100."));
    }
    Ok(n as usize)
}
