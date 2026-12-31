use crate::error::{Failure, Result};
use rusqlite::{Connection, OpenFlags, OptionalExtension};
use starlink_domain::{Code, wire::MonotonicIds};
use std::{
    collections::BTreeMap,
    fs::{self, File},
    io::Write,
    path::{Path, PathBuf},
    time::Duration,
};

pub const SCHEMA_VERSION: i64 = 19;
const DDL: &str = include_str!("../../protocol/schema.sql");

pub struct ExclusiveStore {
    _lock: File,
    path: PathBuf,
}
impl ExclusiveStore {
    pub fn acquire(path: &Path) -> Result<Self> {
        let path = if path.try_exists()? {
            path.canonicalize()?
        } else {
            if path.is_symlink() {
                return Err(Failure::store("Dangling workspace symlink."));
            }
            let file = path
                .file_name()
                .ok_or_else(|| Failure::invalid("Database path requires a filename."))?;
            let abs = std::path::absolute(path)?;
            let parent = abs
                .parent()
                .ok_or_else(|| Failure::invalid("Missing workspace root."))?;
            fs::create_dir_all(parent)?;
            parent.canonicalize()?.join(file)
        };
        let mut lock_path = path.as_os_str().to_owned();
        lock_path.push(".server.lock");
        let mut opts = File::options();
        opts.create(true).read(true).write(true).truncate(false);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        let mut file = opts.open(lock_path)?;
        file.try_lock()
            .map_err(|_| Failure::new(Code::ServerInstanceLocked, "This workspace is exclusively locked. Use the running service's control API, or stop it before offline maintenance."))?;
        // Keep the same inode throughout. No truncate, replace or unlink before acquiring.
        file.set_len(0)?;
        writeln!(file, "pid={}", std::process::id())?;
        Ok(Self { path, _lock: file })
    }
    pub fn open(&self) -> Result<(Connection, MonotonicIds)> {
        let init = if self.path.try_exists()? && self.path.metadata()?.len() > 0 {
            let ro = Connection::open_with_flags(
                &self.path,
                OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
            )?;
            let v: i64 = ro.query_row("PRAGMA user_version", [], |r| r.get(0))?;
            let shape = structure(&ro)?;
            if v == 0 && shape.is_empty() {
                true
            } else {
                if v != SCHEMA_VERSION {
                    return Err(Failure::new(
                        Code::SchemaVersionMismatch,
                        format!(
                            "Incompatible schema user_version={v}, expected {SCHEMA_VERSION}. Use the offline workspace export."
                        ),
                    ));
                }
                let reference = Connection::open_in_memory()?;
                reference.execute_batch(DDL)?;
                let expected = structure(&reference)?;
                for (kind, object) in shape.keys().chain(expected.keys()) {
                    let key = (kind.clone(), object.clone());
                    if shape.get(&key) != expected.get(&key) {
                        return Err(Failure::new(
                            Code::SchemaVersionMismatch,
                            format!("Workspace {kind} '{object}' differs from the published v19 DDL."),
                        ));
                    }
                }
                if ro.prepare("PRAGMA foreign_key_check")?.exists([])? {
                    return Err(Failure::store("Workspace has unresolved foreign keys."));
                }
                validate_pages(&ro)?;
                false
            }
        } else {
            true
        };
        let mut db = Connection::open(&self.path)?;
        db.busy_timeout(Duration::from_secs(30))?;
        let mode: String = db.query_row("PRAGMA journal_mode=WAL", [], |r| r.get(0))?;
        if mode != "wal" {
            return Err(Failure::store("Workspace requires SQLite WAL."));
        }
        configure(&db)?;
        if init {
            let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
            tx.execute_batch(DDL)?;
            tx.pragma_update(None, "user_version", SCHEMA_VERSION)?;
            tx.commit()?;
        }
        let last: i64 = db.query_row(
            "SELECT max( coalesce((SELECT max(agent_id)
            FROM registered_agent),0), coalesce((SELECT max(session_id)
            FROM agent_session),0), coalesce((SELECT max(chat_id)
            FROM chat),0), coalesce((SELECT max(member_id)
            FROM chat_member),0), coalesce((SELECT max(message_id)
            FROM chat_message),0), coalesce((SELECT max(invitation_id)
            FROM chat_invitation),0), coalesce((SELECT max(attachment_id)
            FROM chat_attachment),0), coalesce((SELECT max(cleanup_id)
            FROM blob_cleanup_outbox),0), coalesce((SELECT max(session_id)
            FROM chat_member),0), coalesce((SELECT max(requester_session_id)
            FROM approval_request),0), coalesce((SELECT max(resulting_session_id)
            FROM approval_request),0), coalesce((SELECT
            max(CAST(substr(json_extract(original_payload_json,'$.session_creation.session.id'),5) AS
            INTEGER)) FROM approval_request WHERE status='pending'
            AND kind='add_workspace'),0), coalesce((SELECT max(project_id)
            FROM control_project),0))",
            [],
            |r| r.get(0),
        )?;
        Ok((db, MonotonicIds::after(last)))
    }
    pub fn reader(&self) -> Result<Connection> {
        let db = Connection::open_with_flags(
            &self.path,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )?;
        configure(&db)?;
        db.execute_batch("PRAGMA query_only=ON")?;
        Ok(db)
    }
}
fn configure(db: &Connection) -> Result<()> {
    db.execute_batch("PRAGMA foreign_keys=ON; PRAGMA synchronous=NORMAL;")?;
    let active = db.query_row("PRAGMA foreign_keys", [], |r| r.get::<_, bool>(0))?;
    let sync = db.query_row("PRAGMA synchronous", [], |r| r.get::<_, i64>(0))?;
    if !active || sync != 1 {
        return Err(Failure::store("Failed to establish SQLite integrity settings."));
    }
    db.set_prepared_statement_cache_capacity(96);
    Ok(())
}
fn structure(db: &Connection) -> Result<BTreeMap<(String, String), String>> {
    Ok(db
        .prepare(
            "SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL
            AND name NOT GLOB 'sqlite_*'",
        )?
        .query_map([], |r| Ok(((r.get(0)?, r.get(1)?), r.get(2)?)))?
        .collect::<rusqlite::Result<_>>()?)
}
fn validate_pages(db: &Connection) -> Result<()> {
    let invalid: Option<String> = db
        .query_row(
            "SELECT t.delivery_id FROM delivery_task t
        LEFT JOIN chat_member cm ON cm.member_id=t.target_member_id
        WHERE t.delivery_kind='chat_messages' AND t.status IN ('pending','claimed','retry_wait')
        AND t.frozen_message_ids_json IS NOT NULL
        AND ( cm.member_id IS NULL OR cm.chat_id!=t.chat_id OR cm.session_id!=t.target_session_id
        OR NOT EXISTS (SELECT 1 FROM member_delivery_state st
        WHERE st.member_id=t.target_member_id AND st.chat_id=t.chat_id
        AND st.joined_after_sequence=t.joined_after_sequence
        AND st.session_id=t.target_session_id) OR EXISTS (SELECT 1
        FROM json_each(t.frozen_message_ids_json) j
        LEFT JOIN chat_message m ON m.message_id=j.value
        WHERE m.chat_id IS NULL OR m.chat_id!=t.chat_id OR m.sender_member_id=t.target_member_id)
        ) LIMIT 1",
            [],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(id) = invalid {
        return Err(Failure::store(format!(
            "Unsettled delivery {id} has an invalid frozen recipient or message. Resolve it before switching."
        )));
    }
    Ok(())
}
