//! Input correlation belongs to native protocols. A command lifecycle event,
//! an MCP call and an assistant message are different evidence.
use super::{
    executor::{Run, unknown},
    rpc::send,
    *,
};
use crate::{
    interaction::{End, RpcId},
    prompt,
};
fn nonempty(value: &Value) -> Option<&str> {
    value.as_str().filter(|s| !s.is_empty())
}
fn cancelled() -> Fault {
    Fault::new(Code::TurnCancelled, "Native turn cancelled.")
}
impl Run {
    pub(super) async fn receive(&mut self, v: Value) -> Result<()> {
        if self.kind == DriverKind::ClaudeCode {
            return self.claude(&v).await;
        }
        if let Some(method) = v["method"].as_str() {
            let params = &v["params"];
            if let Ok(id) = serde_json::from_value::<RpcId>(v["id"].clone()) {
                if self.inputs.is_empty()
                    || method == prompt::FORM
                        && self.kind != DriverKind::AntigravityCli
                        && self.kind != DriverKind::Codex
                {
                    return send(&self.process, &prompt::reject(&id, method, None)).await;
                }
                if self.kind == DriverKind::Codex
                    && (params["threadId"].as_str() != self.native.as_deref()
                        || params["turnId"].as_str() != self.turn.as_deref())
                {
                    return send(&self.process,&json!({"jsonrpc":"2.0","id":id,"error":{"code":-32602,"message":"Wrong thread or turn"}})).await;
                }
                return self.prompt(id, method, params).await;
            }
            if self.kind == DriverKind::Codex {
                return self.codex(method, params).await;
            }
            return self.acp(method, params).await;
        }
        let Some(super::executor::PendingRpc { input, method, .. }) =
            v["id"].as_i64().and_then(|seq| self.replies.remove(&seq))
        else {
            return Ok(());
        };
        if !v["error"].is_null() {
            if method == "turn/steer" {
                return self
                    .settle([input].into(), json!({"unconfirmed_input":true}), Some(unknown()))
                    .await;
            }
            return Err(unknown());
        }
        let result = &v["result"];
        match method {
            "turn/start" => {
                let turn = nonempty(&result["turn"]["id"]).ok_or_else(unknown)?;
                self.turn = Some(turn.into());
                self.evidence(&input, Evidence::Accepted).await
            }
            "turn/steer" => {
                if let Some(turn) = nonempty(&result["turnId"])
                    && Some(turn) != self.turn.as_deref()
                {
                    return Err(unknown());
                }
                self.evidence(&input, Evidence::Accepted).await
            }
            "session/prompt" => {
                let status = nonempty(&result["stopReason"]).ok_or_else(unknown)?;
                let entry = self.inputs.first().ok_or_else(unknown)?;
                let mut ack = json!({"external_session_id":self.native,"stop_reason":status,"delivery_id":entry.input.delivery_id});
                let error = match status {
                    "end_turn" => None,
                    "max_tokens" | "max_turn_requests" => {
                        ack["turn_incomplete"] = true.into();
                        None
                    }
                    "refusal" => {
                        ack["agent_refused"] = true.into();
                        None
                    }
                    "cancelled" => Some(cancelled()),
                    _ => return Err(unknown()),
                };
                self.settle([input].into(), ack, error).await?;
                if !self.asks.is_empty() && self.kind == DriverKind::AntigravityCli {
                    return Err(driver(
                        "Antigravity ended with an unanswered ask. Retiring the native connection.",
                    ));
                }
                self.cache.clear();
                self.asks.clear();
                Ok(())
            }
            _ => Err(unknown()),
        }
    }
    async fn emit(&mut self, txt: &str) -> Result<()> {
        // A stream observer can see text. It never creates a collaboration message.
        if let Some(entry) = self.inputs.first() {
            entry
                .events
                .on_stream_event(&entry.input, StreamEvent::Text(txt.to_owned()))
                .await?;
            self.streamed_text = true;
        }
        Ok(())
    }
    async fn claude(&mut self, v: &Value) -> Result<()> {
        let sid = nonempty(&v["session_id"]);
        if let Some(id) = sid {
            if self.native.is_none() {
                let first = self.inputs.first().ok_or_else(unknown)?;
                first.events.on_session_bound(&first.input, id).await?;
                first
                    .events
                    .on_stream_event(&first.input, StreamEvent::Bound(id.into()))
                    .await?;
                self.native = Some(id.into());
            }
            if Some(id) != self.native.as_deref() {
                return Err(driver("Claude returned a different native conversation."));
            }
        }
        match nonempty(&v["type"]).unwrap_or_default() {
            "control_request" | "control_cancel_request" => {
                let Ok(id) = serde_json::from_value::<RpcId>(v["request_id"].clone()) else {
                    return Ok(());
                };
                if v["type"] == "control_cancel_request" {
                    self.withdraw(&id, End::NativeCancelled).await
                } else if v["request"]["subtype"] != "can_use_tool" || self.inputs.is_empty() {
                    send(&self.process, &prompt::reject(&id, prompt::CLAUDE, None)).await?
                } else {
                    self.prompt(id, prompt::CLAUDE, &v["request"]).await?
                }
            }
            "command_lifecycle" => {
                if let Some(id) = nonempty(&v["command_uuid"]) {
                    match v["state"].as_str() {
                        Some("queued" | "started") => self.evidence(id, Evidence::Accepted).await?,
                        Some("completed") => self.evidence(id, Evidence::AwaitingConfirmation).await?,
                        _ => {}
                    }
                }
            }
            "assistant" => {
                if sid.is_some() && (v["error"].is_null() || v["error"] == false) {
                    for id in v["user_message_uuids"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(nonempty)
                    {
                        self.evidence(id, Evidence::ClaudeAssistant).await?
                    }
                }
                for part in v["message"]["content"].as_array().into_iter().flatten() {
                    if let Some(txt) = nonempty(&part["text"]) {
                        self.emit(txt).await?
                    } else if let Some(entry) = self.inputs.first()
                        && part["type"] == "tool_use"
                    {
                        entry
                            .events
                            .on_stream_event(
                                &entry.input,
                                StreamEvent::ToolStart(part["name"].as_str().unwrap_or_default().into()),
                            )
                            .await?
                    }
                }
            }
            "result" => {
                let source: Vec<String> =
                    serde_json::from_value(v["user_message_uuids"].clone()).map_err(|_| unknown())?;
                let zero = v["num_turns"] == 0;
                let fail = v["is_error"] == true;
                if !fail {
                    let last = self
                        .inputs
                        .iter()
                        .rposition(|i| source.contains(&i.input.input_id));
                    let gaps = self
                        .inputs
                        .iter()
                        .enumerate()
                        .filter(|(n, x)| {
                            !x.receipt.confirms()
                                && ((zero && source.contains(&x.input.input_id))
                                    || x.receipt == Evidence::Written
                                        && ((source.is_empty() && self.inputs.len() == 1)
                                            || last.is_some_and(|i| *n < i)
                                                && !source.contains(&x.input.input_id)))
                        })
                        .map(|(_, e)| e.input.input_id.clone())
                        .collect::<Vec<_>>();
                    for id in gaps {
                        self.evidence(&id, Evidence::AwaitingConfirmation).await?
                    }
                    if zero {
                        self.streamed_text = false;
                        return Ok(());
                    }
                }
                let ids = self
                    .inputs
                    .iter()
                    .filter(|i| source.contains(&i.input.input_id))
                    .map(|i| i.input.input_id.clone())
                    .collect();
                self.settle(ids,json!({"external_session_id":self.native,"subtype":v["subtype"],"user_message_uuids":source}),fail.then(unknown)).await?;
                self.streamed_text = false;
            }
            _ => {}
        }
        Ok(())
    }
    async fn codex(&mut self, method: &str, p: &Value) -> Result<()> {
        if self.native.is_none() || nonempty(&p["threadId"]) != self.native.as_deref() {
            return Ok(());
        }
        if method == "serverRequest/resolved" {
            if let Ok(id) = serde_json::from_value::<RpcId>(p["requestId"].clone()) {
                self.withdraw(&id, End::NativeResolved).await
            }
            return Ok(());
        }
        if self.turn.is_none() {
            return Ok(());
        }
        if method == "turn/completed" {
            let turn = &p["turn"];
            if nonempty(&turn["id"]) != self.turn.as_deref() {
                return Ok(());
            }
            let status = turn["status"].as_str().unwrap_or("unknown");
            let mut ack =
                json!({"turn_id":self.turn.take(),"external_session_id":self.native,"turn_status":status});
            let (confirmed, missing): (Vec<_>, Vec<_>) =
                self.inputs.iter().partition(|item| item.receipt.confirms());
            let yes = confirmed.into_iter().map(|x| x.input.input_id.clone()).collect();
            let no = missing.into_iter().map(|x| x.input.input_id.clone()).collect();
            let failure = match status {
                "completed" => None,
                "interrupted" => Some(cancelled()),
                _ => Some(unknown()),
            };
            self.settle(yes, ack.clone(), failure).await?;
            ack["unconfirmed_input"] = true.into();
            self.settle(no, ack, Some(unknown())).await?;
            self.streamed_text = false;
            self.cache.clear();
            for id in self.pending.keys().cloned().collect::<Vec<_>>() {
                self.withdraw(&id, End::NativeResolved).await
            }
            return Ok(());
        }
        if p["turnId"].as_str() != self.turn.as_deref() {
            return Ok(());
        }
        if method == "item/agentMessage/delta" {
            if let Some(text) = nonempty(&p["delta"]) {
                self.emit(text).await?
            }
        } else if matches!(method, "item/started" | "item/completed") {
            let item = &p["item"];
            if let Some(id) = nonempty(&item["id"]) {
                if method == "item/started"
                    && matches!(item["type"].as_str(), Some("commandExecution" | "fileChange"))
                {
                    self.cache.insert(
                        id.into(),
                        json!({"command":item["command"],"changes":item["changes"]}),
                    );
                } else if method == "item/completed" {
                    self.cache.remove(id);
                }
            }
            if method == "item/completed"
                && item["type"] == "userMessage"
                && let Some(cid) = nonempty(&item["clientId"])
            {
                self.evidence(cid, Evidence::CodexUserMessage).await?
            }
            if method == "item/completed"
                && item["type"] == "agentMessage"
                && !self.streamed_text
                && let Some(t) = nonempty(&item["text"])
            {
                self.emit(t).await?
            }
        }
        Ok(())
    }
    async fn acp(&mut self, method: &str, p: &Value) -> Result<()> {
        if matches!(method, "$/cancelRequest" | "notifications/cancelled") {
            if let Ok(id) = serde_json::from_value::<RpcId>(p.get("id").unwrap_or(&p["requestId"]).clone()) {
                self.withdraw(&id, End::NativeCancelled).await
            }
            return Ok(());
        }
        if method != "session/update"
            || self.inputs.is_empty()
            || p["sessionId"].as_str() != self.native.as_deref()
        {
            return Ok(());
        }
        let u = &p["update"];
        let kind = nonempty(&u["sessionUpdate"]).unwrap_or_default();
        let tool = nonempty(&u["toolCallId"]);
        let status = nonempty(&u["status"]).unwrap_or_default();
        let text = nonempty(&u["content"]["text"]);
        if (kind == "agent_message_chunk" && u["content"]["type"] == "text" && text.is_some()
            || kind == "tool_call"
                && tool.is_some()
                && matches!(status, "pending" | "in_progress" | "completed"))
            && let Some(id) = self.inputs.first().map(|e| e.input.input_id.clone())
        {
            self.evidence(&id, Evidence::AcpTurn).await?;
        }
        if kind == "agent_message_chunk"
            && let Some(t) = text
        {
            self.emit(t).await?
        }
        if matches!(kind, "tool_call" | "tool_call_update")
            && let Some(id) = tool
        {
            let existing = self.cache.entry(id.into()).or_insert_with(|| json!({}));
            for k in [
                "toolCallId",
                "title",
                "name",
                "kind",
                "status",
                "rawInput",
                "input",
                "locations",
            ] {
                if !u[k].is_null() {
                    existing[k] = u[k].clone();
                }
            }
            if self.kind == DriverKind::DeepseekHarness && kind == "tool_call" && u["title"].is_string() {
                existing["name"] = u["title"].clone();
            }
            if [existing["title"].as_str(), existing["name"].as_str()]
                .into_iter()
                .flatten()
                .any(|s| s.to_lowercase().contains("ask_question"))
            {
                if matches!(status, "pending" | "in_progress" | "") {
                    self.asks.insert(id.to_owned());
                } else if matches!(status, "completed" | "failed" | "cancelled" | "rejected") {
                    self.asks.remove(id);
                }
            }
            if kind == "tool_call"
                && let Some(f) = self.inputs.first()
            {
                f.events
                    .on_stream_event(
                        &f.input,
                        StreamEvent::ToolStart(existing["name"].as_str().unwrap_or(id).into()),
                    )
                    .await?;
            }
        }
        Ok(())
    }
}
