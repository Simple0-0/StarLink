use super::submit::{normalized_definition, workspace_draft};
use crate::{
    App,
    auth::Actor,
    chat::{operation, text},
    command::Command,
    error::{Failure, Result},
    registry::{environments, native_owner},
    signals::Signal,
    store::{
        Db, Write,
        records::{Approval, Environment},
    },
};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    environment::Definition,
    wire::{Kind, bounded, canonical, description, fingerprint, name, now, random_id, token},
};

fn notify(w: &mut Write<'_>, approval: &Approval) -> Result<()> {
    w.notify(Signal::Approval(approval.request_id.clone()));
    if !matches!(approval.status.as_str(), "approved" | "rejected" | "expired") {
        return Ok(());
    }
    let added = w.execute(
        "INSERT INTO
            delivery_task(delivery_id,delivery_kind,delivery_timing,target_session_id,approval_request_id,status,dispatch_history,created_at_ms,updated_at_ms)
            SELECT ?1,'approval_result','later',s.session_id,?2,'pending','none',?3,?3
            FROM agent_session s JOIN registered_agent a USING(agent_id)
            WHERE s.session_id=?4 AND s.status='active'
            AND a.status='active' AND a.wakeup_mode IN ('http_push','sdk_driver')",
        params![
            random_id("dlv_", 12)?,
            approval.request_id,
            w.at,
            approval.requester_session_id
        ],
    )?;
    if added > 0 {
        w.notify(Signal::Delivery(None));
    }
    Ok(())
}

pub fn reject_environment(w: &mut Write<'_>, id: i64, by: &str) -> Result<Vec<String>> {
    let rows = w
        .prepare(
            "UPDATE approval_request SET
            status='rejected',decision_reason='target_agent_deleted',decided_by_actor=?1,
            decided_at_ms=?2,updated_at_ms=?2,version=version+1
            WHERE status='pending' AND target_agent_id=?3
            RETURNING *",
        )?
        .query_map(params![by, w.at, id], Approval::row)?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut ids = vec![];
    for r in rows {
        if r.requester_agent_id != id {
            notify(w, &r)?;
        } else {
            w.notify(Signal::Approval(r.request_id.clone()));
        }
        ids.push(r.request_id);
    }
    Ok(ids)
}
pub async fn sweep(db: &Db) -> Result<usize> {
    let mut count = 0;
    loop {
        let deadline = now();
        let due = db
            .read(move |db| {
                Ok(db
                    .prepare_cached(
                        "SELECT request_id FROM approval_request WHERE status='pending'
                        AND expires_at_ms<=? ORDER BY expires_at_ms,request_id
                        LIMIT 100",
                    )?
                    .query_map([deadline], |r| r.get(0))?
                    .collect::<rusqlite::Result<Vec<String>>>()?)
            })
            .await?;
        if due.is_empty() {
            return Ok(count);
        }
        let more = due.len() == 100;
        count += db
            .write(move |w| {
                let expired = w
                    .prepare("UPDATE approval_request SET
                        status='expired',decision_reason='approval_ttl_expired',decided_by_actor='system:ttl_expiration',
                        decided_at_ms=?1,updated_at_ms=?1,version=version+1
                        WHERE status='pending' AND expires_at_ms<=?1
                        AND request_id IN (SELECT value FROM json_each(?2))
                        RETURNING *")?
                    .query_map(params![w.at, json!(due)], Approval::row)?
                    .collect::<rusqlite::Result<Vec<_>>>()?;
                for r in &expired {
                    notify(w, r)?;
                }
                Ok(expired.len())
            })
            .await?;
        if !more {
            return Ok(count);
        }
    }
}
fn pending(req: &Approval, at: i64) -> Result<()> {
    if req.status == "expired" || req.status == "pending" && req.expires_at_ms <= at {
        return Err(Failure::new(
            Code::ApprovalExpired,
            "Approval request has expired.",
        ));
    }
    if req.status != "pending" {
        return Err(Failure::new(
            Code::ApprovalNotPending,
            "Approval request already settled.",
        ));
    }
    Ok(())
}
fn digest_mismatch() -> Failure {
    Failure::new(
        Code::ApprovalDigestMismatch,
        "Approval digest mismatch. Refresh and review again.",
    )
}
fn changed() -> Failure {
    Failure::new(
        Code::TargetAgentVersionConflict,
        "Execution environment changed. Refresh and review again.",
    )
}
fn digest<'a>(v: &'a Value, key: &str) -> Result<&'a str> {
    let s = token(text(v, key)?, key, 64)?;
    if s.len() != 64
        || !s
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    {
        return Err(Failure::invalid(format!(
            "{key} must be a lowercase SHA-256 digest."
        )));
    }
    Ok(s)
}
pub async fn cancel(app: &App, actor: &Actor, v: &Value) -> Result<Value> {
    let id = token(text(v, "request_id")?, "request_id", 64)?.to_owned();
    let sid = actor.session()?.0;
    let key = actor.key();
    let command = Command::new(
        actor,
        "agent_request:cancel",
        operation(v)?,
        &json!({ "request_id": id }),
    )?;
    sweep(&app.db).await?;
    command
        .run(&app.db, move |w| {
            let req = Approval::find(w, &id)?
                .filter(|r| r.requester_session_id == sid)
                .ok_or_else(|| Failure::missing("Approval not found."))?;
            pending(&req, w.at)?;
            let saved = w.query_row("UPDATE approval_request SET
                status='cancelled',decision_reason='cancelled_by_requester',decided_by_actor=?1,decided_at_ms=?2,
                updated_at_ms=?2,version=version+1 WHERE request_id=?3
                AND status='pending' AND version=?4 RETURNING *", params![key, w.at, id, req.version], Approval::row)?;
            notify(w, &saved)?;
            Ok(json!({ "request": saved.requester()? }))
        })
        .await
}

pub fn import_environment(db: &Connection, r: &Approval) -> Result<Environment> {
    if fingerprint(&r.original_payload) != r.original_payload_sha256 {
        return Err(digest_mismatch());
    }
    let e = Environment::find(db, r.target_agent_id.ok_or_else(changed)?)?
        .filter(|e| {
            e.status == "active"
                && e.wakeup_mode == "sdk_driver"
                && Some(e.version) == r.target_agent_version_at_submit
        })
        .ok_or_else(changed)?;
    let owner = native_owner(
        db,
        &e.host().ok_or_else(changed)?,
        text(&r.original_payload, "external_session_id")?,
        now(),
    )?;
    let review = &r.original_payload["binding"];
    if let Some(s) = owner {
        let parent = Environment::get(db, s.agent_id)?;
        if !s.discoverable
            || s.external_session_id.is_some()
            || parent.status != "active"
            || parent.wakeup_mode != "pull_only"
            || review["binding"] != "enrolled"
            || review["session"] != Kind::Session.reference(s.session_id, &s.name)
        {
            return Err(Failure::conflict(
                "原生对话已绑定、存在冲突或身份发生变化，请核实并重新申请。",
            ));
        }
    } else if review["binding"] != "new" {
        return Err(changed());
    }
    Ok(e)
}
fn verify_import(db: &Connection, r: &Approval, review: &Value, fp: &Value) -> Result<Environment> {
    if fp["expected_final_sha256"] != fp["final_payload_sha256"] {
        return Err(digest_mismatch());
    }
    if fp["refresh_models_after_approve"] == true {
        return Err(Failure::invalid("Imports cannot refresh model catalogues."));
    }
    if review.as_object().is_none_or(|map| {
        map.keys().any(|k| {
            !matches!(
                k.as_str(),
                "name"
                    | "workspace_root"
                    | "workspace_revision"
                    | "adopt_session_id"
                    | "discoverable"
                    | "runtime_config"
                    | "model"
            )
        })
    }) {
        return Err(Failure::invalid(
            "Import review cannot change the environment or native ID.",
        ));
    }
    if review["discoverable"] != true {
        return Err(Failure::invalid(
            "Confirm that the collaborator may be discovered before approval.",
        ));
    }
    name(text(review, "name")?, "name", 128)?;
    digest(review, "workspace_revision")?;
    bounded(text(review, "workspace_root")?, "workspace_root", 4096)?;
    let expected = &r.original_payload["binding"]["session"];
    if !expected.is_null() && !r.requested_projects()?.is_empty() {
        return Err(Failure::conflict("已有身份不能经导入申请修改项目。"));
    }
    if review["adopt_session_id"] != expected["id"]
        || !expected.is_null() && review["name"] != expected["name"]
    {
        return Err(Failure::conflict("Confirm the exact enrolled identity."));
    }
    if !review["runtime_config"].is_null() && !review["runtime_config"].is_object() {
        return Err(Failure::invalid("Invalid runtime_config."));
    }
    if fp["expected_target_agent_version"].as_i64() != r.target_agent_version_at_submit {
        return Err(changed());
    }
    import_environment(db, r)
}
pub(crate) fn final_register(raw: &Value) -> Result<Value> {
    let mut v = raw.clone();
    if !v.is_object() {
        return Err(Failure::invalid("Expected a registration payload."));
    }
    let driver = text(raw, "driver_kind")?;
    if matches!(driver, "none" | "http_push") || !raw["mcp_callback"].is_object() {
        return Err(Failure::invalid(
            "Approved environment requires a managed driver and MCP callback.",
        ));
    }
    v["wakeup_mode"] = "sdk_driver".into();
    v["description"] = description(raw["description"].as_str().unwrap_or_default())?.into();
    if let Some(cfg) = v["driver_config"].as_object_mut() {
        cfg.insert("driver_kind".into(), driver.into());
    }
    let definition = Definition::parse(&v)?;
    let mut approved = normalized_definition(definition);
    for item in approved["workspaces"].as_array_mut().into_iter().flatten() {
        if let Some(o) = item.as_object_mut() {
            o.remove("is_default");
        }
    }
    Ok(approved)
}
pub(crate) fn final_workspace(e: &Environment, raw: &Value) -> Result<Value> {
    if !raw.as_object().is_some_and(|o| {
        o.keys().all(|k| {
            matches!(
                k.as_str(),
                "workspace_name" | "workspace_path" | "workspace_description"
            )
        })
    }) {
        return Err(Failure::invalid("Unexpected workspace approval fields."));
    }
    let item = workspace_draft(
        &json!({
            "name": raw["workspace_name"],
            "path": raw["workspace_path"],
            "description": raw["workspace_description"]
        }),
        e.transport_kind == "ssh_process",
    )?;
    if !item["path"].is_string() {
        return Err(Failure::invalid("Approval requires a concrete workspace path."));
    }
    Ok(json!({
        "workspace_name": item["name"],
        "workspace_description": item["description"],
        "workspace_path": item["path"]
    }))
}
fn approve(
    w: &mut Write<'_>,
    app: &App,
    req: Approval,
    key: &str,
    review: &Value,
    fp: &Value,
    verified: Option<crate::registry::native::Verified>,
) -> Result<Value> {
    if fingerprint(&req.original_payload) != req.original_payload_sha256
        || fp["expected_original_sha256"] != req.original_payload_sha256
    {
        return Err(digest_mismatch());
    }
    let opt = &app.settings.options;
    let matches = |value: &Value| {
        fp["expected_final_sha256"] == fp["final_payload_sha256"]
            || fp["expected_final_sha256"] == fingerprint(value)
    };
    let mut publication = None;
    let (payload, env) = match req.kind.as_str() {
        "register_agent" => {
            let normalized = final_register(review)?;
            if !matches(&normalized) {
                return Err(digest_mismatch());
            }
            let e = environments::register(w, opt, &normalized)?;
            (normalized, e)
        }
        "import_conversation" => {
            let e = verify_import(w, &req, review, fp)?;
            let checked = verified.ok_or_else(changed)?;
            let (s, _) = checked.publish(w, app, &e, review, req.requested_projects()?)?;
            publication = Some(s);
            (review.clone(), e)
        }
        "add_workspace" => {
            let e = Environment::get(
                w,
                req.target_agent_id
                    .ok_or_else(|| Failure::conflict("Missing target environment."))?,
            )?;
            if e.status != "active" {
                return Err(Failure::conflict("Target environment disabled."));
            }
            if fp["expected_target_agent_version"]
                .as_i64()
                .or(req.target_agent_version_at_submit)
                .is_some_and(|v| v != e.version)
            {
                return Err(changed());
            }
            if req.original_payload["session_creation"].is_object() {
                if fp["final_payload_sha256"] != req.original_payload_sha256
                    || fp["expected_final_sha256"] != req.original_payload_sha256
                {
                    return Err(digest_mismatch());
                }
                if !w.query_row(
                    "SELECT EXISTS(SELECT 1 FROM agent_session s
                        JOIN registered_agent a USING(agent_id) WHERE s.session_id=?
                        AND s.agent_id=? AND s.status='active' AND a.status='active')",
                    params![req.requester_session_id, req.requester_agent_id],
                    |r| r.get::<_, bool>(0),
                )? {
                    return Err(Failure::conflict("Requester no longer active."));
                }
                let (updated, session) = super::creation::approve(w, app, &req, &e)?;
                publication = Some(session);
                (req.original_payload.clone(), updated)
            } else {
                let normalized = final_workspace(&e, review)?;
                if !matches(&normalized) {
                    return Err(digest_mismatch());
                }
                let ws = json!({
                    "name": normalized["workspace_name"],
                    "path": normalized["workspace_path"],
                    "description": normalized["workspace_description"]
                });
                let saved = environments::append(w, opt, &e, &[ws])?;
                (normalized, saved)
            }
        }
        _ => return Err(Failure::store("Invalid approval kind.")),
    };
    let row = w.query_row(
        "UPDATE approval_request SET
            status='approved',final_payload_json=?1,final_payload_sha256=?2,decision_reason=?3,decided_by_actor=?4,
            resulting_agent_id=?5,resulting_agent_name_snapshot=?6,resulting_workspace_name=?7,decided_at_ms=?8,updated_at_ms=?8,version=version+1
            ,resulting_session_id=?11,resulting_session_name_snapshot=?12
            WHERE request_id=?9 AND status='pending' AND version=?10
            RETURNING *",
        params![
            canonical(&payload),
            fingerprint(&payload),
            fp["decision_reason"].as_str(),
            key,
            env.agent_id,
            env.name,
            payload["workspace_name"].as_str(),
            w.at,
            req.request_id,
            req.version,
            publication.as_ref().map(|s| s.session_id),
            publication.as_ref().map(|s| &s.name)
        ],
        Approval::row,
    )?;
    notify(w, &row)?;
    if fp["refresh_models_after_approve"] == true && req.kind == "register_agent" {
        w.notify(Signal::RefreshModels(env.agent_id));
    }
    Ok(json!({ "agent_detail": env.detail(None), "approval": row.operator(w)? }))
}

pub async fn control_decision(app: &App, actor: &Actor, id: &str, v: &Value, accept: bool) -> Result<Value> {
    actor.control()?;
    let id = token(id, "request_id", 64)?.to_string();
    let key = actor.key();
    let review = v["final_payload"].clone();
    let (cmd, fp) = if accept {
        let expected = digest(v, "expected_original_sha256")?;
        let checked = digest(v, "expected_final_sha256")?;
        let reason = v["decision_reason"]
            .as_str()
            .map(str::trim)
            .filter(|s| !s.is_empty());
        (
            "control_approval_approve",
            json!({
                "request_id": id,
                "decision_reason": reason,
                "expected_final_sha256": checked,
                "expected_original_sha256": expected,
                "expected_target_agent_version": v["expected_target_agent_version"],
                "final_payload_sha256": fingerprint(&review),
                "refresh_models_after_approve": v["refresh_models_after_approve"]==true
            }),
        )
    } else {
        let reason = bounded(text(v, "reason")?, "reason", 2000)?;
        (
            "control_approval_reject",
            json!({ "reason": reason, "request_id": id }),
        )
    };
    let command = Command::new(actor, cmd, operation(v)?, &fp)?;
    sweep(&app.db).await?;
    let verified = if accept {
        let command = std::sync::Arc::new(command);
        if let Some(saved) = command.probe(&app.db).await? {
            return Ok(saved.public);
        }
        let (id, fp, review) = (id.clone(), fp.clone(), review.clone());
        let import = app
            .db
            .read(move |db| {
                let record = Approval::get(db, &id)?;
                if record.kind != "import_conversation" || record.status != "pending" {
                    return Ok(None);
                }
                pending(&record, now())?;
                if record.original_payload_sha256 != fp["expected_original_sha256"] {
                    return Err(digest_mismatch());
                }
                let e = verify_import(db, &record, &review, &fp)?;
                Ok(Some((
                    e,
                    text(&record.original_payload, "external_session_id")?.to_owned(),
                    review,
                )))
            })
            .await?;
        let evidence = if let Some((e, external, review)) = import {
            Some(crate::registry::native::verify(app, actor, &e, &external, &review).await?)
        } else {
            None
        };
        (command, evidence)
    } else {
        (std::sync::Arc::new(command), None)
    };
    let (command, evidence) = verified;
    let owner = app.clone();
    app.db
        .write(move |w| {
            command.commit(w, |w| {
                let req = Approval::get(w, &id)?;
                pending(&req, w.at)?;
                if accept {
                    return approve(w, &owner, req, &key, &review, &fp, evidence)
                        .map(crate::command::Receipt::public);
                }
                let row = w.query_row(
                    "UPDATE approval_request SET
                        status='rejected',decision_reason=?1,decided_by_actor=?2,decided_at_ms=?3,
                        updated_at_ms=?3,version=version+1 WHERE request_id=?4
                        AND status='pending' AND version=?5 RETURNING *",
                    params![text(&fp, "reason")?, key, w.at, id, req.version],
                    Approval::row,
                )?;
                notify(w, &row)?;
                Ok(crate::command::Receipt::public(
                    json!({ "approval": row.operator(w)? }),
                ))
            })
        })
        .await
        .map(|r| r.public)
}
