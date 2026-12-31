//! Database records stay private to the application. No record derives Serialize:
//! wire projections explicitly select their own public fields.
use crate::error::{Failure, Result};
use rusqlite::{Connection, OptionalExtension, Row};
use serde_json::Value;

#[derive(Clone)]
pub struct Environment {
    pub agent_id: i64,
    pub name: String,
    pub description: String,
    pub status: String,
    pub wakeup_mode: String,
    pub driver_kind: String,
    pub transport_kind: String,
    pub transport: Value,
    pub driver_config: Value,
    pub launch_spec: Option<Value>,
    pub mcp_callback: Option<Value>,
    pub workspaces: Value,
    pub workspaces_version: i64,
    pub allowed_permission_modes: Value,
    pub default_model: Option<String>,
    pub max_live_sessions: Option<i64>,
    pub model_catalog: Value,
    pub version: i64,
    pub created_at_ms: i64,
    pub updated_at_ms: i64,
}
impl Environment {
    pub fn row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            agent_id: r.get("agent_id")?,
            name: r.get("name")?,
            description: r.get("description")?,
            status: r.get("status")?,
            wakeup_mode: r.get("wakeup_mode")?,
            driver_kind: r.get("driver_kind")?,
            transport_kind: r.get("transport_kind")?,
            transport: r.get("transport_json")?,
            driver_config: r.get("driver_config_json")?,
            launch_spec: r.get("launch_spec_json")?,
            mcp_callback: r.get("mcp_callback_json")?,
            workspaces: r.get("workspaces_json")?,
            workspaces_version: r.get("workspaces_version")?,
            allowed_permission_modes: r.get("allowed_permission_modes_json")?,
            default_model: r.get("default_model")?,
            max_live_sessions: r.get("max_live_sessions")?,
            model_catalog: r.get("model_catalog_json")?,
            version: r.get("version")?,
            created_at_ms: r.get("created_at_ms")?,
            updated_at_ms: r.get("updated_at_ms")?,
        })
    }
    pub fn find(db: &Connection, id: i64) -> Result<Option<Self>> {
        Ok(db
            .prepare_cached("SELECT * FROM registered_agent WHERE agent_id=?")?
            .query_row([id], Self::row)
            .optional()?)
    }
    pub fn get(db: &Connection, id: i64) -> Result<Self> {
        Self::find(db, id)?.ok_or_else(|| Failure::missing("Environment not found."))
    }
}
#[derive(Clone)]
pub struct Credential {
    pub enrollment_id: String,
    pub agent_id: i64,
    pub label: String,
    pub status: String,

    pub default_discoverable: bool,
    pub lease_ttl_seconds: i64,
    pub ticket_ttl_seconds: i64,
    pub issued_by_actor: String,
    pub expires_at_ms: Option<i64>,
    pub last_used_at_ms: Option<i64>,
    pub version: i64,
    pub created_at_ms: i64,
    pub updated_at_ms: i64,
}
impl Credential {
    pub fn row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            enrollment_id: r.get("enrollment_id")?,
            agent_id: r.get("agent_id")?,
            label: r.get("label")?,
            status: r.get("status")?,

            default_discoverable: r.get("default_discoverable")?,
            lease_ttl_seconds: r.get("lease_ttl_seconds")?,
            ticket_ttl_seconds: r.get("ticket_ttl_seconds")?,
            issued_by_actor: r.get("issued_by_actor")?,
            expires_at_ms: r.get("expires_at_ms")?,
            last_used_at_ms: r.get("last_used_at_ms")?,
            version: r.get("version")?,
            created_at_ms: r.get("created_at_ms")?,
            updated_at_ms: r.get("updated_at_ms")?,
        })
    }
    pub fn find(db: &Connection, id: &str) -> Result<Option<Self>> {
        Ok(db
            .prepare_cached("SELECT * FROM agent_enrollment_token WHERE enrollment_id=?")?
            .query_row([id], Self::row)
            .optional()?)
    }
    pub fn get(db: &Connection, id: &str) -> Result<Self> {
        Self::find(db, id)?.ok_or_else(|| Failure::missing("Credential not found."))
    }
}
#[derive(Clone)]
pub struct Session {
    pub session_id: i64,
    pub initial_prompt: String,
    pub presented_identity_sha256: Option<String>,
    pub agent_id: i64,
    pub name: String,
    pub description: String,
    pub discoverable: bool,
    pub status: String,
    pub binding_status: String,
    pub external_session_id: Option<String>,

    pub workspace_root: Option<String>,
    pub additional_workspaces: Value,
    pub model: Option<String>,
    pub model_catalog_match: String,
    pub model_verified_refresh_id: Option<String>,
    pub runtime_config: Value,
    pub config_version: i64,
    pub enrollment_id: Option<String>,
    pub resume_secret_sha256: Option<String>,
    pub active_lease_id: Option<String>,
    pub active_lease_expires_at_ms: Option<i64>,

    pub last_enroll_request_id: Option<String>,
    pub enrollment_identity_kind: Option<String>,
    pub enrollment_conversation_key_sha256: Option<String>,
    pub pending_enroll_claim_sha256: Option<String>,
    pub pending_enroll_claim_expires_at_ms: Option<i64>,
    pub version: i64,
    pub created_at_ms: i64,
    pub updated_at_ms: i64,
}
impl Session {
    pub fn row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            session_id: r.get("session_id")?,
            initial_prompt: r.get("initial_prompt")?,
            presented_identity_sha256: r.get("presented_identity_sha256")?,
            agent_id: r.get("agent_id")?,
            name: r.get("name")?,
            description: r.get("description")?,
            discoverable: r.get("discoverable")?,
            status: r.get("status")?,
            binding_status: r.get("binding_status")?,
            external_session_id: r.get("external_session_id")?,

            workspace_root: r.get("workspace_root")?,
            additional_workspaces: r.get("additional_workspaces_json")?,
            model: r.get("model")?,
            model_catalog_match: r.get("model_catalog_match")?,
            model_verified_refresh_id: r.get("model_verified_refresh_id")?,
            runtime_config: r.get("runtime_config_json")?,
            config_version: r.get("config_version")?,
            enrollment_id: r.get("enrollment_id")?,
            resume_secret_sha256: r.get("resume_secret_sha256")?,
            active_lease_id: r.get("active_lease_id")?,
            active_lease_expires_at_ms: r.get("active_lease_expires_at_ms")?,

            last_enroll_request_id: r.get("last_enroll_request_id")?,
            enrollment_identity_kind: r.get("enrollment_identity_kind")?,
            enrollment_conversation_key_sha256: r.get("enrollment_conversation_key_sha256")?,
            pending_enroll_claim_sha256: r.get("pending_enroll_claim_sha256")?,
            pending_enroll_claim_expires_at_ms: r.get("pending_enroll_claim_expires_at_ms")?,
            version: r.get("version")?,
            created_at_ms: r.get("created_at_ms")?,
            updated_at_ms: r.get("updated_at_ms")?,
        })
    }
    pub fn find(db: &Connection, id: i64) -> Result<Option<Self>> {
        Ok(db
            .prepare_cached("SELECT * FROM agent_session WHERE session_id=?")?
            .query_row([id], Self::row)
            .optional()?)
    }
    pub fn get(db: &Connection, id: i64) -> Result<Self> {
        Self::find(db, id)?.ok_or_else(|| Failure::missing("Session not found."))
    }
}
#[derive(Clone)]
pub struct Ticket {
    pub ticket_id: String,
    pub status: String,

    pub session_id: i64,
    pub ticket_origin: String,
    pub issued_by_actor: Option<String>,
    pub expires_at_ms: Option<i64>,
    pub issued_by_enrollment_id: Option<String>,
    pub issued_by_lease_id: Option<String>,
    pub issued_by_runtime_id: Option<String>,
    pub version: i64,
    pub created_at_ms: i64,
    pub updated_at_ms: i64,
}
impl Ticket {
    pub fn row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            ticket_id: r.get("ticket_id")?,
            status: r.get("status")?,

            session_id: r.get("session_id")?,
            ticket_origin: r.get("ticket_origin")?,
            issued_by_actor: r.get("issued_by_actor")?,
            expires_at_ms: r.get("expires_at_ms")?,
            issued_by_enrollment_id: r.get("issued_by_enrollment_id")?,
            issued_by_lease_id: r.get("issued_by_lease_id")?,
            issued_by_runtime_id: r.get("issued_by_runtime_id")?,
            version: r.get("version")?,
            created_at_ms: r.get("created_at_ms")?,
            updated_at_ms: r.get("updated_at_ms")?,
        })
    }
    pub fn find(db: &Connection, id: &str) -> Result<Option<Self>> {
        Ok(db
            .prepare_cached("SELECT * FROM access_ticket WHERE ticket_id=?")?
            .query_row([id], Self::row)
            .optional()?)
    }
    pub fn get(db: &Connection, id: &str) -> Result<Self> {
        Self::find(db, id)?.ok_or_else(|| Failure::missing("Ticket not found."))
    }
}
#[derive(Clone)]
pub struct Chat {
    pub chat_id: i64,
    pub chat_kind: String,
    pub title: Option<String>,
    pub description: String,
    pub status: String,
    pub history_visibility: String,
    pub allow_member_invites: bool,
    pub allow_member_mention_all: bool,

    pub event_sequence: i64,
    pub version: i64,
    pub created_at_ms: i64,
    pub updated_at_ms: i64,
}
impl Chat {
    pub fn row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            chat_id: r.get("chat_id")?,
            chat_kind: r.get("chat_kind")?,
            title: r.get("title")?,
            description: r.get("description")?,
            status: r.get("status")?,
            history_visibility: r.get("history_visibility")?,
            allow_member_invites: r.get("allow_member_invites")?,
            allow_member_mention_all: r.get("allow_member_mention_all")?,

            event_sequence: r.get("event_sequence")?,
            version: r.get("version")?,
            created_at_ms: r.get("created_at_ms")?,
            updated_at_ms: r.get("updated_at_ms")?,
        })
    }
    pub fn find(db: &Connection, id: i64) -> Result<Option<Self>> {
        Ok(db
            .prepare_cached("SELECT * FROM chat WHERE chat_id=?")?
            .query_row([id], Self::row)
            .optional()?)
    }
    pub fn get(db: &Connection, id: i64) -> Result<Self> {
        Self::find(db, id)?.ok_or_else(|| Failure::missing("Chat not found."))
    }
}
#[derive(Clone, PartialEq)]
pub struct Member {
    pub member_id: i64,
    pub chat_id: i64,
    pub session_id: i64,
    pub role: String,
    pub can_speak: bool,
    pub status: String,
    pub joined_after_sequence: i64,
    pub read_through_sequence: i64,
    pub joined_at_ms: i64,
    pub left_at_ms: Option<i64>,
    pub version: i64,
}
impl Member {
    pub fn row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            member_id: r.get("member_id")?,
            chat_id: r.get("chat_id")?,
            session_id: r.get("session_id")?,
            role: r.get("role")?,
            can_speak: r.get("can_speak")?,
            status: r.get("status")?,
            joined_after_sequence: r.get("joined_after_sequence")?,
            read_through_sequence: r.get("read_through_sequence")?,
            joined_at_ms: r.get("joined_at_ms")?,
            left_at_ms: r.get("left_at_ms")?,
            version: r.get("version")?,
        })
    }
    pub fn find(db: &Connection, id: i64) -> Result<Option<Self>> {
        Ok(db
            .prepare_cached("SELECT * FROM chat_member WHERE member_id=?")?
            .query_row([id], Self::row)
            .optional()?)
    }
}
#[derive(Clone)]
pub struct Invitation {
    pub invitation_id: i64,
    pub chat_id: i64,
    pub inviter_member_id: i64,
    pub inviter_name: String,
    pub target_session_id: i64,
    pub suggested_notification_mode: String,
    pub member_prompt: String,
    pub invite_message: String,
    pub status: String,

    pub decision_reason: Option<String>,
    pub result_member_id: Option<i64>,

    pub created_at_ms: i64,
    pub updated_at_ms: i64,
}
impl Invitation {
    pub fn row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            invitation_id: r.get("invitation_id")?,
            chat_id: r.get("chat_id")?,
            inviter_member_id: r.get("inviter_member_id")?,
            inviter_name: r.get("inviter_name")?,
            target_session_id: r.get("target_session_id")?,
            suggested_notification_mode: r.get("suggested_notification_mode")?,
            member_prompt: r.get("member_prompt")?,
            invite_message: r.get("invite_message")?,
            status: r.get("status")?,

            decision_reason: r.get("decision_reason")?,
            result_member_id: r.get("result_member_id")?,

            created_at_ms: r.get("created_at_ms")?,
            updated_at_ms: r.get("updated_at_ms")?,
        })
    }
    pub fn find(db: &Connection, id: i64) -> Result<Option<Self>> {
        Ok(db
            .prepare_cached("SELECT * FROM chat_invitation WHERE invitation_id=?")?
            .query_row([id], Self::row)
            .optional()?)
    }
    pub fn get(db: &Connection, id: i64) -> Result<Self> {
        Self::find(db, id)?.ok_or_else(|| Failure::missing("Invitation not found."))
    }
}
#[derive(Clone)]
pub struct Message {
    pub message_id: i64,
    pub chat_id: i64,
    pub event_sequence: i64,
    pub sender_member_id: i64,
    pub sender_session_id: Option<i64>,
    pub sender_name: String,
    pub content_text: String,
    pub mentions: Value,
    pub mention_all: i64,
    pub reply_to_message_id: Option<i64>,
    pub delivery_timing: String,
    pub sent_at_ms: i64,
}
impl Message {
    pub fn row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            message_id: r.get("message_id")?,
            chat_id: r.get("chat_id")?,
            event_sequence: r.get("event_sequence")?,
            sender_member_id: r.get("sender_member_id")?,
            sender_session_id: r.get("sender_session_id")?,
            sender_name: r.get("sender_name")?,
            content_text: r.get("content_text")?,
            mentions: r.get("mentions_json")?,
            mention_all: r.get("mention_all")?,
            reply_to_message_id: r.get("reply_to_message_id")?,
            delivery_timing: r.get("delivery_timing")?,
            sent_at_ms: r.get("sent_at_ms")?,
        })
    }
    pub fn find(db: &Connection, id: i64) -> Result<Option<Self>> {
        Ok(db
            .prepare_cached("SELECT * FROM chat_message WHERE message_id=?")?
            .query_row([id], Self::row)
            .optional()?)
    }
}
#[derive(Clone)]
pub struct Approval {
    pub request_id: String,
    pub kind: String,
    pub requester_session_id: i64,
    pub requester_session_name_snapshot: String,
    pub requester_agent_id: i64,
    pub requester_agent_name_snapshot: String,
    pub target_agent_id: Option<i64>,
    pub target_agent_version_at_submit: Option<i64>,

    pub display_name: String,
    pub original_payload: Value,
    pub original_payload_sha256: String,
    pub status: String,
    pub final_payload: Option<Value>,
    pub final_payload_sha256: Option<String>,
    pub decision_reason: Option<String>,
    pub decided_by_actor: Option<String>,
    pub resulting_agent_id: Option<i64>,
    pub resulting_agent_name_snapshot: Option<String>,
    pub resulting_workspace_name: Option<String>,
    pub resulting_session_id: Option<i64>,
    pub resulting_session_name_snapshot: Option<String>,
    pub version: i64,
    pub created_at_ms: i64,
    pub expires_at_ms: i64,
    pub decided_at_ms: Option<i64>,
    pub updated_at_ms: i64,
}
impl Approval {
    pub fn row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            request_id: r.get("request_id")?,
            kind: r.get("kind")?,
            requester_session_id: r.get("requester_session_id")?,
            requester_session_name_snapshot: r.get("requester_session_name_snapshot")?,
            requester_agent_id: r.get("requester_agent_id")?,
            requester_agent_name_snapshot: r.get("requester_agent_name_snapshot")?,
            target_agent_id: r.get("target_agent_id")?,
            target_agent_version_at_submit: r.get("target_agent_version_at_submit")?,

            display_name: r.get("display_name")?,
            original_payload: r.get("original_payload_json")?,
            original_payload_sha256: r.get("original_payload_sha256")?,
            status: r.get("status")?,
            final_payload: r.get("final_payload_json")?,
            final_payload_sha256: r.get("final_payload_sha256")?,
            decision_reason: r.get("decision_reason")?,
            decided_by_actor: r.get("decided_by_actor")?,
            resulting_agent_id: r.get("resulting_agent_id")?,
            resulting_agent_name_snapshot: r.get("resulting_agent_name_snapshot")?,
            resulting_workspace_name: r.get("resulting_workspace_name")?,
            resulting_session_id: r.get("resulting_session_id")?,
            resulting_session_name_snapshot: r.get("resulting_session_name_snapshot")?,
            version: r.get("version")?,
            created_at_ms: r.get("created_at_ms")?,
            expires_at_ms: r.get("expires_at_ms")?,
            decided_at_ms: r.get("decided_at_ms")?,
            updated_at_ms: r.get("updated_at_ms")?,
        })
    }
    pub fn find(db: &Connection, id: &str) -> Result<Option<Self>> {
        Ok(db
            .prepare_cached("SELECT * FROM approval_request WHERE request_id=?")?
            .query_row([id], Self::row)
            .optional()?)
    }
    pub fn get(db: &Connection, id: &str) -> Result<Self> {
        Self::find(db, id)?.ok_or_else(|| Failure::missing("Approval not found."))
    }
}
#[derive(Clone)]
pub struct Dispatch {
    pub delivery_id: String,
    pub introduction: Option<Value>,
    pub delivery_kind: String,
    pub delivery_timing: String,
    pub chat_id: Option<i64>,
    pub target_session_id: i64,
    pub target_member_id: Option<i64>,
    pub joined_after_sequence: Option<i64>,
    pub target_invitation_id: Option<i64>,
    pub approval_request_id: Option<String>,
    pub from_sequence: Option<i64>,
    pub through_sequence: Option<i64>,
    pub batch_origin_sequence: Option<i64>,
    pub batch_end_sequence: Option<i64>,
    pub frozen_end_sequence: Option<i64>,
    pub frozen_page_index: Option<i64>,
    pub frozen_total_pages: Option<i64>,
    pub frozen_has_more_pages: bool,
    pub frozen_message_ids: Option<Value>,
    pub status: String,
    pub claimed_by_worker_id: Option<String>,
    pub claimed_by_runtime_id: Option<String>,
    pub input_uuid: Option<String>,
    pub lease_expires_at_ms: Option<i64>,
    pub dispatch_history: String,
    pub dispatch_phase: String,
    pub dispatch_started_at_ms: Option<i64>,
    pub attempts: i64,
    pub max_attempts: i64,
    pub available_at_ms: Option<i64>,
    pub delivery_guarantee: Option<String>,
    pub ack: Option<Value>,
    pub last_error: Option<String>,
    pub version: i64,
    pub created_at_ms: i64,
    pub updated_at_ms: i64,
}
impl Dispatch {
    pub fn row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            delivery_id: r.get("delivery_id")?,
            introduction: r.get("introduction_json")?,
            delivery_kind: r.get("delivery_kind")?,
            delivery_timing: r.get("delivery_timing")?,
            chat_id: r.get("chat_id")?,
            target_session_id: r.get("target_session_id")?,
            target_member_id: r.get("target_member_id")?,
            joined_after_sequence: r.get("joined_after_sequence")?,
            target_invitation_id: r.get("target_invitation_id")?,
            approval_request_id: r.get("approval_request_id")?,
            from_sequence: r.get("from_sequence")?,
            through_sequence: r.get("through_sequence")?,
            batch_origin_sequence: r.get("batch_origin_sequence")?,
            batch_end_sequence: r.get("batch_end_sequence")?,
            frozen_end_sequence: r.get("frozen_end_sequence")?,
            frozen_page_index: r.get("frozen_page_index")?,
            frozen_total_pages: r.get("frozen_total_pages")?,
            frozen_has_more_pages: r.get("frozen_has_more_pages")?,
            frozen_message_ids: r.get("frozen_message_ids_json")?,
            status: r.get("status")?,
            claimed_by_worker_id: r.get("claimed_by_worker_id")?,
            claimed_by_runtime_id: r.get("claimed_by_runtime_id")?,
            input_uuid: r.get("input_uuid")?,
            lease_expires_at_ms: r.get("lease_expires_at_ms")?,
            dispatch_history: r.get("dispatch_history")?,
            dispatch_phase: r.get("dispatch_phase")?,
            dispatch_started_at_ms: r.get("dispatch_started_at_ms")?,
            attempts: r.get("attempts")?,
            max_attempts: r.get("max_attempts")?,
            available_at_ms: r.get("available_at_ms")?,
            delivery_guarantee: r.get("delivery_guarantee")?,
            ack: r.get("ack_json")?,
            last_error: r.get("last_error")?,
            version: r.get("version")?,
            created_at_ms: r.get("created_at_ms")?,
            updated_at_ms: r.get("updated_at_ms")?,
        })
    }
    pub fn find(db: &Connection, id: &str) -> Result<Option<Self>> {
        Ok(db
            .prepare_cached("SELECT * FROM delivery_task WHERE delivery_id=?")?
            .query_row([id], Self::row)
            .optional()?)
    }
    pub fn get(db: &Connection, id: &str) -> Result<Self> {
        Self::find(db, id)?.ok_or_else(|| Failure::missing("Dispatch not found."))
    }
}
#[derive(Clone)]
pub struct Attachment {
    pub id: i64,
    pub message_id: i64,
    pub created_at_ms: i64,
    pub filename: String,
    pub mime_type: String,
    pub byte_size: i64,
    pub hash: String,
    pub locator: String,
}
impl Attachment {
    pub fn row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            id: r.get("attachment_id")?,
            message_id: r.get("message_id")?,
            created_at_ms: r.get("created_at_ms")?,
            filename: r.get("filename")?,
            mime_type: r.get("mime_type")?,
            byte_size: r.get("byte_size")?,
            hash: r.get("content_sha256")?,
            locator: r.get("blob_locator")?,
        })
    }
}
