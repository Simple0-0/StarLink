//! Native evidence is resolved on the host that owns the conversation.
//! Execution, binding and permission checks are independent from inspection.
mod history;
mod models;
mod records;
use crate::{
    Activity, DriverKind as Kind, connected,
    host::{Host, Secrets},
    native::*,
    process::driver,
    session::{acp, codex, rpc::Rpc},
};
pub use history::history;
pub use models::models;
use serde::Deserialize;
use serde_json::{Value, json};
use starlink_domain::{
    Code, Fault, Result,
    wire::{native_id, now, workspace_key},
};
use std::{
    collections::{BTreeSet, HashMap},
    path::Path,
};

#[derive(Deserialize)]
struct Row {
    id: String,
    title: Option<String>,
    updated_at_ms: i64,
    declared: Vec<String>,
    #[serde(default)]
    dynamic: Vec<String>,
    live: Option<String>,
}
fn text(v: &Value) -> Option<&str> {
    v.as_str().map(str::trim).filter(|s| !s.is_empty())
}
fn same_id(a: &str, b: &str) -> bool {
    a == b || uuid::Uuid::parse_str(a).is_ok_and(|id| Some(id) == uuid::Uuid::parse_str(b).ok())
}
fn name(kind: Kind) -> &'static str {
    match kind {
        Kind::ClaudeCode => "claude_code",
        Kind::Codex => "codex",
        Kind::AntigravityCli => "antigravity_cli",
        Kind::GrokBuild => "grok_build",
        Kind::Opencode => "opencode",
        Kind::DeepseekHarness => "deepseek_harness",
        Kind::HttpPush => "http_push",
    }
}
fn valid_segment(id: &str) -> bool {
    !id.is_empty() && !matches!(id, "." | "..") && !id.contains(['/', '\\', ':', '\0'])
}
fn validate(kind: Kind, id: &str) -> Result<()> {
    let valid = match kind {
        Kind::Opencode => id.strip_prefix("ses_").is_some_and(|s| {
            !s.is_empty()
                && s.bytes()
                    .all(|ch| ch.is_ascii_alphanumeric() || b"_-".contains(&ch))
        }),
        Kind::DeepseekHarness => !id.trim().is_empty() && !id.contains('\0'),
        Kind::GrokBuild => uuid::Uuid::parse_str(id).is_ok(),
        _ => valid_segment(id),
    };
    if !valid {
        return Err(Fault::invalid("Invalid native conversation ID."));
    }
    Ok(())
}
async fn root(host: &Host, kind: Kind) -> Result<String> {
    let home = host.home().await?;
    Ok(match kind {
        Kind::ClaudeCode => host
            .variable("CLAUDE_CONFIG_DIR")
            .unwrap_or_else(|| host.join(&home, ".claude")),
        Kind::AntigravityCli => host.join(&home, ".gemini/antigravity-cli"),
        Kind::GrokBuild => host.join(
            &host
                .variable("GROK_HOME")
                .unwrap_or_else(|| host.join(&home, ".grok")),
            "agent-host",
        ),
        Kind::Codex => return codex::home(host).await,
        _ => home,
    })
}
pub async fn require_available(host: &Host, kind: Kind, id: &str, cwd: &str) -> Result<()> {
    validate(kind, id)?;
    if kind == Kind::DeepseekHarness {
        return Ok(());
    } // session/resume acquires its exclusive writer.
    if kind == Kind::GrokBuild {
        let row = resolve(host, kind, id).await?;
        if !matches!(row.workspace, WorkspaceEvidence::Verified(_)) || !matches_dir(host, &row, Some(cwd)) {
            return Err(driver("Cannot verify the Grok Build workspace."));
        }
    }
    let path = root(host, kind).await?;
    let idle = if host.ssh() {
        host.collect(
            include_str!("../collect/activity.py"),
            &json!([name(kind), path, "occupied", [id]]),
        )
        .await
        .is_ok_and(|v| v == false)
    } else {
        let id = id.to_owned();
        tokio::task::spawn_blocking(move || records::occupied(kind, Path::new(&path), &id))
            .await
            .is_ok_and(|v| matches!(v, Ok(false)))
    };
    if !idle {
        return Err(Fault::new(
            Code::DispatchYielded,
            "Native ownership is occupied or unresolved.",
        ));
    }
    Ok(())
}
fn classify(kind: Kind, v: &Value) -> Activity {
    let status = text(&v["status"]);
    match kind {
        Kind::Codex if status == Some("inProgress") && v["occupied"] == true && v["ended"] == false => {
            Activity::Running
        }
        Kind::Codex if matches!(status, Some("completed" | "interrupted")) && v["ended"] == true => {
            Activity::Idle
        }
        Kind::GrokBuild if v["occupied"] == false => Activity::Idle,
        Kind::ClaudeCode if v["absent"] == true || status == Some("idle") => Activity::Idle,
        Kind::ClaudeCode if status == Some("busy") => Activity::Running,
        Kind::ClaudeCode if status == Some("waiting") => match text(&v["waitingFor"]) {
            Some("permission prompt") => Activity::WaitingApproval,
            Some("input needed") => Activity::WaitingInput,
            _ => Activity::WaitingInteraction,
        },
        Kind::AntigravityCli
            if v["killed"] == false
                && v["not_fully_idle"].is_boolean()
                && v["has_waiting_steps"].is_boolean() =>
        {
            match status {
                Some("CASCADE_RUN_STATUS_IDLE")
                    if v["not_fully_idle"] == false && v["has_waiting_steps"] == false =>
                {
                    Activity::Idle
                }
                Some("CASCADE_RUN_STATUS_RUNNING") if v["occupied"] == true => {
                    if v["has_waiting_steps"] == true {
                        Activity::WaitingInteraction
                    } else {
                        Activity::Running
                    }
                }
                _ => Activity::Unknown,
            }
        }
        _ => Activity::Unknown,
    }
}
pub async fn observe(
    host: &Host,
    kind: Kind,
    targets: &[Observation<'_>],
) -> Result<HashMap<String, Activity>> {
    let mut result = HashMap::new();
    let mut ids = vec![];
    for target in targets {
        let id = target.native_id;
        if let Some(link) = &target.connection {
            if id == link.native_id
                && let Some(cwd) = target.workspace
            {
                result.insert(id.into(), connected::activity(kind, link, cwd).await);
            }
        } else if valid_segment(id) {
            ids.push(id.to_owned())
        }
    }
    if ids.is_empty() || matches!(kind, Kind::Opencode | Kind::DeepseekHarness) {
        return Ok(result);
    }
    let dir = root(host, kind).await?;
    let facts = if kind == Kind::ClaudeCode {
        if !host.plain_claude() {
            return Ok(result);
        }
        let vars = Secrets::from([
            ("CLAUDE_CONFIG_DIR".into(), dir.clone()),
            ("DISABLE_AUTOUPDATER".into(), "1".into()),
            ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC".into(), "1".into()),
        ]);
        let bytes = host
            .output(&dir, &["agents".into(), "--json".into()], &vars, 4 * 1024 * 1024)
            .await?;
        let list: Vec<Value> =
            serde_json::from_slice(&bytes).map_err(|_| driver("Invalid Claude activity."))?;
        let mut facts = json!({});
        for row in list {
            if let Some(sid) = text(&row["sessionId"]) {
                let key = native_id("claude_code", sid);
                if facts.get(&key).is_some() {
                    facts[&key] = json!({})
                } else {
                    facts[&key] = row;
                }
            }
        }
        for id in &ids {
            if facts.get(id).is_none() {
                facts[id] = json!({"absent":true})
            }
        }
        facts
    } else if host.ssh() {
        host.collect(
            include_str!("../collect/activity.py"),
            &json!([name(kind), dir, "records", ids]),
        )
        .await?
    } else {
        let keys = ids.clone();
        tokio::task::spawn_blocking(move || records::activity(kind, Path::new(&dir), &keys))
            .await
            .map_err(|_| driver("Activity query cancelled."))??
    };
    for id in ids {
        result.insert(id.clone(), classify(kind, &facts[&id]));
    }
    Ok(result)
}
fn matches_dir(host: &Host, c: &Conversation, path: Option<&str>) -> bool {
    path.is_none_or(|p| {
        c.workspace
            .paths()
            .iter()
            .any(|dir| workspace_key(dir, host.ssh()) == workspace_key(p, host.ssh()))
    })
}
fn summary(host: &Host, id: &str, title: Option<&str>, ms: i64, dir: Option<&str>) -> Conversation {
    Conversation {
        native_id: id.into(),
        title: title.unwrap_or(id).chars().take(128).collect(),
        updated_at_ms: ms,
        workspace: WorkspaceEvidence::collect(dir, host.ssh()),
    }
}
async fn metadata(host: &Host, kind: Kind, id: Option<&str>) -> Result<Vec<Conversation>> {
    let mut dir = root(host, kind).await?;
    if kind == Kind::ClaudeCode {
        dir = host.join(&dir, "projects");
    }
    let data: Vec<Row> = if host.ssh() {
        serde_json::from_value(
            host.collect(
                include_str!("../collect/workspaces.py"),
                &json!([name(kind), dir, id]),
            )
            .await?,
        )
        .map_err(|_| driver("Invalid remote workspace evidence."))?
    } else {
        let sid = id.map(str::to_owned);
        tokio::task::spawn_blocking(move || records::records(kind, Path::new(&dir), sid.as_deref()))
            .await
            .map_err(|_| driver("Native index query cancelled."))??
    };
    let mut rows = vec![];
    for mut row in data {
        row.declared.extend(row.live);
        if row.declared.is_empty() {
            row.declared = row.dynamic
        }
        let mut view = summary(
            host,
            &row.id,
            row.title.as_deref().filter(|s| !s.is_empty()),
            row.updated_at_ms,
            None,
        );
        view.workspace = WorkspaceEvidence::collect(row.declared.iter().map(String::as_str), host.ssh());
        rows.push(view)
    }
    rows.sort_by_key(|r| std::cmp::Reverse(r.updated_at_ms));
    Ok(rows)
}
async fn output(host: &Host, args: &[&str]) -> Result<Vec<u8>> {
    let dir = host.private_dir().await?;
    let result = host
        .output(
            &dir.path,
            &args.iter().copied().map(str::to_owned).collect::<Vec<_>>(),
            &Secrets::new(),
            64 * 1024 * 1024,
        )
        .await;
    dir.close().await?;
    result
}
async fn opencode(host: &Host, args: &[&str]) -> Result<Value> {
    let bytes = output(host, args).await?;
    serde_json::from_slice(&bytes).map_err(|_| driver("Invalid OpenCode response."))
}
async fn harness(host: &Host, discovery: bool) -> Result<Rpc> {
    let dir = host.private_dir().await?;
    let cwd = dir.path.clone();
    let args = acp::harness(host, &cwd, &dir, discovery).await?;
    let mut rpc = Rpc::start(Kind::DeepseekHarness, host, &cwd, &args, &Secrets::new(), dir).await?;
    rpc.initialize().await?;
    Ok(rpc)
}
async fn thread(host: &Host, id: &str, turns: bool) -> Result<Value> {
    let mut rpc = codex::inspect(host, &host.home().await?).await?;
    let mut response = rpc
        .call("thread/read", json!({"includeTurns":turns,"threadId":id}))
        .await?;
    rpc.close().await;
    let thread = response["thread"].take();
    if !text(&thread["id"]).is_some_and(|k| same_id(k, id)) {
        return Err(driver("Native thread identity mismatch."));
    }
    Ok(thread)
}
pub async fn conversations(host: &Host, kind: Kind, filter: Option<&str>) -> Result<Vec<Conversation>> {
    let err = || driver("Invalid native conversation directory.");
    let mut rows = Vec::new();
    if matches!(kind, Kind::Codex | Kind::DeepseekHarness) {
        let dsh = kind == Kind::DeepseekHarness;
        let mut rpc = if dsh {
            harness(host, false).await?
        } else {
            codex::inspect(host, &host.home().await?).await?
        };
        let mut params = if dsh { json!({}) } else { json!({"limit":50}) };
        if let Some(cwd) = filter {
            params["cwd"] = cwd.into()
        }
        let mut seen = BTreeSet::new();
        let mut ids = BTreeSet::new();
        loop {
            let data = rpc
                .call(if dsh { "session/list" } else { "thread/list" }, params.clone())
                .await?;
            let entries = data[if dsh { "sessions" } else { "data" }]
                .as_array()
                .ok_or_else(err)?;
            for v in entries {
                let cwd = text(&v["cwd"]);
                if dsh {
                    let id = text(&v["sessionId"]).ok_or_else(err)?;
                    let id = native_id("deepseek_harness", id);
                    if !ids.insert(id.clone()) {
                        return Err(err());
                    }
                    let row = summary(host, &id, Some(""), 0, cwd);
                    if !matches!(row.workspace, WorkspaceEvidence::Verified(_))
                        || !matches_dir(host, &row, filter)
                    {
                        return Err(err());
                    }
                    rows.push(row)
                } else if let Some(id) = text(&v["id"]) {
                    let ms = v["updatedAt"]
                        .as_i64()
                        .or_else(|| v["createdAt"].as_i64())
                        .unwrap_or_default();
                    rows.push(summary(
                        host,
                        id,
                        text(&v["preview"]).or_else(|| text(&v["title"])),
                        match ms {
                            0 => now(),
                            1..=9999999999 => ms * 1000,
                            _ => ms,
                        },
                        cwd,
                    ));
                }
            }
            if data["nextCursor"].is_null() {
                break;
            }
            let cursor = text(&data["nextCursor"]).ok_or_else(err)?;
            if dsh && entries.is_empty() || !seen.insert(cursor.to_owned()) {
                return Err(err());
            }
            params["cursor"] = cursor.into()
        }
        rpc.close().await;
    } else if kind == Kind::Opencode {
        let data = opencode(host, &["session", "list", "--format", "json"]).await?;
        for entry in data.as_array().ok_or_else(err)? {
            let id = text(&entry["id"]).ok_or_else(err)?;
            rows.push(summary(
                host,
                id,
                text(&entry["title"]),
                entry["updated"]
                    .as_i64()
                    .or_else(|| entry["created"].as_i64())
                    .unwrap_or_default(),
                text(&entry["directory"]),
            ))
        }
    } else {
        rows = metadata(host, kind, None).await?
    }
    rows.retain(|v| matches_dir(host, v, filter));
    Ok(rows)
}
pub async fn resolve(host: &Host, kind: Kind, id: &str) -> Result<Conversation> {
    validate(kind, id)?;
    let mut rows = match kind {
        Kind::Codex => {
            let v = thread(host, id, false).await?;
            let ms = v["updatedAt"].as_i64().unwrap_or_default();
            let record = summary(
                host,
                id,
                text(&v["title"]).or_else(|| text(&v["preview"])),
                if ms < 10_000_000_000 {
                    ms.saturating_mul(1000)
                } else {
                    ms
                },
                text(&v["cwd"]),
            );
            if !record.workspace.paths().is_empty() {
                return Ok(record);
            }
            let items = conversations(host, kind, None).await?;
            if !items.iter().any(|v| same_id(&v.native_id, id)) {
                return Ok(record);
            }
            items
        }
        Kind::DeepseekHarness => conversations(host, kind, None).await?,
        Kind::Opencode => {
            let mut found = conversations(host, kind, None)
                .await?
                .into_iter()
                .filter(|v| v.native_id == id);
            let mut row = found
                .next()
                .ok_or_else(|| Fault::new(Code::NotFound, "OpenCode session not found."))?;
            let mut all = row.workspace.paths().to_vec();
            for duplicate in found {
                all.extend_from_slice(duplicate.workspace.paths())
            }
            if all.is_empty() {
                let obj = opencode(host, &["export", id]).await?;
                if obj["info"]["id"] != id {
                    return Err(driver("OpenCode export identity mismatch."));
                }
                if let Some(path) = text(&obj["info"]["directory"]) {
                    all.push(path.to_owned())
                }
            }
            row.workspace = WorkspaceEvidence::collect(all.iter().map(String::as_str), host.ssh());
            return Ok(row);
        }
        _ => metadata(host, kind, Some(id)).await?,
    };
    let hit = Conversation::exact(&rows, name(kind), id)?;
    let index = rows
        .iter()
        .position(|row| std::ptr::eq(row, hit))
        .ok_or_else(|| driver("Record missing."))?;
    Ok(rows.swap_remove(index))
}
