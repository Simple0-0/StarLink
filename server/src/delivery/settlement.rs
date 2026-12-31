use super::queue::{self, invalid};
use crate::{
    error::{Failure, Result},
    messages::{read, window::Window},
    signals::Signal,
    store::{
        Db, Write,
        records::{Dispatch, Environment, Member, Session},
    },
};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use starlink_domain::wire::{canonical, random_id, token};
use starlink_runtime::{Evidence, Guarantee, Input, Outcome};
use std::collections::BTreeSet;

pub(super) fn diagnostic(stage: &str, code: &str, summary: &str, retryable: bool) -> Result<String> {
    Ok(canonical(&json!({
        "diagnostic_id": random_id("diag_",6)?,
        "stage": stage,
        "code": code,
        "summary": summary,
        "retryable": retryable
    })))
}

pub fn reject_page(w: &mut Write<'_>, d: &Dispatch, error: &Failure) -> Result<()> {
    let failure = diagnostic("delivery", error.code.as_str(), &error.message, false)?;
    w.execute(
        "UPDATE delivery_task SET
        status='dead_letter',available_at_ms=NULL,last_error=?,version=version+1,updated_at_ms=?
        WHERE delivery_id=? AND version=?",
        params![failure, w.at, d.delivery_id, d.version],
    )?;
    if let Some(cid) = d.chat_id {
        w.notify(Signal::Observe(cid));
    }
    w.notify(Signal::Delivery(d.chat_id));
    Ok(())
}

fn interrupted(
    w: &mut Write<'_>,
    d: &Dispatch,
    diag: String,
    due: Option<i64>,
    receipt: Option<&Value>,
    guarantee: Option<Guarantee>,
) -> Result<()> {
    let changed = w.execute(
        "UPDATE delivery_task SET status=CASE WHEN ?1 IS NULL THEN 'dead_letter' ELSE 'retry_wait'
            END,available_at_ms=?1,
            claimed_by_worker_id=NULL,lease_expires_at_ms=NULL,claimed_by_runtime_id=CASE WHEN ?1 IS
            NULL THEN claimed_by_runtime_id END, dispatch_phase=CASE WHEN ?1 IS NULL THEN
            dispatch_phase ELSE 'not_started' END, dispatch_started_at_ms=CASE WHEN ?1 IS NULL THEN
            dispatch_started_at_ms END,
            delivery_guarantee=coalesce(?2,delivery_guarantee),ack_json=coalesce(?3,ack_json),
            last_error=?4,version=version+1,updated_at_ms=?5
            WHERE delivery_id=?6 AND version=?7 AND status='claimed'",
        params![
            due,
            guarantee.map(guarantee_name),
            receipt.map(canonical),
            diag,
            w.at,
            d.delivery_id,
            d.version
        ],
    )?;
    if changed != 1 {
        return Err(Failure::conflict("Delivery attempt changed."));
    }
    if let Some(cid) = d.chat_id {
        w.notify(Signal::Observe(cid));
    }
    w.notify(Signal::Delivery(d.chat_id));
    Ok(())
}

pub fn failed(
    w: &mut Write<'_>,
    d: &Dispatch,
    stage: &str,
    code: &str,
    message: &str,
    retryable: bool,
) -> Result<()> {
    let retry = retryable && d.attempts < d.max_attempts;
    let due = retry.then(|| w.at + (200_i64 << d.attempts.saturating_sub(1).clamp(0, 8)).min(30_000));
    interrupted(w, d, diagnostic(stage, code, message, retry)?, due, None, None)
}
pub fn reap(w: &mut Write<'_>) -> Result<usize> {
    let expired = w
        .prepare_cached(
            "SELECT d.*,a.wakeup_mode FROM delivery_task d
            JOIN agent_session s ON d.target_session_id=s.session_id
            JOIN registered_agent a USING(agent_id) WHERE d.status='claimed'
            AND d.lease_expires_at_ms<=? ORDER BY d.lease_expires_at_ms,d.delivery_id
            LIMIT 50",
        )?
        .query_map([w.at], |r| {
            Ok((Dispatch::row(r)?, r.get::<_, String>("wakeup_mode")?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for (d, mode) in &expired {
        let before = d.dispatch_phase == "not_started";
        let retry = d.attempts < d.max_attempts && (before || mode == "http_push");
        let diag = if before {
            diagnostic(
                "worker_lease_expired_pre_dispatch",
                "lease_expired",
                "Worker lease expired before external dispatch.",
                retry,
            )?
        } else if retry {
            diagnostic(
                "http_push_lease_expired",
                "lease_expired",
                "HTTP push worker lease expired while awaiting ACK; safe to retry with same delivery_id.",
                true,
            )?
        } else {
            diagnostic(
                "worker_lease_expired_post_dispatch",
                "delivery_outcome_unknown",
                "Worker lease expired after dispatch. External execution outcome is unknown.",
                false,
            )?
        };
        interrupted(w, d, diag, retry.then_some(w.at), None, None)?;
    }
    // A stale owner cannot complete another input. Its slot is retired
    // after every claimed row is classified, including paged recovery.
    let at = w.at;
    let old=w.prepare_cached("SELECT runtime_instance_id FROM session_runtime_lease r WHERE lease_expires_at_ms<=?
        AND NOT EXISTS(SELECT 1 FROM delivery_task d WHERE d.claimed_by_runtime_id=r.runtime_instance_id AND d.status='claimed')")?
        .query_map([at],|r|r.get::<_,String>(0))?.collect::<rusqlite::Result<Vec<_>>>()?;
    for instance in old {
        crate::auth::revoke_tickets(w, "issued_by_runtime_id=?2", params![at, instance])?;
        w.execute(
            "DELETE FROM session_runtime_lease WHERE runtime_instance_id=? AND lease_expires_at_ms<=?",
            params![instance, at],
        )?;
        w.notify(Signal::Directory);
    }
    Ok(expired.len())
}

// The service is the exclusive workspace owner; no old native process can own
// an active server ticket here. Never discard evidence for its in-flight rows.
pub async fn startup(db: &Db) -> Result<()> {
    db.write(|w| {
        let at = w.at;
        crate::auth::revoke_tickets(w, "ticket_origin='managed_runtime'", [at])?;
        Ok(())
    })
    .await?;
    while db.write(reap).await? == 50 {}
    Ok(())
}

fn guarantee_name(g: Guarantee) -> &'static str {
    match g {
        Guarantee::ProcessStdinDispatched => "process_stdin_dispatched",
        Guarantee::SessionQueueAccepted => "session_queue_accepted",
        Guarantee::InvitationDispatched => "invitation_dispatched",
        Guarantee::ApprovalResultDispatched => "approval_result_dispatched",
    }
}

fn contiguous(db: &Connection, m: &Member, delivered: i64) -> Result<i64> {
    let mut pos = delivered.max(m.joined_after_sequence);
    let mut pages = db.prepare_cached(
        "SELECT CASE WHEN coalesce(frozen_page_index,1)=1 THEN
        max(from_sequence,coalesce(batch_origin_sequence,from_sequence)) ELSE from_sequence END
        AS start_seq, frozen_end_sequence FROM delivery_task
        WHERE chat_id=?1 AND target_member_id=?2 AND joined_after_sequence=?3
        AND frozen_end_sequence>?4 AND delivery_kind='chat_messages'
        AND status='delivered' AND frozen_end_sequence<coalesce((SELECT min(frozen_end_sequence)
        FROM delivery_task WHERE chat_id=?1 AND target_member_id=?2
        AND joined_after_sequence=?3 AND frozen_end_sequence>?4
        AND delivery_kind='chat_messages' AND status IN
        ('claimed','pending','retry_wait','dead_letter')),9223372036854775807)
        ORDER BY frozen_end_sequence",
    )?;
    let mut rows = pages.query(params![m.chat_id, m.member_id, m.joined_after_sequence, pos])?;
    while let Some(row) = rows.next()? {
        let from: i64 = row.get(0)?;
        let end: i64 = row.get(1)?;
        let covered = pos.max(m.read_through_sequence);
        if from > covered + 1 {
            let mut incoming = Window::new(m.chat_id, m.joined_after_sequence + 1);
            incoming.for_recipient(m, false, &[]);
            if incoming.exists(db, Some(from), Some(covered))? {
                break;
            }
        }
        pos = pos.max(end);
    }
    Ok(pos)
}

fn confirm(w: &mut Write<'_>, d: &Dispatch, guarantee: Guarantee, mut ack: Value) -> Result<()> {
    ack["input_id"] = json!(d.input_uuid);
    let mut member = None;
    let guarantee = match d.delivery_kind.as_str() {
        "chat_messages" => {
            let Some((m, previous)) = queue::recipient(w, d)? else {
                return queue::cancel(w, d, "participation_or_session_expired_during_delivery");
            };
            let active = w.query_row(
                "SELECT EXISTS(SELECT 1 FROM chat c,agent_session s
                JOIN registered_agent a USING(agent_id) WHERE c.chat_id=?
                AND s.session_id=? AND c.status='active' AND s.status='active'
                AND a.status='active')",
                params![m.chat_id, m.session_id],
                |r| r.get::<_, bool>(0),
            )?;
            if !active {
                return queue::cancel(w, d, "participation_or_session_expired_during_delivery");
            }
            let ids = queue::ids(d)?;
            ack["frozen_end_sequence"] = json!(d.frozen_end_sequence);
            ack["page_count"] = ids.len().into();
            member = Some((m, previous, ids));
            guarantee
        }
        "group_invitation" => {
            let status = w
                .query_row(
                    "SELECT status FROM chat_invitation WHERE invitation_id=?",
                    [d.target_invitation_id],
                    |r| r.get::<_, String>(0),
                )
                .optional()?;
            ack["invitation_status"] = status.as_deref().unwrap_or("unknown").into();
            Guarantee::InvitationDispatched
        }
        "approval_result" => {
            let status = w
                .query_row(
                    "SELECT status FROM approval_request WHERE request_id=?",
                    [&d.approval_request_id],
                    |r| r.get::<_, String>(0),
                )
                .optional()?;
            ack["approval_request_id"] = json!(d.approval_request_id);
            ack["approval_status"] = status.as_deref().unwrap_or("unknown").into();
            Guarantee::ApprovalResultDispatched
        }
        _ => return Err(invalid()),
    };
    if w.execute(
        "UPDATE delivery_task SET
            status='delivered',claimed_by_worker_id=NULL,lease_expires_at_ms=NULL,dispatch_phase='confirmed',
            dispatch_history='intent_recorded',dispatch_started_at_ms=coalesce(dispatch_started_at_ms,?1),delivery_guarantee=?2,ack_json=?3,last_error=NULL,
            version=version+1,updated_at_ms=?1 WHERE delivery_id=?4
            AND version=?5 AND status='claimed' AND dispatch_phase='dispatching'",
        params![
            w.at,
            guarantee_name(guarantee),
            canonical(&ack),
            d.delivery_id,
            d.version
        ],
    )? != 1
    {
        return Err(Failure::conflict("Delivery changed during settlement."));
    }
    if let Some((m, previous, ids)) = member {
        let position = contiguous(w, &m, previous)?;
        if w.execute(
            "UPDATE member_delivery_state SET
                delivered_through_sequence=?,version=version+1,updated_at_ms=?
                WHERE member_id=? AND joined_after_sequence=?
                AND delivered_through_sequence=? AND binding_status='active'",
            params![position, w.at, m.member_id, m.joined_after_sequence, previous],
        )? != 1
        {
            return Err(Failure::conflict("Recipient changed during settlement."));
        }
        read::record(w, &m, &ids)?;
    }
    if let Some(cid) = d.chat_id {
        w.notify(Signal::Observe(cid));
    }
    w.notify(Signal::Delivery(d.chat_id));
    Ok(())
}
fn authorized(db: &Connection, d: &Dispatch, worker: &str, input: &Input, at: i64) -> Result<bool> {
    if d.delivery_id != input.delivery_id
        || d.input_uuid.as_ref() != Some(&input.input_id)
        || d.target_session_id != input.subject.0
        || d.claimed_by_runtime_id.as_deref() != input.runtime.as_ref().map(|r| r.instance.as_str())
    {
        return Ok(false);
    }
    if d.status != "delivered" && (d.dispatch_phase != "dispatching" || !queue::owns(d, worker, input, at)) {
        return Ok(false);
    }
    if let Some(r) = &input.runtime {
        if r.session != input.subject || r.worker != worker {
            return Ok(false);
        }
        return Ok(db.query_row(
            "SELECT EXISTS(SELECT 1 FROM session_runtime_lease
                WHERE session_id=? AND runtime_instance_id=?
                AND owner_worker_id=? AND generation=? AND runtime_fingerprint=?
                AND lease_expires_at_ms>?)",
            params![r.session.0, r.instance, worker, r.generation, r.fingerprint, at],
            |r| r.get(0),
        )?);
    }
    Ok(true)
}
fn save_evidence(w: &Write<'_>, d: &Dispatch, ack: Value) -> Result<()> {
    if w.execute(
        "UPDATE delivery_task SET ack_json=?,updated_at_ms=?,version=version+1
            WHERE delivery_id=? AND input_uuid=? AND version=?",
        params![canonical(&ack), w.at, d.delivery_id, d.input_uuid, d.version],
    )? != 1
    {
        return Err(Failure::conflict("Input ownership changed."));
    }
    Ok(())
}
pub fn evidence(w: &mut Write<'_>, worker: &str, input: &Input, proof: Evidence) -> Result<bool> {
    if input.runtime.is_none() {
        return Ok(false);
    }
    let Some(d) = Dispatch::find(w, &input.delivery_id)? else {
        return Ok(false);
    };
    if !authorized(w, &d, worker, input, w.at)? {
        return Ok(false);
    }
    if d.status == "delivered" {
        return Ok(true);
    }
    let mut ack = d.public_ack().cloned().unwrap_or(json!({}));
    if ack["input_evidence"] == json!(proof) || proof == Evidence::Written && !ack["input_evidence"].is_null()
    {
        return Ok(true);
    }
    ack["input_evidence"] = json!(proof);
    ack["input_id"] = json!(input.input_id);
    if proof.confirms() {
        confirm(w, &d, Guarantee::ProcessStdinDispatched, ack)?;
    } else {
        save_evidence(w, &d, ack)?;
    }
    Ok(true)
}

pub fn outcome(w: &mut Write<'_>, worker: &str, out: &Outcome) -> Result<BTreeSet<String>> {
    let mut committed = BTreeSet::new();
    for id in &out.settled_input_ids {
        let Some(d) = w
            .prepare_cached("SELECT * FROM delivery_task WHERE input_uuid=?")?
            .query_row([id], Dispatch::row)
            .optional()?
        else {
            continue;
        };
        let input = Input {
            subject: out.subject,
            runtime: out.runtime.clone(),
            delivery_id: d.delivery_id.clone(),
            input_id: id.clone(),
        };
        if !authorized(w, &d, worker, &input, w.at)? {
            continue;
        }
        let mut ack = d.public_ack().cloned().unwrap_or(json!({}));
        if ack.get("turn_outcome").is_some() {
            continue;
        }
        let Some(obj) = ack.as_object_mut() else {
            return Err(invalid());
        };
        if let Some(data) = out.ack.as_object() {
            obj.extend(data.clone());
        }
        if out.guarantee == Guarantee::ProcessStdinDispatched {
            ack["turn_outcome"] = out
                .error
                .as_ref()
                .map(|e| e.code.as_str())
                .unwrap_or("completed")
                .into();
        }
        if d.status == "delivered" {
            if ack.get("turn_outcome").is_none() {
                continue;
            }
            save_evidence(w, &d, ack)?;
        } else if let Some(err) = &out.error {
            let code = err.code.as_str();
            let diag = diagnostic(code, code, &err.message, false)?;
            interrupted(w, &d, diag, None, Some(&ack), Some(out.guarantee))?;
        } else {
            if out.guarantee == Guarantee::ProcessStdinDispatched {
                ack["input_evidence"] = "native_result".into();
            }
            confirm(w, &d, out.guarantee, ack)?;
        }
        committed.insert(id.clone());
    }
    Ok(committed)
}

pub fn bind_http(
    w: &mut Write<'_>,
    worker: &str,
    input: &Input,
    expected: &Environment,
    raw: &str,
) -> Result<()> {
    let id = token(raw, "external_session_id", 255)?;
    let d = Dispatch::get(w, &input.delivery_id)?;
    if !authorized(w, &d, worker, input, w.at)? || d.status != "claimed" {
        return Err(Failure::conflict("Delivery lease expired."));
    }
    let s = Session::get(w, d.target_session_id)?;
    let env = Environment::get(w, s.agent_id)?;
    if s.status != "active"
        || env.status != "active"
        || env.wakeup_mode != "http_push"
        || env.agent_id != expected.agent_id
        || env.version != expected.version
        || s.workspace_root.is_some()
    {
        return Err(Failure::conflict("HTTP execution environment changed."));
    }
    if s.external_session_id.as_deref() == Some(id) {
        return Ok(());
    }
    if s.binding_status != "unbound" {
        return Err(Failure::new(
            starlink_domain::Code::InvalidStateTransition,
            "External session already bound.",
        ));
    }
    let key = format!("{}:{id}", env.namespace()?);
    w.execute("UPDATE agent_session SET
        external_session_id=?,active_external_binding_key=?,binding_status='bound',version=version+1,updated_at_ms=?
        WHERE session_id=?", params![id, key, w.at, s.session_id])?;
    w.notify(Signal::Directory);
    Ok(())
}
