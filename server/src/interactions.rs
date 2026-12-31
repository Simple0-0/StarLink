//! Only a live driver can open a human interaction. Answers are short lived.
//! Losing a control response must not cause a second native write.
use crate::{
    auth::Actor,
    cli::Settings,
    error::{Failure, Result},
    managed::Authority,
    store::Db,
};
use serde_json::{Value, json};
use starlink_domain::{
    Code, Fault,
    wire::{Kind, fingerprint, now, random_id},
};
use starlink_runtime::{Call, InteractionKind, RuntimeIdentity, interaction::*};
use std::{
    collections::{HashMap, VecDeque},
    sync::{Arc, Mutex, MutexGuard},
    time::Duration,
};
use tokio::sync::Notify;
use tokio_util::sync::CancellationToken;

#[derive(Clone)]
pub struct Interactions(Arc<Hub>);
struct Hub {
    instance: String,
    local: bool,
    remote: bool,
    db: Db,
    stop: CancellationToken,
    state: Mutex<Book>,
}
#[derive(Default)]
struct Book {
    revision: u64,
    records: HashMap<String, Entry>,
    replies: VecDeque<Receipt>,
}
struct Receipt {
    at: i64,
    key: (String, String, String),
    hash: String,
    data: Value,
}
struct Entry {
    owner: Arc<Authority>,
    key: RequestKey,
    kind: InteractionKind,
    request: Option<NativeInteraction>,
    created: i64,
    expires: i64,
    finished: Option<i64>,
    version: i64,
    write: WriteState,
    end: Option<End>,
    detail: String,
    actor: Option<Actor>,
    answer: Option<Response>,
    wake: Arc<Notify>,
}
fn stale() -> Fault {
    Fault::new(Code::InteractionExpired, "Interaction has expired.")
}
impl Entry {
    fn status(&self) -> &'static str {
        match self.write {
            WriteState::Pending => "pending",
            WriteState::Accepted => "accepted",
            WriteState::Writing(Purpose::HumanResponse) => "writing",
            WriteState::Finished(_, Written::Unknown) => "unknown",
            WriteState::Finished(Purpose::HumanResponse, Written::Written) => "written",
            WriteState::Finished(Purpose::HumanResponse, Written::NotWritten) => "not_written",
            _ => match self.end {
                Some(End::Expired) => "expired",
                Some(End::NativeResolved | End::NativeCancelled | End::UserCancelled | End::Superseded) => {
                    "withdrawn"
                }
                _ => "unavailable",
            },
        }
    }
    fn end(&mut self, reason: End, detail: &str) -> bool {
        if self.write.end(reason).is_err() {
            return false;
        }
        self.end = Some(reason);
        self.detail = detail.into();
        self.finalize();
        true
    }
    fn finalize(&mut self) {
        self.finished = Some(now());
        self.answer = None;
        self.actor = None;
        self.request = None;
        self.version += 1;
        self.wake.notify_one();
    }
    fn summary(&self, id: &str, at: i64) -> Value {
        let o = &self.owner;
        json!({"agent_id":Kind::Agent.id(o.agent_id),"agent_name":o.agent_name,"can_respond":matches!(self.write,WriteState::Pending),"created_at_ms":self.created,"driver_kind":o.driver,"expires_at_ms":self.expires,
          "host_label":o.host,"interaction_id":id,"kind":self.kind,"remaining_ms":(self.expires-at).max(0),
          "runtime_instance_id":o.runtime.instance,"session_id":Kind::Session.id(o.runtime.session.0),
          "session_name":o.session_name,"status":self.status(),"version":self.version})
    }
    fn detail(&self, id: &str, at: i64) -> Value {
        let mut row = self.summary(id, at);
        if let Some(req) = &self.request {
            if let (Some(fields), Value::Object(extra)) = (row.as_object_mut(), req.public()) {
                fields.extend(extra);
            }
            row["workspace_root"] = json!(self.owner.workspace)
        } else {
            row["end_reason"] = json!(self.end);
            row["end_detail"] = json!(self.detail);
            row["permission"] = Value::Null;
            row["user_input"] = Value::Null;
        }
        row
    }
}
impl Interactions {
    pub fn new(db: Db, settings: &Settings, stop: CancellationToken) -> Result<Self> {
        Ok(Self(Arc::new(Hub {
            instance: random_id("srv_", 8)?,
            local: settings.console.is_some(),
            remote: settings.options.allow_remote_operator_runtime_interactions,
            db,
            stop,
            state: Mutex::default(),
        })))
    }
    pub fn port(&self, authority: Arc<Authority>) -> Arc<dyn InteractionPort> {
        Arc::new(Port {
            hub: self.clone(),
            authority,
        })
    }
    pub fn available(&self) -> bool {
        (self.0.local || self.0.remote) && !self.0.stop.is_cancelled()
    }
    pub fn allowed(&self, actor: &Actor) -> bool {
        actor.mode() == "local_console" || actor.operator().is_some() && self.0.remote
    }
    pub fn close(&self, runtime: &RuntimeIdentity) {
        let mut b = self.lock();
        let mut changed = false;
        for item in b.records.values_mut().filter(|e| e.owner.runtime == *runtime) {
            if let WriteState::Writing(purpose) = item.write {
                item.write = WriteState::Finished(purpose, Written::Unknown);
                item.end.get_or_insert(End::RuntimeClosed);
                item.detail = "runtime_closed_during_write".into();
                item.finalize();
                changed = true;
            } else {
                changed |= item.end(End::RuntimeClosed, "runtime_closed");
            }
        }
        if changed {
            self.changed(&mut b);
        }
    }
    fn lock(&self) -> MutexGuard<'_, Book> {
        self.0.state.lock().unwrap_or_else(|e| e.into_inner())
    }
    fn changed(&self, b: &mut Book) {
        b.revision += 1;
        self.0.db.interaction_changed();
    }
    fn refresh(&self, b: &mut Book, at: i64) {
        let mut changed = false;
        let mut done = Vec::new();
        for (k, row) in &mut b.records {
            if at >= row.expires && row.finished.is_none() {
                changed |= row.end(End::Expired, "interaction_wait_timeout");
            }
            if let Some(time) = row.finished {
                done.push((time, k.clone()))
            }
        }
        if changed {
            self.changed(b)
        }
        done.sort_unstable();
        for (index, (timestamp, k)) in done.iter().rev().enumerate() {
            if index >= 1024 || *timestamp <= at - 600000 {
                b.records.remove(k);
            }
        }
        while b.replies.len() > 1024 || b.replies.front().is_some_and(|r| r.at <= at - 600000) {
            b.replies.pop_front();
        }
    }
    pub fn control(&self, actor: &Actor, path: &Value, q: &Value, body: &Value) -> Result<Value> {
        if !self.allowed(actor) {
            return Err(Failure::denied(
                "Current control actor is not authorized to view or respond to runtime interactions.",
            ));
        }
        let mut b = self.lock();
        let at = now();
        self.refresh(&mut b, at);
        if let Some(id) = path["interaction_id"].as_str() {
            if !body.is_null() {
                return self.submit(&mut b, actor, id, body, at);
            }
            let data = b
                .records
                .get(id)
                .ok_or_else(|| Failure::missing(format!("Runtime interaction '{id}' was not found.")))?
                .detail(id, at);
            return Ok(json!({"ok":true,"interaction":data}));
        }
        let sid = q["session_id"]
            .as_str()
            .map(|v| Kind::Session.parse(v))
            .transpose()?;
        let kind = q["kind"].as_str();
        let limit = crate::directory::limit(q)?;
        let mut skip = 0;
        if let Some(cursor) = q["cursor"].as_str() {
            let parts = cursor.splitn(3, ':').collect::<Vec<_>>();
            if parts.len() != 3 || parts[0] != self.0.instance {
                return Err(Failure::conflict(
                    "Runtime interaction cursor expired (service restarted); refresh list.",
                ));
            }
            let parse = |s: &str| {
                s.parse::<i64>()
                    .map_err(|_| Failure::invalid("Malformed runtime interaction cursor."))
            };
            let start = parse(parts[2])?;
            if parse(parts[1])? != b.revision as i64 || start < 0 {
                return Err(Failure::conflict(
                    "Runtime interaction list changed during pagination; refresh list.",
                ));
            }
            skip = start as usize;
        }
        let pending = b
            .records
            .values()
            .filter(|r| matches!(r.write, WriteState::Pending))
            .count();
        let mut items = b
            .records
            .iter()
            .filter(|(_, r)| {
                r.finished.is_none()
                    && sid.is_none_or(|s| s == r.owner.runtime.session.0)
                    && kind.is_none_or(|v| json!(r.kind) == v)
            })
            .collect::<Vec<_>>();
        items.sort_unstable_by_key(|(key, row)| (row.created, *key));
        let next = (skip + limit < items.len())
            .then(|| format!("{}:{}:{}", self.0.instance, b.revision, skip + limit));
        let rows = items
            .into_iter()
            .skip(skip)
            .take(limit)
            .map(|(id, r)| r.summary(id, at))
            .collect::<Vec<_>>();
        Ok(
            json!({"ok":true,"can_respond":true,"channel_available":self.available(),"instance_id":self.0.instance,
          "revision":b.revision,"pending_count":pending,"next_cursor":next,"interactions":rows}),
        )
    }
    fn submit(&self, b: &mut Book, actor: &Actor, id: &str, body: &Value, at: i64) -> Result<Value> {
        let op = crate::chat::operation(body)?.trim();
        let ver = body["expected_version"]
            .as_i64()
            .filter(|v| *v > 0)
            .ok_or_else(|| Failure::invalid("Invalid expected_version."))?;
        if op.is_empty() || op.chars().count() > 128 {
            return Err(Failure::invalid("Invalid interaction operation_id."));
        }
        let key = (actor.key(), id.to_owned(), op.to_owned());
        let hash = fingerprint(&json!([ver, id, body["response"]]));
        if let Some(r) = b.replies.iter().find(|r| r.key == key) {
            if r.hash != hash {
                return Err(Failure::new(
                    Code::CommandConflict,
                    "Interaction operation was reused with another answer.",
                ));
            }
            return Ok(r.data.clone());
        }
        let e = b
            .records
            .get_mut(id)
            .filter(|r| r.finished.is_none())
            .ok_or_else(|| {
                Failure::new(
                    Code::InteractionExpired,
                    format!("Runtime interaction '{id}' is no longer available."),
                )
            })?;
        if !matches!(e.write, WriteState::Pending) {
            return Err(Failure::new(
                Code::InteractionNotPending,
                "Interaction already answered.",
            ));
        }
        if e.version != ver {
            return Err(Failure::conflict("Native interaction version changed."));
        }
        let answer = e
            .request
            .as_ref()
            .ok_or_else(stale)?
            .request
            .response(&body["response"])?;
        e.write.accept()?;
        e.actor = Some(actor.clone());
        e.answer = Some(answer);
        e.version += 1;
        let data =
            json!({"ok":true,"accepted":true,"interaction_id":id,"status":e.status(),"version":e.version});
        e.wake.notify_one();
        b.replies.push_back(Receipt {
            at,
            key,
            hash,
            data: data.clone(),
        });
        if b.replies.len() > 1024 {
            b.replies.pop_front();
        }
        self.changed(b);
        Ok(data)
    }
}
struct Port {
    hub: Interactions,
    authority: Arc<Authority>,
}
impl InteractionPort for Port {
    fn open(&self, request: NativeInteraction) -> Call<'_, starlink_domain::Result<Arc<dyn Handle>>> {
        Box::pin(async move {
            let hub = &self.hub;
            if !hub.available() {
                return Err(Fault::new(
                    Code::InteractionChannelUnavailable,
                    "No human interaction channel is available.",
                ));
            }
            if request.key.runtime != self.authority.runtime {
                return Err(Fault::new(Code::Conflict, "Stale native interaction."));
            }
            request.request.validate()?;
            let mut b = hub.lock();
            let at = now();
            hub.refresh(&mut b, at);
            let expires = request.deadline_ms.unwrap_or(i64::MAX).min(at + 900000);
            if expires <= at {
                return Err(stale());
            }
            let mut count = 0;
            for record in b
                .records
                .values()
                .filter(|e| e.finished.is_none() && e.owner.runtime == request.key.runtime)
            {
                if request.key == record.key {
                    return Err(Fault::new(Code::Conflict, "Duplicate active native interaction."));
                }
                count += 1;
            }
            if count >= 32 {
                return Err(Fault::new(
                    Code::InteractionCapacityExceeded,
                    "Too many pending interactions.",
                ));
            }
            let id = random_id("int_", 10)?;
            let wake = Arc::new(Notify::new());
            let record = Entry {
                owner: self.authority.clone(),
                key: request.key.clone(),
                kind: request.kind(),
                request: Some(request),
                created: at,
                expires,
                finished: None,
                version: 1,
                write: WriteState::default(),
                end: None,
                detail: String::new(),
                actor: None,
                answer: None,
                wake: wake.clone(),
            };
            b.records.insert(id.clone(), record);
            hub.changed(&mut b);
            let handle: Arc<dyn Handle> = Arc::new(Pending {
                hub: hub.clone(),
                id,
                wake,
                expires,
            });
            Ok(handle)
        })
    }
}
struct Pending {
    hub: Interactions,
    id: String,
    wake: Arc<Notify>,
    expires: i64,
}
impl Handle for Pending {
    fn id(&self) -> &str {
        &self.id
    }
    fn wait_response(&self) -> Call<'_, starlink_domain::Result<Reply>> {
        Box::pin(async move {
            loop {
                let notified = self.wake.notified();
                {
                    let mut b = self.hub.lock();
                    self.hub.refresh(&mut b, now());
                    let e = b.records.get_mut(&self.id).ok_or_else(stale)?;
                    if let Some(reason) = e.end {
                        return Ok(Reply::Ended(reason));
                    }
                    if let Some(answer) = e.answer.take() {
                        return Ok(Reply::Answered(answer));
                    }
                }
                let wait = Duration::from_millis((self.expires - now()).max(0) as u64);
                tokio::select! {
                    _=notified=>{},
                    _=tokio::time::sleep(wait)=>{},
                    _=self.hub.0.stop.cancelled()=>{self.withdraw(End::RuntimeClosed,"shutdown").await?;}
                }
            }
        })
    }
    fn withdraw<'a>(&'a self, reason: End, detail: &'a str) -> Call<'a, starlink_domain::Result<()>> {
        Box::pin(async move {
            let mut b = self.hub.lock();
            if let Some(e) = b.records.get_mut(&self.id)
                && e.end(reason, detail)
            {
                self.hub.changed(&mut b);
            }
            Ok(())
        })
    }
    fn begin_write(&self) -> Call<'_, starlink_domain::Result<Permit>> {
        Box::pin(async move {
            let check = {
                let b = self.hub.lock();
                let e = b.records.get(&self.id).ok_or_else(stale)?;
                e.actor.clone().map(|a| (a, e.owner.clone()))
            };
            let authorized = if let Some((actor, owner)) = check {
                self.hub
                    .0
                    .db
                    .read(move |db| {
                        actor.recheck(db, now())?;
                        owner.check(db)
                    })
                    .await
                    .is_ok()
            } else {
                false
            };
            let mut b = self.hub.lock();
            let e = b.records.get_mut(&self.id).ok_or_else(stale)?;
            let invalid = if self.hub.0.stop.is_cancelled() {
                Some(End::RuntimeClosed)
            } else if now() >= e.expires {
                Some(End::Expired)
            } else if !authorized {
                Some(End::AuthorityRevoked)
            } else {
                None
            };
            if let Some(reason) = invalid {
                e.end(reason, "write_authority_recheck");
            }
            let permit = e.write.begin(None, true)?;
            if permit == Permit::Granted {
                e.version += 1
            }
            self.hub.changed(&mut b);
            Ok(permit)
        })
    }
    fn finish_write<'a>(
        &'a self,
        purpose: Purpose,
        result: Written,
        detail: &'a str,
    ) -> Call<'a, starlink_domain::Result<()>> {
        Box::pin(async move {
            let mut b = self.hub.lock();
            let e = b.records.get_mut(&self.id).ok_or_else(stale)?;
            if matches!(e.write, WriteState::Finished(_, Written::Unknown)) {
                return Ok(());
            }
            e.write.finish(purpose, result)?;
            if !detail.is_empty() {
                e.detail = detail.to_owned()
            }
            e.finalize();
            self.hub.changed(&mut b);
            Ok(())
        })
    }
}
