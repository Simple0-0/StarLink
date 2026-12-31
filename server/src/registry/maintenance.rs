use super::native_owner;
use crate::{
    auth::{Actor, TicketOrigin, mint, new_ticket, revoke_tickets},
    command::{Command, Receipt},
    error::{Failure, Result},
    lease,
    signals::Signal,
    store::{
        Db, Write,
        records::{Credential, Environment, Session, Ticket},
    },
};
use rusqlite::{Row, params};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    wire::{Kind, identity_key, name, random_id},
};
use unicode_normalization::UnicodeNormalization;

pub fn operator_view(r: &Row<'_>) -> rusqlite::Result<Value> {
    let id: String = r.get("credential_id")?;
    Ok(json!({
        "actor_key": format!("operator:{id}"),
        "credential_id": id,
        "name": r.get::<_,
        String>("name")?,
        "status": r.get::<_,
        String>("status")?,
        "created_at_ms": r.get::<_,
        i64>("created_at_ms")?,
        "revoked_at_ms": r.get::<_,
        Option<i64>>("revoked_at_ms")?,
        "last_used_at_ms": r.get::<_,
        Option<i64>>("last_used_at_ms")?
    }))
}
fn issue_operator(w: &mut Write<'_>, label: &str, root: bool) -> Result<Receipt> {
    let id = if root {
        random_id("op_root_", 8)?
    } else {
        random_id("op_", 10)?
    };
    let (token, hash) = mint("mao1", &id)?;
    let view = w.query_row(
        "INSERT INTO operator_credential(credential_id,name,status,secret_sha256,created_at_ms)
        VALUES (?,?,'active',?,?) RETURNING *",
        params![id, label, hash, w.at],
        operator_view,
    )?;
    Ok(Receipt::once(json!({ "operator": view }), token))
}
pub async fn bootstrap(db: &Db, label: &str) -> Result<Value> {
    let n = name(label, "operator.name", 128)?.to_owned();
    let mut receipt = db.write(move |w| issue_operator(w, &n, true)).await?;
    receipt.public["operator_token"] = json!(receipt.secret);
    Ok(receipt.public)
}
pub fn deliver(receipt: Receipt, field: &str, hint: Option<&str>) -> Value {
    let mut v = receipt.public;
    v[field] = json!(receipt.secret);
    v["replayed"] = receipt.replayed.into();
    v["secret_retrievable"] = (!receipt.replayed).into();
    if receipt.replayed
        && let Some(text) = hint
    {
        v["recovery_hint"] = text.into();
    }
    v
}
pub async fn create_operator(db: &Db, actor: &Actor, op: &str, label: &str) -> Result<Value> {
    actor.control()?;
    let name = name(label, "operator.name", 128)?.to_owned();
    let c = Command::new(actor, "control_operator_create", op, &json!({ "name": name }))?;
    Ok(deliver(
        c.issue(db, move |w| issue_operator(w, &name, false)).await?,
        "operator_token",
        Some("Secret is never persisted; create a new operator credential with a new operation_id."),
    ))
}
pub async fn manual_ticket(
    db: &Db,
    actor: &Actor,
    op: &str,
    target: &Value,
    ttl: Option<i64>,
) -> Result<Value> {
    actor.control()?;
    if let Some(t) = ttl {
        if t < 1 {
            return Err(Failure::invalid("ttl_seconds must be a positive integer."));
        }
        if t > 2_592_000 {
            return Err(Failure::denied(format!(
                "ttl_seconds {t} exceeds max_ticket_ttl_seconds (2592000)."
            )));
        }
    }
    let sid = Kind::Session.parse(target["id"].as_str().unwrap_or_default())?;
    let expected = name(target["name"].as_str().unwrap_or_default(), "session.name", 255)?.to_owned();
    let c = Command::new(
        actor,
        "control_ticket_issue",
        op,
        &json!({ "target_session": target, "ttl_seconds": ttl }),
    )?;
    let actor = actor.key();
    let receipt = c
        .issue(db, move |w| {
            let s = Session::get(w, sid)?;
            if s.name.trim() != expected {
                return Err(Failure::new(
                    Code::NameIdMismatch,
                    "Collaborator name does not match the supplied ID.",
                ));
            }
            let e = Environment::get(w, s.agent_id)?;
            if s.status != "active" || e.status != "active" {
                return Err(Failure::denied("The collaborator is disabled."));
            }
            if s.enrollment_id.is_some() {
                return Err(Failure::conflict("Cannot manually issue an AccessTicket for an auto-enrolled AgentSession; its credentials are managed exclusively by its AgentEnrollmentToken and active lease."));
            }
            if e.wakeup_mode == "sdk_driver" {
                return Err(Failure::conflict("Cannot manually issue a static AccessTicket for a managed sdk_driver AgentSession; runtime credentials are minted and rotated exclusively by DeliveryOrchestrator."));
            }
            let (id, bearer) = new_ticket(
                w,
                s.id(),
                TicketOrigin::Manual(&actor),
                ttl.map(|n| w.at + n * 1000),
            )?;
            Ok(Receipt::once(
                json!({ "ticket": Ticket::get(w,&id)?.metadata() }),
                bearer,
            ))
        })
        .await?;
    Ok(deliver(
        receipt,
        "bearer_token",
        Some(
            "Secret is never persisted and cannot be retrieved on replay; revoke this ticket and issue a new one with a new operation_id.",
        ),
    ))
}

pub async fn reset(db: &Db, actor: &Actor, op: &str, session: &str, args: &Value) -> Result<Value> {
    actor.control()?;
    let sid = Kind::Session.parse(session)?;
    let host = args["verify_host_namespace"].as_str();
    let key = args["verify_client_identity_key"].as_str();
    let mut fp = json!({ "session_id": session });
    let link = args["link_enrollment_id"].as_str().map(str::to_owned);
    if link.is_some() {
        fp["link_enrollment_id"] = json!(link);
    }
    let verify = match (host, key) {
        (None, None) => None,
        (Some(ns), Some(id)) => {
            let ns = ns.trim().to_owned();
            identity_key("validation", "persistent", &ns, id)?;
            let id = id.nfc().collect::<String>().trim().to_string();
            fp["verify_host_namespace"] = json!(ns);
            fp["verify_client_identity_key"] = json!(id);
            Some((ns, id))
        }
        _ => {
            return Err(Failure::invalid(
                "verify_host_namespace and verify_client_identity_key must both be provided together.",
            ));
        }
    };
    let command = Command::new(actor, "session_resume_secret_reset", op, &fp)?;
    let (evicted, eviction) = tokio::sync::oneshot::channel();
    let receipt = command
        .issue(db, move |w| {
            let s = Session::get(w, sid)?;
            if s.status != "active" {
                return Err(Failure::conflict("Cannot reset resume secret for a closed AgentSession."));
            }
            let env = Environment::get(w, s.agent_id)?;
            if env.status != "active" {
                return Err(Failure::conflict("Execution environment unavailable."));
            }
            let (enr, kind, identity) = if let Some(link) = &link {
                if s.enrollment_id.is_some() || env.wakeup_mode != "sdk_driver" || s.external_session_id.is_none() {
                    return Err(Failure::conflict("Only an unpaired managed native conversation can be linked."));
                }
                let (ns, id) = verify.as_ref().ok_or_else(|| Failure::conflict("Confirm the exact native host and conversation before linking."))?;
                if env.host().as_ref() != Some(ns) || s.external_session_id.as_ref() != Some(id) || native_owner(w, ns, id, w.at)?.is_none_or(|owner| owner.session_id != sid) {
                    return Err(Failure::conflict("Native owner changed."));
                }
                (link.clone(), "conversation".into(), identity_key(link, "conversation", ns, id)?.0)
            } else {
                let enr = s.enrollment_id.ok_or_else(|| Failure::invalid("Select the authorized enrollment ID to link first."))?;
                let mode = s.enrollment_identity_kind.ok_or_else(|| Failure::conflict("Missing binding."))?;
                let key = s.enrollment_conversation_key_sha256.ok_or_else(|| Failure::invalid("Ephemeral sessions cannot be recovered via reset-resume-secret."))?;
                (enr, mode, key)
            };
            let e = Credential::find(w, &enr)?.filter(|e| e.status == "active" && e.expires_at_ms.is_none_or(|t| t > w.at)).ok_or_else(|| Failure::conflict("Enrollment is inactive."))?;
            let parent = Environment::get(w, e.agent_id)?;
            if parent.status != "active" {
                return Err(Failure::conflict("Enrollment is inactive."));
            }
            if link.is_some() && parent.wakeup_mode != "pull_only" {
                return Err(Failure::invalid("Only a pull-only credential can access a managed native conversation."));
            }
            if let Some((ns, id)) = verify
                && identity_key(&enr, &kind, &ns, &id)?.0 != identity
            {
                return Err(Failure::new(Code::ConversationBindingMismatch, "Provided identity does not match this AgentSession's bound identity."));
            }
            let (raw, digest) = lease::resume_secret()?;
            let at = w.at;
            let revoked = revoke_tickets(w, "session_id=?2 AND ticket_origin='enrollment_lease'", params![at, sid])?;
            if let Some(id) = s.active_lease_id {
                w.notify(Signal::Evict(id.clone(), "resume_secret_reset"));
                let _ = evicted.send(id);
            }
            w.execute("UPDATE agent_session SET
                enrollment_id=?,enrollment_identity_kind=?,enrollment_conversation_key_sha256=?,resume_secret_sha256=?,active_lease_id=NULL,
                active_lease_expires_at_ms=NULL,active_bridge_instance_id=NULL,last_enroll_request_id=NULL,pending_enroll_claim_sha256=NULL,pending_enroll_claim_expires_at_ms=NULL,
                version=version+1,updated_at_ms=max(updated_at_ms,?)
                WHERE session_id=?", params![enr, kind, identity, digest, at, sid])?;
            w.notify(Signal::Directory);
            Ok(Receipt::once(json!({
                "enrollment_id": enr,
                "revoked_ticket_ids": revoked,
                "session": Session::get(w,sid)?.detail(&env,false)
            }), raw))
        })
        .await?;
    let mut v = deliver(
        receipt,
        "resume_secret",
        Some(
            "Resume secret is never persisted in command ledger; invoke reset-resume-secret with a new operation_id if the initial response was lost.",
        ),
    );
    v["evicted_lease_ids"] = json!(eviction.await.ok().into_iter().collect::<Vec<_>>());
    Ok(v)
}
