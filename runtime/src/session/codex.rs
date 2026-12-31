//! App-server process isolation is per launch. The user's TOML is read-only.
//! The final inventory, including aliases inherited from a project, is authoritative.
use super::{Config, rpc::Rpc};
use crate::{
    DriverKind,
    host::{Host, Secrets},
    process::driver,
};
use serde_json::{Value, json};
use starlink_domain::{Result, catalog::CATALOG};
use std::collections::BTreeSet;

fn endpoint(raw: &str) -> Option<(String, String, u16, String)> {
    let u = url::Url::parse(raw).ok()?;
    let host = match u.host_str()? {
        "localhost" | "[::1]" | "127.0.0.1" => "loopback",
        other => other,
    };
    Some((
        u.scheme().into(),
        host.into(),
        u.port_or_known_default()?,
        u.path().trim_end_matches('/').into(),
    ))
}
pub fn bridge(command: Option<&str>, args: impl Iterator<Item = String>) -> bool {
    command.map(str::to_owned).into_iter().chain(args).any(|s| {
        let lower = s.trim().trim_matches('"').to_ascii_lowercase();
        matches!(
            lower.rsplit(['/', '\\']).next(),
            Some("starlink-bridge" | "starlink-bridge.exe")
        ) || lower.contains("multi_agent_mcp")
            || lower.contains("stdio-bridge")
    })
}
pub async fn home(host: &Host) -> Result<String> {
    if let Some(home) = host.variable("CODEX_HOME").filter(|s| !s.trim().is_empty()) {
        return Ok(home);
    }
    Ok(host.join(&host.home().await?, ".codex"))
}
struct Inventory {
    disabled: BTreeSet<String>,
    name: String,
}
impl Inventory {
    fn plan(raw: &str, url: Option<&str>) -> Result<Self> {
        let config: toml::Table = toml::from_str(raw)
            .map_err(|_| driver("Cannot parse target Codex configuration for MCP isolation."))?;
        let mut name = "mam_managed".to_owned();
        let mut disabled = BTreeSet::new();
        if let Some(items) = config.get("mcp_servers").and_then(toml::Value::as_table) {
            for (key, value) in items {
                if value.get("enabled").and_then(toml::Value::as_bool) == Some(false) {
                    continue;
                }
                let field = |k: &str| value.get(k).and_then(toml::Value::as_str);
                let args = value
                    .get("args")
                    .and_then(toml::Value::as_array)
                    .into_iter()
                    .flatten()
                    .filter_map(|item| item.as_str().map(str::to_owned));
                if key == "multi_agent_mcp"
                    || bridge(field("command"), args)
                    || url.is_some_and(|u| {
                        endpoint(u).is_some() && field("url").and_then(endpoint) == endpoint(u)
                    })
                {
                    disabled.insert(key.clone());
                }
            }
            let mut n = 0;
            while items.contains_key(&name) {
                n += 1;
                name = format!("mam_managed_{n}")
            }
        }
        Ok(Self { disabled, name })
    }
    async fn check(&self, rpc: &mut Rpc, thread: &str, url: &str) -> Result<()> {
        let bad = || driver("Codex MCP inventory does not isolate the managed client.");
        let expected = endpoint(url).ok_or_else(bad)?;
        let names = CATALOG
            .tools
            .as_array()
            .ok_or_else(bad)?
            .iter()
            .filter_map(|v| v["name"].as_str())
            .collect::<BTreeSet<_>>();
        let mut params = json!({"threadId":thread,"limit":100});
        let mut cursors = BTreeSet::new();
        let mut found = false;
        loop {
            let result = rpc.call("mcpServerStatus/list", params.clone()).await?;
            for entry in result["data"].as_array().ok_or_else(bad)? {
                let key = entry["name"].as_str().ok_or_else(bad)?;
                let tools = entry["tools"]
                    .as_object()
                    .ok_or_else(bad)?
                    .keys()
                    .map(String::as_str)
                    .collect::<BTreeSet<_>>();
                let same = entry["httpUrl"].as_str().and_then(endpoint).as_ref() == Some(&expected);
                if self.name == key {
                    if found
                        || tools != names
                        || !same
                        || !entry["toolsError"].is_null() && entry["toolsError"] != ""
                    {
                        return Err(bad());
                    }
                    found = true;
                } else if !tools.is_empty()
                    && (self.disabled.contains(key)
                        || same
                        || entry["serverInfo"]["name"] == "multi_agent_mcp"
                        || tools.is_superset(&names))
                {
                    return Err(bad());
                }
            }
            if result["nextCursor"].is_null() {
                break;
            }
            let next = result["nextCursor"]
                .as_str()
                .filter(|s| !s.is_empty())
                .ok_or_else(bad)?;
            if !cursors.insert(next.to_owned()) || cursors.len() > 100 {
                return Err(bad());
            }
            params["cursor"] = next.into();
        }
        if found { Ok(()) } else { Err(bad()) }
    }
}
async fn launch(host: &Host, cwd: &str, mcp: Option<(&str, &str)>) -> Result<(Rpc, Inventory)> {
    let path = host.join(&home(host).await?, "config.toml");
    let toml = host.optional_text(&path).await?.unwrap_or_default();
    let inventory = Inventory::plan(&toml, mcp.map(|m| m.0))?;
    let mut args = vec![];
    if !host.carries("app-server") {
        args.push("app-server".into())
    }
    if !host.carries("--stdio") {
        args.push("--stdio".into())
    }
    // Codex parses -c paths by splitting on dots even inside quoted keys.
    // A single inline TOML table preserves literal server names and merges
    // only the selected fields. The bearer itself never appears in argv.
    let mut overrides = inventory
        .disabled
        .iter()
        .map(|k| format!("{}={{enabled=false}}", json!(k)))
        .collect::<Vec<_>>();
    let mut vars = Secrets::new();
    if let Some((url, ticket)) = mcp {
        overrides.push(format!(
            "{}={{url={},bearer_token_env_var=\"MAM_RUNTIME_TOKEN\"}}",
            json!(inventory.name),
            json!(url)
        ));
        vars.insert("MAM_RUNTIME_TOKEN".into(), ticket.into());
    }
    if !overrides.is_empty() {
        args.extend(["-c".into(), format!("mcp_servers={{{}}}", overrides.join(","))]);
    }
    args.extend(host.extra.clone());
    let mut rpc = Rpc::start(
        DriverKind::Codex,
        host,
        cwd,
        &args,
        &vars,
        host.private_dir().await?,
    )
    .await?;
    rpc.initialize().await?;
    Ok((rpc, inventory))
}
pub async fn inspect(host: &Host, cwd: &str) -> Result<Rpc> {
    launch(host, cwd, None).await.map(|v| v.0)
}
pub(super) fn scope(cfg: &Config, turn: bool) -> Value {
    let mut v = json!({"approvalsReviewer":"user","cwd":cfg.cwd});
    if let Some(model) = &cfg.model {
        v["model"] = json!(model)
    }
    if let Some(policy) = cfg.options["approval_policy"].as_str() {
        v["approvalPolicy"] = policy.into()
    }
    if let Some(sandbox) = cfg.options["sandbox_mode"].as_str() {
        if turn {
            let mut policy = match sandbox {
                "read-only" => json!({"type":"readOnly"}),
                "danger-full-access" => json!({"type":"dangerFullAccess"}),
                _ => json!({"type":"workspaceWrite"}),
            };
            if policy["type"] == "workspaceWrite" && !cfg.extra_dirs.is_empty() {
                policy["writableRoots"] = json!(cfg.extra_dirs)
            }
            v["sandboxPolicy"] = policy
        } else {
            v["sandbox"] = sandbox.into()
        }
    }
    if turn {
        if !cfg.options["effort"].is_null() {
            v["effort"] = cfg.options["effort"].clone()
        }
    } else if !cfg.extra_dirs.is_empty() {
        v["config"] = json!({"sandbox_workspace_write":{"writable_roots":cfg.extra_dirs}})
    }
    v
}
pub(super) async fn open(host: &Host, cfg: &Config, url: &str, ticket: &str) -> Result<(Rpc, String)> {
    let (mut rpc, inventory) = launch(host, &cfg.cwd, Some((url, ticket))).await?;
    let mut params = scope(cfg, false);
    let method = if let Some(thread) = &cfg.bound {
        params["threadId"] = json!(thread);
        "thread/resume"
    } else {
        "thread/start"
    };
    let response = rpc.call(method, params).await?;
    let id = response["thread"]["id"]
        .as_str()
        .filter(|id| !id.is_empty() && cfg.bound.as_deref().is_none_or(|b| b == *id))
        .ok_or_else(|| driver("Codex did not confirm the required thread."))?;
    inventory.check(&mut rpc, id, url).await?;
    Ok((rpc, id.into()))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn launch_isolation_retains_unrelated_servers() {
        let v = Inventory::plan(
            r#"[mcp_servers.mam_managed]
enabled=false
[mcp_servers."a.b"]
command='C:\native\STARLINK-BRIDGE.exe'
[mcp_servers.other]
url="http://[::1]:125/mcp/"
[mcp_servers.unrelated]
url="http://localhost:126/mcp/"
"#,
            Some("http://127.0.0.1:125/mcp"),
        )
        .unwrap();
        assert_eq!(v.name, "mam_managed_1");
        assert_eq!(v.disabled, BTreeSet::from(["a.b".into(), "other".into()]));
        assert!(Inventory::plan("missing = \n", None).is_err());
    }
}
