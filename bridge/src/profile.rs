//! Only validate fields needed before the server admits a first identity.
use crate::{Fault, Res, identity::control};
use serde_json::{Value, json};
use std::collections::BTreeSet;

fn checked(raw: &Value, field: &str, max: usize, token: bool) -> Res<String> {
    let raw = raw
        .as_str()
        .ok_or_else(|| Fault::profile(format!("{field} must be a string.")))?;
    let s = raw.trim();
    if s.is_empty() {
        return Err(Fault::profile(format!("{field} must not be empty.")));
    }
    if raw.contains('\0') {
        return Err(Fault::profile(format!(
            "{field} must not contain NUL bytes."
        )));
    }
    if s.chars().count() > max {
        return Err(Fault::profile(format!("{field} exceeds {max} characters.")));
    }
    if let Some(c) = s.chars().find(|&c| control(c)) {
        return Err(Fault::profile(format!(
            "{field} must not contain control, format, line/paragraph separator, or surrogate characters (U+{:04X}).",
            c as u32
        )));
    }
    if token && s.chars().any(char::is_whitespace) {
        return Err(Fault::profile(format!(
            "{field} must not contain whitespace."
        )));
    }
    Ok(s.to_owned())
}
fn workspace(s: &str) -> Res<String> {
    let drive = s.as_bytes().get(1) == Some(&b':') && s.as_bytes()[0].is_ascii_alphabetic();
    let unc = s.starts_with(r"\\") || s.starts_with("//");
    if !(unc || s.starts_with('/') || drive && matches!(s.as_bytes().get(2), Some(b'/' | b'\\'))) {
        return Err(Fault::profile("workspace_root must be an absolute path."));
    }
    if s.split(['\\', '/']).any(|p| p == "..") {
        return Err(Fault::profile(
            "workspace_root must not contain parent directory traversal segments ('..').",
        ));
    }
    let raw = if drive || unc {
        s.replace('\\', "/")
    } else {
        s.to_owned()
    };
    let mut path = raw
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .collect::<Vec<_>>()
        .join("/");
    if drive {
        if path.len() == 2 {
            path.push('/');
        }
    } else if unc {
        path.insert_str(0, "//");
        if raw.ends_with('/') && path.matches('/').count() == 3 {
            path.push('/')
        }
    } else {
        path.insert(0, '/');
    }
    Ok(if drive || unc {
        path.replace('/', "\\")
    } else {
        path
    })
}
fn projects(raw: Option<&Value>) -> Res<BTreeSet<i64>> {
    let mut set = BTreeSet::new();
    if let Some(v) = raw {
        for item in v
            .as_array()
            .ok_or_else(|| Fault::profile("Project IDs must be an array."))?
        {
            let id = item
                .as_str()
                .filter(|s| s.is_ascii() && s.len() <= 23)
                .ok_or_else(|| Fault::profile("Invalid project ID."))?;
            let num = id.trim().strip_prefix("prj_").ok_or_else(|| {
                Fault::profile(format!("project id '{id}' must start with prefix 'prj_'."))
            })?;
            let n = num
                .parse::<i64>()
                .ok()
                .filter(|n| *n > 0 && n.to_string() == num)
                .ok_or_else(|| {
                    Fault::profile(format!(
                        "project id '{id}' has an invalid numeric suffix after 'prj_'."
                    ))
                })?;
            if id != id.trim() {
                return Err(Fault::profile("Expected a canonical project ID."));
            }
            set.insert(n);
        }
    }
    Ok(set)
}
pub fn profile(r: &Value) -> Res<Value> {
    if r["params"]["name"] != "self_profile" {
        return Ok(json!({}));
    }
    let args = r["params"]["arguments"]
        .as_object()
        .ok_or_else(|| Fault::profile("Invalid self_profile arguments."))?;
    checked(
        &r["params"]["arguments"]["operation_id"],
        "operation_id",
        255,
        true,
    )?;
    let add = projects(args.get("add_project_ids"))?;
    let remove = projects(args.get("remove_project_ids"))?;
    if !add.is_disjoint(&remove) {
        return Err(Fault::profile(
            "The same project cannot be added and removed.",
        ));
    }
    let mut fields = json!({});
    for (name, v) in args {
        if matches!(
            name.as_str(),
            "operation_id" | "add_project_ids" | "remove_project_ids"
        ) {
            continue;
        }
        let raw = v
            .as_str()
            .ok_or_else(|| Fault::profile("Invalid self_profile arguments."))?;
        fields[name] = match name.as_str() {
            "name" => json!(checked(v, name, 128, false)?),
            "role_description" => {
                let d = raw
                    .replace("\r\n", "\n")
                    .replace('\r', "\n")
                    .trim()
                    .to_owned();
                if raw.contains('\0') {
                    return Err(Fault::profile(
                        "role_description must not contain NUL bytes.",
                    ));
                }
                if let Some(c) = d.chars().find(|&c| control(c) && c != '\n' && c != '\t') {
                    return Err(Fault::profile(format!(
                        "role_description must not contain control, format/BiDi, line/paragraph separator, or surrogate characters (U+{:04X}).",
                        c as u32
                    )));
                }
                if d.chars().count() > 512 {
                    return Err(Fault::profile("role_description exceeds 512 characters."));
                }
                json!(d)
            }
            "model" | "workspace_root" if raw.trim().is_empty() => Value::Null,
            "model" => json!(checked(v, name, 128, true)?),
            "workspace_root" => json!(workspace(&checked(v, name, 1024, false)?)?),
            _ => {
                return Err(Fault::profile(
                    "Supply name, role_description, workspace_root or model.",
                ));
            }
        };
    }
    if fields.as_object().unwrap().is_empty() && add.is_empty() && remove.is_empty() {
        return Err(Fault::profile(
            "Supply a profile field or a project change.",
        ));
    }
    Ok(fields)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn declaration(fields: Value) -> Res<Value> {
        let mut inputs = fields;
        inputs["operation_id"] = json!("ident");
        profile(&json!({"params":{"name":"self_profile","arguments":inputs}}))
    }

    #[test]
    fn project_delta_never_enters_the_identity_declaration() {
        assert_eq!(
            declaration(json!({"name":"Owner","add_project_ids":["prj_4"]})).ok(),
            Some(json!({"name":"Owner"}))
        );
        assert_eq!(
            declaration(json!({"add_project_ids":["prj_4"]})).ok(),
            Some(json!({}))
        );
        for fields in [
            json!({"name":"Owner","add_project_ids":["prj_01"]}),
            json!({"name":"Owner","add_project_ids":["prj_4"],"remove_project_ids":["prj_4"]}),
            json!({"name":"Owner","add_project_ids":["prj_9223372036854775808"]}),
            json!({"name":"Owner","remove_project_ids":[3]}),
        ] {
            assert!(declaration(fields).is_err());
        }
    }

    #[test]
    fn profile_validation_precedes_enrollment() {
        for args in [
            json!({"name":" \r\n"}),
            json!({"name":"a\u{202e}b"}),
            json!({"workspace_root":"../bad"}),
            json!({"workspace_root":"C:\\a\\..\\b"}),
            json!({"model":"two words"}),
            json!({"name":"Owner","other":1}),
            json!({"role_description":"x".repeat(513)}),
        ] {
            assert!(declaration(args).is_err());
        }
        assert_eq!(
            declaration(
                json!({"name":"  同名 ","workspace_root":"C:/a/./b/","role_description":"a\r\nb"})
            )
            .ok(),
            Some(json!({"name":"同名","workspace_root":"C:\\a\\b","role_description":"a\nb"}))
        );
    }
}
