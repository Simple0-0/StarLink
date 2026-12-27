"""Persist a targeted environment approval in the caller's command transaction."""

import uuid
from typing import Any

from multi_agent_mcp.application.common.caller import CallerContext
from multi_agent_mcp.domain.errors import PermissionDeniedError
from multi_agent_mcp.domain.model.agent import RegisteredAgent
from multi_agent_mcp.domain.model.approval import (
    ApprovalKind,
    ApprovalRequest,
    ApprovalStatus,
    compute_approval_payload_sha256,
)
from multi_agent_mcp.domain.ports.repositories import UnitOfWork


def insert_targeted_request(
    uow: UnitOfWork,
    *,
    caller: CallerContext,
    kind: ApprovalKind,
    target_agent: RegisteredAgent,
    display_name: str,
    dedup_key: str,
    canon: dict[str, Any],
    t_now: int,
    ttl_ms: int,
) -> ApprovalRequest:
    live_sess = uow.sessions.get_by_id(caller.session.session_id)
    live_ag = (
        uow.agents.get_by_id(live_sess.agent_id) if live_sess is not None else None
    )
    if live_sess is None or live_ag is None:
        raise PermissionDeniedError("Caller session or agent is unavailable.")

    req_id = f"apr_{uuid.uuid4().hex[:20]}"
    req = ApprovalRequest(
        request_id=req_id,
        kind=kind,
        requester_session_id=live_sess.session_id,
        requester_session_name_snapshot=live_sess.name,
        requester_agent_id=live_ag.agent_id,
        requester_agent_name_snapshot=live_ag.name,
        target_agent_id=target_agent.agent_id,
        target_agent_version_at_submit=target_agent.version,
        dedup_key=dedup_key,
        display_name=display_name,
        original_payload=canon,
        original_payload_sha256=compute_approval_payload_sha256(canon),
        status=ApprovalStatus.PENDING,
        final_payload=None,
        final_payload_sha256=None,
        decision_reason=None,
        decided_by_actor=None,
        resulting_agent_id=None,
        resulting_agent_name_snapshot=None,
        resulting_workspace_name=None,
        version=0,
        created_at_ms=t_now,
        expires_at_ms=t_now + ttl_ms,
        decided_at_ms=None,
        updated_at_ms=t_now,
    )
    uow.approvals.insert(req)
    return req
