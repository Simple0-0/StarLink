use crate::{
    App,
    auth::Actor,
    chat::text,
    error::{Failure, Result},
    store::{Db, Write, records::Attachment},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    attachments::Upload,
    wire::{Kind, now, sha},
};
use std::path::{Path, PathBuf};
use tokio::{fs, io::AsyncWriteExt};

pub struct FileSpec {
    pub id: i64,
    pub name: String,
    pub media: String,
    pub size: usize,
    pub hash: String,
    pub locator: String,
}
impl FileSpec {
    pub fn new(id: i64, file: &Upload) -> Self {
        Self {
            id,
            name: file.name.clone(),
            media: file.media.clone(),
            size: file.bytes.len(),
            hash: file.hash.clone(),
            locator: format!("attachments/{id}/{}", file.hash),
        }
    }
}

fn location(root: &Path, locator: &str) -> Result<PathBuf> {
    let mut parts = locator.split('/');
    let valid = parts.next() == Some("attachments")
        && parts
            .next()
            .is_some_and(|v| v.parse::<u64>().is_ok_and(|n| n.to_string() == v && n > 0))
        && parts
            .next()
            .is_some_and(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()))
        && parts.next().is_none();
    if !valid {
        return Err(Failure::store("Invalid attachment locator."));
    }
    Ok(root.join(locator))
}

async fn ensure_parent(root: &Path, file: &Path) -> Result<()> {
    let parent = file
        .parent()
        .ok_or_else(|| Failure::store("Missing blob directory."))?;
    let base = fs::canonicalize(root).await?;
    if !fs::canonicalize(parent).await?.starts_with(&base) {
        return Err(Failure::store("Blob directory escaped the configured root."));
    }
    Ok(())
}

pub async fn write(root: &Path, spec: &FileSpec, data: &[u8]) -> Result<()> {
    let path = location(root, &spec.locator)?;
    let dir = path
        .parent()
        .ok_or_else(|| Failure::store("Invalid attachment path."))?;
    fs::create_dir_all(root.join("attachments")).await?;
    ensure_parent(root, dir).await?;
    fs::create_dir(dir).await?;
    let tmp = dir.join(".upload");
    let publish = async {
        let mut f = fs::File::create_new(&tmp).await?;
        f.write_all(data).await?;
        f.sync_all().await?;
        drop(f);
        fs::rename(&tmp, &path).await?;
        Ok(())
    }
    .await;
    if publish.is_err() {
        let _ = fs::remove_file(&tmp).await;
        let _ = fs::remove_dir(dir).await;
    }
    publish
}

async fn remove(root: &Path, locator: &str) -> Result<()> {
    let path = location(root, locator)?;
    if !fs::try_exists(&path).await? {
        return Ok(());
    }
    ensure_parent(root, &path).await?;
    fs::remove_file(&path).await?;
    if let Some(dir) = path.parent() {
        let _ = fs::remove_dir(dir).await;
    }
    Ok(())
}

pub fn enqueue(w: &mut Write<'_>, locator: &str, reason: &str) -> Result<()> {
    let id = w.allocate()?;
    w.execute(
        "INSERT INTO blob_cleanup_outbox(cleanup_id,blob_locator,reason,created_at_ms)
        VALUES(?,?,?,?)",
        params![id, locator, reason, w.at],
    )?;
    Ok(())
}

pub async fn reconcile(db: &Db, root: &Path) -> Result<usize> {
    let mut count = 0;
    let mut last = 0;
    loop {
        let items = db
            .read(move |db| {
                Ok(db
                    .prepare(
                        "SELECT cleanup_id,blob_locator FROM blob_cleanup_outbox
                        WHERE cleanup_id>? AND NOT EXISTS(SELECT 1
                        FROM chat_attachment a WHERE a.blob_locator=blob_cleanup_outbox.blob_locator
                        AND a.status='published') ORDER BY cleanup_id
                        LIMIT 128",
                    )?
                    .query_map([last], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)))?
                    .collect::<rusqlite::Result<Vec<_>>>()?)
            })
            .await?;
        if items.is_empty() {
            break;
        }
        for (id, path) in items {
            last = id;
            let removed = remove(root, &path).await.is_ok();
            db.write(move |w| {
                if removed {
                    w.execute("DELETE FROM blob_cleanup_outbox WHERE cleanup_id=?", [id])?;
                } else {
                    w.execute("UPDATE blob_cleanup_outbox SET attempts=attempts+1,last_error='attachment cleanup failed'
                        WHERE cleanup_id=?", [id])?;
                }
                Ok(())
            })
            .await?;
            count += usize::from(removed);
        }
    }
    Ok(count)
}

pub async fn unbound(db: &Db, root: &Path, created: Vec<String>) -> Result<()> {
    if created.is_empty() {
        return Ok(());
    }
    // Run after the publishing attempt has returned, including ambiguous commits.
    db.reserve_finish()
        .execute(move |w| {
            for path in &created {
                let exists = w.query_row(
                    "SELECT EXISTS(SELECT 1 FROM chat_attachment
                    WHERE blob_locator=?)",
                    [path],
                    |r| r.get::<_, bool>(0),
                )?;
                if !exists {
                    enqueue(w, path, "message_send_unbound")?;
                }
            }
            Ok(())
        })
        .await?;
    reconcile(db, root).await?;
    Ok(())
}

pub async fn content(root: &Path, attachment: &Attachment, mode: &str, mut out: Value) -> Result<Value> {
    if mode == "metadata_only" {
        return Ok(out);
    }
    let path = location(root, &attachment.locator)?;
    let unavailable = || Failure::new(Code::AttachmentUnavailable, "Attachment blob missing.");
    ensure_parent(root, &path).await.map_err(|_| unavailable())?;
    let meta = fs::symlink_metadata(&path).await.map_err(|_| unavailable())?;
    if !meta.file_type().is_file()
        || meta.len() != attachment.byte_size as u64
        || meta.len() > 10 * 1024 * 1024
    {
        return Err(Failure::store("Attachment length mismatch."));
    }
    let bytes = fs::read(path).await.map_err(|_| unavailable())?;
    if sha(&bytes) != attachment.hash {
        return Err(Failure::store("Attachment blob integrity mismatch."));
    }
    if mode == "audit_text" {
        out["content_text"] = String::from_utf8_lossy(&bytes).into_owned().into();
        return Ok(out);
    }
    if mode != "base64" {
        if let Ok(text) = std::str::from_utf8(&bytes) {
            out["content_text"] = text.into();
            out["encoding"] = "utf-8".into();
            return Ok(out);
        }
        if mode == "text" {
            return Err(Failure::invalid(
                "Attachment contains binary data and cannot be decoded as UTF-8 text; use mode='base64'.",
            ));
        }
    }
    out["content_base64"] = STANDARD.encode(&bytes).into();
    out["encoding"] = "base64".into();
    Ok(out)
}
pub fn attachment(db: &rusqlite::Connection, chat: i64, msg: i64, id: i64) -> Result<Attachment> {
    db.query_row(
        "SELECT * FROM chat_attachment WHERE attachment_id=?
        AND message_id=? AND chat_id=? AND status='published'",
        params![id, msg, chat],
        Attachment::row,
    )
    .optional()?
    .ok_or_else(|| Failure::missing("Attachment not found or not accessible."))
}
pub async fn get(app: &App, actor: &Actor, v: Value) -> Result<Value> {
    let msg = Kind::Message.parse(text(&v, "message_id")?)?;
    let id = Kind::Attachment.parse(text(&v, "attachment_id")?)?;
    let action = v["mode"].as_str().unwrap_or("auto").to_owned();
    if !matches!(action.as_str(), "auto" | "base64" | "text" | "metadata_only") {
        return Err(Failure::invalid("Invalid attachment mode."));
    }
    let caller = actor.clone();
    let (row, view) = app
        .db
        .read(move |db| {
            caller.recheck(db, now())?;
            let (chat, _, _) = super::locate(db, &caller, msg, v.get("chat"))?;
            let file = attachment(db, chat.chat_id, msg, id)?;
            let mut view = file.summary();
            view["chat"] = chat.reference(db)?;
            view["message_id"] = json!(Kind::Message.id(msg));
            Ok((file, view))
        })
        .await?;
    content(&app.settings.blobs, &row, &action, view).await
}
