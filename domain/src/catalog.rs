use crate::{Code, Fault, Result, wire::fingerprint};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use std::sync::LazyLock;

pub static CATALOG: LazyLock<Catalog> =
    LazyLock::new(|| Catalog::compile(include_str!("../protocol/tools.json")));

pub struct Catalog {
    pub instructions: String,
    pub tools: Value,
    pub version: String,
    shapes: BTreeMap<String, Tool>,
}
struct Tool {
    index: usize,
    actions: BTreeMap<String, Fields>,
}
struct Fields {
    needed: BTreeSet<String>,
    allowed: BTreeSet<String>,
}

fn strings(v: &Value) -> impl Iterator<Item = &str> {
    v.as_array().into_iter().flatten().filter_map(Value::as_str)
}

impl Catalog {
    fn compile(source: &str) -> Self {
        let mut raw: Value = serde_json::from_str(source).expect("tool artifact must be valid");
        let version = fingerprint(&raw);
        let mut shapes = BTreeMap::new();
        for (index, entry) in raw["tools"].as_array().unwrap().iter().enumerate() {
            let n = entry["name"].as_str().unwrap();
            let schema = &entry["inputSchema"];
            let common: BTreeSet<String> = strings(&schema["required"]).map(String::from).collect();
            let props: BTreeSet<String> = schema["properties"]
                .as_object()
                .unwrap()
                .keys()
                .cloned()
                .collect();
            let mut variants = BTreeMap::new();
            let mut seen = common.clone();
            let declared = &raw["actions"][n];
            if let Some(actions) = declared.as_object() {
                assert!(common.contains("action"));
                assert!(
                    strings(&schema["properties"]["action"]["enum"]).eq(actions.keys().map(String::as_str))
                );
                for (action, rule) in actions {
                    let mut needed = common.clone();
                    for k in strings(&rule["required"]) {
                        assert!(needed.insert(k.to_owned()));
                    }
                    let mut allowed = needed.clone();
                    for k in strings(&rule["optional"]) {
                        assert!(allowed.insert(k.to_owned()));
                    }
                    seen.extend(allowed.iter().cloned());
                    variants.insert(action.clone(), Fields { needed, allowed });
                }
                assert_eq!(seen, props);
            } else {
                assert!(!props.contains("action"));
                variants.insert(
                    String::new(),
                    Fields {
                        needed: common,
                        allowed: props,
                    },
                );
            }
            assert!(
                shapes
                    .insert(
                        n.to_owned(),
                        Tool {
                            index,
                            actions: variants
                        }
                    )
                    .is_none()
            );
        }
        Self {
            instructions: raw["instructions"].as_str().unwrap().to_owned(),
            version,
            tools: raw["tools"].take(),
            shapes,
        }
    }
    pub fn validate(&self, tool: &str, args: &Value) -> Result<()> {
        let info = self.shapes.get(tool).ok_or_else(|| {
            Fault::new(
                Code::ToolNotAuthorized,
                format!("Tool '{tool}' is not available on the collaboration MCP server."),
            )
        })?;
        let obj = args
            .as_object()
            .ok_or_else(|| Fault::invalid(format!("Tool '{tool}' arguments must be a JSON object.")))?;
        let schema = &self.tools[info.index]["inputSchema"];
        let action = if info.actions.contains_key("") {
            ""
        } else {
            args["action"].as_str().unwrap_or("")
        };
        let fields = info.actions.get(action).ok_or_else(|| {
            let acts = strings(&schema["properties"]["action"]["enum"]).collect::<Vec<_>>();
            Fault::invalid(format!("{tool} requires an action from {}.", acts.join(", ")))
        })?;
        let mut failures = vec![];
        let missing = fields
            .needed
            .iter()
            .filter(|k| !obj.contains_key(*k))
            .cloned()
            .collect::<Vec<_>>();
        if !missing.is_empty() {
            failures.push(format!("Missing required fields: {}", missing.join(", ")));
        }
        let mut extra = vec![];
        let mut invalid = vec![];
        for (k, v) in obj {
            if !fields.allowed.contains(k) {
                extra.push(k.as_str());
                continue;
            }
            if !matches_schema(schema, &schema["properties"][k], v) {
                invalid.push(k.as_str());
            }
        }
        for (label, mut keys) in [("Unexpected fields", extra), ("Invalid fields", invalid)] {
            if !keys.is_empty() {
                keys.sort_unstable();
                failures.push(format!("{label}: {}", keys.join(", ")));
            }
        }
        if !failures.is_empty() {
            return Err(Fault::invalid(failures.join(". ")));
        }
        if tool == "message_read" {
            validate_read(args)?;
        }
        Ok(())
    }
}

pub fn validate_read(args: &Value) -> Result<()> {
    let has = |k: &str| args.get(k).is_some();
    match args["action"].as_str() {
        Some("history") if has("message_id") => {
            if args.as_object().is_some_and(|o| {
                o.keys()
                    .any(|s| !matches!(s.as_str(), "action" | "message_id" | "chat"))
            }) {
                return Err(Fault::invalid("Exact message_id excludes timeline parameters."));
            }
        }
        Some("history") if !has("chat") => {
            return Err(Fault::invalid("History requires chat or message_id."));
        }
        Some("incoming") if has("after_message_id") && (has("agents") || has("chats")) => {
            return Err(Fault::invalid(
                "after_message_id locates one chat. Omit chats and agents.",
            ));
        }
        _ => {}
    }
    Ok(())
}

fn matches_schema(doc: &Value, s: &Value, value: &Value) -> bool {
    if let Some(reference) = s["$ref"].as_str() {
        return reference
            .strip_prefix('#')
            .and_then(|p| doc.pointer(p))
            .is_some_and(|t| matches_schema(doc, t, value));
    }
    if let Some(options) = s["enum"].as_array()
        && !options.contains(value)
    {
        return false;
    }
    match s["type"].as_str() {
        Some("string") => value.as_str().is_some_and(|v| {
            if s.get("minLength").is_none() && s.get("maxLength").is_none() {
                return true;
            }
            let len = v.chars().count() as u64;
            len >= s["minLength"].as_u64().unwrap_or(0) && len <= s["maxLength"].as_u64().unwrap_or(u64::MAX)
        }),
        Some("boolean") => value.is_boolean(),
        Some("integer") => value.as_i64().is_some_and(|n| {
            n >= s["minimum"].as_i64().unwrap_or(i64::MIN)
                && n <= s["maximum"].as_i64().unwrap_or(i64::MAX)
                && s["exclusiveMinimum"].as_i64().is_none_or(|m| n > m)
        }),
        Some("array") => value.as_array().is_some_and(|arr| {
            let n = arr.len() as u64;
            n >= s["minItems"].as_u64().unwrap_or(0)
                && n <= s["maxItems"].as_u64().unwrap_or(u64::MAX)
                && arr.iter().all(|v| matches_schema(doc, &s["items"], v))
        }),
        Some("object") => value.as_object().is_some_and(|obj| {
            strings(&s["required"]).all(|k| obj.contains_key(k))
                && obj.iter().all(|(k, v)| {
                    s["properties"]
                        .get(k)
                        .is_some_and(|field| matches_schema(doc, field, v))
                })
        }),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn artifact() {
        assert_eq!(
            CATALOG.version,
            "1bb15d0ad09ad91393235dc116c59cf137fdbaff6a86818856b0a54511ceb967"
        );
        assert_eq!(
            fingerprint(&CATALOG.tools),
            "e31c301330b637fe2eef4deac0589bae2d1bf1cca9e52ab1fedccc46494a0c22"
        );
        assert_eq!(
            CATALOG.shapes.values().map(|t| t.actions.len()).sum::<usize>(),
            32
        );
    }
    #[test]
    fn strict() {
        for bad in [
            json!({ "action": "incoming", "limit": true }),
            json!({ "action": "incoming", "wait": "true" }),
            json!({ "action": "incoming", "wait": null }),
            json!({ "action": "incoming", "timeout_ms": 5 }),
            json!({ "action": "history", "message_id": "msg_1", "wait": true }),
            json!({ "action": "history", "chat": {"id":"cht_1","name":"name","role":"foo"} }),
        ] {
            assert!(CATALOG.validate("message_read", &bad).is_err());
        }
        CATALOG
            .validate(
                "message_read",
                &json!({ "action": "incoming", "wait": true, "timeout_seconds": 300 }),
            )
            .unwrap();
    }
}
