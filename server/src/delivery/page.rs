use crate::{
    error::{Failure, Result},
    messages::{self, first_visible, window::Window},
    profile,
    store::records::{Approval, Chat, Dispatch, Environment, Invitation, Member, Message, Session},
};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    wire::{Kind, sanitized},
};
use starlink_runtime::{Source, Timing};
use std::fmt::Write;

const WINDOW: usize = 20;
const SOFT: usize = 200_000;
const HARD: usize = 262_144;

pub(super) struct Frozen {
    pub origin: i64,
    pub end: i64,
    pub frozen_end: i64,
    pub index: i64,
    pub total: Option<i64>,
    pub more: bool,
    pub ids: Vec<i64>,
    pub later: bool,
}
impl Frozen {
    pub fn from_task(task: &Dispatch) -> Result<Self> {
        let fail = || Failure::store("Incomplete frozen message page.");
        let ids: Vec<i64> = serde_json::from_value(task.frozen_message_ids.clone().ok_or_else(fail)?)?;
        if ids.is_empty() {
            return Err(fail());
        }
        Ok(Self {
            origin: task.batch_origin_sequence.ok_or_else(fail)?,
            end: task.batch_end_sequence.ok_or_else(fail)?,
            frozen_end: task.frozen_end_sequence.ok_or_else(fail)?,
            index: task.frozen_page_index.unwrap_or(1),
            total: task.frozen_total_pages,
            more: task.frozen_has_more_pages,
            ids,
            later: task.delivery_timing == "later",
        })
    }
    pub fn wire(&self) -> Value {
        if let Some(total) = self.total.filter(|t| *t > 1) {
            json!({ "current": self.index, "total": total })
        } else if self.total.is_none() && self.more {
            json!({ "current": self.index, "has_more": true })
        } else if self.total.is_none() && self.index > 1 {
            json!({ "current": self.index, "total": self.index })
        } else {
            Value::Null
        }
    }
}

pub(super) struct Payload {
    pub envelope: Value,
    pub proof: String,
    pub prompt: String,
    pub opening: Option<Value>,
    pub page: Option<Frozen>,
    pub title: Option<String>,
    pub visibility: Option<String>,
    pub timing: Timing,
}

fn quote(s: &str) -> String {
    let normalized = s.replace("\r\n", "\n").replace(
        [
            '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}', '\u{2029}',
        ],
        "\n",
    );
    if normalized.is_empty() {
        return ">".into();
    }
    normalized
        .split_terminator('\n')
        .map(|line| {
            if line.is_empty() {
                ">".into()
            } else {
                format!("> {line}")
            }
        })
        .collect::<Vec<_>>()
        .join("\n")
}
fn string<'a>(v: &'a Value, k: &str) -> &'a str {
    v[k].as_str().unwrap_or_default()
}
fn introduction(context: &Value) -> String {
    let agent = &context["identity"];
    let mut s = format!(
        "[你的协作身份]\nID: {}\n名称: {}\n接收方式: {}\n职责描述:\n{}",
        string(agent, "id"),
        string(agent, "name"),
        string(agent, "delivery_mode"),
        quote(string(agent, "role_description"))
    );
    if let Some(initial) = context["initial_prompt"].as_str() {
        let _ = write!(s, "\n\n[初始化内容]\n{}", quote(initial));
    }
    s.push_str("\n\n");
    s
}

fn message_lines(m: &Value) -> String {
    let time = string(m, "sent_at").get(11..19).unwrap_or_default();
    let mut s = format!(
        "[{time}] {} (id: {}) [message_id: {}]",
        sanitized(string(&m["sender"], "name")),
        string(&m["sender"], "id"),
        string(m, "message_id")
    );
    if let Some(re) = m.get("reply_to") {
        let id = string(re, "message_id");
        if re["readable"] == true {
            let _ = write!(
                s,
                "\n[回复] {} (id: {}) [message_id: {id}]",
                sanitized(string(&re["sender"], "name")),
                string(&re["sender"], "id")
            );
        } else {
            let _ = write!(s, "\n[回复] [不可见历史消息 message_id: {id}]");
        }
    }
    let content = string(m, "content");
    if !content.is_empty() {
        s.push('\n');
        s.push_str(&quote(content));
    }
    for a in m["attachments"].as_array().into_iter().flatten() {
        let n = a["byte_size"].as_u64().unwrap_or(0);
        let size = if n < 1024 {
            format!("{n} B")
        } else if n < 1024 * 1024 {
            format!("{:.1} KB", n as f64 / 1024.)
        } else {
            format!("{:.1} MB", n as f64 / 1048576.)
        };
        let _ = write!(
            s,
            "\n[附件] {} (id: {}, {}, {size})",
            sanitized(string(a, "filename")),
            string(a, "attachment_id"),
            sanitized(string(a, "mime_type"))
        );
    }
    s
}

fn take(lines: &[String], prefix: usize, index: i64) -> usize {
    let mut used = prefix + format!(" [第 {index} 页 · 仍有更多待投递消息]").chars().count();
    for (i, line) in lines.iter().enumerate() {
        used += 2 + line.chars().count();
        if used > SOFT && i != 0 {
            return i;
        }
    }
    lines.len()
}

fn message_body(
    db: &Connection,
    task: &Dispatch,
    c: &Chat,
    m: &Member,
    floor: i64,
    projection: &mut Payload,
) -> Result<bool> {
    let title = c.title(db)?;
    let reference = Kind::Chat.reference(c.chat_id, &title);
    let label = if c.chat_kind == "direct" {
        "单聊"
    } else {
        "群聊"
    };
    let header = format!(
        "[{label}] {} (chat_id: {})",
        sanitized(&title),
        Kind::Chat.id(c.chat_id)
    );
    let minimum = first_visible(c, m);
    let batch_end = task
        .batch_end_sequence
        .or(task.through_sequence)
        .ok_or_else(|| Failure::store("Missing batch end."))?;
    let frozen = task.frozen_message_ids.is_some();
    let (rows, more) = if let Some(ids) = &task.frozen_message_ids {
        let rows = db
            .prepare_cached(
                "SELECT * FROM chat_message WHERE chat_id=?
                AND message_id IN (SELECT value FROM json_each(?))
                ORDER BY event_sequence",
            )?
            .query_map(params![c.chat_id, ids], Message::row)?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        if rows
            .iter()
            .any(|msg| msg.sender_member_id == m.member_id || msg.event_sequence < minimum)
            || json!(rows.iter().map(|m| m.message_id).collect::<Vec<_>>()) != *ids
        {
            return Err(Failure::store("Frozen message set or membership drifted."));
        }
        (rows, task.frozen_has_more_pages)
    } else {
        if batch_end <= floor {
            return Ok(false);
        }
        let mut window = Window::new(c.chat_id, minimum);
        window.condition("event_sequence<=?", batch_end);
        window.for_recipient(m, true, &[]);
        window.page(db, None, Some(floor), WINDOW)?
    };
    if rows.is_empty() {
        return Ok(false);
    }
    let mut views = messages::views(db, &rows, minimum, false)?;
    let lines: Vec<_> = views.iter().map(message_lines).collect();
    let page = if frozen {
        Frozen::from_task(task)?
    } else {
        let index = task.frozen_page_index.unwrap_or(1);
        let start = header.chars().count();
        let len = take(&lines, start + projection.prompt.chars().count(), index);
        let total = if let Some(total) = task.frozen_total_pages {
            Some(total.max(index))
        } else if more {
            None
        } else {
            let mut count = index;
            let mut i = len;
            while i < lines.len() {
                count += 1;
                i += take(&lines[i..], start, count);
            }
            Some(count)
        };
        Frozen {
            origin: task.batch_origin_sequence.unwrap_or(rows[0].event_sequence),
            end: batch_end,
            frozen_end: rows[len - 1].event_sequence,
            index,
            total,
            more: more || len < rows.len(),
            ids: rows[..len].iter().map(|r| r.message_id).collect(),
            later: task.delivery_timing == "later" || rows.iter().any(|r| r.delivery_timing == "later"),
        }
    };
    let out = &mut projection.envelope;
    views.truncate(page.ids.len());
    out["chat"] = reference;
    out["chat_kind"] = c.chat_kind.clone().into();
    out["event"] = "chat_messages_delivered".into();
    out["messages"] = views.into();
    projection.prompt.push_str(&header);
    let pagination = page.wire();
    if !pagination.is_null() {
        let suffix = if let Some(total) = pagination["total"].as_i64() {
            format!(" [第 {}/{total} 页]", page.index)
        } else {
            format!(" [第 {} 页 · 仍有更多待投递消息]", page.index)
        };
        projection.prompt.push_str(&suffix);
        out["page"] = pagination;
    }
    for line in &lines[..page.ids.len()] {
        projection.prompt.push_str("\n\n");
        projection.prompt.push_str(line);
    }
    projection.timing = if page.later { Timing::Later } else { Timing::Next };
    projection.title = Some(title);
    projection.visibility = Some(c.history_visibility.clone());
    projection.page = Some(page);
    Ok(true)
}

pub fn invitation_body(c: &Chat, title: &str, i: &Invitation, prompt: &mut String, envelope: &mut Value) {
    let mut chat = Kind::Chat.reference(c.chat_id, title);
    chat["chat_kind"] = json!(c.chat_kind);
    let inviter = Kind::Member.reference(i.inviter_member_id, &i.inviter_name);
    let id = Kind::Invitation.id(i.invitation_id);
    let mut invite = json!({
        "invitation_id": id,
        "inviter": inviter,
        "suggested_notification_mode": i.suggested_notification_mode
    });
    let _ = write!(
        prompt,
        "[群聊邀请] {} (chat_id: {})\n邀请人: {} (id: {})\ninvitation_id: {id} | 建议通知模式: {}",
        sanitized(title),
        Kind::Chat.id(c.chat_id),
        sanitized(&i.inviter_name),
        Kind::Member.id(i.inviter_member_id),
        i.suggested_notification_mode
    );
    for (heading, text) in [
        ("群简介", &c.description),
        ("邀请附言", &i.invite_message),
        ("群职责参考", &i.member_prompt),
    ] {
        if !text.is_empty() {
            let _ = write!(prompt, "\n[{heading}]\n{}", quote(text));
        }
    }
    prompt.push_str(
        "\n请调用 `group_membership` 处理此邀请（`action='accept_invite'` 或 `'reject_invite'`）。",
    );
    if !c.description.is_empty() {
        chat["description"] = json!(c.description);
    }
    if !i.invite_message.is_empty() {
        invite["invite_message"] = json!(i.invite_message);
    }
    if !i.member_prompt.is_empty() {
        invite["member_prompt"] = json!(i.member_prompt);
    }
    envelope["event"] = "group_invitation_received".into();
    envelope["chat"] = chat;
    envelope["invitation"] = invite;
}

fn approval_body(r: &Approval, prompt: &mut String, envelope: &mut Value) -> Result<()> {
    let view = r.requester()?;
    let _ = write!(
        prompt,
        "[审批结果] {} (request_id: {}) -> {}\n申请项: {}",
        r.kind,
        r.request_id,
        r.status,
        sanitized(&r.display_name)
    );
    if let Some(e) = view.get("resulting_environment") {
        let _ = write!(
            prompt,
            "\n生效执行环境: {} (id: {})",
            sanitized(string(e, "name")),
            string(e, "id")
        );
    }
    if let Some(a) = view.get("resulting_agent") {
        let action = if r.kind == "import_conversation" {
            "已接入"
        } else {
            "已自动创建"
        };
        let _ = write!(
            prompt,
            "\n{action} Agent {} (id: {})",
            sanitized(string(a, "name")),
            string(a, "id")
        );
    }
    if let Some(w) = &r.resulting_workspace_name {
        let _ = write!(prompt, "\n新增共享工作区: {}", sanitized(w));
    }
    if let Some(summary) = view.get("final_summary") {
        if r.kind == "register_agent" {
            let names = summary["workspaces"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|v| sanitized(string(v, "name")))
                .collect::<Vec<_>>();
            let _ = write!(
                prompt,
                "\n批准配置摘要: driver={} | max_live_agents={} | allowed_permission_modes={} | workspaces={:?}",
                string(summary, "driver_kind"),
                summary["max_live_agents"],
                summary["allowed_permission_modes"],
                names
            );
        } else if let Some(d) = summary["workspace_description"]
            .as_str()
            .filter(|d| !d.is_empty())
        {
            let _ = write!(prompt, "\n[工作区说明]\n{}", quote(d));
        }
    }
    if let Some(r) = &r.decision_reason {
        let _ = write!(prompt, "\n[审批说明]\n{}", quote(r));
    }
    envelope["request"] = view;
    envelope["event"] = "approval_request_settled".into();
    Ok(())
}
pub fn source(task: &Dispatch) -> Result<Source<'_>> {
    match (
        task.delivery_kind.as_str(),
        task.chat_id,
        task.approval_request_id.as_deref(),
    ) {
        ("chat_messages", Some(id), None) => Ok(Source::Messages(id)),
        ("group_invitation", Some(id), None) => Ok(Source::Invitation(id)),
        ("approval_result", None, Some(id)) => Ok(Source::Approval(id)),
        _ => Err(Failure::store("Invalid dispatch source.")),
    }
}

pub fn snapshot(task: &Dispatch, s: &Session, e: &Environment) -> Result<Option<Value>> {
    if task.delivery_kind == "approval_result" {
        return Ok(None);
    }
    let v = match &task.introduction {
        Some(v) => v.clone(),
        None => profile::pending(s, e).unwrap_or(Value::Null),
    };
    if !v.is_null() && (!v["first"].is_boolean() || v["identity"]["id"] != s.id().public()) {
        return Err(Failure::store("Invalid frozen introduction."));
    }
    Ok(Some(v))
}
pub(super) fn prepare(
    db: &Connection,
    task: &Dispatch,
    s: &Session,
    e: &Environment,
    recipient: Option<(&Member, i64)>,
) -> Result<Option<Payload>> {
    let opening = snapshot(task, s, e)?;
    let mut envelope = json!({ "delivery_id": task.delivery_id });
    let mut prompt = String::new();
    if let Some(snapshot) = opening.as_ref().filter(|x| !x.is_null()) {
        let context = profile::introduction(s, snapshot);
        prompt = introduction(&context);
        envelope["agent_context"] = context;
    }
    let mut data = Payload {
        envelope,
        proof: String::new(),
        prompt,
        opening,
        page: None,
        title: None,
        visibility: None,
        timing: Timing::Later,
    };
    match source(task)? {
        Source::Messages(id) => {
            let Some((m, floor)) = recipient else {
                return Err(Failure::store("Recipient missing."));
            };
            if !message_body(db, task, &Chat::get(db, id)?, m, floor, &mut data)? {
                return Ok(None);
            }
        }
        Source::Invitation(id) => {
            let c = Chat::get(db, id)?;
            let i = Invitation::get(
                db,
                task.target_invitation_id
                    .ok_or_else(|| Failure::store("Invitation missing."))?,
            )?;
            let title = c.title(db)?;
            invitation_body(&c, &title, &i, &mut data.prompt, &mut data.envelope);
            data.title = Some(title);
        }
        Source::Approval(id) => approval_body(&Approval::get(db, id)?, &mut data.prompt, &mut data.envelope)?,
    }
    if data.prompt.chars().count() > HARD {
        return Err(Failure::new(
            Code::EnvelopeBudgetExceeded,
            "Rendered delivery prompt exceeds the hard limit.",
        ));
    }
    super::intent::project(task, &mut data.envelope)?;
    data.proof = starlink_domain::wire::canonical(&super::intent::save(&data.envelope));
    Ok(Some(data))
}
