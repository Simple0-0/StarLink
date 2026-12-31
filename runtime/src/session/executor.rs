//! The protocol loop owns per-input state. Pipe reading is never cancelled in
//! the middle of a frame. Native prompts wait separately from the reader.
use super::{
    rpc::{Rpc, frame, send},
    *,
};
use crate::{host::Callback, interaction::*, process::Process, prompt};
use tokio::task::JoinSet;

pub(super) struct InFlight {
    pub input: Input,
    pub events: Events,
    pub receipt: Evidence,
}
pub(super) struct PendingRpc {
    pub input: String,
    pub method: &'static str,
    deadline: Option<tokio::time::Instant>,
}
pub(super) struct Run {
    pub live: Arc<Live>,
    pub identity: RuntimeIdentity,
    pub kind: DriverKind,
    pub native: Option<String>,
    pub turn: Option<String>,
    pub inputs: Vec<InFlight>,
    pub replies: HashMap<i64, PendingRpc>,
    pub cache: HashMap<String, Value>,
    pub asks: BTreeSet<String>,
    pub pending: HashMap<RpcId, Pending>,
    pub completion: JoinSet<Result<(RpcId, Option<String>)>>,
    pub port: Arc<dyn InteractionPort>,
    pub process: Arc<Process>,
    pub secrets: Arc<Secrets>,
    pub streamed_text: bool,
}
pub(super) struct Pending {
    pub handle: Arc<dyn Handle>,
    pub kind: InteractionKind,
    pub blocking: bool,
    pub withdrawn: CancellationToken,
}
pub(super) async fn drive(start: Start, first: Job, live: Arc<Live>, jobs: mpsc::Receiver<Job>) {
    let identity = live.snapshot().identity;
    let control = first.events.clone();
    let sessions = tokio::select! {
        result=Box::pin(bootstrap(&start,&first))=>result,
        _=live.stop.cancelled()=>Err(Fault::new(Code::DispatchYielded,"Launch cancelled."))
    };
    let (mut wire, native, callback) = match sessions {
        Err(e) => {
            live.stop.cancel();
            let _ = first.admitted.send(Err(SubmitError::Barrier(e)));
            // The reservation owner classifies and releases failed starts. No
            // close callback races with this not-yet-dispatched result.
            return;
        }
        Ok(t) => t,
    };
    let mut run = Run {
        live: live.clone(),
        identity: identity.clone(),
        kind: start.kind,
        native,
        turn: None,
        inputs: vec![],
        replies: HashMap::new(),
        cache: HashMap::new(),
        asks: BTreeSet::new(),
        pending: HashMap::new(),
        completion: JoinSet::new(),
        port: start.interactions,
        process: wire.process.clone(),
        secrets: start.secrets,
        streamed_text: false,
    };
    let cfg = start.config;
    drop(start.ticket);
    let result = run.pump(&mut wire, &cfg, &callback, first, jobs).await;
    live.stop.cancel();
    if result.is_err() {
        eprintln!(
            "Owned runtime stopped before the next safe frame ({:?}).",
            run.kind
        );
    }
    run.finish(&mut wire).await;
    wire.close().await;
    callback.close().await;
    if let Err(e) = control.on_runtime_closed(&identity, "runtime_closed").await
        && e.code != Code::Conflict
    {
        eprintln!("Runtime close could not be committed: {}", e.code.as_str());
    }
}
async fn bootstrap(start: &Start, first: &Job) -> Result<(Rpc, Option<String>, Callback)> {
    let cfg = &start.config;
    let host = &start.host;
    let callback = host.callback(&start.endpoint, start.port).await?;
    let url = &callback.url;
    let ticket = &start.ticket;
    let (wire, id) = match start.kind {
        DriverKind::ClaudeCode => {
            let work = host.private_dir().await?;
            let cfg_path=work.put("mcp_config.json",json!({"mcpServers":{"multi_agent_mcp":{"type":"http","url":url,"headers":{"Authorization":format!("Bearer {ticket}")}}}}).to_string().as_bytes()).await?;
            let mut args = vec![
                "-p",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--permission-prompt-tool",
                "stdio",
                "--verbose",
            ]
            .into_iter()
            .map(String::from)
            .collect::<Vec<_>>();
            for dir in &cfg.extra_dirs {
                args.extend(["--add-dir".into(), dir.clone()]);
            }
            for (flag, val) in [
                ("--permission-mode", cfg.options["permission_mode"].as_str()),
                ("--resume", cfg.bound.as_deref()),
                ("--model", cfg.model.as_deref()),
                ("--effort", cfg.options["effort"].as_str()),
            ] {
                if let Some(value) = val {
                    args.extend([flag.into(), value.into()])
                }
            }
            args.extend(["--mcp-config".into(), cfg_path, "--strict-mcp-config".into()]);
            args.extend(host.extra.clone());
            (
                Rpc::start(start.kind, host, &cfg.cwd, &args, &Secrets::new(), work).await?,
                cfg.bound.clone(),
            )
        }
        DriverKind::Codex => {
            let (wire, id) = Box::pin(codex::open(host, cfg, url, ticket)).await?;
            (wire, Some(id))
        }
        other => {
            let (wire, id) = Box::pin(acp::open(other, host, cfg, url, ticket)).await?;
            (wire, Some(id))
        }
    };
    if let Some(id) = id.as_deref()
        && cfg.bound.is_none()
    {
        first.events.on_session_bound(&first.input, id).await?;
        first
            .events
            .on_stream_event(&first.input, StreamEvent::Bound(id.into()))
            .await?;
    }
    Ok((wire, id, callback))
}

impl Run {
    fn can_append(&self) -> bool {
        if self.inputs.len() >= 16 || self.native.is_none() {
            return false;
        }
        match self.kind {
            DriverKind::ClaudeCode => true,
            DriverKind::Codex => self.turn.is_some() && !self.pending.values().any(|p| p.blocking),
            _ => false,
        }
    }
    fn active(&self) -> bool {
        self.turn.is_some()
            || self
                .inputs
                .iter()
                .any(|p| self.kind != DriverKind::ClaudeCode || p.receipt != Evidence::AwaitingConfirmation)
    }
    fn publish(&self) {
        let mut v = lock(&self.live.snapshot);
        v.native_session = self.native.clone();
        v.inputs = self.inputs.iter().map(|p| p.input.input_id.clone()).collect();
        v.turn_active = self.active();
        v.starting = false;
        v.can_append_now = self.can_append();
        v.last_activity = Instant::now();
        v.has_pending_request = !self.pending.is_empty();
        v.pending_count = self.pending.len();
        v.supported.extend(self.pending.values().map(|p| p.kind));
        v.blocking = self
            .pending
            .values()
            .filter(|p| p.blocking)
            .map(|p| p.kind)
            .collect();
    }
    async fn pump(
        &mut self,
        wire: &mut Rpc,
        cfg: &Config,
        cb: &Callback,
        first: Job,
        mut jobs: mpsc::Receiver<Job>,
    ) -> Result<()> {
        self.dispatch(wire, cfg, cb, first).await?;
        self.publish();
        let (tx, mut rx) = mpsc::channel(16);
        let process = self.process.clone();
        let mut reader = JoinSet::new();
        reader.spawn(async move {
            loop {
                let item = rpc::read(&process).await;
                let eof = item.is_err();
                if tx.send(item).await.is_err() || eof {
                    break;
                }
            }
        });
        loop {
            // Only a transport admission reply is bounded. An ACP prompt
            // returns at the end of model work and has no such deadline.
            let deadline = self.replies.values().filter_map(|item| item.deadline).min();
            let expired = async move {
                if let Some(at) = deadline {
                    tokio::time::sleep_until(at).await
                } else {
                    std::future::pending::<()>().await
                }
            };
            tokio::select! {
                _=expired=>return Err(unknown()),
                _=self.live.stop.cancelled()=>return Ok(()),
                _=cb.lost()=>return Err(driver("Reverse tunnel closed.")),
                item=rx.recv()=>{self.receive(item.ok_or_else(||driver("Runtime reader closed."))??).await?;}
                Some(job)=jobs.recv()=>self.dispatch(wire,cfg,cb,job).await?,
                Some(answer)=self.completion.join_next()=>{
                    let (id,ask)=answer.map_err(|_|driver("Interaction writer stopped."))??;
                    self.pending.remove(&id);
                    if let Some(a)=ask{self.asks.remove(&a);}
                }
            }
            self.publish();
        }
    }
    async fn dispatch(&mut self, wire: &mut Rpc, cfg: &Config, cb: &Callback, job: Job) -> Result<()> {
        let result = self.submit(wire, cfg, cb, &job).await;
        let fatal = result
            .as_ref()
            .err()
            .filter(|e| e.code != Code::DispatchYielded)
            .cloned();
        self.publish();
        let _ = job.admitted.send(result.map_err(SubmitError::Barrier));
        if let Some(err) = fatal {
            return Err(err);
        }
        Ok(())
    }
    async fn submit(&mut self, wire: &mut Rpc, cfg: &Config, cb: &Callback, job: &Job) -> Result<SubmitAck> {
        let mid = self.active();
        if (mid || !self.pending.is_empty()) && (!self.can_append() || job.timing == Timing::Later) {
            return Err(Fault::new(Code::DispatchYielded, "Host busy before publication."));
        }
        let id = &job.input.input_id;
        let (request, packet) = match self.kind {
            DriverKind::ClaudeCode => (
                None,
                json!({"type":"user","priority":job.timing,"message":{"content":job.text,"role":"user"},"uuid":id}),
            ),
            DriverKind::Codex => {
                let mut params = if mid {
                    json!({"expectedTurnId":self.turn})
                } else {
                    codex::scope(cfg, true)
                };
                params["input"] = json!([{"text":job.text,"type":"text"}]);
                params["threadId"] = json!(self.native);
                params["clientUserMessageId"] = json!(id);
                let method = if mid { "turn/steer" } else { "turn/start" };
                let (seq, packet) = wire.request(method, params);
                (Some((seq, method)), packet)
            }
            _ => {
                let (seq, packet) = wire.request(
                    "session/prompt",
                    json!({"sessionId":self.native,"prompt":[{"type":"text","text":job.text}]}),
                );
                (Some((seq, "session/prompt")), packet)
            }
        };
        let raw = frame(&packet)?;
        let mut slot = self.process.slot().await?;
        if job.admitted.is_closed() || self.live.stop.is_cancelled() || !cb.alive() {
            return Err(Fault::new(Code::DispatchYielded, "Submission withdrawn."));
        }
        let at = job.events.before_external_dispatch(&job.input).await?;
        self.inputs.push(InFlight {
            input: job.input.clone(),
            receipt: Evidence::Written,
            events: job.events.clone(),
        });
        if let Some((seq, method)) = request {
            self.replies.insert(
                seq,
                PendingRpc {
                    input: id.clone(),
                    method,
                    deadline: matches!(method, "turn/start" | "turn/steer")
                        .then(|| tokio::time::Instant::now() + Duration::from_secs(30)),
                },
            );
        }
        if !mid {
            self.streamed_text = false;
            self.cache.clear();
        }
        slot.send(&raw).await.map_err(|_| unknown())?;
        drop(slot);
        if !job.events.on_input_receipt(&job.input, Evidence::Written).await? {
            return Err(unknown());
        }
        Ok(SubmitAck {
            runtime: Some(self.identity.clone()),
            accepted_mid_turn: mid,
            dispatch_started_at_ms: at,
            guarantee: Guarantee::ProcessStdinDispatched,
            immediate_outcome: None,
        })
    }
    async fn finish(&mut self, wire: &mut Rpc) {
        for pending in self.pending.values() {
            pending.withdrawn.cancel();
            let _ = pending
                .handle
                .withdraw(End::RuntimeClosed, "runtime_closed")
                .await;
        }
        if !self.inputs.is_empty() {
            let ids = self.inputs.iter().map(|x| x.input.input_id.clone()).collect();
            let _ = self.settle(ids, json!({}), Some(unknown())).await;
            if self.kind != DriverKind::ClaudeCode && self.kind != DriverKind::Codex {
                let _=tokio::time::timeout(Duration::from_secs(1),send(&self.process,&json!({"jsonrpc":"2.0","method":"session/cancel","params":{"sessionId":self.native}}))).await;
            }
        }
        let _ = tokio::time::timeout(Duration::from_secs(3), async {
            while self.completion.join_next().await.is_some() {}
        })
        .await;
        if let Some(id) = self.native.as_deref() {
            wire.release_dsh(id).await;
        }
    }
    pub(super) async fn evidence(&mut self, id: &str, proof: Evidence) -> Result<()> {
        let Some(item) = self.inputs.iter_mut().find(|i| i.input.input_id == id) else {
            return Ok(());
        };
        if item.receipt.confirms() || item.receipt == proof {
            return Ok(());
        }
        if !item.events.on_input_receipt(&item.input, proof).await? {
            return Err(unknown());
        }
        item.receipt = proof;
        Ok(())
    }
    pub(super) async fn settle(
        &mut self,
        ids: BTreeSet<String>,
        ack: Value,
        error: Option<Fault>,
    ) -> Result<()> {
        if ids.is_empty() {
            return Ok(());
        }
        let Some(event) = self.inputs.iter().find(|x| ids.contains(&x.input.input_id)) else {
            return Ok(());
        };
        let result = Outcome {
            subject: self.identity.session,
            runtime: Some(self.identity.clone()),
            settled_input_ids: ids.clone(),
            guarantee: Guarantee::ProcessStdinDispatched,
            external_session_id: self.native.clone(),
            ack,
            error,
            fatal_runtime_closed: self.live.stop.is_cancelled(),
        };
        let committed = event.events.on_execution_outcome(result).await?;
        self.inputs.retain(|x| !committed.contains(&x.input.input_id));
        self.replies.retain(|_, v| !committed.contains(&v.input));
        if committed != ids {
            return Err(driver("Native outcome did not commit completely."));
        }
        Ok(())
    }
    pub(super) async fn withdraw(&mut self, id: &RpcId, reason: End) {
        if let Some(p) = self.pending.get(id) {
            p.withdrawn.cancel();
            let _ = p.handle.withdraw(reason, "native_withdrawal").await;
        }
    }
    pub(super) async fn prompt(&mut self, id: RpcId, method: &str, params: &Value) -> Result<()> {
        if self.pending.contains_key(&id) {
            return Ok(());
        }
        let incoming = prompt::Incoming {
            runtime: &self.identity,
            native: self.native.as_deref(),
            turn: self.turn.as_deref(),
            driver: self.kind,
            inputs: self.inputs.iter().map(|i| i.input.input_id.clone()).collect(),
            cache: &self.cache,
            secrets: &self.secrets,
        };
        let Some(mapped) = incoming.map(id.clone(), method, params) else {
            return send(
                &self.process,
                &prompt::reject(&id, method, params["tool_use_id"].as_str()),
            )
            .await;
        };
        let blocking = !matches!(mapped.request.blocking, Blocking::Nonblocking);
        let kind = mapped.request.kind();
        let ask = if method == prompt::FORM {
            mapped.request.tool_call_id.clone().or_else(|| {
                if self.asks.len() == 1 {
                    self.asks.first().cloned()
                } else {
                    None
                }
            })
        } else {
            None
        };
        let Ok(handle) = self.port.open(mapped.request).await else {
            return send(&self.process, &mapped.reply.cleanup()).await;
        };
        let withdrawn = CancellationToken::new();
        self.pending.insert(
            id.clone(),
            Pending {
                handle: handle.clone(),
                kind,
                blocking,
                withdrawn: withdrawn.clone(),
            },
        );
        let process = self.process.clone();
        self.completion.spawn(async move {
            let result = deliver_answer(&process, handle.as_ref(), mapped.reply, &withdrawn).await;
            if result.is_err() {
                let _ = handle
                    .withdraw(End::RuntimeClosed, "interaction_pipe_closed")
                    .await;
            }
            result?;
            Ok((id, ask))
        });
        Ok(())
    }
}
pub(super) fn unknown() -> Fault {
    Fault::new(
        Code::DeliveryOutcomeUnknown,
        "Runtime stopped before consumption could be proved.",
    )
}
async fn deliver_answer(
    process: &Process,
    handle: &dyn Handle,
    mapping: prompt::ReplyMap,
    withdrawn: &CancellationToken,
) -> Result<()> {
    let answer = handle.wait_response().await?;
    if withdrawn.is_cancelled() {
        return Ok(());
    }
    let mut slot = process.slot().await?;
    if withdrawn.is_cancelled() {
        return Ok(());
    }
    let (purpose, data) = match handle.begin_write().await? {
        Permit::Granted => {
            let Reply::Answered(response) = answer else {
                return Err(driver("Write permit lacks response."));
            };
            (Purpose::HumanResponse, mapping.apply(response))
        }
        Permit::Denied {
            cleanup_permitted: true,
            ..
        } => (Purpose::ProtocolCleanup, Some(mapping.cleanup())),
        Permit::Denied { .. } => return Ok(()),
    };
    let Some(line) = data.and_then(|v| frame(&v).ok()) else {
        handle
            .finish_write(purpose, Written::NotWritten, "response_mapping_failed")
            .await?;
        return Err(driver("Native response mismatch."));
    };
    if withdrawn.is_cancelled() {
        return handle
            .finish_write(purpose, Written::NotWritten, "request_withdrawn")
            .await;
    }
    let outcome = slot.send(&line).await;
    drop(slot);
    handle
        .finish_write(
            purpose,
            if outcome.is_ok() {
                Written::Written
            } else {
                Written::Unknown
            },
            "",
        )
        .await?;
    outcome
}
