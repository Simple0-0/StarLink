//! Bidirectional mappings are captured from the exact request presented.
//! A wire option can only be reached through its validated public key.
mod codex;
mod forms;
use crate::{DriverKind, RuntimeIdentity, host::Secrets, interaction::*};
use serde_json::{Value, json};
use starlink_domain::{diagnostic::redact, wire::canonical};
use std::collections::{BTreeSet, HashMap};

type Options = HashMap<String, Value>;
pub struct Incoming<'a> {
    pub runtime: &'a RuntimeIdentity,
    pub native: Option<&'a str>,
    pub turn: Option<&'a str>,
    pub driver: DriverKind,
    pub inputs: BTreeSet<String>,
    pub cache: &'a HashMap<String, Value>,
    pub secrets: &'a Secrets,
}
pub struct Mapped {
    pub request: NativeInteraction,
    pub reply: ReplyMap,
}
pub struct ReplyMap {
    id: RpcId,
    method: String,
    tool_id: Option<String>,
    encoding: Encoding,
}
enum Encoding {
    Options(Options),
    Subset(HashMap<String, (&'static str, String)>),
    Questions {
        input: Option<Value>,
        titles: HashMap<String, String>,
        labels: HashMap<(String, String), String>,
    },
    Form(HashMap<String, QuestionType>),
}
pub const CLAUDE: &str = "control_request:can_use_tool";
pub const PERMISSION: &str = "session/request_permission";
pub const FORM: &str = "elicitation/create";
fn text(v: &Value) -> Option<&str> {
    v.as_str().map(str::trim).filter(|s| !s.is_empty())
}
fn clip(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}
fn option(key: &str, label: &str, decision: Decision, scope: Scope) -> PermissionOption {
    PermissionOption {
        key: key.into(),
        label: label.into(),
        decision,
        scope,
        turn_effect: if decision == Decision::Cancel {
            TurnEffect::AbortTurn
        } else {
            TurnEffect::ContinueAllowed
        },
        description: String::new(),
        detail: String::new(),
        human_only: false,
    }
}
fn reply(id: &RpcId, method: &str, tool_id: Option<&str>, mut payload: Value) -> Value {
    if method == CLAUDE {
        if let Some(id) = tool_id {
            payload["toolUseID"] = id.into();
        }
        json!({"type":"control_response","response":{"request_id":id,"response":payload,"subtype":"success"}})
    } else {
        json!({"id":id,"jsonrpc":"2.0","result":payload})
    }
}
pub fn reject(id: &RpcId, method: &str, tool_id: Option<&str>) -> Value {
    let result = match method {
        CLAUDE => {
            json!({"behavior":"deny","message":"Native interaction unavailable or cancelled.","interrupt":false})
        }
        PERMISSION => json!({"outcome":{"outcome":"cancelled"}}),
        FORM | "mcpServer/elicitation/request" => json!({"action":"cancel"}),
        "item/commandExecution/requestApproval" | "item/fileChange/requestApproval" => {
            json!({"decision":"cancel"})
        }
        "item/permissions/requestApproval" => json!({"permissions":{},"scope":"turn"}),
        "item/tool/requestUserInput" => json!({"answers":{}}),
        _ => {
            return json!({"id":id,"jsonrpc":"2.0","error":{"code":-32601,"message":"Method not supported."}});
        }
    };
    reply(id, method, tool_id, result)
}
impl ReplyMap {
    pub fn cleanup(&self) -> Value {
        reject(&self.id, &self.method, self.tool_id.as_deref())
    }
    pub fn apply(self, response: Response) -> Option<Value> {
        let result = match (self.encoding, response) {
            (Encoding::Options(mut map), Response::Option(k)) => map.remove(&k)?,
            (Encoding::Subset(map), Response::Subset { grants, scope }) => {
                let mut out = json!({});
                for g in grants {
                    let (ty, value) = map.get(&g)?;
                    if *ty == "network" {
                        out["network"] = json!({"enabled":true})
                    } else {
                        if out["fileSystem"][*ty].is_null() {
                            out["fileSystem"][*ty] = json!([]);
                        }
                        out["fileSystem"][*ty].as_array_mut()?.push(json!(value));
                    }
                }
                json!({"permissions":out,"scope":scope})
            }
            (
                Encoding::Questions {
                    input,
                    titles,
                    labels,
                },
                Response::Accept(answers),
            ) => {
                let mut data = json!({});
                for a in answers {
                    let mut parts = vec![];
                    for option in a.options {
                        parts.push(labels.get(&(a.key.clone(), option))?.clone())
                    }
                    parts.extend(a.text);
                    if input.is_some() {
                        data[titles.get(&a.key)?] = parts.join(", ").into();
                    } else {
                        data[a.key] = json!({"answers":parts});
                    }
                }
                if let Some(mut input) = input {
                    input["answers"] = data;
                    json!({"behavior":"allow","updatedInput":input})
                } else {
                    json!({"answers":data})
                }
            }
            (Encoding::Form(types), Response::Accept(answers)) => {
                let mut data = json!({});
                for a in answers {
                    let v = match types.get(&a.key)? {
                        QuestionType::SingleSelect => json!(a.options.first()?),
                        QuestionType::MultiSelect => json!(a.options),
                        QuestionType::FreeText => json!(a.text?),
                    };
                    data[a.key] = v;
                }
                json!({"action":"accept","content":data})
            }
            (Encoding::Form(_), Response::Decline) => json!({"action":"decline"}),
            (_, Response::Decline | Response::Cancel) => {
                return Some(reject(&self.id, &self.method, self.tool_id.as_deref()));
            }
            _ => return None,
        };
        Some(reply(&self.id, &self.method, self.tool_id.as_deref(), result))
    }
}
type Translation = (Request, Encoding, Option<String>);
impl Incoming<'_> {
    fn display(&self, t: &str, n: usize) -> String {
        clip(&redact(t, self.secrets), n)
    }
    fn permission(&self, action: &str, target: &str, summary: &str, reason: &str) -> Permission {
        let visible = redact(target, self.secrets);
        let truncated = target.chars().count().max(visible.chars().count()) > 16384;
        Permission {
            action: self.display(action, 128),
            summary: self.display(summary, 4096),
            reason: self.display(reason, 4096),
            target: clip(&visible, 16384),
            approval_id: None,
            human_only: false,
            can_allow: visible == target && !truncated && !target.trim().is_empty(),
            truncated,
            options: vec![],
            grants: vec![],
            scope_choices: vec![],
            allow_empty_grants: false,
            details: vec![],
        }
    }
    pub fn map(&self, id: RpcId, method: &str, p: &Value) -> Option<Mapped> {
        let mut name = method.to_owned();
        let mut tool = text(&p["toolCallId"])
            .or_else(|| text(&p["toolCall"]["toolCallId"]))
            .or_else(|| text(&p["itemId"]))
            .map(str::to_owned);
        let mut blocking = Blocking::Runtime;
        let (request, encoding, tool_name) = match self.driver {
            DriverKind::ClaudeCode => {
                if method != CLAUDE || p["subtype"] != "can_use_tool" {
                    return None;
                }
                tool = text(&p["tool_use_id"]).map(str::to_owned);
                if !self.inputs.is_empty() {
                    blocking = Blocking::Inputs(self.inputs.clone())
                }
                if p["tool_name"] == "AskUserQuestion" {
                    name.push_str(":AskUserQuestion");
                    self.questions(&p["input"], true)?
                } else {
                    self.claude_permission(p)?
                }
            }
            DriverKind::Codex => {
                if self.turn.is_none()
                    || text(&p["threadId"]) != self.native
                    || text(&p["turnId"]) != self.turn
                {
                    return None;
                }
                if method == "item/tool/requestUserInput" && p["isBlocking"] == false {
                    blocking = Blocking::Nonblocking
                }
                if method == "mcpServer/elicitation/request"
                    && p["_meta"]["codex_approval_kind"] == "mcp_tool_call"
                {
                    name.push_str(":mcp_tool_call");
                }
                self.codex(method, p)?
            }
            _ => {
                if let Some(thread) = text(&p["sessionId"])
                    && Some(thread) != self.native
                {
                    return None;
                }
                match method {
                    PERMISSION => self.acp_permission(p, tool.as_deref())?,
                    FORM if self.driver == DriverKind::AntigravityCli => self.form(p)?,
                    _ => return None,
                }
            }
        };
        request.validate().ok()?;
        Some(Mapped {
            request: NativeInteraction {
                key: RequestKey {
                    runtime: self.runtime.clone(),
                    id: id.clone(),
                },
                method: name,
                external_id: self.native.map(str::to_owned),
                turn_id: self.turn.map(str::to_owned),
                item_id: tool.clone(),
                tool_name,
                tool_call_id: tool.clone(),
                blocking,
                deadline_ms: None,
                request,
            },
            reply: ReplyMap {
                id,
                method: method.into(),
                tool_id: tool,
                encoding,
            },
        })
    }
    fn claude_permission(&self, v: &Value) -> Option<Translation> {
        let tool = text(&v["tool_name"]).unwrap_or("tool_execution");
        let input = &v["input"];
        let raw = canonical(input);
        let mut p = self.permission(
            tool,
            &raw,
            &format!("{tool} · {raw}"),
            text(&v["decision_reason"]).unwrap_or_default(),
        );
        p.can_allow &= input.is_object() && text(&v["tool_name"]).is_some();
        if let Some(path) = text(&v["blocked_path"]) {
            let shown = self.display(path, 16384);
            p.can_allow &= shown == path;
            p.details.push(format!("blocked_path={shown}"));
        }
        let mut map = Options::new();
        if p.allows() {
            p.options
                .push(option("allow_once", "允许本次", Decision::Allow, Scope::Once));
            map.insert(
                "allow_once".into(),
                json!({"behavior":"allow","updatedInput":input}),
            );
            for (i, rule) in v["permission_suggestions"]
                .as_array()
                .into_iter()
                .flatten()
                .enumerate()
            {
                let raw = canonical(rule);
                if self.display(&raw, 4096) != raw || !rule.is_object() {
                    continue;
                }
                let dest = text(&rule["destination"]).unwrap_or("session");
                let scope = if matches!(dest, "localSettings" | "userSettings" | "projectSettings") {
                    Scope::PersistentRule
                } else {
                    Scope::Session
                };
                let key = format!("allow_suggestion_{}", i + 1);
                let mut o = option(
                    &key,
                    &format!("允许并应用建议规则 ({dest})"),
                    Decision::Allow,
                    scope,
                );
                o.detail = raw;
                p.options.push(o);
                map.insert(
                    key,
                    json!({"behavior":"allow","updatedInput":input,"updatedPermissions":[rule]}),
                );
            }
        }
        for (key, label, abort) in [
            ("deny_once", "拒绝本次", false),
            ("deny_abort", "拒绝并中止本轮", true),
        ] {
            p.options.push(option(
                key,
                label,
                if abort { Decision::Cancel } else { Decision::Deny },
                Scope::Once,
            ));
            map.insert(
                key.into(),
                json!({"behavior":"deny","interrupt":abort,"message":"Denied by user."}),
            );
        }
        Some((
            Request::Permission(p),
            Encoding::Options(map),
            Some(self.display(tool, 128)),
        ))
    }
    fn acp_permission(&self, v: &Value, id: Option<&str>) -> Option<Translation> {
        let cached = id.and_then(|k| self.cache.get(k));
        let data = &v["toolCall"];
        let field = |k: &str| {
            data.get(k)
                .or_else(|| cached.and_then(|t| t.get(k)))
                .unwrap_or(&Value::Null)
        };
        let title = text(field("title")).or_else(|| text(&v["title"]));
        let tool = text(field("name")).or_else(|| text(field("kind"))).or(title);
        let raw = ["rawInput", "input", "locations"]
            .into_iter()
            .map(field)
            .find(|v| !v.is_null())
            .map(canonical);
        let target = raw.as_deref().or(title).or(tool).unwrap_or("unknown_operation");
        let mut p = self.permission(
            tool.unwrap_or("acp_tool_call"),
            target,
            title.unwrap_or(target),
            "",
        );
        p.can_allow &= tool.is_some() || raw.is_some();
        if let Some(ty) = text(field("kind")) {
            p.details.push(format!("kind={}", self.display(ty, 128)))
        }
        let mut map = Options::new();
        let mut ids = BTreeSet::new();
        for (i, o) in v["options"].as_array()?.iter().enumerate() {
            let id = text(&o["optionId"])?;
            if !ids.insert(id) {
                return None;
            }
            let (decision, scope) = match text(&o["kind"])? {
                "allow_once" => (Decision::Allow, Scope::Once),
                "allow_always" => (Decision::Allow, Scope::PersistentRule),
                "reject_once" => (Decision::Deny, Scope::Once),
                "reject_always" => (Decision::Deny, Scope::PersistentRule),
                _ => continue,
            };
            if decision == Decision::Allow && !p.allows() {
                continue;
            }
            let key = format!("opt_{}", i + 1);
            let mut opt = option(
                &key,
                &self.display(text(&o["name"]).unwrap_or(id), 256),
                decision,
                scope,
            );
            opt.detail = self.display(&format!("optionId={id} ({})", text(&o["kind"])?), 4096);
            p.options.push(opt);
            map.insert(key, json!({"outcome":{"outcome":"selected","optionId":id}}));
        }
        Some((
            Request::Permission(p),
            Encoding::Options(map),
            tool.map(|v| self.display(v, 128)),
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use starlink_domain::wire::SessionId;
    fn translate(driver: DriverKind, method: &str, v: Value) -> Option<Mapped> {
        let runtime = RuntimeIdentity {
            instance: "rt".into(),
            worker: "local".into(),
            session: SessionId(1),
            generation: 1,
            fingerprint: "a".into(),
        };
        let raw = Incoming {
            runtime: &runtime,
            native: Some("thread"),
            turn: Some("turn"),
            inputs: BTreeSet::from(["first".into()]),
            driver,
            cache: &HashMap::new(),
            secrets: &HashMap::new(),
        };
        raw.map(RpcId::Integer(7), method, &v)
    }
    #[test]
    fn form_round_trip_is_keyed_and_optional() {
        let form=translate(DriverKind::AntigravityCli,FORM,json!({"requestedSchema":{
        "type":"object","required":["a"],"properties":{
        "a":{"title":"same","type":"string","oneOf":[{"const":"exact-id","title":"Shown label"}]},
        "skip":{"type":"string"},"notes":{"type":"string"},"c":{"title":"same","type":"array","items":{"anyOf":[{"const":"x"},{"const":"y"}]}}}}})).unwrap();
        let req = &form.request.request;
        assert!(req.response(&json!({"kind":"user_input","answers":[]})).is_err());
        assert!(
            req.response(
                &json!({"kind":"user_input","answers":[{"question_key":"a","option_keys":["Shown label"]}]})
            )
            .is_err()
        );
        assert!(req.response(&json!({"kind":"decline","answers":[]})).is_err());
        assert!(matches!(
            req.response(&json!({"kind":"decline"})).unwrap(),
            Response::Decline
        ));
        let answer=req.response(&json!({"kind":"user_input","answers":[{"question_key":"a","option_keys":["exact-id"]},{"question_key":"notes","text":"ok"},{"question_key":"c","option_keys":["y","x"]}]})).unwrap();
        assert_eq!(
            form.reply.apply(answer).unwrap()["result"],
            json!({"action":"accept","content":{"a":"exact-id","notes":"ok","c":["y","x"]}})
        );
        assert!(
            translate(
                DriverKind::AntigravityCli,
                FORM,
                json!({"requestedSchema":{"properties":{"password":{"type":"string"}}}})
            )
            .is_none()
        );
    }
    #[test]
    fn claude_maps_questions_back_to_text_and_choices() {
        let q = json!({"question":"Which","multiSelect":true,"options":[{"label":"One"},{"label":"Two"}]});
        let make = |qs: Value| {
            translate(
                DriverKind::ClaudeCode,
                CLAUDE,
                json!({"subtype":"can_use_tool","tool_name":"AskUserQuestion","tool_use_id":"abc","input":{"questions":qs}}),
            )
        };
        assert!(make(json!([q, q])).is_none());
        let form = make(json!([q])).unwrap();
        let answer=form.request.request.response(&json!({"kind":"user_input","answers":[{"question_key":"q1","option_keys":["o2","o1"],"text":"extra"}]})).unwrap();
        let reply = form.reply.apply(answer).unwrap();
        assert_eq!(reply["response"]["response"]["toolUseID"], "abc");
        assert_eq!(
            reply["response"]["response"]["updatedInput"]["answers"]["Which"],
            "Two, One, extra"
        );
    }
    #[test]
    fn approval_cancellation_depends_on_codex_request_family() {
        let v = json!({"threadId":"thread","turnId":"turn","serverName":"s","_meta":{"codex_approval_kind":"mcp_tool_call","tool_name":"t","tool_params":{}},"command":"echo ok","availableDecisions":["accept","cancel"]});
        for (method, effect) in [
            ("item/commandExecution/requestApproval", "abort_turn"),
            ("mcpServer/elicitation/request", "continue_allowed"),
        ] {
            let m = translate(DriverKind::Codex, method, v.clone()).unwrap();
            let data = m.request.public();
            assert_eq!(
                data["permission"]["options"].as_array().unwrap().last().unwrap()["turn_effect"],
                effect
            );
        }
        let m=translate(DriverKind::Codex,"item/permissions/requestApproval",json!({"threadId":"thread","turnId":"turn","permissions":{"fileSystem":{"read":["/one","/two"]},"network":{"enabled":true}}})).unwrap();
        assert!(
            m.request
                .request
                .response(&json!({"kind":"permission","grant_keys":["fs_write_1"],"scope_key":"turn"}))
                .is_err()
        );
        let a = m
            .request
            .request
            .response(&json!({"kind":"permission","grant_keys":["fs_read_2"],"scope_key":"turn"}))
            .unwrap();
        assert_eq!(
            m.reply.apply(a).unwrap()["result"],
            json!({"permissions":{"fileSystem":{"read":["/two"]}},"scope":"turn"})
        )
    }
    #[test]
    fn incomplete_target_never_allows() {
        let m = translate(
            DriverKind::ClaudeCode,
            CLAUDE,
            json!({"subtype":"can_use_tool","tool_name":"Bash","input":{"command":"x".repeat(16500)}}),
        )
        .unwrap();
        assert_eq!(m.request.public()["permission"]["can_allow"], false);
        assert!(
            m.request
                .request
                .response(&json!({"kind":"permission","option_key":"allow_once"}))
                .is_err()
        );
        assert!(
            m.request
                .request
                .response(&json!({"kind":"permission","option_key":"deny_once"}))
                .is_ok()
        )
    }
}
