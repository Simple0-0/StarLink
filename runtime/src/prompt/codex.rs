use super::*;

impl Incoming<'_> {
    pub(super) fn codex(&self, method: &str, params: &Value) -> Option<Translation> {
        let cached = text(&params["itemId"])
            .and_then(|k| self.cache.get(k))
            .unwrap_or(&Value::Null);
        let reason = text(&params["reason"]).unwrap_or_default();
        let mut map = Options::new();
        let mut p = match method {
            "item/tool/requestUserInput" => return self.questions(params, false),
            "item/commandExecution/requestApproval" => {
                let cmd = text(&params["command"]).or_else(|| text(&cached["command"]));
                let mut target = cmd.map(str::to_owned).unwrap_or_else(|| canonical(params));
                for k in ["additionalPermissions", "networkApprovalContext"] {
                    if !params[k].is_null() {
                        target.push_str(&format!("\n{k}={}", canonical(&params[k])));
                    }
                }
                let mut p = self.permission(
                    "commandExecution",
                    &target,
                    &format!("执行命令 · {}", cmd.unwrap_or("未知命令")),
                    reason,
                );
                if let Some(cwd) = text(&params["cwd"]) {
                    let path = self.display(cwd, 4096);
                    p.can_allow &= path == cwd;
                    p.details.push(format!("cwd={path}"))
                }
                p.can_allow &= cmd.is_some();
                p.human_only = params["requiredHumanApproval"] == true || params["kind"] == "humanCommand";
                p.approval_id = text(&params["approvalId"]).map(str::to_owned);
                if let Some(options) = params["availableDecisions"].as_array().filter(|o| !o.is_empty()) {
                    for (i, d) in options.iter().enumerate() {
                        let key = format!("d_{}", i + 1);
                        if let Some(o) = self.command_option(&key, d, &p) {
                            p.options.push(o);
                            map.insert(key, json!({"decision":d}));
                        }
                    }
                } else {
                    p.can_allow = false;
                    p.options.push(option(
                        "cancel",
                        "中止未提供选项的命令审批",
                        Decision::Cancel,
                        Scope::Once,
                    ));
                    map.insert("cancel".into(), json!({"decision":"cancel"}));
                }
                p
            }
            "item/fileChange/requestApproval" => {
                let mut lines = vec![];
                let mut valid = true;
                for ch in cached["changes"].as_array().into_iter().flatten() {
                    if let Some(path) = text(&ch["path"]) {
                        lines.push(format!("{} · {path}", text(&ch["kind"]).unwrap_or("modify")));
                        if let Some(diff) = ch["diff"].as_str() {
                            lines.push(diff.into())
                        }
                    } else {
                        valid = false
                    }
                }
                if let Some(root) = text(&params["grantRoot"]) {
                    lines.push(format!("grantRoot={root}"))
                }
                let mut p = self.permission("fileChange", &lines.join("\n"), "文件变更审批", reason);
                p.can_allow &= valid && !lines.is_empty();
                for decision in ["accept", "acceptForSession", "decline", "cancel"] {
                    if let Some(o) = self.command_option(decision, &json!(decision), &p) {
                        p.options.push(o);
                        map.insert(decision.into(), json!({"decision":decision}));
                    }
                }
                p
            }
            "item/permissions/requestApproval" => {
                let requested = &params["permissions"];
                if !requested.is_object() {
                    return None;
                }
                let mut p = self.permission(
                    "requestPermissions",
                    &canonical(requested),
                    "选择要授予的权限，空选可拒绝",
                    reason,
                );
                let mut specs = HashMap::new();
                if p.allows() {
                    for mode in ["read", "write"] {
                        for (i, path) in requested["fileSystem"][mode]
                            .as_array()
                            .into_iter()
                            .flatten()
                            .enumerate()
                        {
                            let Some(path) = text(path).filter(|p| p.chars().count() <= 2048) else {
                                continue;
                            };
                            let key = format!("fs_{mode}_{}", i + 1);
                            p.grants.push(Grant {
                                key: key.clone(),
                                category: format!("fileSystem.{mode}"),
                                label: clip(&format!("{mode} · {path}"), 256),
                                detail: path.to_owned(),
                            });
                            specs.insert(key, (mode, path.to_owned()));
                        }
                    }
                    if requested["network"]["enabled"] == true {
                        p.grants.push(Grant {
                            key: "network_enabled".into(),
                            category: "network".into(),
                            label: "启用网络访问".into(),
                            detail: canonical(&requested["network"]),
                        });
                        specs.insert("network_enabled".into(), ("network", String::new()));
                    }
                }
                p.scope_choices = vec![
                    ("turn".into(), "本轮 (turn)".into()),
                    ("session".into(), "本会话 (session)".into()),
                ];
                p.allow_empty_grants = true;
                return Some((
                    Request::Permission(p),
                    Encoding::Subset(specs),
                    Some("requestPermissions".into()),
                ));
            }
            "mcpServer/elicitation/request" => {
                let meta = &params["_meta"];
                if meta["codex_approval_kind"] != "mcp_tool_call" {
                    return self.form(params);
                }
                let server = text(&params["serverName"]).or_else(|| text(&meta["server_name"]));
                let tool = text(&meta["tool_name"]).or_else(|| text(&meta["toolName"]));
                let args = &meta["tool_params"];
                let action = format!("mcp:{}:{}", server.unwrap_or("server"), tool.unwrap_or("tool"));
                let mut p = self.permission(
                    &action,
                    &canonical(args),
                    text(&params["message"]).unwrap_or(&action),
                    "",
                );
                p.can_allow &= server.is_some() && tool.is_some() && args.is_object();
                if let Some(s) = server {
                    p.details.push(self.display(&format!("server={s}"), 1024));
                }
                for (k, name, d) in [
                    ("accept", "允许本次 MCP 工具调用", Decision::Allow),
                    ("decline", "拒绝本次", Decision::Deny),
                    ("cancel", "取消本次调用", Decision::Cancel),
                ] {
                    if d == Decision::Allow && !p.allows() {
                        continue;
                    }
                    let mut o = option(k, name, d, Scope::Once);
                    o.turn_effect = TurnEffect::ContinueAllowed;
                    p.options.push(o);
                    map.insert(k.into(), json!({"action":k}));
                }
                return Some((
                    Request::Permission(p),
                    Encoding::Options(map),
                    tool.map(|v| self.display(v, 128)),
                ));
            }
            _ => return None,
        };
        let tool = p.action.clone();
        if p.target.is_empty() {
            p.target = "未提供授权对象".into();
            p.can_allow = false
        }
        Some((Request::Permission(p), Encoding::Options(map), Some(tool)))
    }
    fn command_option(&self, key: &str, d: &Value, p: &Permission) -> Option<PermissionOption> {
        let mut item = match d.as_str() {
            Some("accept") => option(key, "允许本次", Decision::Allow, Scope::Once),
            Some("acceptForSession") => option(key, "本会话内允许", Decision::Allow, Scope::Session),
            Some("decline") => option(key, "拒绝本次", Decision::Deny, Scope::Once),
            Some("cancel") => option(key, "拒绝并中止本轮", Decision::Cancel, Scope::Once),
            None if d.as_object()?.len() == 1 => {
                let mut opt = if let Some(rule) = d.get("acceptWithExecpolicyAmendment") {
                    let mut o = option(
                        key,
                        "允许并添加永久命令规则",
                        Decision::Allow,
                        Scope::PersistentRule,
                    );
                    o.detail = canonical(rule);
                    o
                } else {
                    let amend = &d["applyNetworkPolicyAmendment"]["network_policy_amendment"];
                    let host = text(&amend["host"])?;
                    let (decision, action) = match text(&amend["action"])? {
                        "allow" => (Decision::Allow, "允许"),
                        "deny" => (Decision::Deny, "拒绝"),
                        _ => return None,
                    };
                    let mut o = option(
                        key,
                        &format!("添加永久网络{action}规则"),
                        decision,
                        Scope::PersistentRule,
                    );
                    o.detail = format!("{action} · {host}");
                    o
                };
                if self.display(&opt.detail, 4096) != opt.detail {
                    return None;
                }
                opt.human_only = p.human_only;
                opt
            }
            _ => return None,
        };
        if item.decision == Decision::Allow && (!p.allows() || p.human_only && item.scope != Scope::Once) {
            return None;
        }
        item.human_only = p.human_only;
        Some(item)
    }
}
