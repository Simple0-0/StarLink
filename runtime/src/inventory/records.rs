//! Independent read-only views of Claude, Antigravity, Grok and Codex
//! storage. A failed probe never grants ownership or means "idle".
use super::*;
use rusqlite::{Connection, OpenFlags, OptionalExtension};
use std::{
    fs::{File, TryLockError},
    io::{BufRead, BufReader},
    path::{Path, PathBuf},
    time::Duration,
};

fn error() -> Fault {
    driver("Native records could not be verified.")
}
fn paths(root: &Path) -> Result<Vec<PathBuf>> {
    match root.read_dir() {
        Ok(it) => it.map(|p| p.map(|d| d.path()).map_err(|_| error())).collect(),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Vec::new()),
        Err(_) => Err(error()),
    }
}
fn held(path: &Path) -> Result<bool> {
    let file = match File::open(path) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(_) => return Err(error()),
        Ok(file) => file,
    };
    match file.try_lock() {
        Ok(()) => Ok(false),
        Err(TryLockError::WouldBlock) => Ok(true),
        Err(_) => Err(error()),
    }
}
fn modified(path: &Path) -> i64 {
    path.metadata()
        .ok()
        .and_then(|m| m.modified().ok())
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map_or(0, |t| t.as_millis() as i64)
}
fn matches_path(path: &Path, id: Option<&str>) -> bool {
    !path.is_symlink()
        && path.is_file()
        && path
            .file_stem()
            .and_then(|v| v.to_str())
            .is_some_and(|name| id.is_none_or(|id| same_id(id, name)))
}
fn json_file(path: &Path) -> Result<Value> {
    serde_json::from_reader(File::open(path).map_err(|_| error())?).map_err(|_| error())
}
#[cfg(unix)]
fn live(pid: u32) -> Result<bool> {
    Path::new(&format!("/proc/{pid}"))
        .try_exists()
        .map_err(|_| error())
}
#[cfg(windows)]
fn live(pid: u32) -> Result<bool> {
    use std::os::windows::process::CommandExt;
    let result = std::process::Command::new("tasklist.exe")
        .args(["/FI", &format!("PID eq {pid}"), "/FO", "CSV", "/NH"])
        .creation_flags(0x08000000)
        .output()
        .map_err(|_| error())?;
    if !result.status.success() {
        return Err(error());
    }
    Ok(String::from_utf8_lossy(&result.stdout).contains(&format!("\",\"{pid}\",\"")))
}
#[cfg(unix)]
fn native_processes(name: &str) -> Result<Vec<PathBuf>> {
    use std::os::unix::fs::MetadataExt;
    let owner = std::fs::metadata("/proc/self").map_err(|_| error())?.uid();
    Ok(paths(Path::new("/proc"))?
        .into_iter()
        .filter(|p| {
            p.file_name()
                .is_some_and(|s| s.to_string_lossy().parse::<usize>().is_ok())
                && p.metadata().is_ok_and(|s| s.uid() == owner)
                && std::fs::read_to_string(p.join("comm")).is_ok_and(|v| v.trim() == name)
        })
        .collect())
}
#[cfg(unix)]
fn agy_live(root: &Path, id: &str) -> Result<(bool, Vec<String>)> {
    let presence = root.join("presence");
    let mut busy = held(&presence.join(format!("{id}.lock")))?;
    let mut dirs = vec![];
    for process in native_processes("agy")? {
        let Ok(cmd) = std::fs::read(process.join("cmdline")) else {
            continue;
        };
        let interactive = !cmd
            .split(|c| *c == 0)
            .any(|x| matches!(x, b"server" | b"acp" | b"--worker" | b"--hub"));
        let mut locked = Vec::new();
        for fd in paths(&process.join("fd"))? {
            let Ok(dest) = std::fs::read_link(&fd) else {
                continue;
            };
            if dest == root.join("conversations").join(format!("{id}.db")) {
                busy = true;
            }
            if interactive
                && dest.parent() == Some(&presence)
                && dest.extension().is_some_and(|s| s == "lock")
            {
                let info =
                    std::fs::read_to_string(process.join("fdinfo").join(fd.file_name().unwrap_or_default()))
                        .unwrap_or_default();
                if info
                    .lines()
                    .any(|line| line.starts_with("lock:") && line.contains("FLOCK") && line.contains("WRITE"))
                {
                    use std::os::unix::fs::MetadataExt;
                    if let (Ok(a), Ok(b)) = (fd.metadata(), dest.metadata())
                        && a.dev() == b.dev()
                        && a.ino() == b.ino()
                    {
                        locked.push(dest)
                    }
                }
            }
        }
        if locked.len() == 1
            && locked[0].file_stem().is_some_and(|k| k == id)
            && let Ok(cwd) = std::fs::read_link(process.join("cwd"))
            && let Some(dir) = cwd.to_str().filter(|s| !s.ends_with(" (deleted)"))
        {
            dirs.push(dir.into())
        }
    }
    Ok((busy, dirs))
}
#[cfg(windows)]
fn agy_live(root: &Path, id: &str) -> Result<(bool, Vec<String>)> {
    Ok((held(&root.join("presence").join(format!("{id}.lock")))?, vec![]))
}
pub(super) fn occupied(kind: Kind, root: &Path, id: &str) -> Result<bool> {
    match kind {
        Kind::GrokBuild => {
            let canonical = uuid::Uuid::parse_str(id).map_err(|_| error())?.to_string();
            let writer = root.join("session-writers").join(format!("{canonical}.lock"));
            let lease = root.join("session-leases").join(format!("{canonical}.lock"));
            if !root.join("sessions").join(&canonical).join("meta.json").is_file()
                || !writer.is_file()
                || !lease.is_file()
            {
                return Err(error());
            }
            Ok(held(&writer)? || held(&lease)?)
        }
        Kind::Codex => held(&root.join("thread-writer-locks").join(format!("{id}.lock"))),
        Kind::ClaudeCode => {
            for p in paths(&root.join("sessions"))? {
                if p.extension().is_none_or(|x| x != "json") {
                    continue;
                }
                let obj = json_file(&p)?;
                if obj["sessionId"].as_str().is_some_and(|s| same_id(s, id)) {
                    let pid = obj["pid"]
                        .as_u64()
                        .and_then(|n| u32::try_from(n).ok())
                        .filter(|n| *n > 0)
                        .ok_or_else(error)?;
                    if live(pid)? {
                        return Ok(true);
                    }
                }
            }
            Ok(false)
        }
        Kind::AntigravityCli => Ok(agy_live(root, id)?.0),
        Kind::Opencode => {
            #[cfg(unix)]
            {
                for p in native_processes("opencode")? {
                    let Ok(raw) = std::fs::read(p.join("cmdline")) else {
                        continue;
                    };
                    let args = raw.split(|c| *c == 0).collect::<Vec<_>>();
                    if args.windows(2).any(|pair| {
                        matches!(pair[0], b"-s" | b"--session") && pair[1] == id.as_bytes()
                            || pair[0] == format!("--session={id}").as_bytes()
                    }) {
                        return Ok(true);
                    }
                }
                Ok(false)
            }
            #[cfg(windows)]
            {
                use std::os::windows::process::CommandExt;
                let check = r#"$ErrorActionPreference='Stop';$s=[regex]::Escape($env:MAM_SESSION_PROBE);$pattern='(?:^|\s)(?:-s|--session)(?:=|\s+)"?'+$s+'"?(?:\s|$)';if(Get-CimInstance Win32_Process -Filter "Name='opencode.exe'"|Where-Object {$_.CommandLine -cmatch $pattern}){'active'}else{'absent'}"#;
                let out = std::process::Command::new("powershell.exe")
                    .args(["-NoProfile", "-NoLogo", "-NonInteractive", "-Command", check])
                    .env("MAM_SESSION_PROBE", id)
                    .creation_flags(0x08000000)
                    .output()
                    .map_err(|_| error())?;
                if !out.status.success() {
                    return Err(error());
                }
                match String::from_utf8_lossy(&out.stdout).trim() {
                    "active" => Ok(true),
                    "absent" => Ok(false),
                    _ => Err(error()),
                }
            }
        }
        _ => Err(error()),
    }
}
// Read the host's WAL when present. A cold database must not acquire new
// sidecars, and is discarded if a writer appears during the snapshot.
fn snapshot<T>(path: &Path, query: impl FnOnce(&Connection) -> Result<T>) -> Result<T> {
    let wal = PathBuf::from(format!("{}-wal", path.display()));
    let active = wal.try_exists().map_err(|_| error())?;
    if active && !Path::new(&format!("{}-shm", path.display())).exists() {
        return Err(error());
    }
    let mut uri = url::Url::from_file_path(path).map_err(|_| error())?;
    uri.set_query(Some(if active { "mode=ro" } else { "mode=ro&immutable=1" }));
    let db = Connection::open_with_flags(
        uri.as_str(),
        OpenFlags::SQLITE_OPEN_URI | OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .map_err(|_| error())?;
    db.busy_timeout(Duration::from_millis(250)).map_err(|_| error())?;
    db.execute_batch("PRAGMA query_only=ON; BEGIN")
        .map_err(|_| error())?;
    let v = query(&db)?;
    if !active && wal.try_exists().map_err(|_| error())? {
        return Err(error());
    }
    Ok(v)
}
pub(super) fn activity(kind: Kind, root: &Path, ids: &[String]) -> Result<Value> {
    let mut rows = json!({});
    if kind == Kind::GrokBuild {
        for id in ids {
            if let Ok(busy) = occupied(kind, root, id) {
                rows[id] = json!({"occupied":busy})
            }
        }
        return Ok(rows);
    }
    let codex = kind == Kind::Codex;
    let file = if codex {
        "thread_history_1.sqlite"
    } else {
        "conversation_summaries.db"
    };
    snapshot(&root.join(file), |db| {
        for id in ids {
            let row = if codex {
                db.query_row("SELECT status, completed_at FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1",[id],
                    |r|Ok(json!({"status":r.get::<_,String>(0)?,"ended":!matches!(r.get_ref(1)?,rusqlite::types::ValueRef::Null)}))).optional()
            } else {
                db.query_row("SELECT status,not_fully_idle,killed,has_waiting_steps FROM conversation_summaries WHERE conversation_id=?",[id],|r|{
                    let flag=|i|match r.get::<_,i64>(i){Ok(0)=>Some(false),Ok(1)=>Some(true),_=>None};
                    Ok(json!({"status":r.get::<_,String>(0)?,"not_fully_idle":flag(1),"killed":flag(2),"has_waiting_steps":flag(3)}))
                }).optional()
            };
            if let Ok(Some(mut v)) = row {
                if matches!(
                    v["status"].as_str(),
                    Some("inProgress" | "CASCADE_RUN_STATUS_RUNNING")
                ) {
                    v["occupied"] = json!(occupied(kind, root, id).ok())
                }
                rows[id] = v;
            }
        }
        Ok(rows)
    })
}
fn varint(raw: &mut &[u8]) -> Option<u64> {
    let mut value = 0;
    for shift in (0..64).step_by(7) {
        let (&byte, bytes) = raw.split_first()?;
        *raw = bytes;
        if shift == 63 && byte > 1 {
            return None;
        }
        value |= u64::from(byte & 0x7f) << shift;
        if byte < 128 {
            return Some(value);
        }
    }
    None
}
fn fields<'a>(mut raw: &'a [u8], keys: &[u64]) -> Option<Vec<&'a [u8]>> {
    let mut values = vec![];
    while !raw.is_empty() {
        let key = varint(&mut raw)?;
        if key >> 3 == 0 {
            return None;
        }
        let n = match key & 7 {
            0 => {
                varint(&mut raw)?;
                continue;
            }
            1 => 8,
            5 => 4,
            2 => usize::try_from(varint(&mut raw)?).ok()?,
            _ => return None,
        };
        let (value, tail) = raw.split_at_checked(n)?;
        raw = tail;
        if key & 7 == 2 && keys.contains(&(key >> 3)) {
            values.push(value)
        }
    }
    Some(values)
}
fn directory(raw: &str) -> Option<String> {
    let url = url::Url::parse(raw).ok()?;
    if url.scheme() != "file"
        || url.query().is_some()
        || url.fragment().is_some()
        || url.host_str().is_some_and(|h| h != "localhost")
    {
        return None;
    }
    Some(url.to_file_path().ok()?.to_str()?.to_owned())
}
fn agy_meta(path: &Path, id: &str) -> Result<(Vec<String>, Vec<String>)> {
    let mut magic = [0; 16];
    use std::io::Read;
    if File::open(path)
        .map_err(|_| error())?
        .read(&mut magic)
        .map_err(|_| error())?
        != 16
        || &magic != b"SQLite format 3\0"
    {
        return Ok((vec![], vec![]));
    }
    snapshot(path, |db| {
        let has = |table: &str| {
            db.query_row(
                "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?)",
                [table],
                |r| r.get::<_, bool>(0),
            )
            .map_err(|_| error())
        };
        if !has("trajectory_meta")? {
            return Ok((vec![], vec![]));
        }
        let owners = db
            .prepare("SELECT DISTINCT cascade_id FROM trajectory_meta LIMIT 2")
            .map_err(|_| error())?
            .query_map([], |row| row.get::<_, String>(0))
            .map_err(|_| error())?
            .collect::<rusqlite::Result<Vec<_>>>()
            .map_err(|_| error())?;
        if owners.len() != 1 || !same_id(&owners[0], id) {
            return Err(error());
        }
        let mut declared = vec![];
        let mut dynamic = vec![];
        if has("trajectory_metadata_blob")? {
            let mut st = db
                .prepare("SELECT data FROM trajectory_metadata_blob WHERE length(data)<=4194304")
                .map_err(|_| error())?;
            let rows = st
                .query_map([], |r| r.get::<_, Vec<u8>>(0))
                .map_err(|_| error())?;
            for blob in rows {
                for uri in fields(&blob.map_err(|_| error())?, &[7]).unwrap_or_default() {
                    if let Some(path) = std::str::from_utf8(uri).ok().and_then(directory) {
                        declared.push(path)
                    }
                }
            }
        }
        if declared.is_empty() && has("executor_metadata")? {
            let bytes=db.query_row("SELECT CASE WHEN length(data)<=4194304 THEN data END FROM executor_metadata ORDER BY idx DESC LIMIT 1",[],|r|r.get::<_,Option<Vec<u8>>>(0)).optional().map_err(|_|error())?.flatten();
            for block in fields(&bytes.unwrap_or_default(), &[10, 17]).unwrap_or_default() {
                for uri in fields(block, &[12]).unwrap_or_default() {
                    if let Some(path) = std::str::from_utf8(uri).ok().and_then(directory) {
                        dynamic.push(path)
                    }
                }
            }
        }
        Ok((declared, dynamic))
    })
}
pub(super) fn records(kind: Kind, root: &Path, id: Option<&str>) -> Result<Vec<Row>> {
    let mut out = vec![];
    match kind {
        Kind::AntigravityCli => {
            let index = root.join("conversation_summaries.db");
            let mut metadata = HashMap::new();
            if index.is_file() {
                snapshot(&index, |db| {
                    let mut st = db
                        .prepare("SELECT conversation_id,title,workspace_uris FROM conversation_summaries")
                        .map_err(|_| error())?;
                    let mut rows = st.query([]).map_err(|_| error())?;
                    while let Some(row) = rows.next().map_err(|_| error())? {
                        let key: String = row.get(0).map_err(|_| error())?;
                        let title = row.get::<_, String>(1).ok();
                        let dirs = row
                            .get::<_, String>(2)
                            .ok()
                            .and_then(|t| serde_json::from_str::<Vec<String>>(&t).ok())
                            .unwrap_or_default()
                            .into_iter()
                            .filter_map(|u| directory(&u))
                            .collect::<Vec<_>>();
                        metadata.insert(key, (title, dirs));
                    }
                    Ok(())
                })?;
            }
            for path in paths(&root.join("conversations"))? {
                if path.extension().is_none_or(|n| n != "db") || !matches_path(&path, id) {
                    continue;
                }
                let Some(k) = path.file_stem().and_then(|s| s.to_str()) else {
                    continue;
                };
                let (title, mut declared) = metadata.remove(k).unwrap_or_default();
                let mut dynamic = vec![];
                if id.is_some() {
                    let (other, dyn_dirs) = agy_meta(&path, k)?;
                    declared.extend(other);
                    dynamic = dyn_dirs;
                }
                if let Ok((_, live)) = agy_live(root, k) {
                    declared.extend(live)
                }
                out.push(Row {
                    id: k.into(),
                    title,
                    declared,
                    updated_at_ms: modified(&path),
                    dynamic,
                    live: None,
                });
            }
        }
        Kind::ClaudeCode => {
            for dir in paths(root)? {
                if dir.is_symlink() || !dir.is_dir() {
                    continue;
                }
                for file in paths(&dir)? {
                    if file.extension().is_none_or(|e| e != "jsonl") || !matches_path(&file, id) {
                        continue;
                    }
                    let Some(k) = file.file_stem().and_then(|s| s.to_str()) else {
                        continue;
                    };
                    let mut title = None;
                    let mut dirs = BTreeSet::new();
                    let mut seen = 0;
                    for line in BufReader::new(File::open(&file).map_err(|_| error())?).split(b'\n') {
                        if id.is_none() && seen >= 8192 {
                            break;
                        }
                        let line = line.map_err(|_| error())?;
                        seen += line.len() + 1;
                        let Ok(v) = serde_json::from_slice::<Value>(&line) else {
                            continue;
                        };
                        if v["isSidechain"] == true || v["sessionId"].as_str().is_some_and(|s| !same_id(s, k))
                        {
                            continue;
                        }
                        if v["type"] == "custom-title" {
                            title = v["customTitle"].as_str().map(str::to_owned);
                        }
                        if let Some(dir) = text(&v["cwd"]) {
                            dirs.insert(dir.to_owned());
                        }
                    }
                    out.push(Row {
                        id: k.into(),
                        title,
                        declared: dirs.into_iter().collect(),
                        updated_at_ms: modified(&file),
                        dynamic: vec![],
                        live: None,
                    });
                }
            }
        }
        Kind::GrokBuild => {
            for dir in paths(&root.join("sessions"))? {
                if !dir.is_dir() || dir.is_symlink() {
                    continue;
                }
                let Some(k) = dir.file_name().and_then(|s| s.to_str()) else {
                    continue;
                };
                if !uuid::Uuid::parse_str(k).is_ok_and(|v| v.to_string() == k)
                    || id.is_some_and(|i| !same_id(i, k))
                {
                    continue;
                }
                let file = dir.join("meta.json");
                if !file.is_file() || file.is_symlink() {
                    continue;
                }
                let v = json_file(&file)?;
                if v["sessionId"] != k || v["isArchived"] == true {
                    continue;
                }
                out.push(Row {
                    id: k.into(),
                    title: v["title"].as_str().map(str::to_owned),
                    declared: serde_json::from_value(v["workspacePaths"].clone()).map_err(|_| error())?,
                    updated_at_ms: v["updatedAtMs"]
                        .as_i64()
                        .or_else(|| v["createdAtMs"].as_i64())
                        .ok_or_else(error)?,
                    dynamic: vec![],
                    live: None,
                });
            }
        }
        _ => return Err(error()),
    }
    Ok(out)
}
