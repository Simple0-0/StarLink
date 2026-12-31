use crate::{
    Fault, Result,
    wire::{name, sha},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use regex::Regex;
use serde_json::{Value, json};
use std::{collections::HashMap, sync::LazyLock};
static MEDIA: LazyLock<HashMap<String, String>> = LazyLock::new(|| {
    #[cfg(windows)]
    let map = include_str!("../protocol/mime.windows.json");
    #[cfg(unix)]
    let map = include_str!("../protocol/mime.unix.json");
    serde_json::from_str(map).expect("MIME table")
});
static VALID: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}(?:\s*;\s*[A-Za-z0-9-]+=[A-Za-z0-9._-]+)*$").unwrap()
});

pub struct Upload {
    pub name: String,
    pub media: String,
    pub bytes: Vec<u8>,
    pub hash: String,
}
impl Upload {
    pub fn manifest(&self) -> Value {
        json!({
            "filename": self.name,
            "mime_type": self.media,
            "content_sha256": self.hash,
            "byte_size": self.bytes.len()
        })
    }
    pub fn decode(files: &Value) -> Result<Vec<Self>> {
        let Some(items) = files.as_array() else {
            if files.is_null() {
                return Ok(Vec::new());
            }
            return Err(Fault::invalid("Expected attachment array."));
        };
        if items.len() > 10 {
            return Err(Fault::invalid("At most 10 attachments may be sent per message."));
        }
        let mut total = 0;
        let mut uploads = Vec::new();
        for item in items {
            let filename = name(
                item["filename"].as_str().unwrap_or_default(),
                "attachments.filename",
                255,
            )?;
            if filename.contains(['/', '\\']) || filename.contains("..") {
                return Err(Fault::invalid(
                    "Attachment filename must be a basename without path separators.",
                ));
            }
            let (data, default) = match (item["content_text"].as_str(), item["content_base64"].as_str()) {
                (Some(text), None) => (text.as_bytes().to_vec(), "text/plain"),
                (None, Some(base64)) => (
                    STANDARD
                        .decode(base64)
                        .map_err(|_| Fault::invalid("Attachment content_base64 is not valid base64."))?,
                    "application/octet-stream",
                ),
                _ => {
                    return Err(Fault::invalid(
                        "Each attachment must specify exactly one of content_text or content_base64.",
                    ));
                }
            };
            let suffix = std::path::Path::new(filename)
                .extension()
                .and_then(|s| s.to_str())
                .map(|s| format!(".{}", s.to_ascii_lowercase()));
            let media = item["mime_type"]
                .as_str()
                .or_else(|| suffix.and_then(|key| MEDIA.get(&key).map(String::as_str)))
                .unwrap_or(default);
            let media = name(media, "attachments.mime_type", 128)?;
            if !VALID.is_match(media) {
                return Err(Fault::invalid("Invalid attachment MIME type."));
            }
            if data.len() > 10 * 1024 * 1024 {
                return Err(Fault::invalid("Attachment exceeds 10485760 bytes."));
            }
            total += data.len();
            if total > 20 * 1024 * 1024 {
                return Err(Fault::invalid(
                    "Total attachment size exceeds limit (20971520 bytes).",
                ));
            }
            uploads.push(Self {
                name: filename.into(),
                media: media.into(),
                hash: sha(&data),
                bytes: data,
            });
        }
        Ok(uploads)
    }
}
