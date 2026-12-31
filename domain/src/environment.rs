//! Published environment definitions. A successful validation authorizes no
//! execution: each instance must still resolve its own host and workspace.
use crate::{
    Fault, Result,
    wire::{bounded, description, fold, name, token, workspace},
};
use serde_json::{Value, json};
use std::{collections::HashSet, sync::LazyLock};
use url::Url;

pub static DRIVERS: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../protocol/drivers.json")).expect("driver artifact")
});
static RULES: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../protocol/environment.json")).expect("environment artifact")
});

fn str_at<'a>(v: &'a Value, k: &str) -> Result<&'a str> {
    v[k].as_str()
        .ok_or_else(|| Fault::invalid(format!("Expected string {k}.")))
}
fn strings(v: &Value) -> Result<impl Iterator<Item = Result<&str>>> {
    Ok(v.as_array()
        .ok_or_else(|| Fault::invalid("Expected a list."))?
        .iter()
        .map(|s| s.as_str().ok_or_else(|| Fault::invalid("Expected string."))))
}
fn http(s: &str) -> Result<Url> {
    let s = token(s, "url", 512)?;
    let u = Url::parse(s).map_err(|_| Fault::invalid("Invalid HTTP URL."))?;
    if !matches!(u.scheme(), "http" | "https") || u.host().is_none() {
        return Err(Fault::invalid("Expected HTTP or HTTPS URL."));
    }
    Ok(u)
}
pub fn loopback(url: &Url) -> bool {
    match url.host() {
        Some(url::Host::Domain(host)) => host == "localhost" || host.ends_with(".localhost"),
        Some(url::Host::Ipv4(ip)) => ip.is_loopback(),
        Some(url::Host::Ipv6(ip)) => ip.is_loopback(),
        None => false,
    }
}
fn number(o: &Value, key: &str, default: i64, min: i64, max: i64) -> Result<i64> {
    match o.get(key) {
        None => Ok(default),
        Some(v) => v
            .as_i64()
            .filter(|x| (min..=max).contains(x))
            .ok_or_else(|| Fault::invalid(format!("{key} must be between {min} and {max}."))),
    }
}
fn transport(v: &Value, mode: &str) -> Result<Value> {
    match mode {
        "pull_only" if v.is_null() || v["kind"] == "none" => Ok(json!({ "kind": "none" })),
        "http_push" if v["kind"] == "http" => {
            let callback = str_at(v, "callback_url")?;
            http(callback)?;
            let headers = v
                .get("extra_headers")
                .filter(|v| !v.is_null())
                .cloned()
                .unwrap_or(json!({}));
            if !headers
                .as_object()
                .is_some_and(|h| h.values().all(Value::is_string))
            {
                return Err(Fault::invalid("Expected a string-valued extra_headers object."));
            }
            if !v["signing_secret_ref"].is_null() {
                token(str_at(v, "signing_secret_ref")?, "signing_secret_ref", 255)?;
            }
            Ok(json!({
                "kind": "http",
                "callback_url": callback,
                "extra_headers": headers,
                "signing_secret_ref": v["signing_secret_ref"],
                "timeout_seconds": number(v,"timeout_seconds",15,1,300)?
            }))
        }
        "sdk_driver" if v["kind"] == "local_process" => Ok(json!({ "kind": "local_process" })),
        "sdk_driver" if v["kind"] == "ssh_process" => {
            let host = token(str_at(v, "host")?, "ssh.host", 255)?;
            let username = token(str_at(v, "username")?, "ssh.username", 255)?;
            if !v["credential_ref"].is_null() {
                token(str_at(v, "credential_ref")?, "credential_ref", 255)?;
            }
            let policy = v["host_key_policy"].as_str().unwrap_or("strict");
            if !matches!(policy, "strict" | "accept_new")
                || v.get("remote_os").is_some_and(|os| os != "posix")
            {
                return Err(Fault::invalid("Invalid SSH host key policy or remote_os."));
            }
            if !v["known_hosts_path"].is_null() {
                workspace(str_at(v, "known_hosts_path")?, false)?;
            }
            Ok(json!({
                "kind": "ssh_process",
                "host": host,
                "username": username,
                "credential_ref": v["credential_ref"],
                "port": number(v,"port",22,1,65535)?,
                "host_key_policy": policy,
                "known_hosts_path": v["known_hosts_path"],
                "remote_os": "posix",
                "connect_timeout_seconds": number(v,"connect_timeout_seconds",15,1,120)?,
                "server_alive_interval_seconds": number(v,"server_alive_interval_seconds",15,5,120)?
            }))
        }
        _ => Err(Fault::invalid("Transport does not match wakeup_mode.")),
    }
}
fn callback(v: &Value, ssh: bool) -> Result<Value> {
    let mode = if v.is_null() {
        if ssh {
            "ssh_reverse_tunnel"
        } else {
            "service_default"
        }
    } else {
        str_at(v, "mode")?
    };
    let port = number(v, "tunnel_remote_port", 0, 0, 65535)?;
    let host = v["tunnel_remote_bind_host"].as_str().unwrap_or("127.0.0.1");
    if mode != "ssh_reverse_tunnel" && (port != 0 || host != "127.0.0.1") {
        return Err(Fault::invalid("Tunnel settings require ssh_reverse_tunnel."));
    }
    if mode != "direct_url" && !v["direct_url"].is_null() {
        return Err(Fault::invalid("direct_url requires direct_url mode."));
    }
    match mode {
        "ssh_reverse_tunnel" if ssh && matches!(host, "127.0.0.1" | "::1") => {
            Ok(json!({ "mode": mode, "tunnel_remote_bind_host": host, "tunnel_remote_port": port }))
        }
        "service_default" if !ssh => Ok(json!({ "mode": mode })),
        "direct_url" => {
            let url = str_at(v, "direct_url")?.trim();
            let target = http(url)?;
            if ssh && loopback(&target) {
                return Err(Fault::invalid("SSH callback cannot point to loopback."));
            }
            Ok(json!({ "mode": mode, "direct_url": url }))
        }
        _ => Err(Fault::invalid("Callback mode does not match transport.")),
    }
}

pub fn env_key(key: &str) -> Result<&str> {
    let key = token(key, "env", 128)?;
    let upper = key.to_ascii_uppercase();
    if !key.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
        || key.as_bytes()[0].is_ascii_digit()
        || upper.starts_with("MAM_")
        || RULES["forbidden"].as_array().unwrap().iter().any(|v| v == &upper)
    {
        return Err(Fault::invalid(format!(
            "Environment key '{key}' is not permitted."
        )));
    }
    Ok(key)
}
fn launch(spec: &Value, driver: &str) -> Result<Value> {
    let mut result = json!({ "env": {}, "env_secret_refs": {}, "command": [], "extra_args": [] });
    for field in ["command", "extra_args"] {
        if spec[field].is_null() && field == "extra_args" {
            continue;
        }
        let mut items = vec![];
        for part in strings(&spec[field])? {
            let part = part?;
            let executable = items.is_empty() && field == "command";
            let cleaned = if executable {
                name(part, "command[0]", 1024)?
            } else {
                bounded(part, field, 1024)?
            };
            if !executable && cleaned.starts_with('-') {
                let key = cleaned.split('=').next().unwrap_or_default();
                if DRIVERS[driver]["reserved"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|v| v.as_str().is_some_and(|s| s.eq_ignore_ascii_case(key)))
                {
                    return Err(Fault::invalid(format!(
                        "{field} conflicts with driver-managed flag '{key}'."
                    )));
                }
            }
            items.push(cleaned);
        }
        if (field == "command" && !(1..=16).contains(&items.len()))
            || (field == "extra_args"
                && (items.len() > 64 || driver == "deepseek_harness" && !items.is_empty()))
        {
            return Err(Fault::invalid(format!("Invalid {field} length.")));
        }
        result[field] = json!(items);
    }
    let mut public = HashSet::new();
    for field in ["env", "env_secret_refs"] {
        if spec[field].is_null() {
            continue;
        }
        for (k, val) in spec[field]
            .as_object()
            .ok_or_else(|| Fault::invalid("Environment must be an object."))?
        {
            let k = env_key(k)?;
            let upper = k.to_ascii_uppercase();
            let value = val
                .as_str()
                .ok_or_else(|| Fault::invalid("Environment values must be strings."))?;
            if field == "env" {
                if value.contains('\0') || value.chars().count() > 4096 {
                    return Err(Fault::invalid("Invalid environment variable value."));
                }
                if k == "DSH_HOME" && driver == "deepseek_harness" {
                    workspace(value, false)?;
                }
                public.insert(upper);
            } else {
                if public.contains(&upper) || k == "DSH_HOME" && driver == "deepseek_harness" {
                    return Err(Fault::invalid("Ambiguous or private environment reference."));
                }
                token(value, "env_secret_refs", 255)?;
            }
            if result[field][k].is_string() {
                return Err(Fault::invalid("Duplicate environment key."));
            }
            result[field][k] = val.clone();
        }
    }
    Ok(result)
}
pub fn workspaces(items: &Value, posix: bool) -> Result<Value> {
    if items.is_null() {
        return Ok(json!([]));
    }
    let entries = items
        .as_array()
        .filter(|list| list.len() <= 64)
        .ok_or_else(|| Fault::invalid("Expected at most 64 workspaces."))?;
    let mut seen = HashSet::new();
    let mut primary = false;
    let mut output = vec![];
    for ws in entries {
        if !ws.as_object().is_some_and(|o| {
            o.keys()
                .all(|k| matches!(k.as_str(), "name" | "path" | "description" | "is_default"))
        }) {
            return Err(Fault::invalid("Unknown workspace fields."));
        }
        let label = name(str_at(ws, "name")?, "workspace.name", 64)?;
        if !seen.insert(fold(label)) {
            return Err(Fault::invalid("Duplicate workspace name."));
        }
        let path = workspace(str_at(ws, "path")?, posix)?;
        let desc = description(ws["description"].as_str().unwrap_or_default())?;
        if desc.chars().count() > 500 {
            return Err(Fault::invalid("Workspace description exceeds 500 characters."));
        }
        let mut entry = json!({ "name": label, "description": desc, "path": path });
        if let Some(default) = ws.get("is_default") {
            if !default.is_boolean() {
                return Err(Fault::invalid("Expected boolean is_default."));
            }
            if default == true {
                if primary {
                    return Err(Fault::invalid("Only one workspace can be the default."));
                }
                primary = true;
                entry["is_default"] = true.into();
            }
        }
        output.push(entry);
    }
    Ok(output.into())
}

pub struct Definition {
    pub name: String,
    pub description: String,
    pub mode: String,
    pub driver: String,
    pub transport: Value,
    pub config: Value,
    pub launch: Option<Value>,
    pub callback: Option<Value>,
    pub workspaces: Value,
    pub modes: Value,
    pub model: Option<String>,
    pub max_live: Option<i64>,
}
impl Definition {
    pub fn parse(v: &Value) -> Result<Self> {
        let label = name(str_at(v, "name")?, "agent.name", 128)?;
        let desc = v["description"].as_str().unwrap_or("");
        if desc.contains('\0') {
            return Err(Fault::invalid("Invalid agent.description."));
        }
        let mode = v["wakeup_mode"].as_str().unwrap_or("pull_only");
        let driver = if !v["driver_config"].is_null() {
            str_at(&v["driver_config"], "driver_kind")?
        } else {
            v["driver_kind"]
                .as_str()
                .unwrap_or(if mode == "http_push" { "http_push" } else { "none" })
        };
        let def = DRIVERS
            .get(driver)
            .ok_or_else(|| Fault::invalid("Unknown driver."))?;
        let config = def["config"].clone();
        if let Some(cfg) = v["driver_config"].as_object()
            && cfg.iter().any(|(key, value)| config.get(key) != Some(value))
        {
            return Err(Fault::invalid("Unknown driver_config field or value."));
        }
        let transport = transport(&v["transport"], mode)?;
        let ssh = transport["kind"] == "ssh_process";
        let model = v["default_model"]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .map(|s| token(s, "default_model", 128).map(str::to_string))
            .transpose()?;
        let workspaces = workspaces(&v["workspaces"], ssh)?;
        let max_live = if mode == "http_push" {
            if !v["max_live_sessions"].is_null() {
                return Err(Fault::invalid("HTTP transport has no max_live_sessions."));
            }
            None
        } else {
            Some(
                v["max_live_sessions"]
                    .as_i64()
                    .unwrap_or_else(|| RULES["default_live_sessions"].as_i64().expect("live default")),
            )
        };
        let maximum = RULES["maximum_live_sessions"].as_i64().expect("live limit");
        if max_live.is_some_and(|n| !(1..=maximum).contains(&n)) {
            return Err(Fault::invalid(format!(
                "max_live_sessions must be between 1 and {maximum}."
            )));
        }
        let allowed = &v["allowed_permission_modes"];
        let (launch, callback, modes) = if mode == "sdk_driver" {
            if matches!(driver, "none" | "http_push") {
                return Err(Fault::invalid("sdk_driver requires a managed driver."));
            }
            let modes = if allowed.is_null() {
                def["safe"].clone()
            } else {
                let mut names = strings(allowed)?.collect::<Result<Vec<_>>>()?;
                if names
                    .iter()
                    .any(|mode| !def["modes"].as_array().unwrap().iter().any(|v| v == *mode))
                {
                    return Err(Fault::invalid("Invalid permission mode for driver."));
                }
                names.sort_unstable();
                names.dedup();
                json!(names)
            };
            (
                Some(launch(&v["launch_spec"], driver)?),
                Some(callback(&v["mcp_callback"], ssh)?),
                modes,
            )
        } else {
            if driver != if mode == "http_push" { "http_push" } else { "none" }
                || !v["launch_spec"].is_null()
                || !v["mcp_callback"].is_null()
                || model.is_some()
                || workspaces != json!([])
                || (!allowed.is_null() && allowed != &json!([]))
            {
                return Err(Fault::invalid(
                    "Invalid managed settings for a non-managed environment.",
                ));
            }
            (None, None, json!([]))
        };
        Ok(Self {
            name: label.into(),
            description: desc.into(),
            mode: mode.into(),
            driver: driver.into(),
            transport,
            config,
            launch,
            callback,
            workspaces,
            modes,
            model,
            max_live,
        })
    }
}
pub fn empty_catalog() -> Value {
    json!({
        "completeness": "unknown",
        "error": null,
        "fetched_at_ms": null,
        "models": [],
        "probe_protocol_version": null,
        "refresh_id": null,
        "source_agent_version": null,
        "source_env_fingerprint": null,
        "status": "unknown"
    })
}
