-- Standalone Multi-Agent MCP Service SQLite Schema v19 (21 tables)

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS registered_agent (
    agent_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'disabled')),
    wakeup_mode TEXT NOT NULL CHECK (wakeup_mode IN ('pull_only', 'sdk_driver', 'http_push')),
    driver_kind TEXT NOT NULL CHECK (driver_kind IN ('none', 'claude_code', 'antigravity_cli', 'codex', 'opencode', 'grok_build', 'deepseek_harness', 'http_push')),
    transport_kind TEXT NOT NULL CHECK (transport_kind IN ('none', 'local_process', 'ssh_process', 'http')),
    transport_json TEXT NOT NULL,
    driver_config_json TEXT NOT NULL,
    launch_spec_json TEXT NULL,
    mcp_callback_json TEXT NULL,
    workspaces_json TEXT NOT NULL DEFAULT '[]' CHECK (workspaces_json LIKE '[%'),
    workspaces_version INTEGER NOT NULL DEFAULT 0 CHECK (workspaces_version >= 0),
    allowed_permission_modes_json TEXT NOT NULL DEFAULT '[]' CHECK (allowed_permission_modes_json LIKE '[%'),
    default_model TEXT NULL,
    max_live_sessions INTEGER NULL CHECK (max_live_sessions IS NULL OR (max_live_sessions >= 1 AND max_live_sessions <= 256)),
    model_catalog_json TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= created_at_ms),
    CHECK (
        (wakeup_mode = 'pull_only' AND driver_kind = 'none' AND transport_kind = 'none' AND launch_spec_json IS NULL AND mcp_callback_json IS NULL AND workspaces_json = '[]' AND allowed_permission_modes_json = '[]' AND default_model IS NULL AND max_live_sessions IS NOT NULL) OR
        (wakeup_mode = 'http_push' AND driver_kind = 'http_push' AND transport_kind = 'http' AND launch_spec_json IS NULL AND mcp_callback_json IS NULL AND workspaces_json = '[]' AND allowed_permission_modes_json = '[]' AND default_model IS NULL AND max_live_sessions IS NULL) OR
        (wakeup_mode = 'sdk_driver' AND driver_kind IN ('claude_code', 'antigravity_cli', 'codex', 'opencode', 'grok_build', 'deepseek_harness') AND transport_kind IN ('local_process', 'ssh_process') AND launch_spec_json IS NOT NULL AND mcp_callback_json IS NOT NULL AND max_live_sessions IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_registered_agent_status ON registered_agent(status, agent_id);

CREATE TABLE IF NOT EXISTS agent_enrollment_token (
    enrollment_id TEXT PRIMARY KEY,
    agent_id INTEGER NOT NULL REFERENCES registered_agent(agent_id),
    label TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'revoked')),
    secret_sha256 TEXT NOT NULL,
    default_discoverable INTEGER NOT NULL DEFAULT 0 CHECK (default_discoverable IN (0, 1)),
    lease_ttl_seconds INTEGER NOT NULL DEFAULT 180 CHECK (lease_ttl_seconds >= 30 AND lease_ttl_seconds <= 600),
    ticket_ttl_seconds INTEGER NOT NULL DEFAULT 1800 CHECK (ticket_ttl_seconds >= 60 AND ticket_ttl_seconds <= 43200),
    issued_by_actor TEXT NOT NULL,
    expires_at_ms INTEGER NULL CHECK (expires_at_ms IS NULL OR expires_at_ms > 0),
    last_used_at_ms INTEGER NULL CHECK (last_used_at_ms IS NULL OR last_used_at_ms > 0),
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= created_at_ms)
);
CREATE INDEX IF NOT EXISTS idx_agent_enrollment_agent ON agent_enrollment_token(agent_id, status);

CREATE TABLE IF NOT EXISTS agent_session (
    session_id INTEGER PRIMARY KEY,
    initial_prompt TEXT NOT NULL DEFAULT '' CHECK (length(initial_prompt) <= 16384),
    presented_identity_sha256 TEXT NULL CHECK (presented_identity_sha256 IS NULL OR length(presented_identity_sha256) = 64),
    agent_id INTEGER NOT NULL REFERENCES registered_agent(agent_id),
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    discoverable INTEGER NOT NULL DEFAULT 0 CHECK (discoverable IN (0, 1)),
    status TEXT NOT NULL CHECK (status IN ('active', 'closed')),
    binding_status TEXT NOT NULL CHECK (binding_status IN ('unbound', 'bound', 'closed')),
    external_session_id TEXT NULL,
    active_external_binding_key TEXT NULL UNIQUE,
    workspace_root TEXT NULL,
    additional_workspaces_json TEXT NOT NULL DEFAULT '[]',
    model TEXT NULL,
    model_catalog_match TEXT NOT NULL DEFAULT 'not_applicable' CHECK (model_catalog_match IN ('matched', 'unverified', 'not_applicable')),
    model_verified_refresh_id TEXT NULL,
    runtime_config_json TEXT NOT NULL DEFAULT '{}',
    config_version INTEGER NOT NULL DEFAULT 0 CHECK (config_version >= 0),
    enrollment_id TEXT NULL,
    resume_secret_sha256 TEXT NULL,
    active_lease_id TEXT NULL,
    active_lease_expires_at_ms INTEGER NULL,
    active_bridge_instance_id TEXT NULL,
    last_enroll_request_id TEXT NULL,
    enrollment_identity_kind TEXT NULL CHECK (
        enrollment_identity_kind IS NULL OR
        enrollment_identity_kind IN ('ephemeral', 'conversation', 'persistent', 'workspace')
    ),
    enrollment_conversation_key_sha256 TEXT NULL CHECK (
        enrollment_conversation_key_sha256 IS NULL OR length(enrollment_conversation_key_sha256) = 64
    ),
    pending_enroll_claim_sha256 TEXT NULL CHECK (
        pending_enroll_claim_sha256 IS NULL OR length(pending_enroll_claim_sha256) = 64
    ),
    pending_enroll_claim_expires_at_ms INTEGER NULL CHECK (
        pending_enroll_claim_expires_at_ms IS NULL OR pending_enroll_claim_expires_at_ms > 0
    ),
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= created_at_ms),
    CHECK (
        (binding_status = 'unbound' AND external_session_id IS NULL AND active_external_binding_key IS NULL) OR
        (binding_status = 'bound' AND external_session_id IS NOT NULL AND ((status = 'active' AND active_external_binding_key IS NOT NULL) OR (status = 'closed' AND active_external_binding_key IS NULL))) OR
        (binding_status = 'closed' AND status = 'closed' AND active_external_binding_key IS NULL)
    ),
    CHECK (
        additional_workspaces_json LIKE '[%' AND
        (workspace_root IS NOT NULL OR additional_workspaces_json = '[]')
    ),
    CHECK (
        (
            enrollment_id IS NULL
            AND enrollment_identity_kind IS NULL
            AND enrollment_conversation_key_sha256 IS NULL
            AND pending_enroll_claim_sha256 IS NULL
            AND pending_enroll_claim_expires_at_ms IS NULL
        )
        OR (
            enrollment_id IS NOT NULL
            AND enrollment_identity_kind IS NOT NULL
            AND enrollment_identity_kind = 'ephemeral'
            AND enrollment_conversation_key_sha256 IS NULL
        )
        OR (
            enrollment_id IS NOT NULL
            AND enrollment_identity_kind IS NOT NULL
            AND enrollment_identity_kind IN ('conversation', 'persistent', 'workspace')
            AND enrollment_conversation_key_sha256 IS NOT NULL
        )
    ),
    CHECK (
        (pending_enroll_claim_sha256 IS NULL AND pending_enroll_claim_expires_at_ms IS NULL)
        OR (pending_enroll_claim_sha256 IS NOT NULL AND pending_enroll_claim_expires_at_ms IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_agent_session_discoverable ON agent_session(discoverable, status, session_id);
CREATE INDEX IF NOT EXISTS idx_agent_session_agent ON agent_session(agent_id, status, session_id);
CREATE INDEX IF NOT EXISTS idx_agent_session_agent_lease ON agent_session(agent_id, status, active_lease_expires_at_ms);
CREATE INDEX IF NOT EXISTS idx_agent_session_enrollment ON agent_session(enrollment_id, status, active_lease_expires_at_ms);
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_session_active_enrollment_identity ON agent_session(enrollment_id, enrollment_conversation_key_sha256) WHERE status = 'active' AND enrollment_id IS NOT NULL AND enrollment_conversation_key_sha256 IS NOT NULL;

CREATE TABLE IF NOT EXISTS session_runtime_lease (
    session_id INTEGER PRIMARY KEY REFERENCES agent_session(session_id) ON DELETE CASCADE,
    runtime_instance_id TEXT NOT NULL UNIQUE,
    owner_worker_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('starting', 'active', 'idle', 'closing')),
    runtime_fingerprint TEXT NOT NULL,
    lease_expires_at_ms INTEGER NOT NULL CHECK (lease_expires_at_ms > 0),
    generation INTEGER NOT NULL DEFAULT 1 CHECK (generation >= 1),
    last_activity_at_ms INTEGER NOT NULL CHECK (last_activity_at_ms > 0),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= created_at_ms)
);
CREATE INDEX IF NOT EXISTS idx_session_runtime_lease_expiry ON session_runtime_lease(lease_expires_at_ms, owner_worker_id);

CREATE TABLE IF NOT EXISTS access_ticket (
    ticket_id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('active', 'revoked')),
    secret_sha256 TEXT NULL,
    session_id INTEGER NOT NULL REFERENCES agent_session(session_id),
    ticket_origin TEXT NOT NULL CHECK (ticket_origin IN ('manual', 'enrollment_lease', 'managed_runtime')),
    issued_by_actor TEXT NULL,
    expires_at_ms INTEGER NULL CHECK (expires_at_ms IS NULL OR expires_at_ms > 0),
    issued_by_enrollment_id TEXT NULL,
    issued_by_lease_id TEXT NULL,
    issued_by_runtime_id TEXT NULL,
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= created_at_ms),
    CHECK (
        (status = 'active' AND secret_sha256 IS NOT NULL) OR
        (status = 'revoked')
    ),
    CHECK (
        (ticket_origin = 'manual' AND issued_by_enrollment_id IS NULL AND issued_by_lease_id IS NULL AND issued_by_runtime_id IS NULL) OR
        (ticket_origin = 'enrollment_lease' AND issued_by_enrollment_id IS NOT NULL AND issued_by_lease_id IS NOT NULL AND issued_by_runtime_id IS NULL) OR
        (ticket_origin = 'managed_runtime' AND issued_by_enrollment_id IS NULL AND issued_by_lease_id IS NULL AND (status = 'revoked' OR issued_by_runtime_id IS NOT NULL))
    )
);
CREATE INDEX IF NOT EXISTS idx_access_ticket_session ON access_ticket(session_id, status);
CREATE INDEX IF NOT EXISTS idx_access_ticket_enrollment ON access_ticket(issued_by_enrollment_id, status);
CREATE INDEX IF NOT EXISTS idx_access_ticket_lease ON access_ticket(issued_by_lease_id, status);
CREATE INDEX IF NOT EXISTS idx_access_ticket_runtime ON access_ticket(ticket_origin, issued_by_runtime_id, status);

CREATE TABLE IF NOT EXISTS chat (
    chat_id INTEGER PRIMARY KEY,
    chat_kind TEXT NOT NULL CHECK (chat_kind IN ('direct', 'group')),
    title TEXT CHECK (title IS NOT NULL OR chat_kind = 'direct'),
    description TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'closed', 'deleting', 'deleted')),
    history_visibility TEXT NOT NULL CHECK (history_visibility IN ('all', 'since_join')),
    allow_member_invites INTEGER NOT NULL DEFAULT 0 CHECK (allow_member_invites IN (0, 1)),
    allow_member_mention_all INTEGER NOT NULL DEFAULT 0 CHECK (allow_member_mention_all IN (0, 1)),
    pair_participants_key TEXT NULL,
    active_direct_pair_key TEXT NULL UNIQUE,
    event_sequence INTEGER NOT NULL DEFAULT 0 CHECK (event_sequence >= 0),
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= created_at_ms),
    CHECK (
        (chat_kind = 'direct' AND history_visibility = 'all' AND pair_participants_key IS NOT NULL AND ((status = 'active' AND active_direct_pair_key IS NOT NULL AND active_direct_pair_key = pair_participants_key) OR (status <> 'active' AND active_direct_pair_key IS NULL))) OR
        (chat_kind = 'group' AND pair_participants_key IS NULL AND active_direct_pair_key IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_chat_kind_status ON chat(chat_kind, status, chat_id);

CREATE TABLE IF NOT EXISTS chat_member (
    member_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL REFERENCES chat(chat_id),
    session_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('owner', 'member', 'peer')),
    can_speak INTEGER NOT NULL DEFAULT 1 CHECK (can_speak IN (0, 1)),
    status TEXT NOT NULL CHECK (status IN ('active', 'left', 'removed')),
    joined_after_sequence INTEGER NOT NULL CHECK (joined_after_sequence > 0),
    read_through_sequence INTEGER NOT NULL CHECK (read_through_sequence >= joined_after_sequence),
    joined_at_ms INTEGER NOT NULL CHECK (joined_at_ms > 0),
    left_at_ms INTEGER NULL,
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    UNIQUE (chat_id, session_id),
    CHECK (role <> 'owner' OR can_speak = 1),
    CHECK (
        (status = 'active' AND left_at_ms IS NULL) OR
        (status IN ('left', 'removed') AND left_at_ms IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_chat_member_session ON chat_member(session_id, status, chat_id);
CREATE INDEX IF NOT EXISTS idx_chat_member_chat_status ON chat_member(chat_id, status);

CREATE TABLE IF NOT EXISTS member_delivery_state (
    member_id INTEGER NOT NULL REFERENCES chat_member(member_id),
    joined_after_sequence INTEGER NOT NULL CHECK (joined_after_sequence > 0),
    chat_id INTEGER NOT NULL REFERENCES chat(chat_id),
    session_id INTEGER NULL REFERENCES agent_session(session_id),
    binding_status TEXT NOT NULL CHECK (binding_status IN ('active', 'released')),
    notification_mode TEXT NOT NULL CHECK (notification_mode IN ('all_messages', 'mentions_only', 'manual_only')),
    delivered_through_sequence INTEGER NOT NULL CHECK (delivered_through_sequence >= joined_after_sequence),
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= created_at_ms),
    released_at_ms INTEGER NULL,
    PRIMARY KEY (member_id, joined_after_sequence),
    CHECK (
        (binding_status = 'active' AND session_id IS NOT NULL AND released_at_ms IS NULL) OR
        (binding_status = 'released' AND released_at_ms IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_delivery_state_chat ON member_delivery_state(chat_id, binding_status);
CREATE INDEX IF NOT EXISTS idx_delivery_state_session ON member_delivery_state(session_id, binding_status);

CREATE TABLE IF NOT EXISTS chat_invitation (
    invitation_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL REFERENCES chat(chat_id),
    inviter_member_id INTEGER NOT NULL REFERENCES chat_member(member_id),
    inviter_name TEXT NOT NULL,
    target_session_id INTEGER NOT NULL,
    suggested_notification_mode TEXT NOT NULL CHECK (suggested_notification_mode IN ('all_messages', 'mentions_only', 'manual_only')),
    member_prompt TEXT NOT NULL DEFAULT '',
    invite_message TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected', 'cancelled')),
    pending_target_key TEXT NULL UNIQUE,
    decision_reason TEXT NULL,
    result_member_id INTEGER NULL,
    result_joined_after_sequence INTEGER NULL,
    created_event_sequence INTEGER NOT NULL CHECK (created_event_sequence > 0),
    settled_event_sequence INTEGER NULL,
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= created_at_ms),
    CHECK (
        (status = 'pending' AND pending_target_key IS NOT NULL AND settled_event_sequence IS NULL AND result_member_id IS NULL AND result_joined_after_sequence IS NULL AND decision_reason IS NULL) OR
        (status = 'accepted' AND pending_target_key IS NULL AND settled_event_sequence IS NOT NULL AND result_member_id IS NOT NULL AND result_joined_after_sequence IS NOT NULL AND decision_reason IS NULL) OR
        (status IN ('rejected', 'cancelled') AND pending_target_key IS NULL AND settled_event_sequence IS NOT NULL AND result_member_id IS NULL AND result_joined_after_sequence IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_invitation_target ON chat_invitation(target_session_id, status, invitation_id);
CREATE INDEX IF NOT EXISTS idx_invitation_chat ON chat_invitation(chat_id, status, invitation_id);

CREATE TABLE IF NOT EXISTS chat_event (
    chat_id INTEGER NOT NULL REFERENCES chat(chat_id),
    event_sequence INTEGER NOT NULL CHECK (event_sequence > 0),
    event_type TEXT NOT NULL,
    actor_key TEXT NOT NULL,
    actor_member_id INTEGER NULL,
    payload_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    PRIMARY KEY (chat_id, event_sequence)
);

CREATE TABLE IF NOT EXISTS chat_message (
    message_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL REFERENCES chat(chat_id),
    event_sequence INTEGER NOT NULL CHECK (event_sequence > 0),
    sender_member_id INTEGER NOT NULL REFERENCES chat_member(member_id),
    sender_session_id INTEGER NULL,
    sender_name TEXT NOT NULL,
    content_text TEXT NOT NULL,
    mentions_json TEXT NOT NULL,
    mention_all INTEGER NOT NULL DEFAULT 0 CHECK (mention_all IN (0, 1)),
    reply_to_message_id INTEGER NULL,
    delivery_timing TEXT NOT NULL DEFAULT 'next' CHECK (delivery_timing IN ('next', 'later')),
    sent_at_ms INTEGER NOT NULL CHECK (sent_at_ms > 0),
    UNIQUE (chat_id, event_sequence)
);
CREATE INDEX IF NOT EXISTS idx_chat_message_chat_seq_sender ON chat_message(chat_id, event_sequence, sender_member_id);

-- Only messages read beyond the contiguous member prefix need a row.
CREATE TABLE IF NOT EXISTS chat_member_read_ahead (
    member_id INTEGER NOT NULL,
    joined_after_sequence INTEGER NOT NULL,
    message_id INTEGER NOT NULL REFERENCES chat_message(message_id) ON DELETE CASCADE,
    PRIMARY KEY (member_id, joined_after_sequence, message_id),
    FOREIGN KEY (member_id, joined_after_sequence)
        REFERENCES member_delivery_state(member_id, joined_after_sequence) ON DELETE CASCADE
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS chat_attachment (
    attachment_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL REFERENCES chat(chat_id),
    message_id INTEGER NOT NULL REFERENCES chat_message(message_id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    uploader_member_id INTEGER NOT NULL REFERENCES chat_member(member_id),
    uploader_joined_after_sequence INTEGER NOT NULL CHECK (uploader_joined_after_sequence > 0),
    uploader_session_id INTEGER NULL,
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    byte_size INTEGER NOT NULL CHECK (byte_size >= 0),
    content_sha256 TEXT NOT NULL,
    blob_locator TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('published', 'deleted')),
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= created_at_ms),
    UNIQUE (message_id, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_chat_attachment_chat ON chat_attachment(chat_id, status);

CREATE TABLE IF NOT EXISTS blob_cleanup_outbox (
    cleanup_id INTEGER PRIMARY KEY,
    blob_locator TEXT NOT NULL,
    reason TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    last_error TEXT NULL
);

CREATE TABLE IF NOT EXISTS command_ledger (
    command_identity_sha256 TEXT PRIMARY KEY,
    actor_principal_key TEXT NOT NULL,
    command_name TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('committed', 'rejected')),
    receipt_json TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0)
);
CREATE INDEX IF NOT EXISTS idx_command_ledger_actor_op ON command_ledger(actor_principal_key, operation_id);

CREATE TABLE IF NOT EXISTS approval_request (
    request_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('register_agent', 'add_workspace', 'import_conversation')),
    requester_session_id INTEGER NOT NULL,
    requester_session_name_snapshot TEXT NOT NULL,
    requester_agent_id INTEGER NOT NULL,
    requester_agent_name_snapshot TEXT NOT NULL,
    target_agent_id INTEGER NULL REFERENCES registered_agent(agent_id) ON DELETE SET NULL,
    target_agent_version_at_submit INTEGER NULL CHECK (target_agent_version_at_submit IS NULL OR target_agent_version_at_submit >= 0),
    dedup_key TEXT NOT NULL,
    display_name TEXT NOT NULL,
    original_payload_json TEXT NOT NULL,
    original_payload_sha256 TEXT NOT NULL CHECK (length(original_payload_sha256) = 64),
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'cancelled', 'expired')),
    final_payload_json TEXT NULL,
    final_payload_sha256 TEXT NULL CHECK (final_payload_sha256 IS NULL OR length(final_payload_sha256) = 64),
    decision_reason TEXT NULL,
    decided_by_actor TEXT NULL,
    resulting_agent_id INTEGER NULL REFERENCES registered_agent(agent_id) ON DELETE SET NULL,
    resulting_agent_name_snapshot TEXT NULL,
    resulting_workspace_name TEXT NULL,
    resulting_session_id INTEGER NULL,
    resulting_session_name_snapshot TEXT NULL,
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    expires_at_ms INTEGER NOT NULL CHECK (expires_at_ms > created_at_ms),
    decided_at_ms INTEGER NULL CHECK (decided_at_ms IS NULL OR decided_at_ms >= created_at_ms),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= created_at_ms),
    CHECK (
        CASE WHEN status = 'approved' AND (kind = 'import_conversation' OR
                (kind = 'add_workspace' AND json_type(original_payload_json, '$.session_creation') = 'object'))
            THEN resulting_session_id IS NOT NULL AND resulting_session_id > 0 AND resulting_session_name_snapshot IS NOT NULL
            ELSE resulting_session_id IS NULL AND resulting_session_name_snapshot IS NULL END
    ),
    CHECK (
        (kind = 'register_agent' AND target_agent_id IS NULL AND target_agent_version_at_submit IS NULL) OR
        (kind IN ('add_workspace','import_conversation') AND (status <> 'pending' OR (target_agent_id IS NOT NULL AND target_agent_version_at_submit IS NOT NULL)))
    ),
    CHECK (
        (status = 'pending' AND decided_at_ms IS NULL AND final_payload_json IS NULL AND final_payload_sha256 IS NULL AND decided_by_actor IS NULL AND resulting_agent_id IS NULL) OR
        (status = 'approved' AND decided_at_ms IS NOT NULL AND final_payload_json IS NOT NULL AND final_payload_sha256 IS NOT NULL AND decided_by_actor IS NOT NULL) OR
        (status IN ('rejected', 'cancelled', 'expired') AND decided_at_ms IS NOT NULL AND final_payload_json IS NULL AND final_payload_sha256 IS NULL)
    )
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_approval_pending_register
    ON approval_request(requester_session_id, dedup_key)
    WHERE status = 'pending' AND kind = 'register_agent';
CREATE UNIQUE INDEX IF NOT EXISTS uq_approval_pending_add_ws
    ON approval_request(requester_session_id, target_agent_id, dedup_key)
    WHERE status = 'pending' AND kind = 'add_workspace';
CREATE UNIQUE INDEX IF NOT EXISTS uq_approval_pending_import
    ON approval_request(requester_session_id, target_agent_id, dedup_key)
    WHERE status = 'pending' AND kind = 'import_conversation';
CREATE INDEX IF NOT EXISTS idx_approval_status_expires ON approval_request(status, expires_at_ms, created_at_ms);
CREATE INDEX IF NOT EXISTS idx_approval_requester ON approval_request(requester_session_id, status, created_at_ms DESC);

CREATE TABLE IF NOT EXISTS operator_credential (
    credential_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    secret_sha256 TEXT NOT NULL CHECK (length(secret_sha256) = 64),
    status TEXT NOT NULL CHECK (status IN ('active', 'revoked')),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    last_used_at_ms INTEGER NULL CHECK (last_used_at_ms IS NULL OR last_used_at_ms > 0),
    revoked_at_ms INTEGER NULL CHECK (revoked_at_ms IS NULL OR revoked_at_ms > 0),
    CHECK (
        (status = 'active' AND revoked_at_ms IS NULL) OR
        (status = 'revoked' AND revoked_at_ms IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_operator_credential_status ON operator_credential(status, created_at_ms DESC);

CREATE TABLE IF NOT EXISTS delivery_task (
    delivery_id TEXT PRIMARY KEY,
    introduction_json TEXT NULL,
    delivery_kind TEXT NOT NULL CHECK (delivery_kind IN ('chat_messages', 'group_invitation', 'approval_result')),
    delivery_timing TEXT NOT NULL DEFAULT 'next' CHECK (delivery_timing IN ('next', 'later')),
    chat_id INTEGER NULL REFERENCES chat(chat_id),
    target_session_id INTEGER NOT NULL REFERENCES agent_session(session_id),
    target_member_id INTEGER NULL,
    joined_after_sequence INTEGER NULL,
    target_invitation_id INTEGER NULL,
    approval_request_id TEXT NULL REFERENCES approval_request(request_id),
    from_sequence INTEGER NULL CHECK (from_sequence IS NULL OR from_sequence > 0),
    through_sequence INTEGER NULL CHECK (through_sequence IS NULL OR (from_sequence IS NOT NULL AND through_sequence >= from_sequence)),
    batch_origin_sequence INTEGER NULL CHECK (batch_origin_sequence IS NULL OR batch_origin_sequence > 0),
    batch_end_sequence INTEGER NULL CHECK (batch_end_sequence IS NULL OR batch_end_sequence > 0),
    frozen_end_sequence INTEGER NULL CHECK (frozen_end_sequence IS NULL OR frozen_end_sequence > 0),
    frozen_page_index INTEGER NULL CHECK (frozen_page_index IS NULL OR frozen_page_index >= 1),
    frozen_total_pages INTEGER NULL CHECK (frozen_total_pages IS NULL OR frozen_total_pages >= 1),
    frozen_has_more_pages INTEGER NOT NULL DEFAULT 0 CHECK (frozen_has_more_pages IN (0, 1)),
    frozen_message_ids_json TEXT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'claimed', 'delivered', 'retry_wait', 'cancelled', 'dead_letter')),
    claimed_by_worker_id TEXT NULL,
    claimed_by_runtime_id TEXT NULL,
    input_uuid TEXT NULL UNIQUE,
    lease_expires_at_ms INTEGER NULL,
    dispatch_history TEXT NOT NULL CHECK (dispatch_history IN ('none','intent_recorded','unknown')),
    dispatch_phase TEXT NOT NULL DEFAULT 'not_started' CHECK (dispatch_phase IN ('not_started', 'dispatching', 'confirmed')),
    dispatch_started_at_ms INTEGER NULL CHECK (dispatch_started_at_ms IS NULL OR dispatch_started_at_ms > 0),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts >= 1),
    available_at_ms INTEGER NULL CHECK (available_at_ms IS NULL OR available_at_ms > 0),
    delivery_guarantee TEXT NULL CHECK (delivery_guarantee IS NULL OR delivery_guarantee IN ('session_queue_accepted', 'process_stdin_dispatched', 'invitation_dispatched', 'approval_result_dispatched')),
    ack_json TEXT NULL,
    last_error TEXT NULL,
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_at_ms INTEGER NOT NULL CHECK (created_at_ms > 0),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms >= created_at_ms),
    CHECK (
        (
            delivery_kind = 'chat_messages'
            AND chat_id IS NOT NULL
            AND target_member_id IS NOT NULL
            AND joined_after_sequence IS NOT NULL
            AND target_invitation_id IS NULL
            AND approval_request_id IS NULL
            AND from_sequence IS NOT NULL
            AND through_sequence IS NOT NULL
        ) OR (
            delivery_kind = 'group_invitation'
            AND chat_id IS NOT NULL
            AND target_member_id IS NULL
            AND joined_after_sequence IS NULL
            AND target_invitation_id IS NOT NULL
            AND approval_request_id IS NULL
            AND from_sequence IS NOT NULL
            AND through_sequence IS NOT NULL
            AND delivery_timing = 'later'
        ) OR (
            delivery_kind = 'approval_result'
            AND chat_id IS NULL
            AND target_member_id IS NULL
            AND joined_after_sequence IS NULL
            AND target_invitation_id IS NULL
            AND approval_request_id IS NOT NULL
            AND from_sequence IS NULL
            AND through_sequence IS NULL
            AND batch_origin_sequence IS NULL
            AND batch_end_sequence IS NULL
            AND frozen_end_sequence IS NULL
            AND frozen_page_index IS NULL
            AND frozen_total_pages IS NULL
            AND frozen_has_more_pages = 0
            AND frozen_message_ids_json IS NULL
            AND delivery_timing = 'later'
        )
    ),
    CHECK (status <> 'retry_wait' OR attempts >= 1),
    CHECK (dispatch_history = 'intent_recorded' OR (dispatch_phase = 'not_started' AND status <> 'delivered')),
    CHECK (
        (frozen_message_ids_json IS NULL AND frozen_end_sequence IS NULL) OR
        (frozen_message_ids_json IS NOT NULL AND frozen_end_sequence IS NOT NULL)
    ),
    CHECK (
        (dispatch_phase = 'not_started' AND dispatch_started_at_ms IS NULL) OR
        (dispatch_phase IN ('dispatching', 'confirmed'))
    )
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_delivery_task_approval_request
    ON delivery_task(approval_request_id)
    WHERE delivery_kind = 'approval_result';
CREATE INDEX IF NOT EXISTS idx_delivery_task_due ON delivery_task(available_at_ms, created_at_ms)
    WHERE status IN ('pending','retry_wait');
CREATE INDEX IF NOT EXISTS idx_delivery_task_expired_claims ON delivery_task(lease_expires_at_ms, created_at_ms)
    WHERE status='claimed';
CREATE INDEX IF NOT EXISTS idx_delivery_task_session_claimed ON delivery_task(target_session_id, status, claimed_by_runtime_id, lease_expires_at_ms);
CREATE INDEX IF NOT EXISTS idx_delivery_task_member_epoch ON delivery_task(chat_id, target_member_id, joined_after_sequence, status, frozen_end_sequence);

CREATE TABLE IF NOT EXISTS chat_wakeup_state (
    chat_id INTEGER PRIMARY KEY REFERENCES chat(chat_id),
    window_started_at_ms INTEGER NOT NULL DEFAULT 0 CHECK (window_started_at_ms >= 0),
    window_agent_messages INTEGER NOT NULL DEFAULT 0 CHECK (window_agent_messages >= 0),
    cooldown_until_ms INTEGER NULL CHECK (cooldown_until_ms IS NULL OR cooldown_until_ms > 0),
    circuit_breaker_tripped INTEGER NOT NULL DEFAULT 0 CHECK (circuit_breaker_tripped IN (0, 1)),
    updated_at_ms INTEGER NOT NULL CHECK (updated_at_ms > 0)
);
-- Shared project membership. One row links one concrete object.
CREATE TABLE IF NOT EXISTS control_project (
    project_id INTEGER PRIMARY KEY CHECK (project_id > 0),
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 64),
    name_key TEXT NOT NULL UNIQUE,
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0)
);

CREATE TABLE IF NOT EXISTS control_project_item (
    project_id INTEGER NOT NULL REFERENCES control_project(project_id) ON DELETE CASCADE,
    chat_id INTEGER REFERENCES chat(chat_id) ON DELETE CASCADE,
    session_id INTEGER REFERENCES agent_session(session_id) ON DELETE CASCADE,
    CHECK ((chat_id IS NULL) <> (session_id IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_chat ON control_project_item(chat_id, project_id)
    WHERE chat_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_session ON control_project_item(session_id, project_id)
    WHERE session_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_project_items ON control_project_item(project_id);

CREATE TRIGGER IF NOT EXISTS remove_deleted_chat_projects
AFTER UPDATE OF status ON chat WHEN NEW.status = 'deleted'
BEGIN
    DELETE FROM control_project_item WHERE chat_id = NEW.chat_id;
END;
