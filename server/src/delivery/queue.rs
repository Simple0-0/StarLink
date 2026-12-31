use super::{
    page::{self, Payload},
    settlement,
};
use crate::{
    App,
    error::{Failure, Result},
    messages::read,
    signals::Signal,
    store::{
        Write,
        records::{Chat, Dispatch, Environment, Member, Session},
    },
};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::json;
use starlink_domain::{
    Code,
    wire::{SessionId, canonical, random_id},
};
use starlink_runtime::{DriverKind, Input, Timing};
use std::collections::HashSet;
pub const LEASE_MS: i64 = 60_000;
const HEADS: &str = include_str!("../../protocol/dispatch-heads.sql");

pub type Cursor = (i64, i64);
pub struct Candidates {
    pub items: Vec<(Cursor, Dispatch)>,
    pub next_ms: Option<i64>,
}

pub fn candidates(
    db: &Connection,
    at: i64,
    after: Cursor,
    limit: usize,
    scope: &super::ownership::Scan,
) -> Result<Candidates> {
    let empty = || Candidates {
        items: vec![],
        next_ms: None,
    };
    if limit == 0 {
        return Ok(empty());
    }
    let has_work = db
        .prepare_cached(
            "SELECT EXISTS(SELECT 1 FROM delivery_task d
            JOIN agent_session s ON s.session_id=d.target_session_id
            JOIN registered_agent a ON a.agent_id=s.agent_id
            WHERE d.status IN ('pending','retry_wait')
            AND (a.wakeup_mode='http_push' OR (? AND a.wakeup_mode='sdk_driver')))",
        )?
        .query_row([scope.managed], |r| r.get::<_, bool>(0))?;
    if !has_work {
        return Ok(empty());
    }
    let select = format!("{HEADS}, ready AS (
        SELECT *,row_number() OVER (PARTITION BY target_session_id ORDER BY batch_end_sequence IS NULL,created_at_ms,coalesce(from_sequence,0),delivery_id) AS round
        FROM heads WHERE available_at_ms IS NULL OR available_at_ms<=?1)
        SELECT * FROM ready ORDER BY CASE WHEN (round,target_session_id)>(?2,?3) THEN 0 ELSE 1 END,round,target_session_id LIMIT 500");
    let mut stmt = db.prepare_cached(&select)?;
    let mut rows = stmt.query(params![
        at,
        after.0,
        after.1,
        scope.managed,
        scope.blocked,
        scope.links
    ])?;
    let mut items = vec![];
    let mut targets = HashSet::new();
    while let Some(row) = rows.next()? {
        let id = row.get("target_session_id")?;
        if !targets.insert(id) {
            continue;
        }
        items.push(((row.get("round")?, id), Dispatch::row(row)?));
        if items.len() >= limit {
            break;
        }
    }
    let next_ms = if items.is_empty() {
        db.prepare_cached(&format!(
            "{HEADS} SELECT min(available_at_ms) FROM heads WHERE available_at_ms>?1"
        ))?
        .query_row(
            params![at, after.0, after.1, scope.managed, scope.blocked, scope.links],
            |r| r.get(0),
        )?
    } else {
        None
    };
    Ok(Candidates { items, next_ms })
}

pub(super) fn cancel(w: &mut Write<'_>, d: &Dispatch, why: &str) -> Result<()> {
    if w.execute(
        "UPDATE delivery_task SET
        status='cancelled',claimed_by_worker_id=NULL,lease_expires_at_ms=NULL,available_at_ms=NULL,
        last_error=?,version=version+1,updated_at_ms=?
        WHERE delivery_id=? AND version=? AND status IN ('pending','retry_wait','claimed')",
        params![why, w.at, d.delivery_id, d.version],
    )? != 1
    {
        return Err(Failure::conflict("Delivery version changed."));
    }
    w.notify(Signal::Delivery(d.chat_id));
    Ok(())
}
pub fn invalid() -> Failure {
    Failure::store("Invalid delivery record.")
}
pub fn ids(d: &Dispatch) -> Result<Vec<i64>> {
    Ok(serde_json::from_value(
        d.frozen_message_ids.clone().ok_or_else(invalid)?,
    )?)
}

fn replace_if_read(w: &mut Write<'_>, d: &Dispatch, m: &Member) -> Result<bool> {
    if d.dispatch_history != "none" || d.frozen_message_ids.is_none() {
        return Ok(false);
    }
    let frozen = ids(d)?;
    let remaining = read::unread(w, m, &frozen)?;
    if remaining.iter().map(|v| v.0).eq(frozen) {
        return Ok(false);
    }
    if remaining.is_empty() {
        cancel(w, d, "already_read_before_dispatch")?;
        return Ok(true);
    }
    cancel(w, d, "superseded_by_partial_read")?;
    let new_ids = remaining.iter().map(|p| p.0).collect::<Vec<_>>();
    let attempts = (d.attempts - i64::from(d.status == "claimed")).max(0);
    w.execute(
        "INSERT INTO
            delivery_task(delivery_id,delivery_kind,delivery_timing,chat_id,target_session_id,target_member_id,joined_after_sequence,
            from_sequence,through_sequence,batch_origin_sequence,batch_end_sequence,frozen_end_sequence,frozen_page_index,frozen_total_pages,frozen_has_more_pages,
            frozen_message_ids_json,status,dispatch_history,attempts,max_attempts,available_at_ms,last_error,created_at_ms,updated_at_ms)
            VALUES(?,'chat_messages',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'none',?,?,?,?,?,?)",
        params![
            random_id("dlv_", 12)?,
            d.delivery_timing,
            d.chat_id,
            d.target_session_id,
            d.target_member_id,
            d.joined_after_sequence,
            remaining[0].1,
            d.through_sequence,
            d.batch_origin_sequence,
            d.batch_end_sequence,
            remaining.last().unwrap().1,
            d.frozen_page_index,
            d.frozen_total_pages,
            d.frozen_has_more_pages,
            canonical(&json!(new_ids)),
            if attempts == 0 { "pending" } else { "retry_wait" },
            attempts,
            d.max_attempts,
            d.available_at_ms,
            d.last_error,
            d.created_at_ms,
            w.at
        ],
    )?;
    Ok(true)
}

pub fn recipient(db: &Connection, d: &Dispatch) -> Result<Option<(Member, i64)>> {
    Ok(db
        .prepare_cached(
            "SELECT m.*,s.delivered_through_sequence FROM chat_member m
            JOIN member_delivery_state s USING(member_id,joined_after_sequence)
            WHERE m.chat_id=? AND m.member_id=? AND m.joined_after_sequence=?
            AND m.session_id=? AND s.session_id=m.session_id
            AND s.chat_id=m.chat_id AND m.status='active'
            AND s.binding_status='active'",
        )?
        .query_row(
            params![
                d.chat_id,
                d.target_member_id,
                d.joined_after_sequence,
                d.target_session_id
            ],
            |r| Ok((Member::row(r)?, r.get("delivered_through_sequence")?)),
        )
        .optional()?)
}
fn floor(db: &Connection, d: &Dispatch, m: &Member, delivered: i64) -> Result<i64> {
    let prior = if d.batch_end_sequence.is_some() {
        d.from_sequence.ok_or_else(invalid)? - 1
    } else {
        db.prepare_cached(
            "SELECT coalesce(max(frozen_end_sequence),0)
            FROM delivery_task WHERE chat_id=? AND target_member_id=?
            AND joined_after_sequence=? AND delivery_kind='chat_messages'
            AND status<>'cancelled'",
        )?
        .query_row(params![d.chat_id, m.member_id, m.joined_after_sequence], |r| {
            r.get(0)
        })?
    };
    Ok(prior.max(delivered).max(m.read_through_sequence))
}
fn eligibility(db: &Connection, d: &Dispatch) -> Result<Option<&'static str>> {
    if let Some(cid) = d.chat_id
        && !db
            .prepare_cached(
                "SELECT EXISTS(SELECT 1 FROM chat WHERE chat_id=?
                AND status='active')",
            )?
            .query_row([cid], |r| r.get::<_, bool>(0))?
    {
        return Ok(Some("chat_not_active"));
    }
    let reason = match d.delivery_kind.as_str() {
        "chat_messages" => {
            if recipient(db, d)?.is_none() {
                Some("participation_epoch_expired")
            } else {
                None
            }
        }
        "group_invitation" => {
            let pending = db.query_row(
                "SELECT EXISTS(SELECT 1 FROM chat_invitation
                    WHERE invitation_id=? AND chat_id=? AND target_session_id=?
                    AND status='pending')",
                params![d.target_invitation_id, d.chat_id, d.target_session_id],
                |r| r.get::<_, bool>(0),
            )?;
            (!pending).then_some("invitation_not_pending")
        }
        "approval_result" => {
            let eligible = db.query_row(
                "SELECT EXISTS(SELECT 1 FROM approval_request
                    WHERE request_id=? AND requester_session_id=?
                    AND status IN ('approved','rejected','expired'))",
                params![d.approval_request_id, d.target_session_id],
                |r| r.get::<_, bool>(0),
            )?;
            (!eligible).then_some("approval_not_terminal")
        }
        _ => return Err(invalid()),
    };
    Ok(reason)
}
struct ColdCheck {
    session: i64,
    env: Environment,
    native_id: String,
    workspace: String,
}
impl ColdCheck {
    async fn run(&self, app: &App) -> Result<()> {
        let host = crate::registry::native::Host::open(app, &self.env)?;
        host.driver
            .check_ownership(host.target(), &self.native_id, &self.workspace)
            .await?;
        Ok(())
    }
}
pub struct Plan {
    check: Option<ColdCheck>,
    verified: bool,
    id: String,
    version: i64,
    session_version: i64,
    env_version: i64,
    position: Option<(i64, i64)>,
    body: Result<Option<Payload>>,
}
pub fn preview(db: &Connection, d: Dispatch) -> Result<Plan> {
    let session = Session::get(db, d.target_session_id)?;
    let env = Environment::get(db, session.agent_id)?;
    let target = if d.delivery_kind == "chat_messages" {
        recipient(db, &d)?
    } else {
        None
    };
    let bounds = if let Some((m, through)) = target.as_ref() {
        Some((m, floor(db, &d, m, *through)?))
    } else {
        None
    };
    let body = if eligibility(db, &d)?.is_some() {
        Ok(None)
    } else {
        page::prepare(db, &d, &session, &env, bounds)
    };
    let at = starlink_domain::wire::now();
    let cold = matches!(body, Ok(Some(_)))
        && env.wakeup_mode == "sdk_driver"
        && session.status == "active"
        && env.status == "active"
        && session.external_session_id.is_some()
        && session.active_lease_expires_at_ms.is_none_or(|until| until <= at)
        && !super::ownership::running(db, session.session_id, at)?;
    let check = if cold {
        Some(ColdCheck {
            session: session.session_id,
            env: env.clone(),
            native_id: session.external_session_id.clone().ok_or_else(invalid)?,
            workspace: session.workspace_root.clone().ok_or_else(invalid)?,
        })
    } else {
        None
    };
    Ok(Plan {
        check,
        verified: false,
        id: d.delivery_id,
        version: d.version,
        session_version: session.version,
        env_version: env.version,
        position: bounds.map(|(m, pos)| (m.version, pos)),
        body,
    })
}
impl Plan {
    pub fn probe_session(&self) -> Option<i64> {
        self.check.as_ref().map(|v| v.session)
    }
    pub async fn verify(&mut self, app: &App) -> Result<()> {
        let Some(check) = self.check.as_ref() else {
            return Ok(());
        };
        match check.run(app).await {
            Ok(()) => self.verified = true,
            Err(error) if matches!(error.code, Code::DispatchYielded | Code::RuntimeBusy) => {
                return Err(error);
            }
            Err(error) => self.body = Err(error),
        }
        Ok(())
    }
}
pub struct Claimed {
    pub task: Dispatch,
    pub input: Input,
    pub session: Session,
    pub env: Environment,
    pub body: Payload,
    pub native: Option<super::ownership::Reservation>,
}
pub fn claim(w: &mut Write<'_>, worker: &str, plan: Plan, app: &App) -> Result<Option<Claimed>> {
    let Some(task) = Dispatch::find(w, &plan.id)? else {
        return Ok(None);
    };
    if task.version != plan.version
        || !matches!(task.status.as_str(), "pending" | "retry_wait")
        || task.available_at_ms.is_some_and(|t| t > w.at)
    {
        return Ok(None);
    }
    let s = Session::get(w, task.target_session_id)?;
    let e = Environment::get(w, s.agent_id)?;
    let managed = e.wakeup_mode == "sdk_driver";
    if managed && !app.settings.options.managed()
        || !managed && (e.wakeup_mode != "http_push" || e.driver_kind != "http_push")
    {
        return Ok(None);
    }
    if s.status != "active" || e.status != "active" {
        cancel(w, &task, "agent_not_push_enabled")?;
        return Ok(None);
    }
    if e.version != plan.env_version || s.version != plan.session_version {
        return Ok(None);
    }
    if let Some(reason) = eligibility(w, &task)? {
        cancel(w, &task, reason)?;
        return Ok(None);
    }
    let busy = !managed
        && w.query_row::<bool, _, _>(
            "SELECT EXISTS(SELECT 1 FROM delivery_task
        WHERE target_session_id=?1 AND status='claimed') OR EXISTS(SELECT 1
        FROM session_runtime_lease WHERE session_id=?1
        AND lease_expires_at_ms>?2)",
            params![s.session_id, w.at],
            |r| r.get::<_, bool>(0),
        )?;
    if busy {
        return Ok(None);
    }
    // Probe the same queue under the writer to prevent overtaking an earlier
    // pending head materialized between projection and claim.
    let first: String = w.query_row(
        "SELECT delivery_id FROM delivery_task WHERE target_session_id=?1
            AND delivery_kind=?2 AND chat_id IS ?3 AND approval_request_id IS ?4
            AND status IN ('pending','retry_wait') ORDER BY batch_end_sequence IS
            NULL,coalesce(batch_origin_sequence,from_sequence,0),coalesce(from_sequence,0),coalesce(through_sequence,0),created_at_ms,delivery_id
            LIMIT 1",
        params![
            s.session_id,
            task.delivery_kind,
            task.chat_id,
            task.approval_request_id
        ],
        |r| r.get(0),
    )?;
    if first != task.delivery_id {
        return Ok(None);
    }
    if let Some((m, delivered)) = recipient(w, &task)? {
        if replace_if_read(w, &task, &m)? {
            return Ok(None);
        }
        if task.frozen_message_ids.is_none()
            && Some((m.version, floor(w, &task, &m, delivered)?)) != plan.position
        {
            return Ok(None);
        }
    }
    let body = match plan.body {
        Ok(Some(body)) => body,
        Ok(None) => {
            cancel(w, &task, "already_delivered_or_read")?;
            return Ok(None);
        }
        Err(error) => {
            settlement::reject_page(w, &task, &error)?;
            return Ok(None);
        }
    };
    if !same_source(w, &task, &s, &e, &body)? {
        return Ok(None);
    }
    if managed
        && !plan.verified
        && s.external_session_id.is_some()
        && s.active_lease_expires_at_ms.is_none_or(|expiry| expiry <= w.at)
        && !super::ownership::running(w, s.session_id, w.at)?
    {
        // Losing a warm generation does not authorize a blind cold launch.
        return Ok(None);
    }
    let native = if managed {
        match super::ownership::reserve(w, app, worker, &s, &e, &task, body.timing) {
            Ok(Some(r)) => Some(r),
            Ok(None) => return Ok(None),
            Err(e)
                if matches!(
                    e.code,
                    Code::PermissionDenied | Code::InvalidArgument | Code::ManagedExecutionUnavailable
                ) =>
            {
                settlement::reject_page(w, &task, &e)?;
                return Ok(None);
            }
            Err(e) => return Err(e),
        }
    } else {
        None
    };
    let page = body.page.as_ref();
    if task.frozen_message_ids.is_none()
        && let Some(page) = page
        && page.more
    {
        w.execute(
            "INSERT INTO
                delivery_task(delivery_id,delivery_kind,delivery_timing,chat_id,target_session_id,target_member_id,joined_after_sequence,
                from_sequence,through_sequence,batch_origin_sequence,batch_end_sequence,frozen_page_index,frozen_total_pages,status,dispatch_history,created_at_ms,updated_at_ms)
                VALUES (?,'chat_messages',?,?,?,?,?,?,?,?,?,?,?,'pending','none',?,?)",
            params![
                random_id("dlv_", 12)?,
                if page.later { "later" } else { "next" },
                task.chat_id,
                task.target_session_id,
                task.target_member_id,
                task.joined_after_sequence,
                page.frozen_end + 1,
                page.end,
                page.origin,
                page.end,
                page.index + 1,
                page.total,
                w.at,
                w.at
            ],
        )?;
    }
    let uid = match &task.input_uuid {
        Some(previous) if !managed => previous.clone(),
        _ => random_id("in_", 12)?,
    };
    let d = w.query_row(
        "UPDATE delivery_task SET
            status='claimed',claimed_by_worker_id=?,claimed_by_runtime_id=?,
            input_uuid=?,lease_expires_at_ms=?,attempts=attempts+1,available_at_ms=NULL,dispatch_phase='not_started',dispatch_started_at_ms=NULL,
            delivery_timing=?,batch_origin_sequence=?,batch_end_sequence=?,frozen_end_sequence=?,frozen_page_index=?,frozen_total_pages=?,
            frozen_has_more_pages=?,frozen_message_ids_json=?,version=version+1,updated_at_ms=?
            WHERE delivery_id=? AND status IN ('pending','retry_wait')
            AND version=? RETURNING *",
        params![
            worker,
            native.as_ref().map(|r|&r.owner.runtime.instance),
            uid,
            w.at + LEASE_MS,
            if body.timing == Timing::Later {
                "later"
            } else {
                "next"
            },
            page.map(|p| p.origin),
            page.map(|p| p.end),
            page.map(|p| p.frozen_end),
            page.map(|p| p.index),
            page.and_then(|p| p.total),
            page.is_some_and(|p| p.more),
            page.map(|p| canonical(&json!(p.ids))),
            w.at,
            task.delivery_id,
            task.version
        ],
        Dispatch::row,
    )?;
    let input = Input {
        subject: SessionId(s.session_id),
        delivery_id: d.delivery_id.clone(),
        input_id: uid,
        runtime: native.as_ref().map(|r| r.owner.runtime.clone()),
    };
    Ok(Some(Claimed {
        task: d,
        input,
        session: s,
        env: e,
        native,
        body,
    }))
}

fn same_source(db: &Connection, d: &Dispatch, s: &Session, e: &Environment, p: &Payload) -> Result<bool> {
    if let Some(cid) = d.chat_id {
        let c = Chat::get(db, cid)?;
        if p.title.as_ref() != Some(&c.title(db)?)
            || p.visibility.as_ref().is_some_and(|v| v != &c.history_visibility)
        {
            return Ok(false);
        }
        if d.delivery_kind == "group_invitation"
            && d.publication().is_none()
            && p.envelope["chat"]["description"].as_str().unwrap_or_default() != c.description
        {
            return Ok(false);
        }
    }
    Ok(page::snapshot(d, s, e)? == p.opening)
}
pub fn owns(d: &Dispatch, worker: &str, input: &Input, at: i64) -> bool {
    d.status == "claimed"
        && d.delivery_id == input.delivery_id
        && d.target_session_id == input.subject.0
        && d.input_uuid.as_deref() == Some(&input.input_id)
        && d.claimed_by_worker_id.as_deref() == Some(worker)
        && d.claimed_by_runtime_id.as_deref() == input.runtime.as_ref().map(|r| r.instance.as_str())
        && d.lease_expires_at_ms.is_some_and(|v| v > at)
}

pub fn unclaim(w: &mut Write<'_>, d: &Dispatch) -> Result<()> {
    if d.dispatch_phase != "not_started" {
        return Err(Failure::conflict("Cannot release a dispatched attempt."));
    }
    let changed = w.execute(
        "UPDATE delivery_task SET status=CASE WHEN attempts>1 THEN 'retry_wait' ELSE 'pending'
        END,
        attempts=max(0,attempts-1),available_at_ms=NULL,claimed_by_worker_id=NULL,claimed_by_runtime_id=NULL,
        input_uuid=CASE WHEN dispatch_history='none' THEN NULL ELSE input_uuid
        END,lease_expires_at_ms=NULL,version=version+1,updated_at_ms=?
        WHERE delivery_id=? AND version=? AND status='claimed'
        AND dispatch_phase='not_started'",
        params![w.at, d.delivery_id, d.version],
    )?;
    if changed != 1 {
        return Err(Failure::conflict("Lost claim."));
    }
    w.notify(Signal::Delivery(d.chat_id));
    Ok(())
}

pub fn barrier(w: &mut Write<'_>, app: &App, claimed: &Claimed, worker: &str) -> Result<Option<i64>> {
    let Some(d) = Dispatch::find(w, &claimed.task.delivery_id)? else {
        return Ok(None);
    };
    if d.dispatch_phase != "not_started"
        || !owns(&d, worker, &claimed.input, w.at)
        || d.attempts != claimed.task.attempts
    {
        return Ok(None);
    }
    if app.stop.is_cancelled() || app.drivers.get(DriverKind::HttpPush).is_none() {
        unclaim(w, &d)?;
        return Ok(None);
    }
    let s = Session::get(w, d.target_session_id)?;
    let e = Environment::get(w, s.agent_id)?;
    if s.status != "active" || e.status != "active" || e.wakeup_mode != claimed.env.wakeup_mode {
        cancel(w, &d, "target_inactive_before_dispatch")?;
        return Ok(None);
    }
    if let Some(reason) = eligibility(w, &d)? {
        cancel(w, &d, reason)?;
        return Ok(None);
    }
    if let Some((m, _)) = recipient(w, &d)?
        && replace_if_read(w, &d, &m)?
    {
        return Ok(None);
    }
    if let Some(native) = &claimed.native
        && !native.valid(w, app, &s, &e, w.at)?
    {
        unclaim(w, &d)?;
        return Ok(None);
    }
    if e.version != claimed.env.version
        || e.agent_id != claimed.env.agent_id
        || s.config_version != claimed.session.config_version
        || s.external_session_id.as_ref()
            != claimed
                .native
                .as_ref()
                .and_then(|m| m.bound.get())
                .or(claimed.session.external_session_id.as_ref())
        || !same_source(w, &d, &s, &e, &claimed.body)?
    {
        unclaim(w, &d)?;
        return Ok(None);
    }
    if d.introduction.is_none()
        && let Some(open) = claimed.body.opening.as_ref().filter(|v| !v.is_null())
    {
        crate::profile::record(w, &s, open)?;
    }
    let changed = w.execute(
        "UPDATE delivery_task SET dispatch_phase='dispatching',dispatch_history='intent_recorded',
            introduction_json=coalesce(introduction_json,?),ack_json=coalesce(ack_json,?),dispatch_started_at_ms=?,version=version+1,updated_at_ms=?
            WHERE delivery_id=? AND version=? AND status='claimed'
            AND dispatch_phase='not_started'",
        params![
            claimed.body.opening.as_ref().map(canonical),
            claimed.native.is_none().then_some(&claimed.body.proof),
            w.at,
            w.at,
            d.delivery_id,
            d.version
        ],
    )?;
    if changed != 1 {
        return Err(Failure::new(Code::RuntimeBusy, "Concurrent dispatch change."));
    }
    if let Some(native) = &claimed.native {
        native.activate(w)?;
    }
    Ok(Some(w.at))
}
