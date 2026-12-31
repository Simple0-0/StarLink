use crate::{
    auth::Actor,
    command::Command,
    error::{Failure, Result},
    projects::{Delta, Item, affiliations},
    signals::Signal,
    store::{
        Db,
        records::{Environment, Session},
    },
};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use starlink_domain::wire::{description, name, now, token, workspace};

pub fn identity(s: &Session, e: &Environment) -> Value {
    json!({
        "id": s.id().public(),
        "name": s.name,
        "role_description": s.description,
        "delivery_mode": e.delivery_mode()
    })
}
fn own(s: &Session, e: &Environment) -> Value {
    let mut profile = identity(s, e);
    profile["discoverable"] = s.discoverable.into();
    profile["workspace_root"] = json!(s.workspace_root);
    profile["model"] = json!(s.model);
    profile
}
pub fn get(db: &Connection, actor: &Actor) -> Result<Value> {
    actor.recheck(db, now())?;
    let s = Session::get(db, actor.session()?.0)?;
    let e = Environment::get(db, s.agent_id)?;
    let mut v = own(&s, &e);
    v["projects"] = affiliations(db, Item::Session, s.session_id)?;
    Ok(v)
}
pub async fn update(db: &Db, actor: &Actor, v: &Value) -> Result<Value> {
    let id = actor.session()?.0;
    if v.get("role_description").is_some_and(Value::is_null) {
        return Err(Failure::invalid("role_description must be a string."));
    }
    let mut fp = json!({});
    let delta = Delta::parse(v)?;
    let n = v
        .get("name")
        .map(|x| name(x.as_str().unwrap_or_default(), "name", 128).map(str::to_owned))
        .transpose()?;
    let desc = v
        .get("role_description")
        .map(|x| description(x.as_str().unwrap_or_default()))
        .transpose()?;
    if n.is_some() {
        fp["name"] = json!(n);
    }
    if desc.is_some() {
        fp["description"] = json!(desc);
    }
    for key in ["workspace_root", "model"] {
        if let Some(value) = v.get(key) {
            fp[key] = match value.as_str().filter(|v| !v.trim().is_empty()) {
                Some(s) if key == "workspace_root" => workspace(s, false)?.into(),
                Some(s) => token(s, key, 128)?.into(),
                _ => Value::Null,
            };
        }
    }
    delta.fingerprint(&mut fp);
    if fp == json!({}) {
        return Err(Failure::invalid("Supply a profile field or a project change."));
    }
    let cmd = Command::new(
        actor,
        "self_profile",
        v["operation_id"].as_str().unwrap_or_default(),
        &fp,
    )?;
    cmd.run(db, move |w| {
        let mut s = Session::get(w, id)?;
        let e = Environment::get(w, s.agent_id)?;
        if (fp.get("workspace_root").is_some() || fp.get("model").is_some()) && e.wakeup_mode != "pull_only" {
            return Err(Failure::denied("Only active_fetch Agents may self-report display workspace_root or model via self_profile."));
        }
        delta.apply(w, Item::Session, &[id])?;
        let before = own(&s, &e);
        if let Some(n) = n {
            s.name = n;
        }
        if let Some(d) = desc {
            s.description = d;
        }
        if let Some(x) = fp.get("workspace_root") {
            s.workspace_root = x.as_str().map(str::to_owned);
        }
        if let Some(x) = fp.get("model") {
            s.model = x.as_str().map(str::to_owned);
        }
        let after = own(&s, &e);
        if before != after {
            w.execute(
                "UPDATE agent_session SET
                    name=?,description=?,workspace_root=?,model=?,version=version+1,updated_at_ms=max(updated_at_ms,?)
                    WHERE session_id=?",
                params![s.name, s.description, s.workspace_root, s.model, w.at, id],
            )?;
            w.notify(Signal::Directory);
        }
        Ok(after)
    })
    .await
}

pub fn pending(s: &Session, e: &Environment) -> Option<Value> {
    let identity = identity(s, e);
    let digest = starlink_domain::wire::fingerprint(&identity);
    (s.presented_identity_sha256.as_ref() != Some(&digest))
        .then(|| json!({ "identity": identity, "first": s.presented_identity_sha256.is_none() }))
}
pub fn introduction(s: &Session, snapshot: &Value) -> Value {
    let mut context = json!({ "identity": snapshot["identity"] });
    if snapshot["first"] == true && !s.initial_prompt.is_empty() {
        context["initial_prompt"] = json!(s.initial_prompt);
    }
    context
}
pub fn record(db: &crate::store::Write<'_>, s: &Session, snapshot: &Value) -> Result<()> {
    let digest = starlink_domain::wire::fingerprint(&snapshot["identity"]);
    let changed = db.execute(
        "UPDATE agent_session SET presented_identity_sha256=?
            WHERE session_id=? AND version=? AND presented_identity_sha256 IS ?",
        params![digest, s.session_id, s.version, s.presented_identity_sha256],
    )?;
    if changed != 1 {
        return Err(Failure::conflict("Profile changed during introduction."));
    }
    Ok(())
}
pub fn present(w: &crate::store::Write<'_>, s: &Session, e: &Environment, out: &mut Value) -> Result<()> {
    if e.wakeup_mode == "pull_only"
        && let Some(snapshot) = pending(s, e)
    {
        record(w, s, &snapshot)?;
        out["agent_context"] = introduction(s, &snapshot);
    }
    Ok(())
}
