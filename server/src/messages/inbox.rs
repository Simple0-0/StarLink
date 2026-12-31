//! A wait is a repeated snapshot of the same selection. No cursor or delivery
//! reservation is taken until a nonempty page is revalidated under the writer.
use super::{
    first_visible, locate,
    read::{self, NEW_FOR_MEMBER},
    views,
    window::{Window, page_size},
};
use crate::{
    App,
    auth::Actor,
    chat::text,
    error::{Failure, Result},
    profile,
    signals::Signal,
    store::{
        Write,
        records::{Chat, Environment, Member, Session},
    },
};
use rusqlite::{Connection, params_from_iter};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    catalog::validate_read,
    wire::{Kind, canonical, now},
};
use std::{
    collections::{BTreeMap, HashMap},
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::sync::broadcast;

struct Query {
    actor: Actor,
    args: Value,
    chats: Vec<(i64, String)>,
    agents: Vec<(i64, String)>,
    anchor: Option<i64>,
    limit: usize,
    wait: bool,
    filtered: bool,
}
fn selection(arg: &Value, kind: Kind) -> Result<Vec<(i64, String)>> {
    if arg.is_null() {
        return Ok(Vec::new());
    }
    let list = arg
        .as_array()
        .filter(|a| (1..=16).contains(&a.len()))
        .ok_or_else(|| Failure::invalid("Supply 1–16 references or omit the field."))?;
    let mut refs = Vec::new();
    for v in list {
        let id = kind.parse(text(v, "id")?)?;
        if refs.iter().any(|(k, _)| *k == id) {
            return Err(Failure::invalid("Duplicate reference."));
        }
        refs.push((id, text(v, "name")?.trim().to_owned()));
    }
    Ok(refs)
}
impl Query {
    fn parse(actor: &Actor, args: Value) -> Result<Self> {
        validate_read(&args)?;
        let chats = selection(&args["chats"], Kind::Chat)?;
        let agents = selection(&args["agents"], Kind::Agent)?;
        let me = actor.session()?.0;
        if agents.iter().any(|v| v.0 == me) {
            return Err(Failure::invalid("Select other collaborators, not yourself."));
        }
        let anchor = args["after_message_id"]
            .as_str()
            .map(|v| Kind::Message.parse(v))
            .transpose()?;
        let filtered = ["sender_name", "keyword"].into_iter().any(|k| !args[k].is_null());
        if filtered
            && ((anchor.is_none() && chats.len() != 1)
                || ["sender_name", "keyword"]
                    .iter()
                    .any(|k| args[*k].as_str().is_some_and(|v| v.trim().is_empty())))
        {
            return Err(Failure::invalid(
                "Non-blank keyword or sender_name requires one explicit chat or an anchor.",
            ));
        }
        let limit = page_size(&args)?;
        let wait = args["wait"].as_bool().unwrap_or(false);
        if !args["timeout_seconds"].is_null()
            && (!wait || args["timeout_seconds"].as_i64().is_none_or(|i| i <= 0))
        {
            return Err(Failure::invalid(
                "timeout_seconds requires wait=true and a positive whole number of seconds.",
            ));
        }
        Ok(Self {
            actor: actor.clone(),
            args,
            chats,
            agents,
            anchor,
            limit,
            wait,
            filtered,
        })
    }
    fn counted(&self) -> bool {
        !self.filtered && self.anchor.is_none()
    }
}

#[derive(Default, Clone)]
struct Observation {
    started: bool,
    checked_expiry: Option<i64>,
    epochs: HashMap<i64, (i64, i64)>,
    initial: HashMap<(i64, i64), i64>,
}
impl Observation {
    fn consistent(&mut self, m: &Member) -> bool {
        let epoch = (m.member_id, m.joined_after_sequence);
        *self.epochs.entry(m.chat_id).or_insert(epoch) == epoch
    }
}
struct Target {
    member: Member,
    latest: i64,
    status: String,
    peers: Vec<(i64, i64)>,
}
impl Target {
    fn senders(&self) -> Vec<i64> {
        self.peers.iter().map(|p| p.1).collect()
    }
    fn epoch(&self) -> (i64, i64) {
        (self.member.member_id, self.member.joined_after_sequence)
    }
}

#[derive(Default)]
struct Scope {
    targets: BTreeMap<i64, Target>,
    changes: Vec<Value>,
    after: Option<i64>,
}
fn resolve(db: &Connection, q: &Query, tracking: &mut Observation) -> Result<Scope> {
    let mut scope = Scope::default();
    if let Some(id) = q.anchor {
        let (c, m, msg) = locate(db, &q.actor, id, None)?;
        if !tracking.consistent(&m) {
            return Err(Failure::denied("Original participation expired."));
        }
        scope.after = Some(msg.event_sequence);
        scope.targets.insert(
            c.chat_id,
            Target {
                member: m,
                latest: c.event_sequence,
                status: c.status,
                peers: vec![],
            },
        );
        return Ok(scope);
    }
    let sid = q.actor.session()?.0;
    let mut args = vec![];
    let (selection, peers) = if q.agents.is_empty() {
        ("", "")
    } else {
        args.push(json!(q.agents.iter().map(|p| p.0).collect::<Vec<_>>()));
        (
            ",peer.session_id peer_id,peer.member_id sender_id",
            "LEFT JOIN chat_member peer ON peer.chat_id=m.chat_id
             AND peer.session_id IN (SELECT value FROM json_each(?))
             AND (peer.status='active' OR (c.chat_kind='direct' AND c.status='closed'))",
        )
    };
    let mut sql = format!(
        "SELECT m.*,c.status AS chat_status,c.event_sequence AS latest{selection}
         FROM chat_member m JOIN chat c ON c.chat_id=m.chat_id
         {peers}
         WHERE m.session_id=? AND m.status='active' AND c.status IN ('active','closed')"
    );
    args.push(json!(sid));
    if !q.chats.is_empty() {
        sql.push_str(" AND m.chat_id IN (SELECT value FROM json_each(?))");
        args.push(json!(q.chats.iter().map(|p| p.0).collect::<Vec<_>>()));
    }
    sql.push_str(" ORDER BY m.chat_id");
    let mut stmt = db.prepare_cached(&sql)?;
    let mut cursor = stmt.query(params_from_iter(args))?;
    while let Some(row) = cursor.next()? {
        let id = row.get("chat_id")?;
        let target = match scope.targets.entry(id) {
            std::collections::btree_map::Entry::Vacant(v) => v.insert(Target {
                member: Member::row(row)?,
                latest: row.get("latest")?,
                status: row.get("chat_status")?,
                peers: vec![],
            }),
            std::collections::btree_map::Entry::Occupied(v) => v.into_mut(),
        };
        if !q.agents.is_empty()
            && let Some(peer) = row.get::<_, Option<i64>>("peer_id")?
        {
            target.peers.push((peer, row.get("sender_id")?));
        }
    }
    for (cid, title) in &q.chats {
        let accessible = if let Some(t) = scope.targets.get(cid) {
            Chat::get(db, *cid)?.title(db)?.trim() == title && tracking.consistent(&t.member)
        } else {
            false
        };
        if !accessible {
            if !tracking.started {
                return Err(Failure::missing("Chat not found or not accessible."));
            }
            scope.targets.remove(cid);
            scope
                .changes
                .push(json!({ "id": Kind::Chat.id(*cid), "status": "inaccessible" }));
        }
    }
    if !q.agents.is_empty() {
        scope.targets.retain(|_, t| !t.peers.is_empty());
    }
    if scope.targets.is_empty() && !scope.changes.is_empty() {
        return Err(Failure::denied("Original participation expired or inaccessible."));
    }
    for (aid, name) in &q.agents {
        let shared = scope
            .targets
            .values()
            .any(|t| t.peers.iter().any(|(sid, _)| sid == aid));
        if !shared || Session::find(db, *aid)?.is_none_or(|s| s.name.trim() != name) {
            if !tracking.started {
                return Err(Failure::missing("Collaborator not found in the selected chats."));
            }
            scope
                .changes
                .push(json!({ "id": Kind::Agent.id(*aid), "status": "inaccessible" }));
            scope.targets.retain(|_, t| {
                t.peers.retain(|p| p.0 != *aid);
                !t.peers.is_empty()
            });
        }
    }
    if !q.agents.is_empty() && scope.targets.is_empty() {
        return Err(Failure::denied("Selected collaboration is no longer available."));
    }
    Ok(scope)
}

impl Scope {
    fn query_members(&self) -> (Vec<i64>, Vec<i64>) {
        let mut members = vec![];
        let mut senders = vec![];
        for t in self
            .targets
            .values()
            .filter(|t| t.latest > t.member.read_through_sequence)
        {
            members.push(t.member.member_id);
            senders.extend(t.peers.iter().map(|p| p.1));
        }
        (members, senders)
    }
    fn ready(&self, db: &Connection, q: &Query) -> Result<Vec<i64>> {
        if !q.counted() {
            return Ok(self.targets.keys().copied().collect());
        }
        let (members, senders) = self.query_members();
        if members.is_empty() {
            return Ok(vec![]);
        }
        let extra = if senders.is_empty() {
            ""
        } else {
            "AND x.sender_member_id IN (SELECT value FROM json_each(?3))"
        };
        let sql = format!(
            "SELECT m.chat_id FROM chat_member m JOIN chat_message first_msg
            ON first_msg.message_id=( SELECT x.message_id
            FROM chat_message x WHERE {NEW_FOR_MEMBER} {extra}
            ORDER BY x.event_sequence LIMIT 1) WHERE m.member_id IN (SELECT value
            FROM json_each(?1)) ORDER BY first_msg.sent_at_ms,first_msg.message_id
            LIMIT ?2"
        );
        let mut binds = vec![json!(members), json!(q.limit)];
        if !senders.is_empty() {
            binds.push(json!(senders));
        }
        Ok(db
            .prepare_cached(&sql)?
            .query_map(params_from_iter(binds), |r| r.get(0))?
            .collect::<rusqlite::Result<_>>()?)
    }
    fn remaining(&self, db: &Connection) -> Result<i64> {
        let (members, senders) = self.query_members();
        if members.is_empty() {
            return Ok(0);
        }
        let extra = if senders.is_empty() {
            ""
        } else {
            "AND x.sender_member_id IN (SELECT value FROM json_each(?2))"
        };
        let sql = format!(
            "SELECT coalesce(sum((SELECT count(*) FROM chat_message x
            WHERE {NEW_FOR_MEMBER} {extra})),0) FROM chat_member m
            WHERE m.member_id IN (SELECT value FROM json_each(?1))"
        );
        let mut binds = vec![json!(members)];
        if !senders.is_empty() {
            binds.push(json!(senders));
        }
        Ok(db
            .prepare_cached(&sql)?
            .query_row(params_from_iter(binds), |r| r.get(0))?)
    }
    fn consumed(&self, db: &Connection, q: &Query, state: &Observation) -> Result<bool> {
        if self.after.is_some() {
            return Ok(false);
        }
        for t in self.targets.values() {
            let m = &t.member;
            let start = state.initial[&t.epoch()];
            if t.latest > start {
                let mut window = Window::new(m.chat_id, m.joined_after_sequence + 1);
                window.for_recipient(m, false, &t.senders());
                window.filter(&q.args)?;
                if window.exists(db, None, Some(start))? {
                    return Ok(true);
                }
            }
        }
        Ok(false)
    }
}

struct Page {
    chat: Chat,
    reference: Value,
    items: Vec<Value>,
    ids: Vec<i64>,
    more: bool,
    after: i64,
}
impl Page {
    fn view(&self, anchored: bool) -> Value {
        let mut out = json!({ "chat": self.reference, "messages": self.items });
        if self.chat.status == "closed" {
            out["status"] = "closed".into();
        }
        if self.more
            && anchored
            && let Some(id) = self.ids.last()
        {
            out["next_after_message_id"] = Kind::Message.id(*id).into();
        }
        out
    }
}
fn cost(v: &Value) -> i64 {
    canonical(v).chars().count() as i64 + 1
}

fn collect(
    db: &Connection,
    q: &Query,
    scope: &Scope,
    mut ready: Vec<i64>,
    mut chars: i64,
) -> Result<Vec<Page>> {
    let mut pages: Vec<Page> = vec![];
    let mut remain = q.limit;
    let anchored = scope.after.is_some();
    if anchored {
        chars -= r#","next_after_message_id":"msg_9223372036854775807""#.len() as i64;
    }
    while !ready.is_empty() && remain > 0 {
        let mut again = Vec::new();
        let quota = if pages.is_empty() && ready.len() > 1 {
            1
        } else {
            (remain / ready.len()).max(1)
        };
        for cid in ready {
            if remain == 0 {
                break;
            }
            let target = &scope.targets[&cid];
            let m = &target.member;
            let index = pages.iter().position(|p| p.chat.chat_id == cid);
            let chat = Chat::get(db, cid)?;
            let minimum = first_visible(&chat, m);
            let mut filter = Window::new(cid, minimum);
            filter.for_recipient(m, !anchored, &target.senders());
            filter.filter(&q.args)?;
            let after = index
                .map(|i| pages[i].after)
                .or(scope.after)
                .unwrap_or(m.read_through_sequence);
            let (rows, more) = filter.page(db, None, Some(after), quota.min(remain))?;
            if rows.is_empty() {
                continue;
            }
            let page = if let Some(i) = index {
                &mut pages[i]
            } else {
                let page = Page {
                    reference: chat.reference(db)?,
                    chat,
                    items: vec![],
                    ids: vec![],
                    more: false,
                    after,
                };
                chars -= cost(&page.view(false));
                pages.push(page);
                pages.last_mut().unwrap()
            };
            let projected = views(db, &rows, minimum, false)?;
            let mut cut = false;
            for (msg, view) in rows.iter().zip(projected) {
                let price = cost(&view);
                if price > chars && remain != q.limit {
                    cut = true;
                    break;
                }
                page.items.push(view);
                page.ids.push(msg.message_id);
                page.after = msg.event_sequence;
                remain -= 1;
                chars -= price;
            }
            page.more = cut || more;
            if more && !cut {
                again.push(cid);
            }
        }
        ready = again;
    }
    pages.retain(|p| !p.ids.is_empty());
    Ok(pages)
}
fn introduction(db: &Connection, sid: i64) -> Result<Option<Value>> {
    let s = Session::get(db, sid)?;
    let e = Environment::get(db, s.agent_id)?;
    if e.wakeup_mode != "pull_only" {
        return Ok(None);
    }
    Ok(profile::pending(&s, &e).map(|v| profile::introduction(&s, &v)))
}

struct Batch {
    scope: Scope,
    pages: Vec<Page>,
    result: Value,
}
fn preview(db: &Connection, q: &Query, state: &mut Observation, done: bool) -> Result<Option<Batch>> {
    state.checked_expiry = q.actor.checked_expiry(db, now())?;
    let scope = resolve(db, q, state)?;
    let started = std::mem::replace(&mut state.started, true);
    for target in scope.targets.values() {
        state.initial.entry(target.epoch()).or_insert(target.latest);
    }
    let ready = scope.ready(db, q)?;
    let intro = if ready.is_empty() {
        None
    } else {
        introduction(db, q.actor.session()?.0)?
    };
    let mut changed = scope.changes.clone();
    let closing = !q.chats.is_empty()
        || q.anchor.is_some()
        || !q.agents.is_empty() && scope.targets.values().all(|t| t.status == "closed");
    let closed = scope
        .targets
        .iter()
        .filter(|(_, t)| closing && t.status == "closed")
        .map(|(&cid, _)| (cid, json!({ "id": Kind::Chat.id(cid), "status": "closed" })))
        .collect::<Vec<_>>();
    let mut envelope = json!({ "outcome": "messages", "chats": [] });
    if let Some(v) = intro.as_ref() {
        envelope["agent_context"] = v.clone();
    }
    if q.counted() {
        envelope["remaining_unread"] = i64::MAX.into();
    }
    if q.wait {
        envelope["waited_seconds"] = i64::MAX.into();
    }
    if !closed.is_empty() || !changed.is_empty() {
        envelope["changes"] = json!(
            changed
                .iter()
                .chain(closed.iter().map(|p| &p.1))
                .collect::<Vec<_>>()
        );
    }
    let pages = collect(db, q, &scope, ready, 200001 - cost(&envelope))?;
    changed.extend(
        closed
            .into_iter()
            .filter(|(cid, _)| !pages.iter().any(|p| p.chat.chat_id == *cid))
            .map(|p| p.1),
    );
    let outcome = if !pages.is_empty() {
        "messages"
    } else if !changed.is_empty() {
        "scope_changed"
    } else if q.wait && started && scope.consumed(db, q, state)? {
        "received_elsewhere"
    } else if !done {
        return Ok(None);
    } else if q.wait {
        "timeout"
    } else {
        "empty"
    };
    let mut result = json!({
        "outcome": outcome,
        "chats": pages.iter().map(|p|p.view(q.anchor.is_some())).collect::<Vec<_>>()
    });
    if !changed.is_empty() {
        result["changes"] = changed.into();
    }
    if !pages.is_empty() {
        if let Some(v) = intro {
            result["agent_context"] = v;
        }
    } else if q.counted() {
        result["remaining_unread"] = 0.into();
    }
    Ok(Some(Batch { scope, pages, result }))
}

fn commit(w: &mut Write<'_>, q: &Query, state: &mut Observation, mut batch: Batch) -> Result<Option<Value>> {
    q.actor.recheck(w, w.at)?;
    if introduction(w, q.actor.session()?.0)?.as_ref() != batch.result.get("agent_context") {
        return Ok(None);
    }
    let current = resolve(w, q, state)?;
    if current.changes != batch.scope.changes {
        return Ok(None);
    }
    // Validate the entire read set before advancing any member.
    for p in &batch.pages {
        let cid = p.chat.chat_id;
        let Some(live) = current.targets.get(&cid) else {
            return Ok(None);
        };
        let old = &batch.scope.targets[&cid];
        if live.member != old.member || live.peers != old.peers || live.status != old.status {
            return Ok(None);
        }
        let chat = Chat::get(w, cid)?;
        if chat.reference(w)? != p.reference || chat.history_visibility != p.chat.history_visibility {
            return Ok(None);
        }
    }
    for p in &batch.pages {
        read::record(w, &current.targets[&p.chat.chat_id].member, &p.ids)?;
    }
    if q.counted() {
        batch.result["remaining_unread"] = current.remaining(w)?.into();
    }
    if batch.result.get("agent_context").is_some() {
        let s = Session::get(w, q.actor.session()?.0)?;
        let e = Environment::get(w, s.agent_id)?;
        profile::present(w, &s, &e, &mut batch.result)?;
    }
    Ok(Some(batch.result))
}

async fn attempt(app: &App, q: &Arc<Query>, state: &mut Observation, done: bool) -> Result<Option<Value>> {
    for _ in 0..4 {
        let mut next = std::mem::take(state);
        let read = q.clone();
        let context = app.clone();
        let (observed, result) = app
            .db
            .read(move |db| {
                let mut batch = preview(db, &read, &mut next, done)?;
                if let Some(b) = &mut batch
                    && b.pages.is_empty()
                    && b.result.get("changes").is_none()
                    && b.scope.targets.len() == 1
                    && (!read.chats.is_empty() || read.anchor.is_some() || !read.agents.is_empty())
                    && let Some(cid) = b.scope.targets.keys().next()
                    && let Some(activity) =
                        crate::activity::direct_peer(&context, db, *cid, read.actor.session()?.0)?
                {
                    b.result["peer_activity"] = json!(activity);
                }
                Ok((next, batch))
            })
            .await?;
        *state = observed;
        let Some(batch) = result else {
            return Ok(None);
        };
        if batch.pages.is_empty() {
            return Ok(Some(batch.result));
        }
        if app.stop.is_cancelled() {
            return Err(Failure::closing());
        }
        let query = q.clone();
        let mut snapshot = state.clone();
        if let Some(out) = app
            .db
            .write(move |w| commit(w, &query, &mut snapshot, batch))
            .await?
        {
            return Ok(Some(out));
        }
    }
    Err(Failure::conflict("Concurrent inbox change. Retry the read."))
}
fn waited(mut value: Value, start: Instant) -> Value {
    value["waited_seconds"] = json!((start.elapsed().as_secs_f64() * 1000.).round() / 1000.);
    value
}
pub async fn incoming(app: &App, caller: &Actor, args: Value) -> Result<Value> {
    let start = Instant::now();
    let q = Arc::new(Query::parse(caller, args)?);
    let mut state = Observation::default();
    let duration = q.args["timeout_seconds"].as_u64().map(Duration::from_secs);
    if let Some(out) = attempt(app, &q, &mut state, !q.wait).await? {
        return Ok(if q.wait { waited(out, start) } else { out });
    }
    let _slot = app.waiters.try_acquire().map_err(|_| {
        Failure::new(Code::RuntimeBusy, "Message wait capacity reached.")
            .details(json!({ "retryable": true }))
    })?;
    let mut rx = app.db.subscribe();
    let me = caller.session()?.0;
    loop {
        if app.stop.is_cancelled() {
            return Err(Failure::closing());
        }
        let done = duration.is_some_and(|d| start.elapsed() >= d);
        if let Some(out) = attempt(app, &q, &mut state, done).await? {
            return Ok(waited(out, start));
        }
        let mut until = Duration::from_millis(
            1500 + u64::from(
                std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap_or_default()
                    .subsec_nanos()
                    % 501,
            ),
        );
        if let Some(d) = duration {
            until = until.min(d.saturating_sub(start.elapsed()));
        }
        if let Some(expires) = state.checked_expiry {
            until = until.min(Duration::from_millis((expires - now()).max(0) as u64));
        }
        let scoped =
            |chat: i64| (q.chats.is_empty() && q.anchor.is_none()) || state.epochs.contains_key(&chat);
        let wake = tokio::time::sleep(until);
        tokio::pin!(wake);
        loop {
            tokio::select! {
                _ = app.stop.cancelled() => return Err(Failure::closing()),
                _ = &mut wake => break,
                event = rx.recv() => match event {
                    Ok(Signal::Posted {chat, sender, recipients}) => {
                        let matches = scoped(chat)
                            && (q.agents.is_empty() || q.agents.iter().any(|p| p.0 == sender));
                        if matches && recipients.contains(&me) { break; }
                    }
                    Ok(Signal::TicketsRevoked(ids)) if caller.ticket().is_some_and(|id| ids.iter().any(|k| k == id)) => break,
                    Ok(Signal::Read(c, sid)) if sid == me && scoped(c) => break,
                    Ok(Signal::Chat(c) | Signal::ChatDirectory(c)) if scoped(c) => break,
                    Ok(Signal::Invalidate | Signal::Directory) => break,
                    Err(broadcast::error::RecvError::Lagged(_)) => break,
                    Err(broadcast::error::RecvError::Closed) => return Err(Failure::closing()),
                    _ => {}
                }
            }
        }
    }
}
