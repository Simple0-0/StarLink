//! Private history windows are rendered for authenticated control. These
//! records are never interpreted as collaboration input or marked read.
use super::*;
use starlink_domain::wire::canonical;
fn block(kind: &str, content: impl Into<String>) -> HistoryBlock {
    HistoryBlock {
        kind: kind.into(),
        content: content.into(),
        tool_name: None,
        tool_call_id: None,
    }
}
fn msg(
    message_id: String,
    role: &str,
    blocks: Vec<HistoryBlock>,
    created_at_ms: Option<i64>,
) -> HistoryMessage {
    HistoryMessage {
        message_id,
        role: role.into(),
        blocks,
        created_at_ms,
    }
}
fn claude(obj: &Value, id: &str, i: usize) -> Option<HistoryMessage> {
    if obj["isSidechain"] == true || text(&obj["sessionId"]).is_some_and(|raw| !same_id(raw, id)) {
        return None;
    }
    let role = text(&obj["type"]).filter(|r| matches!(*r, "user" | "assistant"))?;
    let mut blocks = vec![];
    let contents = &obj["message"]["content"];
    if let Some(raw) = contents.as_str() {
        blocks.push(block("text", raw))
    }
    for b in contents.as_array().into_iter().flatten() {
        let Some(ty) = text(&b["type"]) else { continue };
        let item = match ty {
            "text" | "thinking" => block(ty, b[ty].as_str().unwrap_or_default()),
            "tool_use" => HistoryBlock {
                kind: ty.into(),
                content: canonical(b.get("input").unwrap_or(&json!({}))),
                tool_name: text(&b["name"]).map(str::to_owned),
                tool_call_id: text(&b["id"]).map(str::to_owned),
            },
            "tool_result" => HistoryBlock {
                kind: ty.into(),
                content: b["content"]
                    .as_str()
                    .map(str::to_owned)
                    .unwrap_or_else(|| canonical(&b["content"])),
                tool_name: None,
                tool_call_id: text(&b["tool_use_id"]).map(str::to_owned),
            },
            _ => continue,
        };
        blocks.push(item);
    }
    (!blocks.is_empty()).then(|| {
        msg(
            text(&obj["uuid"]).map_or_else(|| format!("line-{i}"), str::to_owned),
            role,
            blocks,
            None,
        )
    })
}
fn antigravity(v: &Value, i: usize) -> Option<HistoryMessage> {
    let mut blocks = vec![];
    let (role, ty) = if v["type"] == "USER_INPUT" || v["source"] == "USER_EXPLICIT" {
        ("user", "text")
    } else if v["type"] == "PLANNER_RESPONSE" {
        if let Some(t) = v["thinking"].as_str().filter(|t| !t.is_empty()) {
            blocks.push(block("thinking", t))
        }
        ("assistant", "text")
    } else if v["type"] == "GENERIC" && v["source"] == "MODEL" {
        ("assistant", "tool_result")
    } else {
        return None;
    };
    if let Some(t) = v["content"].as_str().filter(|t| !t.is_empty()) {
        blocks.push(block(ty, t))
    }
    let key = v["step_index"]
        .as_i64()
        .map_or_else(|| format!("line-{i}"), |n| format!("step-{n}"));
    let ts = text(&v["created_at"])
        .and_then(|s| chrono::DateTime::parse_from_rfc3339(s).ok())
        .map(|t| t.timestamp_millis());
    (!blocks.is_empty()).then(|| msg(key, role, blocks, ts))
}
fn grok(id: &str, raw: &[u8]) -> Result<Vec<HistoryMessage>> {
    let mut rows = vec![];
    let mut fence = None;
    let mut who = None;
    let mut data = String::new();
    let source = std::str::from_utf8(raw).map_err(|_| driver("Invalid Grok Build history encoding."))?;
    if source.trim().is_empty() {
        return Ok(rows);
    }
    let mut flush = |who: Option<&str>, data: &mut String| {
        if let Some(role) = who
            && !data.is_empty()
        {
            rows.push(msg(
                format!("{id}:{}", rows.len()),
                role,
                vec![block("text", data.trim())],
                None,
            ));
        }
        data.clear();
    };
    for line in source.lines() {
        if let Some(mark) = fence {
            if line.trim().starts_with(mark) {
                fence = None
            }
        } else if line.starts_with("```") || line.starts_with("~~~") {
            fence = line.get(..3)
        } else if let Some(role) = match line {
            "## User" => Some("user"),
            "## Assistant" => Some("assistant"),
            "## Tools" => Some("tool"),
            "## System" => Some("system"),
            _ => None,
        } {
            flush(who, &mut data);
            who = Some(role);
            continue;
        }
        data.push_str(line);
        data.push('\n')
    }
    flush(who, &mut data);
    if rows.is_empty() {
        return Err(driver("Unrecognized Grok Build export."));
    }
    Ok(rows)
}

pub async fn history(
    host: &Host,
    kind: Kind,
    id: &str,
    workspace: Option<&str>,
    limit: usize,
) -> Result<Vec<HistoryMessage>> {
    validate(kind, id)?;
    let mut out = vec![];
    match kind {
        Kind::AntigravityCli | Kind::ClaudeCode => {
            let dir = root(host, kind).await?;
            let path = if kind == Kind::ClaudeCode {
                let Some(cwd) = workspace else { return Ok(vec![]) };
                let key = cwd
                    .chars()
                    .map(|v| if v.is_ascii_alphanumeric() { v } else { '-' })
                    .collect::<String>();
                host.join(&dir, &format!("projects/{key}/{id}.jsonl"))
            } else {
                host.join(
                    &dir,
                    &format!("brain/{id}/.system_generated/logs/transcript.jsonl"),
                )
            };
            let raw = host.read(&path, 128 * 1024 * 1024).await?;
            return tokio::task::spawn_blocking({
                let sid = id.to_owned();
                move || {
                    let mut window = std::collections::VecDeque::new();
                    for (i, line) in raw.split(|v| *v == b'\n').enumerate() {
                        let Ok(v) = serde_json::from_slice::<Value>(line) else {
                            continue;
                        };
                        if let Some(entry) = if kind == Kind::ClaudeCode {
                            claude(&v, &sid, i)
                        } else {
                            antigravity(&v, i)
                        } {
                            window.push_back(entry);
                            if window.len() > limit {
                                window.pop_front();
                            }
                        }
                    }
                    Vec::from(window)
                }
            })
            .await
            .map_err(|_| driver("History conversion failed."));
        }
        Kind::Codex => {
            let history = thread(host, id, true).await?;
            for item in history["turns"]
                .as_array()
                .into_iter()
                .flatten()
                .flat_map(|t| t["items"].as_array().into_iter().flatten())
            {
                let key = text(&item["id"]).map_or_else(|| format!("item_{}", out.len()), str::to_owned);
                if item["type"] == "agentMessage" {
                    if let Some(t) = item["text"].as_str().filter(|v| !v.is_empty()) {
                        out.push(msg(key, "assistant", vec![block("text", t)], None))
                    }
                } else if item["type"] == "userMessage" {
                    let content = &item["content"];
                    let body = content.as_str().map(str::to_owned).unwrap_or_else(|| {
                        content
                            .as_array()
                            .into_iter()
                            .flatten()
                            .filter_map(|part| part["text"].as_str())
                            .collect::<Vec<_>>()
                            .join("\n")
                    });
                    if !body.is_empty() {
                        out.push(msg(key, "user", vec![block("text", body)], None))
                    }
                }
            }
        }
        Kind::Opencode => {
            let data = opencode(host, &["export", id]).await?;
            if data["info"]["id"] != id
                || workspace.is_some_and(|cwd| {
                    !text(&data["info"]["directory"])
                        .is_some_and(|dir| workspace_key(dir, host.ssh()) == workspace_key(cwd, host.ssh()))
                })
            {
                return Err(driver("OpenCode history binding mismatch."));
            }
            for item in data["messages"]
                .as_array()
                .ok_or_else(|| driver("Invalid OpenCode history."))?
            {
                let m = &item["info"];
                if m["sessionID"] != id {
                    return Err(driver("Mismatched OpenCode message owner."));
                }
                let mut blocks = vec![];
                for v in item["parts"].as_array().into_iter().flatten() {
                    if v["type"] == "text"
                        && let Some(t) = v["text"].as_str().filter(|s| !s.is_empty())
                    {
                        blocks.push(block("text", t))
                    }
                    if v["type"] == "tool" {
                        blocks.push(HistoryBlock {
                            kind: "tool_use".into(),
                            content: text(&v["state"]["status"]).unwrap_or_default().into(),
                            tool_name: text(&v["tool"]).map(str::to_owned),
                            tool_call_id: text(&v["callID"]).map(str::to_owned),
                        })
                    }
                }
                if !blocks.is_empty() {
                    out.push(msg(
                        text(&m["id"])
                            .ok_or_else(|| driver("Missing OpenCode message identity."))?
                            .into(),
                        text(&m["role"]).unwrap_or("unknown"),
                        blocks,
                        m["time"]["created"].as_i64(),
                    ))
                }
            }
        }
        Kind::GrokBuild => {
            let row = resolve(host, kind, id).await?;
            if !matches_dir(host, &row, workspace) {
                return Err(driver("Grok Build history workspace mismatch."));
            }
            out = grok(id, &output(host, &["export", id]).await?)?;
        }
        Kind::DeepseekHarness => {
            return Err(driver("DeepSeek Harness ACP does not expose transcript replay."));
        }
        _ => return Err(driver("Native history unavailable.")),
    }
    if out.len() > limit {
        out.drain(..out.len() - limit);
    }
    Ok(out)
}
