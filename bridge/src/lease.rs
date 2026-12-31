//! One stream-bound lease per identity. The caller holds the identity lane
//! until the handle is pinned; incoming waits can subsequently release the lane.
use crate::{
    Fault, Res,
    identity::Config,
    storage::{millis, nonce},
    store::{Record, Store},
};
use reqwest::{Client, Response, header::ACCEPT};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};
use tokio::{
    sync::{Mutex as AsyncMutex, Notify},
    time::timeout,
};

#[derive(Clone)]
pub struct Auth {
    pub cfg: Arc<Config>,
    pub client: Client,
}
fn transport() -> Fault {
    Fault::new("transport_error", "Agent auth stream transport error.")
}
fn unexpected() -> Fault {
    Fault::new("invalid_response", "Invalid agent authentication response.")
}
fn field(v: &Value) -> Res<String> {
    v.as_str()
        .map(str::trim)
        .filter(|v| !v.is_empty())
        .map(str::to_owned)
        .ok_or_else(unexpected)
}
async fn auth_result(resp: Response) -> Res<Value> {
    let status = resp.status().as_u16();
    if resp.status().is_redirection() {
        let mut fault = Fault::new("transport_error", "Agent auth endpoint redirect refused.");
        fault.status = status;
        return Err(fault);
    }
    let bytes = resp.bytes().await.map_err(|_| transport())?;
    let v: Value = serde_json::from_slice(&bytes).map_err(|_| unexpected())?;
    if status >= 400 {
        let e = &v["error"];
        let mut fault = Fault::new(
            e["code"].as_str().unwrap_or("http_error"),
            e["message"].as_str().unwrap_or("Agent auth failed."),
        );
        fault.status = status;
        if e["details"].is_object() {
            fault.details = Some(Box::new(e["details"].clone()));
        }
        return Err(fault);
    }
    if v.is_object() {
        Ok(v)
    } else {
        Err(unexpected())
    }
}
impl Auth {
    fn url(&self, part: &str) -> String {
        format!("{}/api/v1/agent-auth/{part}", self.cfg.base)
    }
    pub async fn discover(&self) -> Res<Value> {
        let r = self
            .client
            .get(self.url("tools"))
            .bearer_auth(&self.cfg.token)
            .header(ACCEPT, "application/json")
            .timeout(self.cfg.timeout)
            .send()
            .await
            .map_err(|_| transport())?;
        let mut data = auth_result(r).await?;
        if !data["tools"].is_array() {
            return Err(unexpected());
        }
        Ok(data["tools"].take())
    }
    async fn post(&self, action: &str, body: &Value, seconds: u64) -> Res<Value> {
        let mut retried = false;
        loop {
            let r = self
                .client
                .post(self.url(action))
                .bearer_auth(&self.cfg.token)
                .header(ACCEPT, "application/json")
                .timeout(Duration::from_secs(seconds))
                .json(body)
                .send()
                .await;
            let result = match r {
                Ok(response) => auth_result(response).await,
                Err(_) => Err(transport()),
            };
            // Only renew is idempotent for the same immutable challenge. This also
            // covers a broken connection after headers, before the full response.
            if action == "renew"
                && !retried
                && matches!(&result, Err(e) if e.status == 0 && e.code == "transport_error")
            {
                retried = true;
                tokio::time::sleep(Duration::from_millis(150)).await;
                continue;
            }
            return result;
        }
    }
    async fn stream(&self, body: &Value) -> Res<Stream> {
        let r = self
            .client
            .post(self.url("lease-stream"))
            .bearer_auth(&self.cfg.token)
            .header(ACCEPT, "application/x-ndjson, application/json")
            .json(body)
            .send()
            .await
            .map_err(|_| transport())?;
        if !r.status().is_success() {
            auth_result(r).await?;
            return Err(unexpected());
        }
        Ok(Stream {
            r,
            remainder: Vec::new(),
        })
    }
    async fn open(&self, key: &str, fields: &Value) -> Res<(Arc<Handle>, Stream, Duration)> {
        let c = &self.cfg;
        let enrollment = c.enrollment.as_ref().ok_or_else(unexpected)?;
        let store = Store::new(c, enrollment, key);
        let mut body = json!({
            "bridge_instance_id":format!("brg_{}",nonce()?),
            "request_id":format!("enr_{}",nonce()?),
            "role_description":c.role_description,
            "initial_prompt":c.initial_prompt,
            "session_mode":enrollment.identity.mode(),
            "session_name":c.session_name,
            "wait_timeout_ms":c.lease_wait_ms
        });
        for (k, v) in [("workspace_root", &c.workspace_root), ("model", &c.model)] {
            if v.is_some() {
                body[k] = json!(v);
            }
        }
        for (name, val) in fields.as_object().unwrap() {
            let dest = if name == "name" {
                "session_name"
            } else {
                name.as_str()
            };
            if val.is_null() {
                body.as_object_mut().unwrap().remove(dest);
            } else {
                body[dest] = val.clone();
            }
        }
        if let Some(s) = &store {
            body["host_namespace"] = json!(enrollment.namespace);
            body["client_identity_key"] = json!(key);
            let first = if body["session_name"]
                .as_str()
                .is_some_and(|s| !s.trim().is_empty())
            {
                Some((
                    field(&body["request_id"])?,
                    field(&body["bridge_instance_id"])?,
                ))
            } else {
                None
            };
            match s.load(first).await? {
                Record::Pending {
                    claim,
                    request,
                    bridge,
                } => {
                    body["request_id"] = json!(request);
                    body["bridge_instance_id"] = json!(bridge);
                    body["enroll_claim_secret"] = json!(claim);
                }
                Record::Saved { sid, secret } => {
                    body["resume_session_id"] = json!(sid);
                    body["resume_secret"] = json!(secret);
                }
                Record::Missing => {}
            }
        }
        let start = Instant::now();
        let mut stream = match self.stream(&body).await {
            Ok(s) => s,
            Err(e)
                if e.status == 409
                    && e.code == "resume_credential_required"
                    && body.get("enroll_claim_secret").is_some() =>
            {
                let Some(s) = store.as_ref() else {
                    return Err(e);
                };
                let Record::Saved { sid, secret } = s.load(None).await? else {
                    return Err(e);
                };
                body.as_object_mut().unwrap().remove("enroll_claim_secret");
                body["request_id"] = json!(format!("enr_{}", nonce()?));
                body["bridge_instance_id"] = json!(format!("brg_{}", nonce()?));
                body["wait_timeout_ms"] = json!(
                    c.lease_wait_ms
                        .saturating_sub(start.elapsed().as_millis() as u64)
                );
                body["resume_session_id"] = json!(sid);
                body["resume_secret"] = json!(secret);
                self.stream(&body).await?
            }
            Err(e) => return Err(e),
        };
        let frame = stream.next().await?;
        if frame["event"] != "enrolled" {
            return Err(unexpected());
        }
        let sid = field(&frame["session"]["session"]["id"])?;
        let lid = field(&frame["lease_id"])?;
        let token = field(&frame["bearer_token"])?;
        let challenge = field(&frame["heartbeat_challenge"])?;
        let is_resume = body.get("resume_session_id").is_some();
        let secret = if is_resume {
            let Some(s) = &store else {
                return Err(Fault::corrupt());
            };
            match s.load(None).await? {
                Record::Saved { sid: old, secret }
                    if old == sid
                        && body["resume_secret"] == secret
                        && body["resume_session_id"] == sid =>
                {
                    secret
                }
                _ => return Err(Fault::corrupt()),
            }
        } else {
            let secret = field(&frame["resume_secret"])?;
            if !secret.starts_with("mar1.") {
                return Err(unexpected());
            }
            secret
        };
        let binding = json!({"lease_id":lid,"session_id":sid,"resume_secret":secret});
        if !is_resume && let Some(s) = store {
            s.finalize(&body, &sid, &secret).await?;
            let _ = self.post("ack-enroll", &binding, 5).await;
        }
        let ttl = frame["lease_ttl_seconds"]
            .as_i64()
            .unwrap_or(180)
            .max(1)
            .saturating_mul(1000);
        let expires = frame["ticket"]["expires_at_ms"].as_i64();
        let ticket_ttl = expires
            .zip(frame["ticket"]["created_at_ms"].as_i64())
            .map_or(1800000, |(e, c)| e.saturating_sub(c).max(60000));
        let interval = frame["heartbeat_interval_seconds"].as_f64().unwrap_or(15.);
        let read = Duration::try_from_secs_f64((interval * 2.5).max(if interval >= 1. {
            5.
        } else {
            1.5
        }))
        .map_err(|_| unexpected())?;
        let h = Arc::new(Handle {
            auth: self.clone(),
            binding,
            closed: AtomicBool::new(false),
            stop: Notify::new(),
            usage: Mutex::new(Usage {
                in_flight: 1,
                last_used: Instant::now(),
            }),
            token: Mutex::new(token),
            state: AsyncMutex::new(Heartbeat {
                seq: frame["heartbeat_seq"].as_i64().unwrap_or(0),
                challenge,
                lease_expires: frame["lease_expires_at_ms"]
                    .as_i64()
                    .unwrap_or_else(|| millis().saturating_add(ttl)),
                lease_ttl: ttl,
                ticket_expires: expires,
                ticket_ttl,
            }),
        });
        Ok((h, stream, read))
    }
}
struct Stream {
    r: Response,
    remainder: Vec<u8>,
}
impl Stream {
    async fn next(&mut self) -> Res<Value> {
        loop {
            if let Some(n) = self.remainder.iter().position(|b| *b == b'\n') {
                let line = self.remainder.drain(..=n).collect::<Vec<_>>();
                if line.iter().all(u8::is_ascii_whitespace) {
                    continue;
                }
                let v: Value = serde_json::from_slice(&line).map_err(|_| unexpected())?;
                if v.is_object() {
                    return Ok(v);
                } else {
                    return Err(unexpected());
                }
            }
            let b = self
                .r
                .chunk()
                .await
                .map_err(|_| transport())?
                .ok_or_else(transport)?;
            self.remainder.extend_from_slice(&b);
        }
    }
}
struct Heartbeat {
    seq: i64,
    challenge: String,
    lease_expires: i64,
    lease_ttl: i64,
    ticket_expires: Option<i64>,
    ticket_ttl: i64,
}
struct Usage {
    in_flight: u32,
    last_used: Instant,
}
pub struct Handle {
    auth: Auth,
    binding: Value,
    closed: AtomicBool,
    stop: Notify,
    usage: Mutex<Usage>,
    token: Mutex<String>,
    state: AsyncMutex<Heartbeat>,
}
impl Handle {
    fn closed(&self) -> bool {
        self.closed.load(Ordering::Acquire)
    }
    fn terminate(&self) -> bool {
        let open = !self.closed.swap(true, Ordering::AcqRel);
        self.stop.notify_one();
        open
    }
    async fn close(&self) {
        if self.terminate() {
            let _ = self.auth.post("release", &self.binding, 2).await;
        }
    }
    async fn observe(self: Arc<Self>, mut stream: Stream, read: Duration) {
        while !self.closed() {
            let next = tokio::select! {
              _ = self.stop.notified() => break,
              result = timeout(read, stream.next()) => result,
            };
            let Ok(Ok(v)) = next else { break };
            match v["event"].as_str() {
                Some("heartbeat") => {
                    if let (Some(seq), Some(ch)) = (v["seq"].as_i64(), v["challenge"].as_str())
                        && !ch.is_empty()
                        && self.update(false, Some((seq, ch))).await.is_err()
                    {
                        break;
                    }
                }
                Some("lease_revoked" | "lease_expired") => break,
                _ => {}
            }
        }
        self.terminate();
    }
    pub fn token(&self) -> Res<String> {
        if self.closed() {
            return Err(Fault::new(
                "handle_closed",
                "EnrolledSessionHandle is closed.",
            ));
        }
        Ok(self.token.lock().unwrap().clone())
    }
    pub async fn rotate(&self) -> Res<String> {
        self.update(true, None).await?;
        self.token()
    }
    async fn update(&self, force: bool, frame: Option<(i64, &str)>) -> Res<()> {
        let mut state = self.state.lock().await;
        if self.closed() {
            return Err(Fault::new(
                "handle_closed",
                "EnrolledSessionHandle is closed.",
            ));
        }
        if let Some((seq, challenge)) = frame
            && seq > state.seq
        {
            state.seq = seq;
            state.challenge = challenge.to_owned();
        }
        let now = millis();
        let rotate = force
            || state
                .ticket_expires
                .is_some_and(|e| e.saturating_sub(now) < state.ticket_ttl.saturating_mul(4) / 10);
        if !rotate
            && state.lease_expires.saturating_sub(now) > state.lease_ttl.saturating_mul(6) / 10
        {
            return Ok(());
        }
        let mut body = self.binding.clone();
        body["lease_seq"] = json!(state.seq);
        body["lease_challenge"] = json!(state.challenge);
        body["rotate_ticket"] = json!(rotate);
        let response = self.auth.post("renew", &body, 10).await.inspect_err(|_| {
            self.terminate();
        })?;
        if self.closed() {
            return Err(Fault::new(
                "handle_closed",
                "EnrolledSessionHandle closed during renew.",
            ));
        }
        if let Some(t) = response["bearer_token"].as_str().filter(|t| !t.is_empty()) {
            *self.token.lock().unwrap() = t.to_owned();
        }
        if let Some(t) = response["ticket"]["expires_at_ms"].as_i64() {
            state.ticket_expires = Some(t);
        }
        if let Some(t) = response["lease_expires_at_ms"].as_i64().filter(|v| *v > 0) {
            state.lease_expires = t;
        }
        Ok(())
    }
}
pub struct Pin(pub Arc<Handle>);
impl Drop for Pin {
    fn drop(&mut self) {
        let mut u = self.0.usage.lock().unwrap();
        u.in_flight -= 1;
        u.last_used = Instant::now();
    }
}
#[derive(Default)]
pub struct Pool(Arc<Mutex<HashMap<String, Arc<Handle>>>>);
impl Pool {
    // Pinning is synchronous under the per-identity lane and the same lock used by eviction.
    pub async fn pin(&self, auth: &Auth, key: &str, fields: &Value) -> Res<Pin> {
        {
            let pool = self.0.lock().unwrap();
            if let Some(h) = pool.get(key).filter(|h| !h.closed()) {
                let mut u = h.usage.lock().unwrap();
                u.in_flight += 1;
                u.last_used = Instant::now();
                return Ok(Pin(h.clone()));
            }
        }
        let opening = Duration::from_millis(auth.cfg.lease_wait_ms.saturating_add(5000).max(10000));
        let (h, stream, read) = timeout(opening, auth.open(key, fields))
            .await
            .map_err(|_| transport())??;
        let identity = key.to_owned();
        self.0.lock().unwrap().insert(identity.clone(), h.clone());
        let owner = Arc::downgrade(&self.0);
        let active = h.clone();
        tokio::spawn(async move {
            active.clone().observe(stream, read).await;
            // A newer lease may have opened while the old task was shutting down.
            // Cleaning up this stream must not evict its successor.
            if let Some(entries) = owner.upgrade() {
                let mut entries = entries.lock().unwrap();
                if entries
                    .get(&identity)
                    .is_some_and(|entry| Arc::ptr_eq(entry, &active))
                {
                    entries.remove(&identity);
                }
            }
        });
        Ok(Pin(h))
    }
    pub fn expired(&self, idle: Option<Duration>) -> Vec<Arc<Handle>> {
        let mut expired = Vec::new();
        self.0.lock().unwrap().retain(|_, h| {
            if h.closed() {
                return false;
            }
            let inactive = {
                let u = h.usage.lock().unwrap();
                u.in_flight == 0 && idle.is_none_or(|d| u.last_used.elapsed() > d)
            };
            if inactive {
                expired.push(h.clone());
            }
            !inactive
        });
        expired
    }
    pub async fn release(batch: Vec<Arc<Handle>>) {
        let mut closing = tokio::task::JoinSet::new();
        for handle in batch {
            closing.spawn(async move { handle.close().await });
        }
        while closing.join_next().await.is_some() {}
    }
}
