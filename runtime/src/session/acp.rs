//! Shared ACP framing with host-specific identity, restore and option rules.
use super::{Config, codex, rpc::Rpc};
use crate::{
    DriverKind as Kind,
    host::{Host, PrivateDirectory, Secrets},
    process::driver,
};
use serde_json::{Value, json};
use starlink_domain::{Result, wire::workspace_key};

fn require_harness_profile(raw: &[u8], store: Option<&str>) -> Result<()> {
    let bad = || driver("DeepSeek Harness did not confirm an isolated, exclusive JSONL session store.");
    let rows: Vec<Value> = serde_yaml_ng::from_slice(raw).map_err(|_| bad())?;
    let mut found = false;
    for row in rows {
        if row["disabled"] == true || row["disabled"] == "true" {
            continue;
        }
        let name = row["name"].as_str().ok_or_else(bad)?;
        let cfg = &row["config"];
        if !cfg.is_null() && !cfg.is_object() {
            return Err(bad());
        }
        if name.starts_with("@deepseek-ai/dsh-session-persistence-") {
            if found
                || name != "@deepseek-ai/dsh-session-persistence-jsonl"
                || store.is_some_and(|s| cfg["root"] != s)
            {
                return Err(bad());
            }
            found = true
        }
        if store.is_some() && name == "@deepseek-ai/dsh-session-projection-cache" {
            return Err(bad());
        }
        if matches!(
            name,
            "@deepseek-ai/dsh-mcp-client" | "@deepseek-ai/dsh-mcp-manager/server"
        ) {
            let key = cfg["serverName"]
                .as_str()
                .unwrap_or_default()
                .to_lowercase()
                .replace('-', "_");
            if matches!(key.as_str(), "multi_agent_mcp" | "starlink")
                || codex::bridge(
                    cfg["command"].as_str(),
                    cfg["args"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(|s| s.as_str().map(str::to_owned)),
                )
            {
                return Err(driver(
                    "Shared collaboration client in DeepSeek Harness ACP profile.",
                ));
            }
        }
    }
    if !found {
        return Err(bad());
    }
    Ok(())
}
pub async fn harness(
    host: &Host,
    cwd: &str,
    work: &PrivateDirectory,
    discovery: bool,
) -> Result<Vec<String>> {
    let mut args = vec!["--profile".into(), "acp".into()];
    let store = discovery.then(|| work.file("sessions"));
    if let Some(path) = &store {
        let patch = json!([{"id":"session-persistence-jsonl","config":{"root":path}},{"id":"session-projection-cache","disabled":true}]);
        let file = work.put("catalog.yml", patch.to_string().as_bytes()).await?;
        args.extend(["--patch".into(), file]);
    }
    let mut check = args.clone();
    check.push("--dump-config".into());
    let bytes = host.output(cwd, &check, &Secrets::new(), 8 * 1024 * 1024).await?;
    require_harness_profile(&bytes, store.as_deref())?;
    Ok(args)
}
async fn command(kind: Kind, host: &Host, cfg: &Config, work: &PrivateDirectory) -> Result<Vec<String>> {
    let mut argv = vec![];
    match kind {
        Kind::GrokBuild => {
            argv.extend(["agent".into(), "--no-leader".into()]);
            argv.extend(host.extra.clone());
            argv.push("stdio".into());
            return Ok(argv);
        }
        Kind::AntigravityCli => {
            if !host.ends_in("acp") {
                argv.push("acp".into())
            }
            argv.push("--stdio".into());
            for dir in &cfg.extra_dirs {
                argv.extend(["--add-dir".into(), dir.clone()])
            }
            if cfg.options["mode"] == "bypass-permissions" {
                argv.push("--dangerously-skip-permissions".into())
            }
            if cfg.options["sandbox"] == true {
                argv.push("--sandbox".into())
            }
            if let Some(name) = cfg.options["agent_name"].as_str() {
                argv.extend(["--agent".into(), name.into()])
            }
        }
        Kind::Opencode => {
            if !host.ends_in("acp") {
                argv.push("acp".into())
            }
            argv.extend(["--cwd".into(), cfg.cwd.clone()])
        }
        Kind::DeepseekHarness => return harness(host, &cfg.cwd, work, false).await,
        _ => return Err(driver("Host is not an ACP service.")),
    }
    argv.extend(host.extra.clone());
    Ok(argv)
}
pub fn choices(option: &Value) -> Vec<(&str, &str)> {
    let mut out = vec![];
    for v in option["options"].as_array().into_iter().flatten() {
        for item in v["options"]
            .as_array()
            .map(Vec::as_slice)
            .unwrap_or_else(|| std::slice::from_ref(v))
        {
            if let Some(key) = item["value"].as_str() {
                out.push((key, item["name"].as_str().unwrap_or(key)))
            }
        }
    }
    out
}
fn aliases(mode: &str) -> &'static [&'static str] {
    match mode {
        "default" => &["ask"],
        "accept-edits" => &["accept_edits", "auto_edit", "auto-edit", "code"],
        "auto" => &["always_proceed", "always-proceed", "yolo"],
        "plan" => &["architect", "read_only", "read-only"],
        _ => &[],
    }
}
fn resolve<'a>(target: &str, choices: &[(&'a str, &str)], aliases: &[&str]) -> Option<&'a str> {
    let candidates = || std::iter::once(target).chain(aliases.iter().copied());
    for c in candidates() {
        if let Some((v, _)) = choices.iter().find(|x| x.0 == c) {
            return Some(*v);
        }
    }
    for c in candidates() {
        if let Some((v, _)) = choices
            .iter()
            .find(|x| x.0.eq_ignore_ascii_case(c) || x.1.eq_ignore_ascii_case(c))
        {
            return Some(*v);
        }
    }
    None
}
pub fn option<'a>(response: &'a Value, key: &str) -> Option<&'a Value> {
    response["configOptions"]
        .as_array()?
        .iter()
        .find(|v| v["id"] == key)
}
pub async fn select(
    rpc: &mut Rpc,
    sid: &str,
    response: &mut Value,
    key: &str,
    value: &str,
    force: bool,
) -> Result<()> {
    let strict = matches!(rpc.kind, Kind::DeepseekHarness | Kind::GrokBuild);
    let agy = rpc.kind == Kind::AntigravityCli;
    let aliases = if agy && key == "mode" { aliases(value) } else { &[] };
    let is_mode = key == "mode";
    let selected = if strict {
        option(response, key)
    } else {
        response["configOptions"]
            .as_array()
            .into_iter()
            .flatten()
            .find(|cfg| {
                ["id", "category"].iter().any(|field| {
                    cfg[*field].as_str().is_some_and(|name| {
                        name.eq_ignore_ascii_case(key)
                            || key == "effort" && matches!(name, "thought_level" | "reasoning_effort")
                    })
                })
            })
    };
    let result = if let Some(opts) = selected.filter(|_| !(is_mode && rpc.kind == Kind::GrokBuild)) {
        let options = choices(opts);
        let id = opts["id"].as_str().unwrap_or(key);
        let v = if strict {
            if options.iter().filter(|(v, _)| *v == value).count() != 1 {
                return Err(driver(format!("Missing or ambiguous {key}.")));
            }
            value
        } else {
            let v = resolve(value, &options, aliases);
            if key == "effort" && !options.is_empty() && v.is_none() {
                return Err(driver("Unsupported native effort."));
            }
            v.unwrap_or(value)
        };
        if !force && opts["currentValue"] == v {
            return Ok(());
        }
        let result = rpc
            .call(
                "session/set_config_option",
                json!({"sessionId":sid,"configId":id,"value":v}),
            )
            .await?;
        if strict && !option(&result, key).is_some_and(|item| item["currentValue"] == v) {
            return Err(driver(format!("Unconfirmed {key} selection.")));
        }
        result
    } else {
        if !matches!(key, "mode" | "model") || strict && !is_mode {
            return Err(driver(format!("Host does not expose {key}.")));
        }
        let (state, values, id, current, method, field) = if is_mode {
            (
                "modes",
                "availableModes",
                "id",
                "currentModeId",
                "session/set_mode",
                "modeId",
            )
        } else {
            (
                "models",
                "availableModels",
                "modelId",
                "currentModelId",
                "session/set_model",
                "modelId",
            )
        };
        let list = response[state][values]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|v| {
                let k = v[id].as_str().or_else(|| v["id"].as_str())?;
                Some((k, v["name"].as_str().unwrap_or(k)))
            })
            .collect::<Vec<_>>();
        let target = resolve(value, &list, aliases).unwrap_or(value);
        if strict && !list.iter().any(|v| v.0 == value) {
            return Err(driver("Grok Build mode unavailable."));
        }
        if !force && response[state][current] == target {
            return Ok(());
        }
        if agy && !is_mode && response[state].is_null() {
            match rpc
                .call(
                    "session/set_config_option",
                    json!({"configId":"model","value":target,"sessionId":sid}),
                )
                .await
            {
                Err(err) if err.details.as_ref().is_some_and(|v| v["native_status"] == -32601) => {
                    rpc.call(method, json!({(field):target,"sessionId":sid})).await?
                }
                value => value?,
            }
        } else {
            rpc.call(method, json!({(field):target,"sessionId":sid})).await?
        }
    };
    for k in ["configOptions", "models", "modes"] {
        if !result[k].is_null() {
            response[k] = result[k].clone()
        }
    }
    Ok(())
}
pub fn identity(kind: Kind, response: &Value, bound: Option<&str>, cwd: &str) -> Result<String> {
    let bad = || driver("ACP did not confirm the required conversation and workspace.");
    let id = match response.get("sessionId") {
        Some(v) => v.as_str().filter(|s| !s.trim().is_empty()).ok_or_else(bad)?,
        None => bound.ok_or_else(bad)?,
    };
    if bound.is_some_and(|s| s != id) {
        return Err(bad());
    }
    if kind == Kind::GrokBuild {
        let detail = &response["_meta"]["x.ai/sessionDetail"];
        if uuid::Uuid::parse_str(id).is_err()
            || detail["sessionId"] != id
            || !detail["cwd"].as_str().is_some_and(|s| {
                workspace_key(s, cwd.starts_with('/')) == workspace_key(cwd, cwd.starts_with('/'))
            })
        {
            return Err(bad());
        }
    }
    if kind == Kind::DeepseekHarness && !response["configOptions"].is_array() {
        return Err(bad());
    }
    Ok(id.into())
}
pub(super) async fn open(
    kind: Kind,
    host: &Host,
    cfg: &Config,
    url: &str,
    ticket: &str,
) -> Result<(Rpc, String)> {
    let work = host.private_dir().await?;
    let argv = command(kind, host, cfg, &work).await?;
    let mut rpc = Rpc::start(kind, host, &cfg.cwd, &argv, &Secrets::new(), work).await?;
    let init = rpc.initialize().await?;
    let mut params = json!({"cwd":cfg.cwd,"mcpServers":[{"name":"multi_agent_mcp","type":"http","url":url,"headers":[{"name":"Authorization","value":format!("Bearer {ticket}")}]}]});
    if kind == Kind::GrokBuild {
        params["_meta"] = json!({"yoloMode":false,"autoMode":false})
    }
    let method = if let Some(id) = &cfg.bound {
        params["sessionId"] = json!(id);
        if kind == Kind::DeepseekHarness {
            "session/resume"
        } else if init["agentCapabilities"]["loadSession"] == true {
            "session/load"
        } else {
            return Err(driver("The native service does not advertise restoration."));
        }
    } else {
        "session/new"
    };
    let mut response = rpc.call(method, params).await?;
    let sid = identity(kind, &response, cfg.bound.as_deref(), &cfg.cwd)?;
    let force = cfg.bound.is_some() && matches!(kind, Kind::GrokBuild | Kind::Opencode);
    if let Some(mode) = cfg.options["mode"]
        .as_str()
        .filter(|m| kind != Kind::AntigravityCli || *m != "bypass-permissions")
    {
        select(&mut rpc, &sid, &mut response, "mode", mode, force).await?;
    }
    if let Some(model) = cfg.model.as_deref() {
        select(&mut rpc, &sid, &mut response, "model", model, force).await?
    }
    if let Some(value) = cfg.options["effort"].as_str() {
        let key = if matches!(kind, Kind::DeepseekHarness | Kind::GrokBuild) {
            "reasoning_effort"
        } else {
            "effort"
        };
        select(&mut rpc, &sid, &mut response, key, value, force).await?;
        if kind == Kind::DeepseekHarness
            && cfg
                .model
                .as_ref()
                .is_some_and(|m| !option(&response, "model").is_some_and(|o| o["currentValue"] == *m))
        {
            return Err(driver("DeepSeek Harness changed the selected model."));
        }
    }
    Ok((rpc, sid))
}
