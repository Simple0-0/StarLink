use crate::{Code, Fault, Result};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use chrono::{DateTime, SecondsFormat};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::time::{SystemTime, UNIX_EPOCH};
use unicode_casefold::UnicodeCaseFold;
use unicode_general_category::{GeneralCategory as Category, get_general_category};
use unicode_normalization::UnicodeNormalization;

pub fn now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as i64
}

pub fn iso(ms: i64) -> String {
    DateTime::from_timestamp_millis(ms)
        .map(|t| t.to_rfc3339_opts(SecondsFormat::Secs, true))
        .unwrap_or_default()
}

pub fn sha(bytes: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(bytes.as_ref()))
}

pub fn nonce(bytes: usize) -> Result<String> {
    let mut buf = vec![0; bytes];
    getrandom::fill(&mut buf)
        .map_err(|_| Fault::new(Code::PersistenceError, "OS random source unavailable."))?;
    Ok(URL_SAFE_NO_PAD.encode(buf))
}

pub fn random_id(prefix: &str, bytes: usize) -> Result<String> {
    use std::fmt::Write;
    let mut buf = vec![0; bytes];
    getrandom::fill(&mut buf)
        .map_err(|_| Fault::new(Code::PersistenceError, "OS random source unavailable."))?;
    let mut s = String::from(prefix);
    for x in buf {
        let _ = write!(s, "{x:02x}");
    }
    Ok(s)
}

// Python's JSON encoder prints a signed, zero-padded exponent outside [-4, 15].
fn float_text(n: f64) -> String {
    if n == 0.0 {
        return if n.is_sign_negative() { "-0.0" } else { "0.0" }.into();
    }
    let s = serde_json::Value::from(n).to_string();
    if let Some((m, e)) = s.split_once('e')
        && let Ok(e) = e.parse::<i32>()
    {
        return format!("{m}e{e:+03}");
    }
    if !(0.0001..1e16).contains(&n.abs()) {
        let scientific = format!("{n:e}");
        if let Some((m, e)) = scientific.split_once('e')
            && let Ok(e) = e.parse::<i32>()
        {
            return format!("{m}e{e:+03}");
        }
    }
    s
}

pub fn canonical(value: &Value) -> String {
    fn write(v: &Value, s: &mut String) {
        match v {
            Value::Object(o) => {
                let mut items: Vec<_> = o.iter().collect();
                items.sort_unstable_by_key(|(k, _)| *k);
                s.push('{');
                for (i, (k, val)) in items.into_iter().enumerate() {
                    if i != 0 {
                        s.push(',');
                    }
                    s.push_str(&serde_json::to_string(k).expect("string serializes"));
                    s.push(':');
                    write(val, s);
                }
                s.push('}');
            }
            Value::Array(values) => {
                s.push('[');
                for (i, val) in values.iter().enumerate() {
                    if i != 0 {
                        s.push(',');
                    }
                    write(val, s);
                }
                s.push(']');
            }
            Value::Number(n) if n.is_f64() => s.push_str(&float_text(n.as_f64().expect("finite JSON float"))),
            _ => s.push_str(&v.to_string()),
        }
    }
    let mut out = String::new();
    write(value, &mut out);
    out
}

pub fn fingerprint(value: &Value) -> String {
    sha(canonical(value))
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Kind {
    Agent,
    Environment,
    Attachment,
    Chat,
    Invitation,
    Member,
    Message,
    Session,
    Project,
}

impl Kind {
    pub fn prefix(self) -> &'static str {
        match self {
            Self::Agent => "agt_",
            Self::Environment => "env_",
            Self::Attachment => "att_",
            Self::Chat => "cht_",
            Self::Invitation => "inv_",
            Self::Member => "mbr_",
            Self::Message => "msg_",
            Self::Session => "ses_",
            Self::Project => "prj_",
        }
    }
    pub fn id(self, n: i64) -> String {
        format!("{}{n}", self.prefix())
    }
    pub fn parse(self, s: &str) -> Result<i64> {
        let p = self.prefix();
        let raw = s
            .trim()
            .strip_prefix(p)
            .ok_or_else(|| Fault::invalid(format!("{self:?} id '{s}' must start with prefix '{p}'.")))?;
        if !raw.starts_with('0')
            && raw.bytes().all(|c| c.is_ascii_digit())
            && let Ok(n) = raw.parse::<i64>()
            && n > 0
        {
            return Ok(n);
        }
        Err(Fault::invalid(format!(
            "{self:?} id '{s}' has an invalid numeric suffix after '{p}'."
        )))
    }
    pub fn reference(self, n: i64, name: &str) -> Value {
        json!({ "id": self.id(n), "name": name })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Ord, PartialOrd)]
pub struct SessionId(pub i64);
impl SessionId {
    pub fn principal(self) -> String {
        format!("agent_session:ses_{}", self.0)
    }
    pub fn of_principal(s: &str) -> Result<Self> {
        Kind::Session
            .parse(
                s.strip_prefix("agent_session:")
                    .ok_or_else(|| Fault::invalid("Expected AgentSession principal."))?,
            )
            .map(Self)
    }
    pub fn internal(self) -> String {
        Kind::Session.id(self.0)
    }
    pub fn public(self) -> String {
        Kind::Agent.id(self.0)
    }
}

pub struct MonotonicIds(i64);
impl MonotonicIds {
    pub fn after(highest: i64) -> Self {
        Self(highest)
    }
    pub fn allocate(&mut self, ts: i64) -> Result<i64> {
        let tick = ts.saturating_sub(1_767_225_600_000).max(1);
        let fail = || Fault::new(Code::PersistenceError, "Entity ID range exhausted.");
        self.0 = tick
            .checked_mul(4096)
            .ok_or_else(fail)?
            .max(self.0.checked_add(1).ok_or_else(fail)?);
        Ok(self.0)
    }
}

pub fn fold(s: &str) -> String {
    s.case_fold().collect()
}
pub fn forbidden(c: char) -> bool {
    matches!(
        get_general_category(c),
        Category::Control
            | Category::Format
            | Category::LineSeparator
            | Category::ParagraphSeparator
            | Category::Surrogate
    )
}
pub fn sanitized(s: &str) -> String {
    s.chars()
        .filter(|c| get_general_category(*c) != Category::Format)
        .map(|c| if forbidden(c) { ' ' } else { c })
        .collect::<String>()
        .trim()
        .to_owned()
}
pub fn bounded<'a>(raw: &'a str, field: &str, limit: usize) -> Result<&'a str> {
    let s = raw.trim();
    if s.is_empty() {
        return Err(Fault::invalid(format!("{field} must not be empty.")));
    }
    if s.contains('\0') {
        return Err(Fault::invalid(format!("{field} must not contain NUL bytes.")));
    }
    if s.chars().count() > limit {
        return Err(Fault::invalid(format!("{field} exceeds {limit} characters.")));
    }
    Ok(s)
}
pub fn name<'a>(raw: &'a str, field: &str, limit: usize) -> Result<&'a str> {
    let s = bounded(raw, field, limit)?;
    if s.chars().any(forbidden) {
        return Err(Fault::invalid(format!(
            "{field} must not contain control, format/BiDi or line separator characters."
        )));
    }
    Ok(s)
}
pub fn token<'a>(raw: &'a str, field: &str, limit: usize) -> Result<&'a str> {
    let s = name(raw, field, limit)?;
    if s.chars().any(char::is_whitespace) {
        return Err(Fault::invalid(format!("{field} must not contain whitespace.")));
    }
    Ok(s)
}
pub fn description(raw: &str) -> Result<String> {
    let normalized = raw.replace("\r\n", "\n").replace('\r', "\n");
    let text = normalized.trim();
    if text.chars().count() > 512 || text.chars().any(|c| c != '\n' && c != '\t' && forbidden(c)) {
        return Err(Fault::invalid(
            "description exceeds 512 characters or contains a forbidden character.",
        ));
    }
    Ok(text.to_owned())
}
pub fn prompt(raw: &str) -> Result<&str> {
    if raw.contains('\0') || raw.chars().count() > 16384 {
        return Err(Fault::invalid(
            "Prompt must not contain NUL bytes or exceed 16384 characters.",
        ));
    }
    Ok(raw)
}

pub fn native_id(host: &str, key: &str) -> String {
    if matches!(
        host,
        "codex" | "claude_code" | "antigravity_cli" | "grok_build" | "deepseek_harness"
    ) || host.starts_with("remote_")
    {
        let compact = key
            .trim_start_matches("urn:")
            .trim_start_matches("uuid:")
            .trim_matches(['{', '}'])
            .replace('-', "");
        if compact.len() == 32 && compact.bytes().all(|c| c.is_ascii_hexdigit()) {
            let v = compact.to_ascii_lowercase();
            return format!(
                "{}-{}-{}-{}-{}",
                &v[..8],
                &v[8..12],
                &v[12..16],
                &v[16..20],
                &v[20..]
            );
        }
    }
    key.to_owned()
}
pub fn identity_key(enrollment: &str, mode: &str, namespace: &str, raw: &str) -> Result<(String, String)> {
    let ns = bounded(namespace, "host_namespace", 32)?;
    if ns.starts_with(['_', '-'])
        || !ns
            .bytes()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, b'_' | b'-'))
    {
        return Err(Fault::invalid("Invalid host_namespace."));
    }
    let norm = raw.nfc().collect::<String>();
    let k = name(&norm, "client_identity_key", 512)?;
    let key = if mode == "conversation" {
        native_id(ns, k)
    } else {
        k.to_owned()
    };
    Ok((sha(format!("mam_id_v1\0{enrollment}\0{mode}\0{ns}\0{key}")), key))
}
pub fn workspace(raw: &str, posix: bool) -> Result<String> {
    let s = name(raw, "workspace_root", 1024)?;
    let drive = s.as_bytes().get(1) == Some(&b':') && s.as_bytes()[0].is_ascii_alphabetic();
    let unc = s.starts_with("\\\\") || s.starts_with("//");
    let windows = (drive || unc) && !posix;
    if !(s.starts_with('/') || windows && (!drive || s[2..].starts_with(['\\', '/']))) {
        return Err(Fault::invalid("workspace_root must be an absolute path."));
    }
    let mut out = if windows && drive {
        format!("{}\\", &s[..2])
    } else if windows {
        r"\\".into()
    } else if posix && s.starts_with("//") && !s.starts_with("///") {
        "//".into()
    } else {
        "/".into()
    };
    let sep = if windows { "\\" } else { "/" };
    let raw = if drive { &s[2..] } else { s };
    if raw
        .split(|c| c == '/' || !posix && c == '\\')
        .any(|seg| seg == "..")
    {
        return Err(Fault::invalid(
            "workspace_root must not contain parent directory traversal segments ('..').",
        ));
    }
    let parts = raw
        .split(|c| c == '/' || windows && c == '\\')
        .filter(|x| !x.is_empty() && *x != ".")
        .collect::<Vec<_>>();
    out.push_str(&parts.join(sep));
    Ok(out)
}
pub fn workspace_key(path: &str, posix: bool) -> String {
    if !posix && (path.starts_with(r"\\") || path.as_bytes().get(1) == Some(&b':')) {
        let s = fold(&path.replace('\\', "/"));
        return if s.len() == 3 && s.ends_with(":/") {
            s
        } else {
            s.trim_end_matches('/').into()
        };
    }
    if path.trim_end_matches('/').is_empty() {
        return "/".into();
    }
    path.trim_end_matches('/').to_owned()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn bytes_and_identity() {
        assert_eq!(
            canonical(&json!({"🧑": [0.000001,-0.0,1.0,1e16],"a":true})),
            r#"{"a":true,"🧑":[1e-06,-0.0,1.0,1e+16]}"#
        );
        assert!(Kind::Chat.parse("cht_012").is_err());
        assert_eq!(
            identity_key("e", "conversation", "codex", "CAFEBABE102010201020102010201020")
                .unwrap()
                .1,
            "cafebabe-1020-1020-1020-102010201020"
        );
        assert!(name("A\u{202e}", "name", 100).is_err());
        assert_eq!(fold("Straße"), "strasse");
    }
    #[test]
    fn monotone() {
        let start = 1_767_225_600_100;
        let mut ids = MonotonicIds::after(0);
        let mut last = ids.allocate(start).unwrap();
        for _ in 0..5000 {
            let x = ids.allocate(start - 10).unwrap();
            assert_eq!(last + 1, x);
            last = x;
        }
        assert!(MonotonicIds::after(last).allocate(start).unwrap() > last);
        assert!(MonotonicIds::after(i64::MAX).allocate(start).is_err());
    }
}
