use super::maintenance::{deliver, operator_view};
use crate::{
    auth::{Actor, mint, revoke_tickets},
    chat::{operation, text},
    command::{Command, Receipt},
    error::{Failure, Result},
    signals::Signal,
    store::{
        Db, Write,
        records::{Credential, Environment, Ticket},
    },
};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use starlink_domain::wire::{Kind, name, now, random_id, token};

impl Credential {
    fn metadata(&self, db: &Connection) -> Result<Value> {
        let env = Environment::get(db, self.agent_id)?;
        let count = if self.status == "revoked" {
            0
        } else {
            env.count_leases(db, now(), None)?
        };
        Ok(json!({
            "agent_id": Kind::Agent.id(self.agent_id),
            "created_at_ms": self.created_at_ms,
            "default_discoverable": self.default_discoverable,
            "enrollment_id": self.enrollment_id,
            "expires_at_ms": self.expires_at_ms,
            "issued_by_actor": self.issued_by_actor,
            "label": self.label,
            "last_used_at_ms": self.last_used_at_ms,
            "lease_ttl_seconds": self.lease_ttl_seconds,
            "status": self.status,
            "ticket_ttl_seconds": self.ticket_ttl_seconds,
            "updated_at_ms": self.updated_at_ms,
            "version": self.version,
            "agent": Kind::Agent.reference(env.agent_id,&env.name),
            "max_live_sessions": env.max_live_sessions,
            "wakeup_mode": env.wakeup_mode,
            "active_leases": count
        }))
    }
}

pub async fn list(db: &Db, actor: &Actor, route: &str, v: &Value) -> Result<Value> {
    actor.control()?;
    let actor = actor.clone();
    let limit = v["limit"].as_i64().unwrap_or(100);
    if route != "tickets" && !(1..=200).contains(&limit) {
        return Err(Failure::invalid("limit must be between 1 and 200."));
    }
    let status = v["status"].as_str().map(str::to_string);
    if status
        .as_deref()
        .is_some_and(|s| !matches!(s, "active" | "revoked"))
    {
        return Err(Failure::invalid("Unknown status."));
    }
    let agent = v["agent_id"].as_str().map(|s| Kind::Agent.parse(s)).transpose()?;
    let route = route.to_string();
    db.read(move |db| {
        actor.recheck(db, now())?;
        match route.as_str() {
            "tickets" => {
                let items = db
                    .prepare(
                        "SELECT * FROM access_ticket WHERE ?1 IS NULL OR status=?1
                        ORDER BY created_at_ms DESC LIMIT ?2",
                    )?
                    .query_map(params![status, limit], |r| Ok(Ticket::row(r)?.metadata()))?
                    .collect::<rusqlite::Result<Vec<_>>>()?;
                Ok(json!({ "tickets": items }))
            }
            "control/operators" => {
                let items = db
                    .prepare(
                        "SELECT * FROM operator_credential WHERE ?1 IS NULL OR status=?1
                        ORDER BY created_at_ms DESC LIMIT ?2",
                    )?
                    .query_map(params![status, limit], operator_view)?
                    .collect::<rusqlite::Result<Vec<_>>>()?;
                Ok(json!({ "operators": items }))
            }
            "enrollment-tokens" => {
                let mut items = vec![];
                let mut st = db.prepare(
                    "SELECT * FROM agent_enrollment_token WHERE (?1 IS NULL OR status=?1)
                    AND (?2 IS NULL OR agent_id=?2) ORDER BY created_at_ms DESC
                    LIMIT ?3",
                )?;
                for row in st.query_map(params![status, agent, limit], Credential::row)? {
                    items.push(row?.metadata(db)?);
                }
                Ok(json!({ "enrollment_tokens": items }))
            }
            _ => Err(Failure::missing("Credentials unavailable.")),
        }
    })
    .await
}
pub async fn operator_revoke(db: &Db, actor: &Actor, id: &str, op: &str) -> Result<Value> {
    actor.control()?;
    let id = token(id, "credential_id", 64)?.to_string();
    let c = Command::new(
        actor,
        "control_operator_revoke",
        op,
        &json!({ "credential_id": id }),
    )?;
    c.run(db, move |w| {
        let changed = w.execute(
            "UPDATE operator_credential SET status='revoked',revoked_at_ms=?
            WHERE credential_id=? AND status='active'",
            params![w.at, id],
        )?;
        let operator = w
            .query_row(
                "SELECT * FROM operator_credential WHERE credential_id=?",
                [&id],
                operator_view,
            )
            .optional()?
            .ok_or_else(|| Failure::missing("Operator credential not found."))?;
        if changed > 0 {
            w.notify(Signal::OperatorRevoked(id));
        }
        Ok(json!({ "operator": operator, "revoked": true }))
    })
    .await
}
pub async fn ticket(db: &Db, actor: &Actor, id: &str, op: &str, delete: bool) -> Result<Value> {
    actor.control()?;
    let id = token(id, "ticket_id", 64)?.to_string();
    let command = if delete {
        "ticket_delete"
    } else {
        "control_ticket_revoke"
    };
    Command::new(actor, command, op, &json!({ "ticket_id": id }))?
        .run(db, move |w| {
            let t = Ticket::get(w, &id)?;
            if delete {
                if t.status == "active" {
                    return Err(Failure::conflict(
                        "无法直接删除仍处于 active 状态的票据；请先吊销后再删除。",
                    ));
                }
                w.execute("DELETE FROM access_ticket WHERE ticket_id=?", [&id])?;
                w.notify(Signal::Directory);
                return Ok(json!({ "deleted_ticket_id": id }));
            }
            let at = w.at;
            revoke_tickets(w, "ticket_id=?2", params![at, id])?;
            Ok(json!({ "ticket": Ticket::get(w,&id)?.metadata() }))
        })
        .await
}

pub fn evict(w: &mut Write<'_>, id: &str, reason: &'static str) -> Result<Vec<String>> {
    let at = w.at;
    let revoked = revoke_tickets(w, "issued_by_enrollment_id=?2", params![at, id])?;
    let leases = w
        .prepare_cached(
            "SELECT active_lease_id FROM agent_session
            WHERE enrollment_id=? AND active_lease_id IS NOT NULL",
        )?
        .query_map([id], |row| row.get(0))?
        .collect::<rusqlite::Result<Vec<String>>>()?;
    if !leases.is_empty() {
        w.execute("UPDATE agent_session SET
            active_lease_id=NULL,active_lease_expires_at_ms=NULL,active_bridge_instance_id=NULL,
            last_enroll_request_id=NULL,pending_enroll_claim_sha256=NULL,pending_enroll_claim_expires_at_ms=NULL,
            version=version+1,updated_at_ms=? WHERE enrollment_id=?
            AND active_lease_id IS NOT NULL", params![at, id])?;
        for lease in leases {
            w.notify(Signal::Evict(lease, reason));
        }
        w.notify(Signal::Lease);
    }
    Ok(revoked)
}
fn validate_ttls(lease: Option<i64>, ticket: Option<i64>) -> Result<()> {
    if lease.is_some_and(|t| !(30..=600).contains(&t)) {
        return Err(Failure::invalid("lease_ttl_seconds must be between 30 and 600."));
    }
    if ticket.is_some_and(|t| !(60..=43200).contains(&t)) {
        return Err(Failure::invalid(
            "ticket_ttl_seconds must be between 60 and 43200.",
        ));
    }
    Ok(())
}

pub async fn issue(db: &Db, actor: &Actor, id: &str, v: &Value) -> Result<Value> {
    actor.control()?;
    let label = name(text(v, "label")?, "enrollment.label", 128)?.to_string();
    let discoverable = v["default_discoverable"].as_bool().unwrap_or(true);
    let lease = v["lease_ttl_seconds"].as_i64().unwrap_or(180);
    let ticket = v["ticket_ttl_seconds"].as_i64().unwrap_or(1800);
    validate_ttls(Some(lease), Some(ticket))?;
    let seconds = v["ttl_seconds"].as_i64();
    if seconds.is_some_and(|n| n < 60) {
        return Err(Failure::invalid("ttl_seconds must be at least 60."));
    }
    if seconds.is_some_and(|n| n > 2_592_000) {
        return Err(Failure::denied("ttl_seconds exceeds max_ticket_ttl_seconds."));
    }
    let reference = json!({ "id": id, "name": v["agent_name"] });
    let fp = json!({
        "agent": reference,
        "label": label,
        "default_discoverable": discoverable,
        "lease_ttl_seconds": lease,
        "ticket_ttl_seconds": ticket,
        "ttl_seconds": seconds
    });
    let key = actor.key();
    let receipt = Command::new(actor, "enrollment_token_issue", operation(v)?, &fp)?
        .issue(db, move |w| {
            let env = Environment::qualify(w, &reference, Kind::Agent, true)?;
            if env.wakeup_mode == "sdk_driver" {
                return Err(Failure::invalid("Managed sdk_driver agents receive runtime tickets automatically and cannot use AgentEnrollmentTokens (mae1.)."));
            }
            let id = random_id("enr_", 10)?;
            let (token, hash) = mint("mae1", &id)?;
            let row = w.query_row(
                "INSERT INTO
                    agent_enrollment_token(enrollment_id,agent_id,label,status,secret_sha256,default_discoverable,lease_ttl_seconds,
                    ticket_ttl_seconds,issued_by_actor,expires_at_ms,created_at_ms,updated_at_ms)
                    VALUES(?,?,?,'active',?,?,?,?,?,?,?,?) RETURNING *",
                params![
                    id,
                    env.agent_id,
                    label,
                    hash,
                    discoverable,
                    lease,
                    ticket,
                    key,
                    seconds.map(|t| w.at + t * 1000),
                    w.at,
                    w.at
                ],
                Credential::row,
            )?;
            w.notify(Signal::Directory);
            Ok(Receipt::once(json!({ "enrollment": row.metadata(w)? }), token))
        })
        .await?;
    Ok(deliver(
        receipt,
        "enrollment_token",
        Some(
            "Secret is never persisted and cannot be retrieved on replay; rotate or revoke this enrollment token.",
        ),
    ))
}

pub async fn modify(db: &Db, actor: &Actor, action: &str, id: &str, v: &Value) -> Result<Value> {
    actor.control()?;
    let id = token(id, "enrollment_id", 64)?.to_owned();
    let mut fp = json!({ "enrollment_id": id });
    let command = match action {
        "rotate" => {
            fp["revoke_active_tickets"] = v["revoke_active_tickets"].as_bool().unwrap_or(true).into();
            "enrollment_token_rotate"
        }
        "revoke" => "enrollment_token_revoke",
        "delete" => "enrollment_token_delete",
        "patch" => {
            fp["label"] = json!(
                v["label"]
                    .as_str()
                    .map(|s| name(s, "enrollment.label", 128))
                    .transpose()?
            );
            for k in ["default_discoverable", "lease_ttl_seconds", "ticket_ttl_seconds"] {
                fp[k] = v[k].clone();
            }
            validate_ttls(
                fp["lease_ttl_seconds"].as_i64(),
                fp["ticket_ttl_seconds"].as_i64(),
            )?;
            "enrollment_token_update"
        }
        _ => return Err(Failure::invalid("Unknown enrollment action.")),
    };
    let result = Command::new(actor, command, operation(v)?, &fp)?
        .issue(db, move |w| {
            let current = Credential::get(w, &id)?;
            if current.status != "active"
                && matches!(command, "enrollment_token_update" | "enrollment_token_rotate")
            {
                return Err(Failure::conflict(
                    "Revoked AgentEnrollmentToken cannot be changed.",
                ));
            }
            let at = w.at;
            w.notify(Signal::Directory);
            let mut output = json!({});
            let mut once = None;
            match command {
                "enrollment_token_update" => {
                    w.execute(
                        "UPDATE agent_enrollment_token SET
                            label=coalesce(?,label),default_discoverable=coalesce(?,default_discoverable),lease_ttl_seconds=coalesce(?,lease_ttl_seconds),
                            ticket_ttl_seconds=coalesce(?,ticket_ttl_seconds),version=version+1,updated_at_ms=?
                            WHERE enrollment_id=?",
                        params![
                            fp["label"].as_str(),
                            fp["default_discoverable"].as_bool(),
                            fp["lease_ttl_seconds"].as_i64(),
                            fp["ticket_ttl_seconds"].as_i64(),
                            at,
                            id
                        ],
                    )?;
                }
                "enrollment_token_rotate" => {
                    let (token, digest) = mint("mae1", &id)?;
                    once = Some(token);
                    w.execute("UPDATE agent_enrollment_token SET secret_sha256=?,version=version+1,updated_at_ms=?
                        WHERE enrollment_id=?", params![digest, at, id])?;
                    let revoked = if fp["revoke_active_tickets"] == true {
                        evict(w, &id, "enrollment_token_rotated")?
                    } else {
                        vec![]
                    };
                    output["revoked_ticket_ids"] = json!(revoked);
                }
                "enrollment_token_revoke" => {
                    w.execute("UPDATE agent_enrollment_token SET status='revoked',version=version+1,updated_at_ms=?
                        WHERE enrollment_id=? AND status='active'", params![at, id])?;
                    output["revoked_ticket_ids"] = json!(evict(w, &id, "enrollment_token_revoked")?);
                }
                "enrollment_token_delete" => {
                    if current.status == "active" {
                        return Err(Failure::conflict("无法删除仍处于 active 状态的 Agent 接入凭证；请先吊销后再删除。"));
                    }
                    let revoked = evict(w, &id, "enrollment_token_deleted")?;
                    w.execute("DELETE FROM agent_enrollment_token WHERE enrollment_id=?", [&id])?;
                    return Ok(Receipt::public(
                        json!({ "deleted_enrollment_id": id, "revoked_ticket_ids": revoked }),
                    ));
                }
                _ => unreachable!(),
            }
            output["enrollment"] = Credential::get(w, &id)?.metadata(w)?;
            Ok(if let Some(secret) = once {
                Receipt::once(output, secret)
            } else {
                Receipt::public(output)
            })
        })
        .await?;
    Ok(if action == "rotate" {
        deliver(result, "enrollment_token", None)
    } else {
        result.public
    })
}
