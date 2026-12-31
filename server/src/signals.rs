use serde_json::{Value, json};
use starlink_domain::wire::{Kind, now};

#[derive(Debug, Clone)]
pub enum Signal {
    Chat(i64),
    Posted {
        chat: i64,
        sender: i64,
        recipients: std::sync::Arc<[i64]>,
    },
    TicketsRevoked(std::sync::Arc<[String]>),
    OperatorRevoked(String),
    Invitation(i64, i64),
    ChatDirectory(i64),
    Directory,
    Delivery(Option<i64>),
    Approval(String),
    Projects,
    ChatProject(i64),
    Observe(i64),
    Invalidate,
    Read(i64, i64),
    Lease,
    Interaction,
    RefreshModels(i64),
    Evict(String, &'static str),
}
impl Signal {
    pub fn chat(&self) -> Option<i64> {
        match self {
            Self::Chat(c)
            | Self::ChatProject(c)
            | Self::Observe(c)
            | Self::ChatDirectory(c)
            | Self::Invitation(c, _)
            | Self::Read(c, _)
            | Self::Posted { chat: c, .. } => Some(*c),
            Self::Delivery(c) => *c,
            _ => None,
        }
    }
    pub fn wire(&self) -> Option<Value> {
        let event = match self {
            Self::Chat(_) | Self::Posted { .. } => "chat_updated",
            Self::Invitation(..) => "invitation_updated",
            Self::ChatDirectory(_) | Self::Directory => "directory_updated",
            Self::Delivery(_) => "delivery_updated",
            Self::Interaction => "runtime_interaction_updated",
            Self::Approval(_) => "approval_updated",
            Self::Projects | Self::ChatProject(_) => "projects_updated",
            Self::Observe(_) => "workspace_group_updated",
            Self::Invalidate
            | Self::Read(..)
            | Self::TicketsRevoked(_)
            | Self::OperatorRevoked(_)
            | Self::Lease
            | Self::Evict(..)
            | Self::RefreshModels(_) => return None,
        };
        let mut v = json!({ "type": event, "ts_ms": now() });
        if let Some(c) = self.chat()
            && !matches!(self, Self::ChatProject(_))
        {
            v["chat_id"] = Kind::Chat.id(c).into();
        }
        if let Self::Approval(id) = self {
            v["approval_request_id"] = id.clone().into();
        }
        Some(v)
    }
}
