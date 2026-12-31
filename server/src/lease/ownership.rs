use crate::{
    auth::{Enrollment, TicketOrigin, new_ticket, revoke_tickets, same},
    error::{Failure, Result},
    registry::native_owner,
    signals::Signal,
    store::{
        Write,
        records::{Environment, Session, Ticket},
    },
};
use rusqlite::{Connection, OptionalExtension, params};
use serde::Deserialize;
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    wire::{
        Kind, SessionId, description, fingerprint, identity_key, name, nonce, now, prompt, random_id, sha,
        token, workspace,
    },
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Open {
    request_id: String,
    bridge_instance_id: String,
    session_mode: String,
    host_namespace: Option<String>,
    client_identity_key: Option<String>,
    session_name: Option<String>,
    #[serde(default)]
    role_description: String,
    #[serde(default)]
    initial_prompt: String,
    workspace_root: Option<String>,
    model: Option<String>,
    resume_session_id: Option<String>,
    resume_secret: Option<String>,
    enroll_claim_secret: Option<String>,
    pub wait_timeout_ms: Option<i64>,
}

pub struct Granted {
    pub session: i64,
    pub lease: String,
    pub expires: i64,
    pub ttl_ms: i64,
    pub frame: Value,
}
fn already_registered() -> Failure {
    Failure::new(Code::ResumeCredentialRequired, "An active AgentSession already exists for this native identity, but no valid resume credential (mar1.) or active pre-flight claim was provided.")
        .details(json!({ "recovery_action": "reset_resume_secret_or_close_session" }))
}
fn mismatch() -> Failure {
    Failure::new(
        Code::ConversationBindingMismatch,
        "Resume credential does not match the presented session_mode, host_namespace, or client_identity_key.",
    )
}
fn denied() -> Failure {
    Failure::denied("Session does not match this enrollment token or resume secret.")
}
fn proof(s: &str) -> Result<String> {
    Ok(sha(s
        .trim()
        .strip_prefix("mar1.")
        .filter(|v| !v.is_empty())
        .ok_or_else(|| {
            Failure::new(
                Code::EnrollmentTokenInvalid,
                "Malformed session resume secret (expected mar1.<secret>).",
            )
        })?))
}
pub fn resume_secret() -> Result<(String, String)> {
    let body = nonce(32)?;
    Ok((format!("mar1.{body}"), sha(body)))
}
fn owns(sess: &Session, eid: &str, secret: &str) -> Result<()> {
    if sess.enrollment_id.as_deref() != Some(eid)
        || !sess
            .resume_secret_sha256
            .as_ref()
            .is_some_and(|v| same(v, secret))
    {
        return Err(denied());
    }
    Ok(())
}
pub fn lease_ticket(
    w: &mut Write<'_>,
    id: i64,
    enr: &str,
    lease: &str,
    expires: i64,
) -> Result<(String, Value)> {
    let (tid, secret) = new_ticket(
        w,
        SessionId(id),
        TicketOrigin::Enrollment {
            enrollment: enr,
            lease,
        },
        Some(expires),
    )?;
    Ok((secret, Ticket::get(w, &tid)?.metadata()))
}

pub fn enroll(w: &mut Write<'_>, enr: &Enrollment, request: &Open) -> Result<Granted> {
    let at = w.at;
    let req = token(&request.request_id, "request_id", 128)?;
    let bridge = token(&request.bridge_instance_id, "bridge_instance_id", 128)?;
    let mode = request.session_mode.as_str();
    let host = request.host_namespace.as_deref().map(str::trim);
    let desc = description(&request.role_description)?;
    prompt(&request.initial_prompt)?;
    let folder = request
        .workspace_root
        .as_deref()
        .filter(|v| !v.trim().is_empty())
        .map(|v| workspace(v, false))
        .transpose()?;
    let model = request
        .model
        .as_deref()
        .filter(|v| !v.trim().is_empty())
        .map(|s| token(s, "model", 128))
        .transpose()?;
    let identity = match mode {
        "ephemeral" => {
            if request.client_identity_key.is_some() {
                return Err(Failure::invalid(
                    "client_identity_key must be omitted when session_mode='ephemeral'.",
                ));
            }
            if let Some(ns) = host {
                identity_key(&enr.id, mode, ns, "ephemeral")?;
            }
            None
        }
        "persistent" | "conversation" | "workspace" => {
            let ns = host.ok_or_else(|| {
                Failure::invalid(format!("host_namespace is required when session_mode='{mode}'."))
            })?;
            let raw = request.client_identity_key.as_deref().ok_or_else(|| {
                Failure::invalid(format!(
                    "client_identity_key is required when session_mode='{mode}'."
                ))
            })?;
            Some(identity_key(&enr.id, mode, ns, raw)?)
        }
        _ => return Err(Failure::invalid("Unknown session_mode.")),
    };
    let key = identity.as_ref().map(|k| &k.0);
    let claim = match (&request.enroll_claim_secret, key) {
        (Some(token), Some(identity)) => {
            let raw = token
                .trim()
                .strip_prefix("macl1.")
                .filter(|v| v.len() >= 16)
                .ok_or_else(|| {
                    Failure::new(
                        Code::EnrollmentTokenInvalid,
                        "Malformed enroll claim secret (expected macl1.<high-entropy-secret>).",
                    )
                })?;
            Some(fingerprint(&json!({
                "bridge_instance_id": bridge,
                "enrollment_id": enr.id,
                "identity_key_sha256": identity,
                "request_id": req,
                "secret_sha256": sha(raw),
                "session_mode": mode,
                "v": 2
            })))
        }
        _ => None,
    };
    let terms = enr.check(w, at)?;
    let expires = at + terms.lease_ms;
    let lease = random_id("lse_", 10)?;
    let mut resumed = false;
    let existing = match (&request.resume_session_id, &request.resume_secret) {
        (Some(sid), Some(secret)) => {
            let s = Session::find(w, Kind::Session.parse(sid)?)?.ok_or_else(denied)?;
            owns(&s, &enr.id, &proof(secret)?)?;
            if s.status != "active" {
                return Err(Failure::conflict(
                    "Target AgentSession is closed and cannot be resumed.",
                ));
            }
            if s.enrollment_identity_kind.as_deref() != Some(mode)
                || s.enrollment_conversation_key_sha256.as_ref() != key
            {
                return Err(mismatch());
            }
            resumed = true;
            Some(s)
        }
        (None, None) => {
            let previous = w
                .query_row(
                    "SELECT * FROM agent_session WHERE enrollment_id=?
                    AND last_enroll_request_id=? ORDER BY session_id DESC
                    LIMIT 1",
                    params![enr.id, req],
                    Session::row,
                )
                .optional()?;
            if let Some(s) = &previous {
                let matching = s.status == "active"
                    && key.is_some()
                    && s.enrollment_conversation_key_sha256.as_ref() == key;
                if !matching
                    || s.enrollment_identity_kind.as_deref() != Some(mode)
                    || !claim
                        .as_ref()
                        .zip(s.pending_enroll_claim_sha256.as_ref())
                        .is_some_and(|(a, b)| same(a, b))
                    || s.pending_enroll_claim_expires_at_ms.is_none_or(|v| v <= at)
                {
                    if matching {
                        return Err(already_registered());
                    }
                    return Err(Failure::new(
                        Code::SessionLeaseActive,
                        "Enroll request_id cannot be replayed without a valid pending enroll claim.",
                    ));
                }
            }
            previous
        }
        _ => {
            return Err(Failure::invalid(
                "resume_session_id and resume_secret must either both be provided or both omitted.",
            ));
        }
    };
    let replayed = !resumed && existing.is_some();
    let (resume, digest) = if resumed {
        (None, None)
    } else {
        let (s, d) = resume_secret()?;
        (Some(s), Some(d))
    };
    let mut revoked = vec![];
    let env = Environment::get(w, existing.as_ref().map_or(terms.agent, |s| s.agent_id))?;
    let pull = env.wakeup_mode == "pull_only";
    let sid = if let Some(s) = existing {
        if env.status != "active" {
            return Err(Failure::denied("The session environment is not active."));
        }
        if w.query_row(
            "SELECT EXISTS(SELECT 1 FROM session_runtime_lease
            WHERE session_id=? AND lease_expires_at_ms>?)",
            params![s.session_id, at],
            |r| r.get::<_, bool>(0),
        )? {
            return Err(Failure::new(
                Code::SessionLeaseActive,
                "Managed runtime owns this conversation.",
            ));
        }
        if let Some(until) = s
            .active_lease_expires_at_ms
            .filter(|v| s.active_lease_id.is_some() && *v > at)
        {
            return Err(Failure::new(
                Code::SessionLeaseActive,
                "Target AgentSession currently has an active lease.",
            )
            .details(json!({ "lease_expires_at_ms": until, "retry_after_ms": until-at })));
        }
        env.capacity(w, at, Some(s.session_id))?;
        revoked = revoke_tickets(
            w,
            "ticket_origin='enrollment_lease' AND session_id=?2",
            params![at, s.session_id],
        )?;
        w.execute(
            "UPDATE agent_session SET
                active_lease_id=?,active_lease_expires_at_ms=?,active_bridge_instance_id=?,
                last_enroll_request_id=?,resume_secret_sha256=coalesce(?,resume_secret_sha256),
                workspace_root=coalesce(?,workspace_root),model=coalesce(?,model),
                pending_enroll_claim_sha256=CASE WHEN ? THEN NULL ELSE pending_enroll_claim_sha256 END,
                pending_enroll_claim_expires_at_ms=CASE WHEN ? THEN NULL ELSE
                pending_enroll_claim_expires_at_ms END,
                version=version+1,updated_at_ms=max(updated_at_ms,?)
                WHERE session_id=?",
            params![
                lease,
                expires,
                bridge,
                req,
                digest,
                folder.filter(|_| resumed && pull),
                model.filter(|_| resumed && pull),
                resumed,
                resumed,
                at,
                s.session_id
            ],
        )?;
        s.session_id
    } else {
        if key.is_some()
            && w.query_row(
                "SELECT EXISTS(SELECT 1 FROM agent_session
            WHERE enrollment_id=? AND status='active'
            AND enrollment_conversation_key_sha256=?)",
                params![enr.id, key],
                |r| r.get::<_, bool>(0),
            )?
        {
            return Err(already_registered());
        }
        if mode == "conversation"
            && let Some((_, id)) = &identity
            && let Some(ns) = host
            && native_owner(w, ns, id, at)?.is_some()
        {
            return Err(Failure::new(
                Code::ResumeCredentialRequired,
                "Native conversation already registered. Use its authorized resume credential.",
            ));
        }
        let display = request
            .session_name
            .as_deref()
            .filter(|s| !s.trim().is_empty())
            .ok_or_else(|| Failure::new(Code::SessionNameRequired, "First registration needs a name. Call self_profile with operation_id and name, then retry. A role-based name is helpful."))?;
        let display = name(display, "session_name", 128)?;
        env.capacity(w, at, None)?;
        let id = w.allocate()?;
        w.execute(
            "INSERT INTO
                agent_session(session_id,agent_id,name,description,initial_prompt,discoverable,status,binding_status,workspace_root,model,enrollment_id,resume_secret_sha256,active_lease_id,active_lease_expires_at_ms,active_bridge_instance_id,last_enroll_request_id,enrollment_identity_kind,enrollment_conversation_key_sha256,pending_enroll_claim_sha256,pending_enroll_claim_expires_at_ms,created_at_ms,updated_at_ms)
                VALUES(?,?,?,?,?,?,'active','unbound',?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            params![
                id,
                env.agent_id,
                display,
                desc,
                request.initial_prompt,
                terms.discoverable,
                folder.filter(|_| pull),
                model.filter(|_| pull),
                enr.id,
                digest,
                lease,
                expires,
                bridge,
                req,
                mode,
                key,
                claim,
                claim.as_ref().map(|_| at + 300_000),
                at,
                at
            ],
        )?;
        id
    };
    let (ticket, metadata) = lease_ticket(
        w,
        sid,
        &enr.id,
        &lease,
        (at + terms.ticket_ms).min(terms.expires.unwrap_or(i64::MAX)),
    )?;
    touch(w, &enr.id)?;
    let session = Session::get(w, sid)?.detail(&env, false);
    w.notify(Signal::Directory);
    let frame = json!({
        "event": "enrolled",
        "ok": true,
        "session": session,
        "lease_id": lease,
        "lease_ttl_seconds": terms.lease_ms/1000,
        "lease_expires_at_ms": expires,
        "bearer_token": ticket,
        "ticket": metadata,
        "resume_secret": resume,
        "resumed": resumed,
        "replayed": replayed,
        "revoked_ticket_ids": revoked
    });
    Ok(Granted {
        session: sid,
        lease,
        expires,
        ttl_ms: terms.lease_ms,
        frame,
    })
}

fn touch(w: &Write<'_>, id: &str) -> Result<()> {
    w.execute(
        "UPDATE agent_enrollment_token SET
        last_used_at_ms=?1,updated_at_ms=max(updated_at_ms,?1),version=version+1
        WHERE enrollment_id=?2",
        params![w.at, id],
    )?;
    Ok(())
}

#[derive(Deserialize)]
pub struct Proof {
    pub lease_id: String,
    pub session_id: String,
    pub resume_secret: String,
}
impl Proof {
    pub fn subject(&self, db: &Connection, e: &Enrollment, at: i64) -> Result<Session> {
        e.check(db, at)?;
        let s = Session::find(db, Kind::Session.parse(&self.session_id)?)?.ok_or_else(denied)?;
        owns(&s, &e.id, &proof(&self.resume_secret)?)?;
        token(&self.lease_id, "lease_id", 64)?;
        Ok(s)
    }
}
fn live(s: &Session, lease: &str, at: i64) -> Result<()> {
    if s.status != "active" {
        return Err(Failure::conflict("AgentSession is closed."));
    }
    if s.active_lease_id.as_deref() != Some(lease) || s.active_lease_expires_at_ms.is_none_or(|t| t <= at) {
        return Err(Failure::new(
            Code::SessionLeaseActive,
            "Lease is expired or no longer owned by this client.",
        ));
    }
    Ok(())
}
pub fn acknowledge(w: &mut Write<'_>, enr: &Enrollment, credentials: Proof) -> Result<Value> {
    let s = credentials.subject(w, enr, w.at)?;
    live(&s, &credentials.lease_id, w.at)?;
    if s.pending_enroll_claim_sha256.is_some() || s.last_enroll_request_id.is_some() {
        w.execute("UPDATE agent_session SET
            pending_enroll_claim_sha256=NULL,pending_enroll_claim_expires_at_ms=NULL,last_enroll_request_id=NULL,updated_at_ms=max(updated_at_ms,?),version=version+1
            WHERE session_id=?", params![w.at, s.session_id])?;
    }
    Ok(json!({ "ok": true, "acknowledged": true, "session_id": credentials.session_id }))
}
#[derive(Deserialize)]
pub struct Renew {
    #[serde(flatten)]
    pub proof: Proof,
    pub lease_seq: u64,
    pub lease_challenge: String,
    #[serde(default)]
    pub rotate_ticket: bool,
}
pub fn renew(w: &mut Write<'_>, enr: &Enrollment, request: Renew) -> Result<Value> {
    let at = w.at;
    let terms = enr.check(w, at)?;
    let id = Kind::Session.parse(&request.proof.session_id)?;
    let s = Session::find(w, id)?.ok_or_else(denied)?;
    let lease = &request.proof.lease_id;
    owns(&s, &enr.id, &proof(&request.proof.resume_secret)?)?;
    live(&s, lease, at)?;
    let expires = at + terms.lease_ms;
    w.execute("UPDATE agent_session SET
        active_lease_expires_at_ms=?,pending_enroll_claim_sha256=NULL,pending_enroll_claim_expires_at_ms=NULL,last_enroll_request_id=NULL,updated_at_ms=max(updated_at_ms,?),version=version+1
        WHERE session_id=?", params![expires, at, id])?;
    let mut revoked = Vec::new();
    let (ticket, meta) = if request.rotate_ticket {
        revoked = revoke_tickets(
            w,
            "session_id=?2 AND issued_by_lease_id=?3",
            params![at, id, lease],
        )?;
        let (t, m) = lease_ticket(
            w,
            id,
            &enr.id,
            lease,
            (at + terms.ticket_ms).min(terms.expires.unwrap_or(i64::MAX)),
        )?;
        (Some(t), m)
    } else {
        (None, Value::Null)
    };
    touch(w, &enr.id)?;
    Ok(json!({
        "ok": true,
        "bearer_token": ticket,
        "lease_expires_at_ms": expires,
        "lease_id": lease,
        "lease_seq": request.lease_seq,
        "lease_ttl_seconds": terms.lease_ms/1000,
        "replayed": false,
        "revoked_ticket_ids": revoked,
        "ticket": meta
    }))
}

pub fn release(w: &mut Write<'_>, sid: i64, lease: &str, burn: bool) -> Result<Value> {
    let Some(s) = Session::find(w, sid)?.filter(|s| s.active_lease_id.as_deref() == Some(lease)) else {
        return Ok(json!({
            "ok": true,
            "released": false,
            "reason": "lease_not_current",
            "revoked_ticket_ids": [],
            "session_closed": false
        }));
    };
    let at = w.at;
    let revoked = revoke_tickets(
        w,
        "session_id=?2 AND issued_by_lease_id=?3",
        params![at, sid, lease],
    )?;
    let ephemeral = s.enrollment_identity_kind.as_deref() == Some("ephemeral") && s.status == "active";
    let close = ephemeral
        && !w.query_row(
            "SELECT EXISTS(SELECT 1 FROM chat_member m
        JOIN chat c USING(chat_id) WHERE m.session_id=?
        AND m.status='active' AND c.status='active')",
            [sid],
            |r| r.get::<_, bool>(0),
        )?;
    let keep = !burn
        && !close
        && s.pending_enroll_claim_sha256.is_some()
        && s.pending_enroll_claim_expires_at_ms.is_some_and(|t| t > at);
    let public = s.discoverable && !ephemeral;
    w.execute(
        "UPDATE agent_session SET discoverable=?1,status=CASE WHEN ?2 THEN 'closed' ELSE status
        END, binding_status=CASE WHEN ?2 THEN 'closed' ELSE binding_status END,
        active_lease_id=NULL,active_lease_expires_at_ms=NULL,active_bridge_instance_id=NULL,
        pending_enroll_claim_sha256=CASE WHEN ?3 THEN pending_enroll_claim_sha256 END,
        pending_enroll_claim_expires_at_ms=CASE WHEN ?3 THEN pending_enroll_claim_expires_at_ms
        END, last_enroll_request_id=CASE WHEN ?3 THEN last_enroll_request_id
        END,version=version+1,updated_at_ms=max(updated_at_ms,?4)
        WHERE session_id=?5 AND active_lease_id=?6",
        params![public, close, keep, at, sid, lease],
    )?;
    w.notify(Signal::Lease);
    w.notify(Signal::Directory);
    w.notify(Signal::Evict(
        lease.to_string(),
        if burn {
            "explicit_release"
        } else {
            "lease_released"
        },
    ));
    Ok(json!({
        "ok": true,
        "released": true,
        "revoked_ticket_ids": revoked,
        "session_closed": close,
        "discoverable": public
    }))
}

pub fn reclaim(w: &mut Write<'_>) -> Result<usize> {
    let mut last = 0;
    let mut count = 0;
    loop {
        let rows = w
            .prepare(
                "SELECT session_id,active_lease_id FROM agent_session
                WHERE session_id>? AND enrollment_id IS NOT NULL
                AND active_lease_id IS NOT NULL ORDER BY session_id
                LIMIT 200",
            )?
            .query_map([last], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        if rows.is_empty() {
            break;
        }
        for (sid, id) in rows {
            release(w, sid, &id, false)?;
            last = sid;
            count += 1;
        }
    }
    Ok(count)
}

pub fn verify(db: &Connection, expected: Option<&Enrollment>, sid: i64, v: &Value) -> Result<Value> {
    let at = now();
    let s = Session::find(db, sid)?.ok_or_else(denied)?;
    let id = s.enrollment_id.as_ref().ok_or_else(denied)?;
    if let Some(e) = expected {
        e.check(db, at)?;
        if e.id != *id {
            return Err(denied());
        }
    }
    let active = db
        .query_row(
            "SELECT expires_at_ms FROM agent_enrollment_token
            WHERE enrollment_id=? AND status='active'",
            [id],
            |r| r.get::<_, Option<i64>>(0),
        )
        .optional()?
        .ok_or_else(|| {
            Failure::new(
                Code::EnrollmentTokenInvalid,
                "Parent AgentEnrollmentToken is revoked or unavailable.",
            )
        })?;
    if active.is_some_and(|expires| expires <= at) {
        return Err(Failure::new(
            Code::TicketExpired,
            "Parent AgentEnrollmentToken has expired.",
        ));
    }
    owns(&s, id, &proof(v["resume_secret"].as_str().unwrap_or_default())?)?;
    if s.status != "active" {
        return Err(Failure::conflict("Target AgentSession is closed."));
    }
    let ns = v["host_namespace"].as_str().unwrap_or_default().trim();
    let mode = v["session_mode"].as_str().unwrap_or_default();
    let (key, _) = identity_key(
        id,
        mode,
        ns,
        v["client_identity_key"].as_str().unwrap_or_default(),
    )?;
    if s.enrollment_identity_kind.as_deref() != Some(mode)
        || s.enrollment_conversation_key_sha256 != Some(key)
    {
        return Err(mismatch());
    }
    Ok(json!({
        "ok": true,
        "enrollment_id": id,
        "host_namespace": ns,
        "session_id": s.id().internal(),
        "session_mode": mode,
        "verified": true
    }))
}
