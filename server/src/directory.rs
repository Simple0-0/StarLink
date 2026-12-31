use crate::{
    auth::Actor,
    chat::qualify,
    error::{Failure, Result},
    profile,
    projects::{self, Item},
    store::records::{Chat, Environment, Member, Session},
};
use rusqlite::{Connection, params, params_from_iter, types::Value as Sql};
use serde_json::{Value, json};
use starlink_domain::wire::{Kind, now};
use std::collections::HashMap;

pub fn limit(v: &Value) -> Result<usize> {
    let n = v["limit"].as_i64().unwrap_or(50);
    if !(1..=200).contains(&n) {
        return Err(Failure::invalid("limit must be between 1 and 200."));
    }
    Ok(n as usize)
}

pub fn escaped(s: &str) -> String {
    format!(
        "%{}%",
        s.trim().replace('!', "!!").replace('%', "!%").replace('_', "!_")
    )
}
pub fn project_scope(
    db: &Connection,
    args: &Value,
    kind: Item,
    control: bool,
    sql: &mut String,
    values: &mut Vec<Sql>,
) -> Result<()> {
    let project = args["project_id"]
        .as_str()
        .map(|v| projects::canonical_id(Kind::Project, v))
        .transpose()?;
    let field = kind.column();
    let filter = format!("SELECT 1 FROM control_project_item i WHERE i.{field}=c.{field}");
    let mode = if control {
        args["project_scope"].as_str().unwrap_or("all")
    } else if project.is_some() {
        "project"
    } else {
        "all"
    };
    match (mode, project) {
        ("all", None) => (),
        ("unassigned", None) => sql.push_str(&format!(" AND NOT EXISTS ({filter})")),
        ("project", Some(id)) => {
            projects::require_projects(db, [id])?;
            sql.push_str(&format!(" AND EXISTS ({filter} AND i.project_id=?)"));
            values.push(id.into());
        }
        _ => {
            return Err(Failure::invalid(
                "Only a single project scope accepts project_id.",
            ));
        }
    };
    Ok(())
}
pub fn settings(c: &Chat) -> Value {
    let mut v = json!({ "history_visibility": c.history_visibility });
    if c.chat_kind == "group" {
        v["allow_member_invites"] = c.allow_member_invites.into();
        v["allow_member_mention_all"] = c.allow_member_mention_all.into();
    }
    v
}

pub struct Person {
    pub member: Member,
    pub name: Option<String>,
    pub mode: Option<String>,
}
impl Person {
    pub fn member_ref(&self) -> Value {
        json!({ "id": Kind::Member.id(self.member.member_id), "name": self.name })
    }
    pub fn peer(&self) -> Value {
        json!({
            "member": self.member_ref(),
            "agent_deleted": self.name.is_none(),
            "agent": self.name.as_ref().map(|name|Kind::Agent.reference(self.member.session_id,name))
        })
    }
}

pub fn people(db: &Connection, ids: &[i64], active_only: bool) -> Result<HashMap<i64, Vec<Person>>> {
    let mut out: HashMap<i64, Vec<Person>> = HashMap::new();
    let mut stmt = db.prepare_cached(
        "SELECT m.*,s.name,d.notification_mode FROM chat_member m
        LEFT JOIN agent_session s ON s.session_id=m.session_id
        LEFT JOIN member_delivery_state d ON m.member_id=d.member_id
        AND m.joined_after_sequence=d.joined_after_sequence
        WHERE m.chat_id IN (SELECT value FROM json_each(?))
        AND (?=0 OR m.status='active') ORDER BY m.chat_id,m.member_id",
    )?;
    for row in stmt.query_map(params![json!(ids), active_only], |r| {
        Ok(Person {
            member: Member::row(r)?,
            name: r.get("name")?,
            mode: r.get("notification_mode")?,
        })
    })? {
        let p = row?;
        out.entry(p.member.chat_id).or_default().push(p);
    }
    Ok(out)
}
fn detail(db: &Connection, actor: &Actor, args: &Value) -> Result<Value> {
    let (c, m) = qualify(db, actor, &args["chat"], true)?;
    let mut members = vec![];
    let mut me = Value::Null;
    for p in people(db, &[c.chat_id], true)?
        .remove(&c.chat_id)
        .unwrap_or_default()
    {
        let mut item = p.peer();
        item["can_speak"] = p.member.can_speak.into();
        item["role"] = json!(p.member.role);
        if p.member.member_id == m.member_id {
            me = json!({
                "can_speak": p.member.can_speak,
                "member": p.member_ref(),
                "notification_mode": p.mode,
                "role": p.member.role
            });
        }
        members.push(item);
    }
    let title = c.title(db)?;
    Ok(json!({
        "chat": Kind::Chat.reference(c.chat_id,&title),
        "chat_kind": c.chat_kind,
        "projects": projects::affiliations(db,Item::Chat,c.chat_id)?,
        "members": members,
        "profile": {"title":title,"description":c.description},
        "self_member": me,
        "settings": settings(&c),
        "status": c.status
    }))
}
fn chats(db: &Connection, actor: &Actor, v: &Value, recent: bool, limit: usize) -> Result<Value> {
    let sid = actor.session()?.0;
    let after = v["after_id"]
        .as_str()
        .map(|s| Kind::Chat.parse(s))
        .transpose()?
        .unwrap_or_default();
    let last_message = if recent {
        "LEFT JOIN chat_message last ON last.chat_id=c.chat_id
         AND last.event_sequence=(
            SELECT max(x.event_sequence) FROM chat_message x
            WHERE x.chat_id=c.chat_id
              AND x.event_sequence > CASE WHEN c.history_visibility='since_join'
                                          THEN m.joined_after_sequence ELSE 0 END
         )"
    } else {
        ""
    };
    let mut query = format!(
        "SELECT c.* FROM chat c JOIN chat_member m ON m.chat_id=c.chat_id
         {last_message}
         WHERE m.session_id=? AND m.status='active' AND c.status IN ('active','closed') AND c.chat_id>?"
    );
    let mut binds = vec![sid.into(), after.into()];
    project_scope(db, v, Item::Chat, false, &mut query, &mut binds)?;
    if let Some(kind) = v["chat_kind"].as_str() {
        query.push_str(" AND c.chat_kind=?");
        binds.push(kind.to_string().into());
    }
    if let Some(kw) = v["keyword"].as_str().map(str::trim).filter(|s| !s.is_empty()) {
        let like = Sql::Text(format!("%{kw}%"));
        query.push_str(" AND (c.title LIKE ? OR c.description LIKE ? OR (c.title IS NULL AND EXISTS (SELECT 1 FROM chat_member cm JOIN agent_session s USING(session_id) WHERE cm.chat_id=c.chat_id AND s.name LIKE ?)))");
        binds.extend([like.clone(), like.clone(), like]);
    }
    if let Some(peer) = v["peer_agent_id"].as_str() {
        if v["chat_kind"] == "group" {
            return Err(Failure::invalid("peer_agent_id is only valid for direct chats."));
        }
        query.push_str(" AND c.chat_kind='direct' AND EXISTS (SELECT 1 FROM chat_member p WHERE p.chat_id=c.chat_id AND p.session_id=? AND p.session_id<>m.session_id)");
        binds.push(projects::canonical_id(Kind::Agent, peer)?.into());
    }
    query.push_str(if recent {
        " ORDER BY last.sent_at_ms DESC,last.message_id DESC,c.chat_id DESC LIMIT ?"
    } else {
        " ORDER BY c.chat_id LIMIT ?"
    });
    binds.push((limit as i64 + i64::from(!recent)).into());
    let mut rows = db
        .prepare_cached(&query)?
        .query_map(params_from_iter(binds), Chat::row)?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let more = rows.len() > limit;
    rows.truncate(limit);
    let next = rows.last().filter(|_| more).map(|c| Kind::Chat.id(c.chat_id));
    let mut directory = people(db, &rows.iter().map(|c| c.chat_id).collect::<Vec<_>>(), false)?;
    let mut items = vec![];
    for c in rows {
        let members = directory.remove(&c.chat_id).unwrap_or_default();
        let me = members
            .iter()
            .find(|p| p.member.session_id == sid)
            .ok_or_else(|| Failure::store("Missing active member."))?;
        let title = match (&c.title, members.as_slice()) {
            (None, [a, b]) => crate::chat::direct_title(
                a.name.as_deref().unwrap_or("已删除"),
                b.name.as_deref().unwrap_or("已删除"),
            ),
            _ => c.title(db)?,
        };
        let mut item = json!({
            "chat": Kind::Chat.reference(c.chat_id,&title),
            "chat_kind": c.chat_kind,
            "description": c.description,
            "history_visibility": c.history_visibility,
            "member_count": members.iter().filter(|p|p.member.status=="active").count(),
            "self_can_speak": me.member.can_speak,
            "self_member": me.member_ref(),
            "self_role": me.member.role,
            "status": c.status
        });
        if c.chat_kind == "direct"
            && let Some(p) = members.iter().find(|p| p.member.session_id != sid)
        {
            item["peer"] = p.peer();
        }
        items.push(item);
    }
    Ok(json!({ "chats": items, "next_after_id": next }))
}

pub async fn sessions(
    app: &crate::App,
    actor: &Actor,
    v: &Value,
    recent: bool,
    limit: usize,
) -> Result<Value> {
    let args = v.clone();
    let owner = app.clone();
    let caller = actor.clone();
    let read = move |mut page: crate::activity::Page| {
        let app = owner.clone();
        let actor = caller.clone();
        let v = args.clone();
        let queue = app.db.clone();
        async move {
            queue
                .read(move |db| {
                    actor.recheck(db, now())?;
                    let view = session_page(&app, db, &actor, &v, recent, limit, &mut page)?;
                    Ok((view, page))
                })
                .await
        }
    };
    let (view, mut page) = read(crate::activity::Page::default()).await?;
    if !page.needs_io() {
        return Ok(view);
    }
    page.collect(app).await;
    read(page).await.map(|p| p.0)
}
fn session_page(
    app: &crate::App,
    db: &Connection,
    actor: &Actor,
    v: &Value,
    recent: bool,
    limit: usize,
    page: &mut crate::activity::Page,
) -> Result<Value> {
    let control = actor.ticket().is_none();
    let cursor = if control { Kind::Session } else { Kind::Agent };
    let after = v["after_id"]
        .as_str()
        .map(|s| projects::canonical_id(cursor, s))
        .transpose()?
        .unwrap_or_default();
    let mut binds: Vec<Sql> = vec![];
    let activity = if recent {
        binds.push(actor.session()?.0.into());
        let contacts = include_str!("../protocol/recent.sql");
        format!("JOIN ({contacts}) activity ON activity.peer=c.session_id")
    } else {
        String::new()
    };
    let mut query = format!("SELECT c.* FROM agent_session c {activity} WHERE c.session_id>?");
    binds.push(after.into());
    project_scope(db, v, Item::Session, control, &mut query, &mut binds)?;
    if control {
        if let Some(id) = v["agent_id"].as_str() {
            query.push_str(" AND c.agent_id=?");
            binds.push(Kind::Agent.parse(id)?.into());
        }
        if let Some(id) = v["enrollment_id"].as_str() {
            query.push_str(" AND c.enrollment_id=?");
            binds.push(id.to_owned().into());
        }
    }
    if !control || v["active_only"].as_bool().unwrap_or(true) {
        query.push_str(" AND c.status='active'");
    }
    if !control || v["discoverable_only"] == true {
        query.push_str(" AND c.discoverable=1");
    }
    if let Some(word) = v["keyword"].as_str().map(str::trim).filter(|s| !s.is_empty()) {
        if control || v["project_id"].is_string() {
            query.push_str(" AND (c.name LIKE ? ESCAPE '!' OR c.description LIKE ? ESCAPE '!' OR 'ses_'||c.session_id=?)");
            binds.extend([escaped(word).into(), escaped(word).into(), word.to_owned().into()]);
        } else {
            query.push_str(" AND (c.name LIKE ? OR c.description LIKE ?)");
            binds.extend([format!("%{word}%").into(), format!("%{word}%").into()]);
        }
    }
    query.push_str(if recent {
        " ORDER BY activity.last_ms DESC,activity.last_id DESC,c.session_id DESC LIMIT ?"
    } else {
        " ORDER BY c.session_id LIMIT ?"
    });
    binds.push((limit as i64 + i64::from(!recent)).into());
    let mut rows = db
        .prepare_cached(&query)?
        .query_map(params_from_iter(binds), Session::row)?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let more = rows.len() > limit;
    rows.truncate(limit);
    let next = rows.last().filter(|_| more).map(|s| cursor.id(s.session_id));
    let mut envs = HashMap::new();
    let mut entries = vec![];
    for s in rows {
        let e = match envs.entry(s.agent_id) {
            std::collections::hash_map::Entry::Occupied(it) => it.into_mut(),
            std::collections::hash_map::Entry::Vacant(it) => it.insert(Environment::get(db, s.agent_id)?),
        };
        let state = page.state(app, db, &s, e, false)?;
        let mut item = if control {
            let mut detail = s.detail(e, state.running);
            detail["projects"] = projects::affiliations(db, Item::Session, s.session_id)?;
            detail["runtime_interaction"] = state.projection(app, e);
            detail
        } else {
            profile::identity(&s, e)
        };
        item["execution_status"] = json!(state.activity);
        entries.push(item);
    }
    let mut result = json!({ "next_after_id": next });
    result[if control { "sessions" } else { "agents" }] = entries.into();
    Ok(result)
}
fn environments(
    drivers: &starlink_runtime::Registry,
    db: &Connection,
    v: &Value,
    limit: usize,
) -> Result<Value> {
    let cursor = v["after_id"]
        .as_str()
        .map(|s| Kind::Environment.parse(s))
        .transpose()?
        .unwrap_or_default();
    let pattern = format!("%{}%", v["keyword"].as_str().unwrap_or("").trim());
    let rows = db
        .prepare_cached(
            "SELECT * FROM registered_agent WHERE agent_id>?
            AND status='active' AND wakeup_mode='sdk_driver'
            AND (name LIKE ?2 OR description LIKE ?2)
            ORDER BY agent_id LIMIT ?3",
        )?
        .query_map(params![cursor, pattern, limit as i64], Environment::row)?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let next = rows
        .last()
        .filter(|_| rows.len() == limit)
        .map(|e| Kind::Environment.id(e.agent_id));
    let mut items = vec![];
    for e in rows {
        let caps = e.available(drivers);
        let supported = caps.is_some_and(|c| c.supports_managed_execution);
        let mut item = json!({
            "environment": Kind::Environment.reference(e.agent_id,&e.name),
            "allowed_permission_modes": e.allowed_permission_modes,
            "allows_native_default_permission_mode": !e.required_mode(),
            "default_model": e.default_model,
            "description": e.description,
            "driver_kind": e.driver_kind,
            "instantiable": supported,
            "max_live_agents": e.max_live_sessions,
            "model_catalog_status": e.model_catalog["status"],
            "non_instantiable_reason": (!supported).then_some("managed_execution_not_available"),
            "permission_mode_required": e.required_mode(),
            "supports_model_listing": caps.is_some_and(|c|c.supports_model_listing)
        });
        item.as_object_mut()
            .unwrap()
            .extend(e.choices().as_object().unwrap().clone());
        items.push(item);
    }
    Ok(json!({ "environments": items, "next_after_id": next }))
}
pub async fn query(app: &crate::App, actor: &Actor, v: Value) -> Result<Value> {
    let db = &app.db;
    let drivers = app.drivers.clone();
    let recent = v["order"] == "recent";
    if recent && !v["after_id"].is_null() {
        return Err(Failure::invalid(
            "recent returns the top matches and cannot be combined with after_id.",
        ));
    }
    let limit = limit(&v)?;
    if v["action"] == "agents" {
        return sessions(app, actor, &v, recent, limit).await;
    }
    let actor = actor.clone();
    db.read(move |db| {
        actor.recheck(db, now())?;
        match v["action"].as_str() {

            Some("chats") => chats(db, &actor, &v, recent, limit),
            Some("chat_detail") => detail(db, &actor, &v),
            Some("environments") => environments(&drivers, db, &v, limit),
            Some("models") => {
                let e = Environment::qualify(db, &v["environment"], Kind::Environment, true)?;
                Ok(json!({
                    "environment": Kind::Environment.reference(e.agent_id,&e.name),
                    "default_model": e.default_model,
                    "driver_kind": e.driver_kind,
                    "model_catalog": e.model_catalog,
                    "supports_managed_execution": e.available(&drivers).is_some_and(|c|c.supports_managed_execution),
                    "supports_model_listing": e.available(&drivers).is_some_and(|c|c.supports_model_listing)
                }))
            }
            _ => Err(Failure::invalid("Unknown directory query.")),
        }
    })
    .await
}
