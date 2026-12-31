use crate::{
    error::{Failure, Result},
    signals::Signal,
    store::{Db, Write},
};
use rusqlite::{Connection, OptionalExtension, params};
use starlink_domain::{
    Code,
    wire::{SessionId, nonce, now, random_id, sha},
};
use subtle::ConstantTimeEq;

pub fn same(a: &str, b: &str) -> bool {
    bool::from(a.as_bytes().ct_eq(b.as_bytes()))
}

#[derive(Clone)]
pub struct Actor(Identity);
#[derive(Clone)]
enum Identity {
    Console,
    Operator {
        id: String,
    },
    Ticket {
        ticket: String,
        session: SessionId,
        expires: Option<i64>,
    },
}
impl Actor {
    pub fn key(&self) -> String {
        match &self.0 {
            Identity::Console => "console:local".into(),
            Identity::Operator { id } => format!("operator:{id}"),
            Identity::Ticket { session, .. } => session.principal(),
        }
    }
    pub fn session(&self) -> Result<SessionId> {
        match self.0 {
            Identity::Ticket { session, .. } => Ok(session),
            _ => Err(Failure::denied("A collaboration ticket is required.")),
        }
    }
    pub fn ticket(&self) -> Option<&str> {
        match &self.0 {
            Identity::Ticket { ticket, .. } => Some(ticket),
            _ => None,
        }
    }
    pub fn operator(&self) -> Option<&str> {
        if let Identity::Operator { id } = &self.0 {
            Some(id)
        } else {
            None
        }
    }
    pub fn mode(&self) -> &'static str {
        match self.0 {
            Identity::Console => "local_console",
            Identity::Operator { .. } => "operator",
            Identity::Ticket { .. } => "agent_session",
        }
    }
    pub fn control(&self) -> Result<()> {
        if self.ticket().is_none() {
            Ok(())
        } else {
            Err(Failure::denied("Control Plane authentication required."))
        }
    }
    pub fn expiration(&self) -> Option<i64> {
        match self.0 {
            Identity::Ticket { expires, .. } => expires,
            _ => None,
        }
    }
    pub fn recheck(&self, db: &Connection, at: i64) -> Result<()> {
        self.checked_expiry(db, at).map(|_| ())
    }
    // A wait can outlive the credential deadline captured when it started.
    // Return the expiration from the same snapshot that authenticated this poll.
    pub fn checked_expiry(&self, db: &Connection, at: i64) -> Result<Option<i64>> {
        match &self.0 {
            Identity::Console => Ok(None),
            Identity::Operator { id } => check_operator(db, id, None).map(|_| None),
            Identity::Ticket { session, ticket, .. } => {
                let live = authenticate_ticket(db, ticket, None, at)?;
                if live.session()? != *session {
                    return Err(Failure::denied("Invalid session binding."));
                }
                Ok(live.expiration())
            }
        }
    }
}

pub fn bearer(header: Option<&str>) -> Result<&str> {
    let header = header.filter(|s| !s.is_empty()).ok_or_else(|| {
        Failure::new(
            Code::AuthenticationRequired,
            "Missing Authorization Bearer token.",
        )
    })?;
    let (_, token) = header
        .trim()
        .split_once(' ')
        .filter(|(s, _)| s.eq_ignore_ascii_case("bearer"))
        .ok_or_else(|| {
            Failure::new(
                Code::TicketInvalid,
                "Authorization header must use Bearer scheme.",
            )
        })?;

    if token.trim().is_empty() {
        return Err(Failure::new(Code::TicketInvalid, "Empty Bearer token."));
    }
    Ok(token.trim())
}
fn parts<'a>(raw: &'a str, prefix: &str, code: Code) -> Result<(&'a str, &'a str)> {
    raw.strip_prefix(prefix)
        .and_then(|v| v.split_once('.'))
        .filter(|(id, secret)| !id.is_empty() && !secret.is_empty())
        .ok_or_else(|| {
            Failure::new(
                code,
                match code {
                    Code::EnrollmentTokenInvalid => {
                        "Malformed agent enrollment token (expected mae1.<enrollment_id>.<secret>)."
                    }
                    Code::OperatorCredentialInvalid => {
                        "Malformed operator credential token (expected mao1.<credential_id>.<secret>)."
                    }
                    _ => "Malformed access ticket token.",
                },
            )
        })
}
pub fn mint(prefix: &str, id: &str) -> Result<(String, String)> {
    let body = nonce(32)?;
    Ok((format!("{prefix}.{id}.{body}"), sha(body)))
}

pub async fn collaboration(db: &Db, raw: &str) -> Result<Actor> {
    if raw.starts_with("mae1.") {
        return Err(Failure::new(
            Code::EnrollmentTokenNotForMcp,
            "Agent enrollment token (mae1.*) cannot call MCP or collaboration endpoints directly; use starlink-bridge or open a streaming lease via POST /api/v1/agent-auth/lease-stream.",
        ));
    }
    if raw.starts_with("mac1.") {
        return Err(Failure::new(
            Code::ConsoleTokenNotForCollaboration,
            "Local console token (mac1.*) cannot be used on MCP or collaboration endpoints.",
        ));
    }
    if raw.starts_with("mao1.") {
        return Err(Failure::new(
            Code::OperatorTokenNotForCollaboration,
            "Operator maintenance credential (mao1.*) cannot be used on MCP or collaboration endpoints.",
        ));
    }
    let (id, secret) = parts(raw, "mam1.", Code::TicketInvalid)?;
    let (id, digest) = (id.to_owned(), sha(secret));
    db.read(move |db| authenticate_ticket(db, &id, Some(&digest), now()))
        .await
}

fn authenticate_ticket(db: &Connection, id: &str, digest: Option<&str>, at: i64) -> Result<Actor> {
    let mut statement = db.prepare_cached(
        "SELECT t.status,t.secret_sha256,t.expires_at_ms,t.session_id,t.ticket_origin,
        s.status,a.status,e.status,e.expires_at_ms,p.status,s.enrollment_id=t.issued_by_enrollment_id,
        s.active_lease_id=t.issued_by_lease_id,s.active_lease_expires_at_ms,
        r.runtime_instance_id=t.issued_by_runtime_id,r.lease_expires_at_ms
        FROM access_ticket t LEFT JOIN agent_session s
        ON s.session_id=t.session_id LEFT JOIN registered_agent a
        ON a.agent_id=s.agent_id LEFT JOIN agent_enrollment_token e
        ON e.enrollment_id=t.issued_by_enrollment_id
        LEFT JOIN registered_agent p ON p.agent_id=e.agent_id
        LEFT JOIN session_runtime_lease r ON r.session_id=s.session_id
        WHERE ticket_id=?",
    )?;
    let mut cursor = statement.query([id])?;
    let invalid = || Failure::new(Code::TicketInvalid, "Invalid access ticket.");
    let row = cursor.next()?.ok_or_else(invalid)?;
    let active = |i: usize| {
        row.get::<_, Option<String>>(i)
            .map(|v| v.as_deref() == Some("active"))
    };
    if !active(0)? {
        return Err(Failure::new(
            Code::TicketRevoked,
            "Access ticket has been revoked.",
        ));
    }
    let secret = row.get::<_, Option<String>>(1)?.ok_or_else(invalid)?;
    let expires: Option<i64> = row.get(2)?;
    if expires.is_some_and(|t| t <= at) {
        return Err(Failure::new(Code::TicketExpired, "Access ticket has expired."));
    }
    if !active(5)? {
        return Err(Failure::denied("Bound AgentSession is closed or unavailable."));
    }
    if !active(6)? {
        return Err(Failure::denied(
            "Parent RegisteredAgent is disabled or unavailable.",
        ));
    }
    match row.get::<_, String>(4)?.as_str() {
        "manual" => {}
        "enrollment_lease" => {
            if !active(7)? {
                return Err(Failure::new(
                    Code::TicketRevoked,
                    "Parent AgentEnrollmentToken has been revoked or deleted.",
                ));
            }
            if row.get::<_, Option<i64>>(8)?.is_some_and(|t| t <= at) {
                return Err(Failure::new(
                    Code::TicketExpired,
                    "Parent AgentEnrollmentToken has expired.",
                ));
            }
            if !active(9)? || row.get::<_, Option<bool>>(10)? != Some(true) {
                return Err(Failure::denied("Enrollment authorization is inactive."));
            }
            if row.get::<_, Option<bool>>(11)? != Some(true)
                || row.get::<_, Option<i64>>(12)?.is_none_or(|t| t <= at)
            {
                return Err(Failure::new(
                    Code::TicketExpired,
                    "Session lease bound to this access ticket has expired or been replaced.",
                ));
            }
        }
        "managed_runtime" => {
            if row.get::<_, Option<bool>>(13)? != Some(true)
                || row.get::<_, Option<i64>>(14)?.is_none_or(|t| t <= at)
            {
                return Err(Failure::new(
                    Code::TicketExpired,
                    "Managed runtime lease bound to this access ticket has expired or been replaced.",
                ));
            }
        }
        _ => return Err(invalid()),
    }
    if digest.is_some_and(|d| !same(&secret, d)) {
        return Err(Failure::new(Code::TicketInvalid, "Invalid access ticket secret."));
    }
    Ok(Actor(Identity::Ticket {
        ticket: id.to_owned(),
        session: SessionId(row.get(3)?),
        expires,
    }))
}

pub async fn control(db: &Db, raw: &str, console: Option<&str>) -> Result<Actor> {
    if raw.starts_with("mac1.") {
        if console.is_some_and(|key| same(raw, key)) {
            return Ok(Actor(Identity::Console));
        }
        return Err(Failure::new(
            Code::OperatorCredentialInvalid,
            "Invalid local console secret.",
        ));
    }
    if raw.starts_with("mam1.") || raw.starts_with("mae1.") {
        return Err(Failure::denied(
            "Collaboration or enrollment credentials cannot access Control Plane endpoints; use the local console or an operator credential (mao1.*).",
        ));
    }
    let (id, secret) = parts(raw, "mao1.", Code::OperatorCredentialInvalid)?;
    let (id, digest) = (id.to_owned(), sha(secret));
    db.read(move |db| {
        check_operator(db, &id, Some(&digest))?;
        Ok(Actor(Identity::Operator { id }))
    })
    .await
}
fn check_operator(db: &Connection, id: &str, digest: Option<&str>) -> Result<()> {
    let (status, stored): (String, String) = db
        .query_row(
            "SELECT status,secret_sha256 FROM operator_credential
            WHERE credential_id=?",
            [id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?
        .ok_or_else(|| Failure::new(Code::OperatorCredentialInvalid, "Invalid operator credential."))?;
    if status != "active" {
        return Err(Failure::new(
            Code::OperatorCredentialRevoked,
            "Operator credential has been revoked.",
        ));
    }
    if digest.is_some_and(|s| !same(s, &stored)) {
        return Err(Failure::new(
            Code::OperatorCredentialInvalid,
            "Invalid operator credential secret.",
        ));
    }
    Ok(())
}

#[derive(Clone)]
pub struct Enrollment {
    pub id: String,
    digest: String,
}
pub struct Terms {
    pub agent: i64,
    pub discoverable: bool,
    pub lease_ms: i64,
    pub ticket_ms: i64,
    pub expires: Option<i64>,
    pub version: i64,
}
impl Enrollment {
    pub async fn authenticate(db: &Db, raw: &str) -> Result<Self> {
        let (id, secret) = parts(raw, "mae1.", Code::EnrollmentTokenInvalid)?;
        let identity = Self {
            id: id.into(),
            digest: sha(secret),
        };
        db.read(move |db| {
            identity.check(db, now())?;
            Ok(identity)
        })
        .await
    }
    pub fn check(&self, db: &Connection, at: i64) -> Result<Terms> {
        let mut stmt = db.prepare_cached("SELECT
            e.status,e.secret_sha256,e.expires_at_ms,e.agent_id,e.default_discoverable,e.lease_ttl_seconds,e.ticket_ttl_seconds,a.status,a.wakeup_mode,e.version
            FROM agent_enrollment_token e JOIN registered_agent a USING(agent_id)
            WHERE enrollment_id=?")?;
        let mut rows = stmt.query([&self.id])?;
        let r = rows
            .next()?
            .ok_or_else(|| Failure::new(Code::EnrollmentTokenInvalid, "Invalid agent enrollment token."))?;
        if r.get::<_, String>(0)? != "active" {
            return Err(Failure::new(
                Code::TicketRevoked,
                "Agent enrollment token has been revoked.",
            ));
        }
        if r.get::<_, Option<i64>>(2)?.is_some_and(|v| v <= at) {
            return Err(Failure::new(
                Code::TicketExpired,
                "Agent enrollment token has expired.",
            ));
        }
        if !same(&r.get::<_, String>(1)?, &self.digest) {
            return Err(Failure::new(
                Code::EnrollmentTokenInvalid,
                "Invalid agent enrollment token secret.",
            ));
        }
        if r.get::<_, String>(7)? != "active" {
            return Err(Failure::denied(
                "Parent RegisteredAgent is disabled or unavailable.",
            ));
        }
        if !matches!(r.get::<_, String>(8)?.as_str(), "pull_only" | "http_push") {
            return Err(Failure::denied(
                "Agent enrollment tokens are only permitted for pull_only or http_push agents.",
            ));
        }
        Ok(Terms {
            agent: r.get(3)?,
            discoverable: r.get(4)?,
            lease_ms: r.get::<_, i64>(5)? * 1000,
            ticket_ms: r.get::<_, i64>(6)? * 1000,
            expires: r.get(2)?,
            version: r.get(9)?,
        })
    }
}

pub fn new_ticket(
    w: &mut Write<'_>,
    s: SessionId,
    origin: TicketOrigin<'_>,
    expires: Option<i64>,
) -> Result<(String, String)> {
    let enrollment_actor;
    let mut runtime = None;
    let (kind, actor, eid, lease) = match origin {
        TicketOrigin::Managed { worker, instance } => {
            runtime = Some(instance);
            ("managed_runtime", Some(worker), None, None)
        }
        TicketOrigin::Manual(actor) => ("manual", Some(actor), None, None),
        TicketOrigin::Enrollment { enrollment, lease } => {
            enrollment_actor = format!("enrollment:{enrollment}");
            (
                "enrollment_lease",
                Some(enrollment_actor.as_str()),
                Some(enrollment),
                Some(lease),
            )
        }
    };
    let id = if runtime.is_some() {
        random_id("tk_rt_", 10)?
    } else if eid.is_some() {
        random_id("tk_enr_", 10)?
    } else {
        random_id("tk_", 12)?
    };
    let (token, digest) = mint("mam1", &id)?;
    w.execute(
        "INSERT INTO
            access_ticket(ticket_id,status,secret_sha256,session_id,ticket_origin,issued_by_actor,expires_at_ms,issued_by_enrollment_id,issued_by_lease_id,issued_by_runtime_id,version,created_at_ms,updated_at_ms)
            VALUES (?,'active',?,?,?,?,?,?,?,?,0,?,?)",
        params![id, digest, s.0, kind, actor, expires, eid, lease, runtime, w.at, w.at],
    )?;
    Ok((id, token))
}
pub enum TicketOrigin<'a> {
    Manual(&'a str),
    Managed { worker: &'a str, instance: &'a str },
    Enrollment { enrollment: &'a str, lease: &'a str },
}

pub fn revoke_tickets(
    w: &mut Write<'_>,
    filter: &'static str,
    params: impl rusqlite::Params,
) -> Result<Vec<String>> {
    // ?1 is the write snapshot's timestamp. All other predicates are constants in this crate.
    let query = format!(
        "UPDATE access_ticket SET
        status='revoked',updated_at_ms=max(updated_at_ms,?1),version=version+1
        WHERE status='active' AND ({filter}) RETURNING ticket_id"
    );
    let ids = w
        .prepare_cached(&query)?
        .query_map(params, |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    if !ids.is_empty() {
        w.notify(Signal::TicketsRevoked(ids.as_slice().into()));
    }
    Ok(ids)
}
