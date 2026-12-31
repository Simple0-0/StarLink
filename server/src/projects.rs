use crate::{
    error::{Failure, Result},
    signals::Signal,
    store::Write,
};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use starlink_domain::wire::Kind;

#[derive(Clone, Copy)]
pub enum Item {
    Session,
    Chat,
}
impl Item {
    pub fn column(self) -> &'static str {
        match self {
            Self::Session => "session_id",
            Self::Chat => "chat_id",
        }
    }
}

pub fn ids(v: &Value) -> Result<Vec<i64>> {
    if v.is_null() {
        return Ok(Vec::new());
    }
    let mut ids = v
        .as_array()
        .ok_or_else(|| Failure::invalid("Project IDs must be an array."))?
        .iter()
        .map(|s| {
            let s = s
                .as_str()
                .ok_or_else(|| Failure::invalid("Invalid project ID."))?;
            let id = Kind::Project.parse(s)?;
            if s != Kind::Project.id(id) {
                return Err(Failure::invalid("Expected a canonical project ID."));
            }
            Ok(id)
        })
        .collect::<Result<Vec<_>>>()?;
    ids.sort_unstable();
    ids.dedup();
    Ok(ids)
}

#[derive(Default)]
pub struct Delta {
    pub add: Vec<i64>,
    pub remove: Vec<i64>,
}
impl Delta {
    pub fn parse(v: &Value) -> Result<Self> {
        let add = ids(&v["add_project_ids"])?;
        let remove = ids(&v["remove_project_ids"])?;
        if add.iter().any(|i| remove.binary_search(i).is_ok()) {
            return Err(Failure::invalid("The same project cannot be added and removed."));
        }
        Ok(Self { add, remove })
    }
    pub fn empty(&self) -> bool {
        self.add.is_empty() && self.remove.is_empty()
    }
    pub fn fingerprint(&self, v: &mut Value) {
        if !self.empty() {
            v["add_project_ids"] = json!(self.add);
            v["remove_project_ids"] = json!(self.remove);
        }
    }
    pub fn apply(&self, w: &mut Write<'_>, kind: Item, ids: &[i64]) -> Result<bool> {
        if self.empty() || ids.is_empty() {
            return Ok(false);
        }
        require_projects(w, self.add.iter().chain(&self.remove).copied())?;
        let column = kind.column();
        let delete = format!(
            "DELETE FROM control_project_item WHERE {column}=?
            AND project_id=?"
        );
        let add = format!(
            "INSERT INTO control_project_item({column},project_id) VALUES(?,?)
            ON CONFLICT({column},project_id) WHERE {column} IS NOT NULL DO NOTHING"
        );
        let mut changed = false;
        for &id in ids {
            for project in &self.remove {
                if w.prepare_cached(&delete)?.execute(params![id, project])? != 1 {
                    return Err(Failure::conflict("所选对象的项目归属已变化，请刷新后重试。"));
                }
                changed = true;
            }
            for project in &self.add {
                changed |= w.prepare_cached(&add)?.execute(params![id, project])? > 0;
            }
        }
        if changed {
            match (kind, ids) {
                (Item::Chat, [chat]) => w.notify(Signal::ChatProject(*chat)),
                _ => w.notify(Signal::Projects),
            }
        }
        Ok(changed)
    }
}

pub fn require_projects(db: &Connection, ids: impl IntoIterator<Item = i64>) -> Result<()> {
    for id in ids {
        if !db
            .prepare_cached(
                "SELECT EXISTS(SELECT 1 FROM control_project
                WHERE project_id=?)",
            )?
            .query_row([id], |r| r.get::<_, bool>(0))?
        {
            return Err(Failure::missing("Project not found."));
        }
    }
    Ok(())
}
pub fn affiliations(db: &Connection, kind: Item, id: i64) -> Result<Value> {
    let query = format!(
        "SELECT project_id,name FROM control_project_item i
        JOIN control_project USING(project_id) WHERE i.{}=?
        ORDER BY name_key,project_id",
        kind.column()
    );
    let rows = db
        .prepare_cached(&query)?
        .query_map([id], |r| {
            Ok(Kind::Project.reference(r.get(0)?, &r.get::<_, String>(1)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(rows.into())
}

use crate::{
    App,
    auth::Actor,
    chat::{operation, qualify, text},
    command::{Command, Receipt},
    store::{
        Db,
        records::{Chat, Member},
    },
};
use rusqlite::OptionalExtension;
use starlink_domain::wire::{fold, name, now};

pub(crate) fn canonical_id(kind: Kind, s: &str) -> Result<i64> {
    let value = kind.parse(s)?;
    if kind.id(value) != s {
        return Err(Failure::invalid("Expected a canonical typed ID."));
    }
    Ok(value)
}
pub fn public(ids: &[i64]) -> Value {
    json!(ids.iter().map(|&i| Kind::Project.id(i)).collect::<Vec<_>>())
}
pub fn attach_ids(fp: &mut Value, ids: &[i64]) {
    if !ids.is_empty() {
        fp["project_ids"] = public(ids);
    }
}

pub async fn list(db: &Db, actor: &Actor, args: &Value) -> Result<Value> {
    let limit = args["limit"].as_i64().unwrap_or(50);
    if !(1..=200).contains(&limit) {
        return Err(Failure::invalid("limit must be between 1 and 200."));
    }
    let after = args["after_id"]
        .as_str()
        .map(|s| canonical_id(Kind::Project, s))
        .transpose()?
        .unwrap_or_default();
    let needle = fold(args["keyword"].as_str().unwrap_or_default().trim());
    let actor = actor.clone();
    db.read(move |db| {
        actor.recheck(db, now())?;
        let mut rows = db
            .prepare_cached(
                "SELECT project_id,name FROM control_project
                WHERE project_id>? AND instr(name_key,?)>0
                ORDER BY project_id LIMIT ?",
            )?
            .query_map(params![after, needle, limit + 1], |r| {
                Ok(Kind::Project.reference(r.get(0)?, &r.get::<_, String>(1)?))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let more = rows.len() > limit as usize;
        rows.truncate(limit as usize);
        Ok(json!({ "projects": rows, "next_after_id": rows.last().filter(|_|more).map(|r|&r["id"]) }))
    })
    .await
}

pub async fn update_chat(db: &Db, actor: &Actor, args: &Value) -> Result<Value> {
    let delta = Delta::parse(args)?;
    if delta.empty() {
        return Err(Failure::invalid("Specify add_project_ids or remove_project_ids."));
    }
    let mut fp = json!({ "chat": args["chat"] });
    delta.fingerprint(&mut fp);
    let c = Command::new(actor, "chat_manage:update_projects", operation(args)?, &fp)?;
    let actor = actor.clone();
    c.run(db, move |w| {
        let (chat, m) = qualify(w, &actor, &fp["chat"], false)?;
        if m.role
            != if chat.chat_kind == "direct" {
                "peer"
            } else {
                "owner"
            }
        {
            return Err(Failure::denied(
                "Only a current direct peer or the current group owner can change chat projects.",
            ));
        }
        Ok(json!({ "changed": delta.apply(w,Item::Chat,&[chat.chat_id])? }))
    })
    .await
}

fn directory(db: &Connection, direct: bool) -> Result<Value> {
    let rows = db
        .prepare_cached(
            "SELECT p.project_id,p.name,p.version,count(i.session_id),count(c.chat_id)
            FROM control_project p LEFT JOIN control_project_item i USING(project_id)
            LEFT JOIN chat c ON c.chat_id=i.chat_id AND c.status IN ('active','closed')
            AND (? OR c.chat_kind='group') GROUP BY p.project_id
            ORDER BY p.name_key,p.project_id",
        )?
        .query_map([direct], |r| {
            Ok(json!({
                "id": Kind::Project.id(r.get(0)?),
                "name": r.get::<_,
                String>(1)?,
                "version": r.get::<_,
                i64>(2)?,
                "session_count": r.get::<_,
                i64>(3)?,
                "chat_count": r.get::<_,
                i64>(4)?
            }))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let (s, s0): (i64, i64) = db.query_row(
        "SELECT count(*),count(*) FILTER(WHERE NOT EXISTS(SELECT 1
        FROM control_project_item i WHERE i.session_id=s.session_id))
        FROM agent_session s",
        [],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    let (c, c0): (i64, i64) = db.query_row(
        "SELECT count(*),count(*) FILTER(WHERE NOT EXISTS(SELECT 1
        FROM control_project_item i WHERE i.chat_id=c.chat_id))
        FROM chat c WHERE c.status IN ('active','closed')
        AND (? OR c.chat_kind='group')",
        [direct],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    Ok(json!({
        "projects": rows,
        "total": {"session_count":s,"chat_count":c},
        "unassigned": {"session_count":s0,"chat_count":c0}
    }))
}

#[derive(serde::Serialize, Clone)]
struct Selection {
    chat_ids: Vec<i64>,
    session_ids: Vec<i64>,
    members: Vec<(i64, i64)>,
}
impl Selection {
    fn parse(v: &Value) -> Result<Self> {
        let selection = |key: &str, kind: Kind| -> Result<Vec<i64>> {
            let mut ids = v[key]
                .as_array()
                .into_iter()
                .flatten()
                .map(|x| canonical_id(kind, x.as_str().unwrap_or("")))
                .collect::<Result<Vec<_>>>()?;
            ids.sort_unstable();
            ids.dedup();
            Ok(ids)
        };
        let chat_ids = selection("chat_ids", Kind::Chat)?;
        let session_ids = selection("session_ids", Kind::Session)?;
        let mut members = v["members"]
            .as_array()
            .into_iter()
            .flatten()
            .map(|x| {
                Ok((
                    canonical_id(Kind::Member, text(x, "member_id")?)?,
                    x["joined_after_sequence"]
                        .as_i64()
                        .filter(|&x| x > 0)
                        .ok_or_else(|| Failure::invalid("Invalid participation epoch."))?,
                ))
            })
            .collect::<Result<Vec<_>>>()?;
        members.sort_unstable();
        members.dedup();
        if !members.is_empty() && (chat_ids.len() != 1 || !session_ids.is_empty()) {
            return Err(Failure::invalid(
                "选择群成员时请只提交一个群聊，不能混入独立会话。",
            ));
        }
        if members.windows(2).any(|w| w[0].0 == w[1].0) {
            return Err(Failure::invalid("同一成员存在多个参与期。"));
        }
        Ok(Self {
            chat_ids,
            session_ids,
            members,
        })
    }
    fn check_chats(&self, db: &Connection, direct: bool) -> Result<()> {
        let n = db.query_row(
            "SELECT count(*) FROM chat WHERE status IN ('active','closed')
            AND (? OR chat_kind='group') AND chat_id IN(SELECT value
            FROM json_each(?))",
            params![direct, json!(self.chat_ids)],
            |r| r.get::<_, i64>(0),
        )?;
        if n as usize != self.chat_ids.len() {
            return Err(Failure::missing("所选对象不存在或不可见，请刷新目录。"));
        }
        Ok(())
    }
    fn apply(self, w: &mut Write<'_>, change: Delta, direct: bool) -> Result<()> {
        self.check_chats(w, direct)?;
        let mut sessions = self.session_ids;
        if !self.members.is_empty() {
            let c = Chat::get(w, self.chat_ids[0])?;
            if c.chat_kind != "group" {
                return Err(Failure::invalid("只有群聊可以同时选择成员会话。"));
            }
            if c.status != "active" {
                return Err(Failure::conflict("群聊已关闭，请刷新后重试。"));
            }
            for (id, epoch) in self.members {
                let m = Member::find(w, id)?
                    .filter(|m| {
                        m.chat_id == c.chat_id && m.status == "active" && m.joined_after_sequence == epoch
                    })
                    .ok_or_else(|| Failure::conflict("群成员已变化，请刷新并重新选择。"))?;
                sessions.push(m.session_id);
            }
        }
        let n = w.query_row(
            "SELECT count(*) FROM agent_session WHERE session_id IN (SELECT value
            FROM json_each(?))",
            [json!(sessions)],
            |r| r.get::<_, i64>(0),
        )?;
        if n as usize != sessions.len() {
            return Err(Failure::missing("所选对象不存在或不可见，请刷新目录。"));
        }
        change.apply(w, Item::Chat, &self.chat_ids)?;
        change.apply(w, Item::Session, &sessions)?;
        Ok(())
    }
}
pub async fn control(
    app: &App,
    actor: &Actor,
    method: &str,
    route: &str,
    path: &Value,
    v: &Value,
) -> Result<Value> {
    actor.control()?;
    let direct = !app.settings.options.hide_direct_chats_in_control_plane;
    if method == "get" {
        let caller = actor.clone();
        return app
            .db
            .read(move |db| {
                caller.recheck(db, now())?;
                directory(db, direct)
            })
            .await;
    }
    let op = operation(v)?;
    let receipt = if method == "post" {
        let selection = Selection::parse(v)?;
        let mut fp = json!(&selection);
        let create = !route.ends_with("/assign");
        let label = if create {
            Some(name(text(v, "name")?, "project.name", 64)?.to_owned())
        } else {
            None
        };
        let delta = Delta::parse(v)?;
        let command = if create {
            fp["name"] = json!(label);
            "control_project_create"
        } else {
            if (selection.chat_ids.is_empty() && selection.session_ids.is_empty()) || delta.empty() {
                return Err(Failure::invalid("请选择对象和项目。"));
            }
            if !selection.members.is_empty() && (!delta.remove.is_empty() || delta.add.len() != 1) {
                return Err(Failure::invalid("群成员与群聊只能同时加入一个项目。"));
            }
            fp["add"] = json!(delta.add);
            fp["remove"] = json!(delta.remove);
            "control_project_assign"
        };

        if !direct && !selection.chat_ids.is_empty() {
            let filter = selection.clone();
            app.db.read(move |db| filter.check_chats(db, false)).await?;
        }
        Command::new(actor, command, op, &fp)?
            .issue(&app.db, move |w| {
                let out = if let Some(label) = label {
                    let id = w.allocate()?;
                    w.execute(
                        "INSERT INTO control_project(project_id,name,name_key) VALUES(?,?,?)",
                        params![id, label, fold(&label)],
                    )?;
                    selection.apply(
                        w,
                        Delta {
                            add: vec![id],
                            remove: vec![],
                        },
                        direct,
                    )?;
                    json!({ "project_id": Kind::Project.id(id) })
                } else {
                    selection.apply(w, delta, direct)?;
                    json!({})
                };
                w.notify(Signal::Projects);
                Ok(Receipt::public(out))
            })
            .await?
    } else {
        let id = canonical_id(Kind::Project, text(path, "project_id")?)?;
        let version = v["expected_version"]
            .as_i64()
            .filter(|v| *v >= 0)
            .ok_or_else(|| Failure::invalid("Expected a nonnegative version."))?;
        let mut fp = json!({ "project_id": id, "expected_version": version });
        let label = if method == "delete" {
            None
        } else {
            Some(name(text(v, "name")?, "project.name", 64)?.to_owned())
        };
        let command = if let Some(label) = &label {
            fp["name"] = label.clone().into();
            "control_project_rename"
        } else {
            "control_project_delete"
        };
        Command::new(actor, command, op, &fp)?
            .issue(&app.db, move |w| {
                let (old, current): (String, i64) = w
                    .query_row(
                        "SELECT name,version FROM control_project WHERE project_id=?",
                        [id],
                        |r| Ok((r.get(0)?, r.get(1)?)),
                    )
                    .optional()?
                    .ok_or_else(|| Failure::missing("Project not found."))?;
                if current != version {
                    return Err(Failure::conflict("项目已被其他操作修改，请刷新后重试。"));
                }
                if let Some(label) = label {
                    if label != old {
                        w.execute(
                            "UPDATE control_project SET name=?,name_key=?,version=version+1
                            WHERE project_id=?",
                            params![label, fold(&label), id],
                        )?;
                    }
                } else {
                    w.execute("DELETE FROM control_project WHERE project_id=?", [id])?;
                }
                w.notify(Signal::Projects);
                Ok(Receipt::public(json!({ "project_id": Kind::Project.id(id) })))
            })
            .await?
    };
    let mut out = receipt.public;
    out["replayed"] = receipt.replayed.into();
    Ok(out)
}
