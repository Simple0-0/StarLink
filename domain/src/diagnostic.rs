use regex::Regex;
use std::{collections::HashMap, sync::LazyLock};

static PATTERNS: LazyLock<Vec<(Regex, &str)>> = LazyLock::new(|| {
    [
        (
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            "[REDACTED_PRIVATE_KEY]",
        ),
        (
            r"\b(?:ma[meo]1\.[A-Za-z0-9_-]+\.|ma[rc]1\.|macl1\.)[A-Za-z0-9_-]+",
            "[REDACTED_BEARER_TOKEN]",
        ),
        (r"(?i)\b(authorization\s*[:=]\s*bearer\s+)\S+", "1[REDACTED]"),
        (r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{12,}", "1[REDACTED]"),
        (r"\b(MAM_SECRET_[A-Za-z0-9_]+\s*=\s*)\S+", "1[REDACTED]"),
        (
            r#"(?i)\b((?:api_?key|secret|password|token|private_?key)['"]?\s*[:=]\s*['"]?)([^\s'",;}{]{6,})"#,
            "1[REDACTED]",
        ),
    ]
    .into_iter()
    .map(|(pattern, replacement)| (Regex::new(pattern).unwrap(), replacement))
    .collect()
});

pub fn redact(raw: &str, values: &HashMap<String, String>) -> String {
    let mut safe = raw.replace('\0', "");
    for (regex, replacement) in PATTERNS.iter() {
        if regex.is_match(&safe) {
            safe = regex.replace_all(&safe, *replacement).into_owned();
        }
    }
    let mut secrets = values.values().filter(|s| !s.is_empty()).collect::<Vec<_>>();
    secrets.sort_by_key(|v| std::cmp::Reverse(v.len()));
    for value in secrets {
        safe = safe.replace(value, "[REDACTED]");
    }
    safe
}
pub fn sanitize(raw: &str, values: &HashMap<String, String>) -> String {
    let safe = redact(raw, values);
    let safe = safe.split_whitespace().collect::<Vec<_>>().join(" ");
    if safe.chars().count() > 512 {
        return safe.chars().take(509).chain("...".chars()).collect();
    }
    if safe.is_empty() {
        return "Execution error.".into();
    }
    safe
}
