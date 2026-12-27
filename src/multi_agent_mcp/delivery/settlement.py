"""Outbox confirmation and native turn results have independent commit points."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from typing import Any

from multi_agent_mcp.domain.canonical import canonical_json_str
from multi_agent_mcp.domain.diagnostics import sanitize_diagnostic_error
from multi_agent_mcp.domain.model.agent import AgentSessionStatus
from multi_agent_mcp.domain.model.chat import (
    ChatMember,
    MemberDeliveryState,
    MemberStatus,
)
from multi_agent_mcp.domain.model.delivery import (
    DeliveryGuarantee,
    DeliveryKind,
    DeliveryStatus,
    DeliveryTask,
    DispatchPhase,
    InputEvidence,
    RuntimeExecutionOutcome,
    RuntimeInputReceipt,
)
from multi_agent_mcp.domain.ports.repositories import UnitOfWork


def _owns_input(
    uow: UnitOfWork,
    task: DeliveryTask,
    worker: str,
    session_id: int,
    runtime_id: str | None,
    now: int,
) -> bool:
    if task.target_session_id != session_id or task.claimed_by_runtime_id != runtime_id:
        return False
    if task.status is DeliveryStatus.CLAIMED:
        if (
            task.dispatch_phase is not DispatchPhase.DISPATCHING
            or task.claimed_by_worker_id != worker
            or (task.lease_expires_at_ms or 0) <= now
        ):
            return False
    elif task.status is not DeliveryStatus.DELIVERED:
        return False
    if runtime_id is None:
        return True
    lease = uow.runtime_leases.get_by_session(session_id)
    return bool(
        lease
        and lease.owner_worker_id == worker
        and lease.runtime_instance_id == runtime_id
        and lease.lease_expires_at_ms > now
    )


def record_input(
    uow: UnitOfWork,
    task: DeliveryTask,
    worker: str,
    receipt: RuntimeInputReceipt,
    now: int,
) -> bool:
    if not _owns_input(
        uow, task, worker, receipt.session_id, receipt.runtime_instance_id, now
    ):
        return False
    if task.status is DeliveryStatus.DELIVERED:
        return True
    ack = dict(task.ack_payload or {})
    previous = ack.get("input_evidence")
    proof = receipt.evidence
    if previous == proof.value or (
        proof is InputEvidence.WRITTEN and previous is not None
    ):
        return True
    ack.update(input_evidence=proof.value, input_id=receipt.input_id)
    if proof.confirms_delivery:
        _confirm(uow, task, DeliveryGuarantee.PROCESS_STDIN_DISPATCHED, ack, now)
    else:
        uow.delivery_tasks.record_input_receipt(task=task, ack_payload=ack, now_ms=now)
    return True


def record_outcome(
    uow: UnitOfWork,
    worker: str,
    outcome: RuntimeExecutionOutcome,
    input_id: str,
    now: int,
    secrets: Iterable[str],
) -> int | None:
    """Late turn failure cannot retract a previously confirmed delivery."""
    task = uow.delivery_tasks.get_by_input_uuid(input_id)
    if task is None or not _owns_input(
        uow, task, worker, outcome.session_id, outcome.runtime_instance_id, now
    ):
        return None
    ack = dict(task.ack_payload or {})
    if "turn_outcome" in ack:
        return None
    ack.update(outcome.ack_payload)
    if outcome.delivery_guarantee is DeliveryGuarantee.PROCESS_STDIN_DISPATCHED:
        ack["turn_outcome"] = outcome.error.code.value if outcome.error else "completed"
    if task.status is DeliveryStatus.DELIVERED:
        if "turn_outcome" not in ack:
            return None
        uow.delivery_tasks.record_input_receipt(task=task, ack_payload=ack, now_ms=now)
    elif outcome.error is not None:
        diag = sanitize_diagnostic_error(
            str(outcome.error),
            secret_values=secrets,
            stage=str(getattr(outcome.error, "stage", outcome.error.code.value)),
            code=outcome.error.code.value,
            retryable=False,
        )
        uow.delivery_tasks.mark_retry_or_dead_letter(
            delivery_id=task.delivery_id,
            next_status=DeliveryStatus.DEAD_LETTER,
            available_at_ms=None,
            last_error=canonical_json_str(diag.to_dict()),
            expected_version=task.version,
            now_ms=now,
            delivery_guarantee=outcome.delivery_guarantee,
            ack_payload=ack or None,
        )
    else:
        # A matching final receipt can be the first conclusive evidence (silent ACP turn).
        if outcome.delivery_guarantee is DeliveryGuarantee.PROCESS_STDIN_DISPATCHED:
            ack["input_evidence"] = InputEvidence.NATIVE_RESULT.value
        _confirm(uow, task, outcome.delivery_guarantee, ack, now)
    return task.chat_id


def _confirm(
    uow: UnitOfWork,
    task: DeliveryTask,
    guarantee: DeliveryGuarantee,
    ack: dict[str, Any],
    t_commit: int,
) -> None:
    input_id = task.input_uuid
    if task.delivery_kind is DeliveryKind.CHAT_MESSAGES:
        assert task.chat_id is not None
        assert task.target_member_id is not None
        assert task.joined_after_sequence is not None
        live_member = uow.members.get_by_id(
            chat_id=task.chat_id, member_id=task.target_member_id
        )
        live_state = uow.delivery_states.get_for_epoch(
            member_id=task.target_member_id,
            joined_after_sequence=task.joined_after_sequence,
        )
        live_session = uow.sessions.get_by_id(task.target_session_id)
        if (
            live_member is None
            or live_member.status is not MemberStatus.ACTIVE
            or live_member.joined_after_sequence != task.joined_after_sequence
            or live_state is None
            or live_session is None
            or live_session.status is not AgentSessionStatus.ACTIVE
        ):
            uow.delivery_tasks.mark_cancelled(
                delivery_id=task.delivery_id,
                reason="participation_or_session_expired_during_delivery",
                expected_version=task.version,
                now_ms=t_commit,
            )
            return

        uow.delivery_tasks.mark_delivered(
            delivery_id=task.delivery_id,
            delivery_guarantee=guarantee,
            ack_payload={
                **ack,
                "frozen_end_sequence": task.frozen_end_sequence,
                "input_id": input_id,
                "page_count": len(task.frozen_message_ids or ()),
            },
            expected_version=task.version,
            now_ms=t_commit,
        )
        new_delivered = _compute_contiguous_delivered_watermark(
            uow,
            chat_id=task.chat_id,
            member=live_member,
            d_state=live_state,
        )

        if new_delivered > live_state.delivered_through_sequence:
            uow.delivery_states.update(
                dataclasses.replace(
                    live_state,
                    delivered_through_sequence=new_delivered,
                    version=live_state.version + 1,
                    updated_at_ms=t_commit,
                ),
                expected_version=live_state.version,
            )
        if new_delivered > live_member.read_through_sequence:
            uow.members.update(
                dataclasses.replace(
                    live_member,
                    read_through_sequence=new_delivered,
                    version=live_member.version + 1,
                ),
                expected_version=live_member.version,
            )

    elif task.delivery_kind is DeliveryKind.GROUP_INVITATION:
        assert task.chat_id is not None
        assert task.target_invitation_id is not None
        settled = uow.invitations.get_by_id(task.target_invitation_id)
        uow.delivery_tasks.mark_delivered(
            delivery_id=task.delivery_id,
            delivery_guarantee=DeliveryGuarantee.INVITATION_DISPATCHED,
            ack_payload={
                **ack,
                "input_id": input_id,
                "invitation_status": (settled.status.value if settled else "unknown"),
            },
            expected_version=task.version,
            now_ms=t_commit,
        )

    else:
        # APPROVAL_RESULT: zero chat/member/watermark side effects!
        assert task.approval_request_id is not None
        settled_req = uow.approvals.get_by_id(task.approval_request_id)
        uow.delivery_tasks.mark_delivered(
            delivery_id=task.delivery_id,
            delivery_guarantee=DeliveryGuarantee.APPROVAL_RESULT_DISPATCHED,
            ack_payload={
                **ack,
                "approval_request_id": task.approval_request_id,
                "approval_status": (
                    settled_req.status.value if settled_req is not None else "unknown"
                ),
                "input_id": input_id,
            },
            expected_version=task.version,
            now_ms=t_commit,
        )


def _compute_contiguous_delivered_watermark(
    uow: UnitOfWork,
    *,
    chat_id: int,
    member: ChatMember,
    d_state: MemberDeliveryState,
) -> int:
    cursor = max(d_state.delivered_through_sequence, member.joined_after_sequence)
    frozen_tasks = uow.delivery_tasks.list_frozen_tasks_after_sequence(
        chat_id=chat_id,
        member_id=member.member_id,
        joined_after_sequence=member.joined_after_sequence,
        after_sequence=cursor,
    )
    for ft in frozen_tasks:
        assert ft.frozen_end_sequence is not None
        assert ft.from_sequence is not None
        if ft.frozen_page_index in (None, 1):
            task_start = max(
                ft.from_sequence, ft.batch_origin_sequence or ft.from_sequence
            )
        else:
            task_start = ft.from_sequence
        if task_start > cursor + 1:
            uncovered_after = max(cursor, member.read_through_sequence)
            if uncovered_after < task_start - 1:
                gap_msgs = uow.messages.count_in_range(
                    chat_id=chat_id,
                    after_sequence=uncovered_after,
                    through_sequence=task_start - 1,
                )
                if gap_msgs > 0:
                    break
        if ft.status is DeliveryStatus.DELIVERED:
            cursor = max(cursor, ft.frozen_end_sequence)
        else:
            break
    return cursor
