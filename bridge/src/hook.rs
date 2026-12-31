//! Claude PreToolUse produces one private record for the exact tool call.
//! The host's request metadata consumes it once. Never rewrite model arguments.
use crate::{Fault, Res, storage};
use serde_json::{Value, json};
use std::{
    fs,
    path::{Path, PathBuf},
    time::{Duration, Instant, SystemTime},
};

const TTL_MS: i64 = 60_000;
const SHARDS: u16 = 64;

struct Paths {
    record: PathBuf,
    lock: PathBuf,
}
fn paths(dir: &Path, ns: &str, id: &str) -> Paths {
    let key = storage::digest(&format!("{ns}\0{id}"));
    let shard = u16::from_str_radix(&key[..4], 16).expect("SHA-256 hex") % SHARDS;
    Paths {
        record: dir.join(format!("tu_{key}.corr.json")),
        lock: dir.join(format!("shard_{shard:02}.lock")),
    }
}

fn expired(meta: fs::Metadata) -> bool {
    meta.modified()
        .ok()
        .and_then(|m| SystemTime::now().duration_since(m).ok())
        .is_some_and(|d| d > Duration::from_secs(300))
}

fn prune(dir: &Path) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    let mut removed = 0;
    for entry in entries.flatten() {
        if removed >= 20 {
            break;
        }
        let path = entry.path();
        let Some(key) = path
            .file_name()
            .and_then(|s| s.to_str())
            .and_then(|s| s.strip_prefix("tu_"))
            .and_then(|s| s.strip_suffix(".corr.json"))
        else {
            continue;
        };
        if key.len() != 32
            || !key.bytes().all(|c| c.is_ascii_hexdigit())
            || !entry.metadata().is_ok_and(expired)
        {
            continue;
        }
        let shard = u16::from_str_radix(&key[..4], 16).expect("checked hex") % SHARDS;
        let Ok(_guard) = storage::exclusive(&dir.join(format!("shard_{shard:02}.lock"))) else {
            continue;
        };
        if fs::symlink_metadata(&path).is_ok_and(expired) && fs::remove_file(path).is_ok() {
            removed += 1;
        }
    }
}

fn text(v: &Value, name: &str) -> Option<String> {
    v[name]
        .as_str()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
}

pub fn record(dir: &Path, event: &Value) -> Res<()> {
    let (Some(id), Some(session), Some(tool)) = (
        text(event, "tool_use_id"),
        text(event, "session_id"),
        text(event, "tool_name"),
    ) else {
        return Ok(());
    };
    let suffix = tool.rsplit("__").next().unwrap_or_default().trim();
    if suffix.is_empty() {
        return Err(Fault::host("Missing tool name."));
    }
    let path = paths(dir, "claude_code", &id);
    {
        let _guard = storage::exclusive(&path.lock)?;
        let now = storage::millis();
        let ambiguous = match storage::read(&path.record)? {
            Some(buf) => match serde_json::from_slice::<Value>(&buf) {
                Ok(old) if old["expires_at_ms"].as_i64().is_some_and(|t| t < now) => false,
                Ok(old) => {
                    old["ambiguous"] != false
                        || old["session_id"] != session
                        || old["version"] != 1
                        || old["tool_use_id"] != id
                        || old["host_namespace"] != "claude_code"
                        || old["tool_name_suffix"] != suffix
                }
                Err(_) => true,
            },
            None => false,
        };
        storage::persist(
            &path.record,
            &json!({
                "version":1,"host_namespace":"claude_code","tool_use_id":id,
                "tool_name_suffix":suffix,"session_id":session,"created_at_ms":now,
                "expires_at_ms":now+TTL_MS,"ambiguous":ambiguous
            }),
        )?;
    }
    prune(dir);
    Ok(())
}
fn consume_once(path: &Paths, ns: &str, id: &str, tool: &str) -> Res<Option<String>> {
    let bad = || Fault::host("Corrupted tool_use correlation record.");
    if !path.record.try_exists().map_err(|_| bad())? {
        return Ok(None);
    }
    let _guard = storage::exclusive(&path.lock).map_err(|_| bad())?;
    let Some(buf) = storage::read(&path.record).map_err(|_| bad())? else {
        return Ok(None);
    };
    fs::remove_file(&path.record).map_err(|_| bad())?;
    let data: Value = serde_json::from_slice(&buf).map_err(|_| bad())?;
    if data["version"] != 1 || data["host_namespace"] != ns || data["tool_use_id"] != id {
        return Err(Fault::host("PreToolUse correlation identity mismatch."));
    }
    if data["ambiguous"] != false {
        return Err(Fault::new(
            "host_identity_ambiguous",
            "Conflicting PreToolUse session_id records detected for the same tool_use_id.",
        ));
    }
    if data["expires_at_ms"].as_i64().unwrap_or(0) < storage::millis() {
        return Err(Fault::host(
            "PreToolUse correlation record expired before tools/call arrived.",
        ));
    }
    if data["tool_name_suffix"] != tool {
        return Err(Fault::host("PreToolUse correlation tool name mismatch."));
    }
    text(&data, "session_id").map(Some).ok_or_else(bad)
}

pub async fn consume(dir: &Path, namespace: &str, id: &str, tool: &str) -> Res<String> {
    let path = paths(dir, namespace, id);
    let id = id.to_owned();
    let namespace = namespace.to_owned();
    let tool = tool.to_owned();
    tokio::task::spawn_blocking(move ||{
        let until=Instant::now()+Duration::from_millis(500);
        loop {
            if let Some(session)=consume_once(&path,&namespace,&id,&tool)?{return Ok(session)}
            if Instant::now()>=until{return Err(Fault::host("No matching PreToolUse record. Check the starlink-bridge claude-tool-hook configuration."))}
            std::thread::sleep(Duration::from_millis(20));
        }
    }).await.map_err(|_|Fault::host("Cannot read PreToolUse correlation."))?
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;

    #[test]
    fn sticky_conflicts_namespace_expiration_and_atomic_consumption() {
        let dir =
            std::env::temp_dir().join(format!("starlink-hook-{}", storage::nonce().ok().unwrap()));
        let put = |id: &str, sid: &str| {
            assert!(record(&dir,&json!({"tool_use_id":id,"session_id":sid,"tool_name":"mcp__multi_agent_mcp__t"})).is_ok());
        };
        let take =
            |id: &str, ns: &str, name: &str| consume_once(&paths(&dir, ns, id), ns, id, name);
        for sid in ["a", "b", "b"] {
            put("duplicate", sid)
        }
        assert_eq!(
            take("duplicate", "claude_code", "t").err().unwrap().code,
            "host_identity_ambiguous"
        );
        put("match", "one");
        assert!(take("match", "elsewhere", "t").ok().unwrap().is_none());
        assert_eq!(
            take("match", "claude_code", "t").ok().flatten().as_deref(),
            Some("one")
        );
        assert!(take("match", "claude_code", "t").ok().unwrap().is_none());
        put("wrong", "one");
        assert!(take("wrong", "claude_code", "other").is_err());
        put("old", "one");
        let p = paths(&dir, "claude_code", "old");
        let mut value: Value = serde_json::from_slice(&fs::read(&p.record).unwrap()).unwrap();
        value["expires_at_ms"] = json!(storage::millis() - 1);
        fs::write(&p.record, serde_json::to_vec(&value).unwrap()).unwrap();
        assert!(take("old", "claude_code", "t").is_err());
        for i in 0..16 {
            put(&format!("tool-{i}"), &format!("session-{i}"));
        }
        let sessions = std::thread::scope(|scope| {
            let workers: Vec<_> = (0..32)
                .map(|i| {
                    scope.spawn(move || {
                        take(&format!("tool-{}", i / 2), "claude_code", "t")
                            .ok()
                            .unwrap()
                    })
                })
                .collect();
            workers
                .into_iter()
                .filter_map(|w| w.join().unwrap())
                .collect::<Vec<_>>()
        });
        assert_eq!(sessions.len(), 16);
        assert_eq!(sessions.into_iter().collect::<HashSet<_>>().len(), 16);
        for entry in fs::read_dir(&dir).unwrap() {
            let file = entry.unwrap().path();
            assert_eq!(file.extension().unwrap(), "lock");
            fs::remove_file(file).unwrap();
        }
        fs::remove_dir(dir).unwrap();
    }
}
