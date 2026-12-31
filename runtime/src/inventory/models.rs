use super::*;
use crate::session::rpc;
use std::time::Duration;

fn choices(rows: impl Iterator<Item = String>, unsupported: bool) -> Efforts {
    let mut efforts = Vec::new();
    for id in rows {
        if !id.is_empty() && !efforts.contains(&id) {
            efforts.push(id)
        }
    }
    if !efforts.is_empty() {
        Efforts::Known(efforts)
    } else if unsupported {
        Efforts::Unsupported
    } else {
        Efforts::Unknown
    }
}
fn basic(id: &str, display: Option<&str>, is_default: bool) -> Model {
    Model {
        id: id.into(),
        name: display.unwrap_or(id).into(),
        is_default,
        resolved_model: None,
        efforts: Efforts::Unknown,
        default_effort: None,
    }
}
fn catalog_row(kind: Kind, v: &Value) -> Option<Model> {
    if kind == Kind::Codex && v["hidden"] == true {
        return None;
    }
    let pick = |keys: &[&str]| keys.iter().find_map(|k| text(&v[*k]));
    let id = if kind == Kind::Codex {
        pick(&["model", "id"])
    } else {
        pick(&["value", "id", "model_id", "model"]).or_else(|| text(v))
    }?;
    let mut m = basic(
        id,
        pick(&["displayName", "name"]),
        v["isDefault"] == true || v["is_default"] == true,
    );
    if kind == Kind::ClaudeCode {
        m.resolved_model = pick(&["resolvedModel", "resolved_model"]).map(str::to_owned);
        m.default_effort = pick(&["defaultEffort", "default_effort"]).map(str::to_owned);
        m.efforts = choices(
            v.get("supportedEffortLevels")
                .unwrap_or(&v["supported_efforts"])
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|s| text(s).map(str::to_owned)),
            v["supportsEffort"] == false,
        );
    }
    if kind == Kind::Codex {
        m.default_effort = pick(&["defaultReasoningEffort"]).map(str::to_owned);
        let list = &v["supportedReasoningEfforts"];
        m.efforts = choices(
            list.as_array().into_iter().flatten().filter_map(|e| {
                text(e)
                    .or_else(|| text(&e["reasoningEffort"]))
                    .or_else(|| text(&e["effort"]))
                    .or_else(|| text(&e["value"]))
                    .map(str::to_owned)
            }),
            !list.is_null(),
        );
    }
    Some(m)
}
fn parse_rows(kind: Kind, v: &Value) -> Vec<Model> {
    let mut ids = BTreeSet::new();
    v.as_array()
        .into_iter()
        .flatten()
        .filter_map(|row| catalog_row(kind, row))
        .filter(|m| ids.insert(m.id.clone()))
        .collect()
}
async fn claude(host: &Host) -> Result<Models> {
    let work = host.private_dir().await?;
    let file = work.put("catalog.json", br#"{"mcpServers":{}}"#).await?;
    let mut args = [
        "-p",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
        "--strict-mcp-config",
        "--mcp-config",
        &file,
    ]
    .into_iter()
    .map(str::to_owned)
    .collect::<Vec<_>>();
    args.extend(host.extra.clone());
    let cwd = work.path.clone();
    let wire = Rpc::start(Kind::ClaudeCode, host, &cwd, &args, &Secrets::new(), work).await?;
    let id = starlink_domain::wire::random_id("init_", 6)?;
    rpc::send(
        &wire.process,
        &json!({"type":"control_request","request_id":id,"request":{"subtype":"initialize"}}),
    )
    .await?;
    let find = async {
        let mut hint = None;
        let version = "claude_stream_json_init_v1".to_owned();
        loop {
            let frame = match rpc::read(&wire.process).await {
                Ok(v) => v,
                Err(err) => return hint.map(|m| Models::Hint(vec![m], version)).ok_or(err),
            };
            let raw = if frame["type"] == "control_response" {
                let r = &frame["response"];
                if r["request_id"].as_str().is_some_and(|other| other != id) {
                    continue;
                }
                if r["subtype"] == "error" {
                    return Err(driver("Claude model probe refused."));
                }
                r["response"].get("models").unwrap_or(&r["models"])
            } else if frame["type"] == "system" && frame["subtype"] == "init" {
                if let Some(m) = text(&frame["model"]) {
                    hint = Some(basic(m, None, true))
                }
                &frame["models"]
            } else {
                continue;
            };
            let items = parse_rows(Kind::ClaudeCode, raw);
            if !items.is_empty() {
                return Ok(Models::Authoritative(items, version));
            }
        }
    };
    let result = tokio::time::timeout(Duration::from_secs(20), find).await;
    wire.close().await;
    result.map_err(|_| driver("Claude model catalog timed out."))?
}
async fn codex_models(host: &Host) -> Result<Models> {
    let tmp = host.private_dir().await?;
    let mut c = codex::inspect(host, &tmp.path).await?;
    let mut args = json!({"limit":100});
    let mut list = vec![];
    let mut ids = BTreeSet::new();
    let mut seen = BTreeSet::new();
    for _ in 0..20 {
        let page = c.call("model/list", args.clone()).await?;
        list.extend(
            parse_rows(Kind::Codex, &page["data"])
                .into_iter()
                .filter(|m| ids.insert(m.id.clone())),
        );
        let Some(cur) = text(&page["nextCursor"]) else {
            break;
        };
        if !seen.insert(cur.to_owned()) {
            return Err(driver("Cyclic Codex model cursor."));
        }
        args["cursor"] = cur.into();
    }
    let version = c
        .version
        .take()
        .unwrap_or_else(|| "codex_app_server_stdio_v1".into());
    c.close().await;
    tmp.close().await?;
    Ok(Models::Authoritative(list, version))
}
async fn deepseek(host: &Host) -> Result<Models> {
    let mut c = harness(host, true).await?;
    let list = c.call("session/list", json!({})).await?;
    if list["sessions"] != json!([]) || !list["nextCursor"].is_null() {
        return Err(driver("DeepSeek Harness catalog store is not isolated."));
    }
    let mut response = c
        .call("session/new", json!({"cwd":c.work.path,"mcpServers":[]}))
        .await?;
    let id = acp::identity(Kind::DeepseekHarness, &response, None, &c.work.path)?;
    let opt = acp::option(&response, "model")
        .ok_or_else(|| driver("No DeepSeek model selector."))?
        .clone();
    let mut entries = vec![];
    let mut seen = BTreeSet::new();
    for group in opt["options"].as_array().into_iter().flatten() {
        let title = text(&group["name"]).or_else(|| text(&group["group"]));
        for (v, label) in acp::choices(group) {
            if v.is_empty() || !seen.insert(v) {
                return Err(driver("Ambiguous DeepSeek Harness model ID."));
            }
            acp::select(&mut c, &id, &mut response, "model", v, false).await?;
            let mut m = basic(v, Some(label), opt["currentValue"] == v);
            if let Some(name) = title {
                m.name = format!("{name} · {label}")
            }
            let effort = acp::option(&response, "reasoning_effort").unwrap_or(&Value::Null);
            m.default_effort = text(&effort["currentValue"]).map(str::to_owned);
            m.efforts = choices(acp::choices(effort).into_iter().map(|item| item.0.into()), true);
            entries.push(m);
        }
    }
    c.release_dsh(&id).await;
    c.close().await;
    Ok(Models::Hint(entries, "dsh_acp_config_options_v1".into()))
}
fn listed(kind: Kind, raw: &str) -> Option<Vec<Model>> {
    let v = serde_json::from_str::<Value>(raw).ok()?;
    let rows = if v.is_array() {
        &v
    } else {
        v.get("models").unwrap_or(&v["data"])
    };
    Some(parse_rows(kind, rows))
}
fn agy(raw: &str) -> Vec<Model> {
    if let Some(rows) = listed(Kind::AntigravityCli, raw) {
        return rows;
    }
    let mut seen = BTreeSet::new();
    let mut models = vec![];
    for line in raw.lines().map(str::trim) {
        if line.starts_with(['#', '-', '='])
            || ["available ", "model", "name ", "usage:"]
                .iter()
                .any(|k| line.to_lowercase().starts_with(k))
        {
            continue;
        }
        let cleaned = line.trim_start_matches(['*', '-', '•', ' ']);
        let mut parts = cleaned.splitn(2, char::is_whitespace);
        let id = parts.next().unwrap_or_default().trim_matches([',', ':']);
        if id.is_empty() || id.chars().count() > 128 || !seen.insert(id) {
            continue;
        }
        let label = parts.next().map(str::trim).filter(|s| !s.is_empty());
        models.push(basic(
            id,
            label,
            line.starts_with('*') || line.to_lowercase().contains("(default)"),
        ))
    }
    models
}
fn opencode_models(raw: &str) -> Vec<Model> {
    if let Some(rows) = listed(Kind::Opencode, raw) {
        return rows;
    }
    let mut seen = BTreeSet::new();
    let mut models = vec![];
    let mut rest = raw.trim();
    while !rest.is_empty() {
        let (line, tail) = rest.split_once('\n').unwrap_or((rest, ""));
        rest = tail.trim_start();
        let id = line.split_whitespace().next().unwrap_or_default();
        if !id.contains('/') || id.len() > 128 || !seen.insert(id) {
            continue;
        }
        let mut info = Value::Null;
        if rest.starts_with('{') {
            let mut data = serde_json::Deserializer::from_str(rest).into_iter::<Value>();
            if let Some(Ok(v)) = data.next() {
                info = v;
                rest = rest[data.byte_offset()..].trim_start();
            }
        }
        let mut m = basic(id, text(&info["name"]), false);
        m.efforts = choices(
            info["variants"]
                .as_object()
                .into_iter()
                .flatten()
                .map(|(k, x)| text(&x["reasoningEffort"]).unwrap_or(k).into()),
            !info["capabilities"].is_null() && info["capabilities"]["reasoning"] != true,
        );
        models.push(m)
    }
    models
}
async fn grok(host: &Host) -> Result<Vec<Model>> {
    let out = output(host, &["models"]).await?;
    let raw = String::from_utf8_lossy(&out);
    let path = host.join(&root(host, Kind::GrokBuild).await?, "models_cache.json");
    let cache = host
        .optional_text(&path)
        .await?
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .unwrap_or_default();
    let mut rows = vec![];
    let mut seen = BTreeSet::new();
    for line in raw
        .split_once("Available models:")
        .map(|v| v.1)
        .unwrap_or_default()
        .lines()
    {
        let mut parts = line.split_whitespace();
        let (Some(marker @ ("-" | "*")), Some(id)) = (parts.next(), parts.next()) else {
            continue;
        };
        if parts.next().is_some_and(|s| s != "(default)") || !seen.insert(id) {
            continue;
        }
        let data = cache["models"]
            .as_object()
            .into_iter()
            .flat_map(|m| m.values())
            .find(|v| v["name"] == id)
            .unwrap_or(&Value::Null);
        let mut m = basic(id, text(&data["clientDisplayName"]), marker == "*");
        if let Some(e) = data["parameterDefinitions"]
            .as_array()
            .into_iter()
            .flatten()
            .find(|v| v["id"] == "reasoning_effort")
        {
            m.efforts = choices(
                e["parameterType"]["enumParameter"]["values"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(|v| text(&v["value"]).map(str::to_owned)),
                false,
            );
        }
        rows.push(m)
    }
    Ok(rows)
}
pub async fn models(host: &Host, kind: Kind) -> Result<Models> {
    let result = match kind {
        Kind::ClaudeCode => claude(host).await?,
        Kind::Codex => codex_models(host).await?,
        Kind::DeepseekHarness => deepseek(host).await?,
        Kind::GrokBuild => Models::Authoritative(grok(host).await?, "grok_build_models_v1".into()),
        Kind::Opencode => Models::Authoritative(
            opencode_models(&String::from_utf8_lossy(
                &output(host, &["models", "--verbose"]).await?,
            )),
            "opencode_models_verbose_v1".into(),
        ),
        Kind::AntigravityCli => Models::Hint(
            agy(&String::from_utf8_lossy(
                &output(host, &["--no-server", "models"]).await?,
            )),
            "agy_cli_models_v1".into(),
        ),
        _ => return Ok(Models::Unsupported),
    };
    if matches!(&result,Models::Hint(rows,_)|Models::Authoritative(rows,_)if rows.is_empty()) {
        return Err(driver("Native host returned no selectable models."));
    }
    Ok(result)
}
