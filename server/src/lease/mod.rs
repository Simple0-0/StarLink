//! One task owns admission, stream, challenge sequencing, and conditional release.
//! HTTP futures hold receivers only. Dropping a receiver cannot interrupt a commit.
mod ownership;

use crate::{
    auth::{Enrollment, same},
    error::{Failure, Result},
    signals::Signal,
    store::Db,
};

use ownership::{Granted, Open};
pub use ownership::{Proof, Renew, acknowledge, reclaim, release, resume_secret, verify};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    wire::{canonical, nonce, now},
};
use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
};
use tokio::{
    sync::{broadcast, mpsc, oneshot},
    time::{Duration, Instant},
};
use tokio_util::{sync::CancellationToken, task::TaskTracker};

struct Refresh {
    enrollment: Enrollment,
    request: Renew,
    answer: oneshot::Sender<Result<Value>>,
}

#[derive(Clone)]
pub struct Leases {
    db: Db,
    owners: Arc<Mutex<HashMap<String, mpsc::Sender<Refresh>>>>,
    stop: CancellationToken,
    tasks: TaskTracker,
}
fn closed() -> Failure {
    Failure::new(Code::LeaseStreamRequired, "Lease stream is closed.")
}
fn invalid_challenge() -> Failure {
    Failure::new(
        Code::LeaseStreamRequired,
        "Lease stream is not active or the monotonic lease challenge is invalid/already consumed.",
    )
}
fn frame(v: &Value) -> String {
    canonical(v) + "\n"
}
fn challenge() -> Result<String> {
    Ok(format!("lch_{}", nonce(24)?))
}

struct Challenges {
    seq: u64,
    latest: String,
    prior: Option<String>,
    consumed: Option<(u64, bool, Value)>,
    expires: i64,
}
impl Challenges {
    fn next(&mut self) -> Result<()> {
        self.prior = Some(std::mem::replace(&mut self.latest, challenge()?));
        self.seq += 1;
        Ok(())
    }
    async fn renew(&mut self, db: &Db, enr: Enrollment, r: Renew) -> Result<Value> {
        let seq = r.lease_seq;
        let rotate = r.rotate_ticket;
        if now() >= self.expires {
            return Err(invalid_challenge());
        }
        let expected = if seq == self.seq {
            Some(&self.latest)
        } else if self.seq.checked_sub(1) == Some(seq) {
            self.prior.as_ref()
        } else {
            None
        };
        if !expected.is_some_and(|c| same(c, &r.lease_challenge)) {
            return Err(invalid_challenge());
        }
        if let Some((last, rot, result)) = &self.consumed {
            if seq < *last || seq == *last && rotate != *rot {
                return Err(invalid_challenge());
            }
            if *last == seq {
                db.read(move |db| {
                    let at = now();
                    let s = r.proof.subject(db, &enr, at)?;
                    if s.active_lease_id.as_ref() != Some(&r.proof.lease_id)
                        || s.status != "active"
                        || s.active_lease_expires_at_ms.is_none_or(|v| v <= at)
                    {
                        return Err(Failure::denied("Invalid session or expired lease."));
                    }
                    Ok(())
                })
                .await?;
                let mut replay = result.clone();
                replay["replayed"] = true.into();
                return Ok(replay);
            }
        }
        let receipt = db.write(move |w| ownership::renew(w, &enr, r)).await?;
        self.expires = receipt["lease_expires_at_ms"]
            .as_i64()
            .ok_or_else(|| Failure::store("Renew receipt has no expiration."))?;
        self.consumed = Some((seq, rotate, receipt.clone()));
        Ok(receipt)
    }
}

impl Leases {
    pub fn new(db: Db, stop: CancellationToken, tasks: TaskTracker) -> Self {
        Self {
            db,
            owners: Arc::default(),
            stop,
            tasks,
        }
    }
    pub async fn renew(&self, enr: Enrollment, request: Renew) -> Result<Value> {
        let sender = self
            .owners
            .lock()
            .map_err(|_| closed())?
            .get(&request.proof.lease_id)
            .cloned()
            .ok_or_else(closed)?;
        let (answer, rx) = oneshot::channel();
        sender
            .try_send(Refresh {
                request,
                enrollment: enr,
                answer,
            })
            .map_err(|e| {
                if matches!(e, mpsc::error::TrySendError::Full(_)) {
                    Failure::busy()
                } else {
                    closed()
                }
            })?;
        rx.await.map_err(|_| closed())?
    }
    pub async fn open(&self, enr: Enrollment, r: Open) -> Result<mpsc::Receiver<String>> {
        let (ready, head) = oneshot::channel();
        let (out, input) = mpsc::channel::<String>(3);
        let worker = self.clone();
        self.tasks.spawn(async move {
            let permit = worker.db.reserve_finish();
            let mut events = worker.db.subscribe();
            let wait = r.wait_timeout_ms.unwrap_or(1000).clamp(0, 5000) as u64;
            let deadline = Instant::now() + Duration::from_millis(wait);
            let request = Arc::new(r);
            let grant = loop {
                if ready.is_closed() || worker.stop.is_cancelled() {
                    return;
                }
                let (request, enr) = (request.clone(), enr.clone());
                match worker
                    .db
                    .write(move |w| ownership::enroll(w, &enr, &request))
                    .await
                {
                    Ok(g) => break g,
                    Err(e) if e.code == Code::SessionLeaseActive && Instant::now() < deadline => {
                        let tick = deadline.min(Instant::now() + Duration::from_millis(200));
                        loop {
                            tokio::select! {
                                _ = worker.stop.cancelled() => return,
                                _ = out.closed() => return,
                                _ = tokio::time::sleep_until(tick) => break,
                                change = events.recv() => if matches!(change, Ok(Signal::Lease) | Err(_)) { break },
                            }
                        }
                    }
                    Err(e) => {
                        let _ = ready.send(Err(e));
                        return;
                    }
                }
            };
            let sid = grant.session;
            let lease = grant.lease.clone();
            worker.own(grant, ready, out, events).await;
            if let Ok(mut owners) = worker.owners.lock() {
                owners.remove(&lease);
            }
            if let Err(e) = permit.execute(move |w| release(w, sid, &lease, false)).await {
                eprintln!("Lease cleanup failed for ses_{sid}: {}", e.code.as_str());
                worker.stop.cancel();
            }
        });
        head.await.map_err(|_| Failure::closing())??;
        Ok(input)
    }

    async fn own(
        &self,
        mut grant: Granted,
        ready: oneshot::Sender<Result<()>>,
        out: mpsc::Sender<String>,
        mut events: broadcast::Receiver<Signal>,
    ) {
        let Ok(first) = challenge() else {
            return;
        };
        let mut challenges = Challenges {
            latest: first,
            prior: None,
            consumed: None,
            expires: grant.expires,
            seq: 0,
        };
        let (tx, mut incoming) = mpsc::channel(4);
        let id = grant.lease;
        if let Ok(mut owners) = self.owners.lock() {
            owners.insert(id.clone(), tx);
        } else {
            return;
        }
        let heartbeat = Duration::from_millis((grant.ttl_ms / 4).clamp(50, 15_000) as u64);
        grant.frame["heartbeat_interval_seconds"] = heartbeat.as_secs_f64().into();
        grant.frame["heartbeat_seq"] = 0.into();
        grant.frame["heartbeat_challenge"] = challenges.latest.clone().into();
        if self.stop.is_cancelled()
            || out.try_send(frame(&grant.frame)).is_err()
            || ready.send(Ok(())).is_err()
        {
            return;
        }
        drop(grant.frame);
        let mut next = Instant::now() + heartbeat;
        let reason = loop {
            let ms = challenges.expires - now();
            if ms <= 0 {
                break None;
            }
            tokio::select! {
                _ = self.stop.cancelled() => break Some("server_shutdown"),
                _ = out.closed() => return,
                _ = tokio::time::sleep_until(next.min(Instant::now() + Duration::from_millis(ms as u64))) => {
                    if challenges.expires <= now() { break None; }
                    if challenges.next().is_err() { return; }
                    let beat = json!({
                        "event": "heartbeat",
                        "challenge": challenges.latest,
                        "lease_id": id,
                        "seq": challenges.seq,
                        "server_time_ms": now()
                    });
                    if out.try_send(frame(&beat)).is_err() { return; }
                    next = Instant::now() + heartbeat;
                }
                change = events.recv() => match change {
                    Ok(Signal::Evict(target, reason)) if target == id => break Some(reason),
                    Err(broadcast::error::RecvError::Lagged(_)) => {
                        // A delayed receiver may have missed a targeted eviction.
                        // Only a confirmed loss of ownership ends a healthy lease.
                        let sid = grant.session;
                        let expected = id.clone();
                        let live = self.db.read(move |db| {
                            Ok(db.query_row(
                                "SELECT EXISTS(SELECT 1 FROM agent_session WHERE session_id=? AND active_lease_id=?)",
                                rusqlite::params![sid,expected], |r| r.get::<_,bool>(0)
                            )?)
                        }).await;
                        match live {
                            Ok(false) => break Some("lease_revoked"),
                            Ok(true) => (),
                            Err(e) if e.code == Code::RuntimeBusy => (),
                            Err(_) => break Some("lease_revoked"),
                        }
                    }
                    Err(broadcast::error::RecvError::Closed) => return,
                    _ => {}
                },
                request = incoming.recv() => {
                    let Some(Refresh { enrollment, request, answer }) = request else { return; };
                    let result = challenges.renew(&self.db, enrollment, request).await;
                    let _ = answer.send(result);
                }
            }
        };
        let closing = if let Some(reason) = reason {
            json!({ "event": "lease_revoked", "reason": reason, "lease_id": id, "server_time_ms": now() })
        } else {
            json!({ "event": "lease_expired", "lease_id": id, "server_time_ms": now() })
        };
        let _ = out.try_send(frame(&closing));
    }
}
