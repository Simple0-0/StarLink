"""Frozen 6-step write command IdempotencyExecutor (ledger BEFORE live state, in-lock credential revalidation, SAVEPOINT)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    ControlActor,
    OperatorContext,
    revalidate_live_operator,
    revalidate_live_ticket_and_lease,
)
from multi_agent_mcp.domain.canonical import (
    canonical_sha256,
    command_identity_sha256,
    now_ms,
    require_identity,
)
from multi_agent_mcp.domain.errors import CommandConflictError
from multi_agent_mcp.domain.model.message import CommandLedgerEntry
from multi_agent_mcp.domain.model.ticket import COLLAB_CAPABILITIES
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork


def _revalidate_actor_in_tx(
    uow: UnitOfWork,
    *,
    caller: CallerContext | ControlActor,
    required_tool: str | None,
    current_ms: int,
) -> None:
    if isinstance(caller, CallerContext):
        revalidate_live_ticket_and_lease(
            uow,
            ticket_id=caller.ticket.ticket_id,
            required_tool=required_tool,
            current_ms=current_ms,
        )
    elif isinstance(caller, OperatorContext):
        revalidate_live_operator(uow, credential_id=caller.credential.credential_id)


class IdempotencyExecutor:
    """Enforces exact 6-step idempotent execution order for every side-effecting write command."""

    def __init__(self, tx: TransactionManager) -> None:
        self._tx = tx

    def lookup_replay(
        self,
        *,
        caller: CallerContext | ControlActor,
        command_name: str,
        operation_id: str,
        fingerprint_payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        require_identity(operation_id, field_name="operation_id")
        cmd_id = command_identity_sha256(
            actor_principal_key=caller.actor_key,
            command_name=command_name,
            operation_id=operation_id,
        )
        req_fp = canonical_sha256(fingerprint_payload)
        with self._tx.read() as uow:
            _revalidate_actor_in_tx(
                uow, caller=caller, required_tool=None, current_ms=now_ms()
            )
            existing = uow.ledger.get(cmd_id)
            if existing is None:
                return None
            if existing.request_fingerprint != req_fp:
                raise CommandConflictError(
                    f"operation_id '{operation_id}' was already used for '{command_name}' with different parameters."
                )
            return dict(existing.receipt)

    def execute(
        self,
        *,
        caller: CallerContext | ControlActor,
        command_name: str,
        operation_id: str,
        fingerprint_payload: dict[str, Any],
        action: Callable[[UnitOfWork, int], dict[str, Any]],
        required_tool: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Execute `action` atomically and return `(receipt, was_replayed)`."""
        require_identity(operation_id, field_name="operation_id")
        cmd_id = command_identity_sha256(
            actor_principal_key=caller.actor_key,
            command_name=command_name,
            operation_id=operation_id,
        )
        req_fp = canonical_sha256(fingerprint_payload)
        effective_tool = (
            required_tool
            if required_tool is not None
            else (command_name if command_name in COLLAB_CAPABILITIES else None)
        )

        # Fast-path ledger check BEFORE live entity checks (re-verifying live credential)
        with self._tx.read() as uow:
            existing = uow.ledger.get(cmd_id)
            if existing is not None:
                _revalidate_actor_in_tx(
                    uow,
                    caller=caller,
                    required_tool=effective_tool,
                    current_ms=now_ms(),
                )
                if existing.request_fingerprint != req_fp:
                    raise CommandConflictError(
                        f"operation_id '{operation_id}' was already used for '{command_name}' with different parameters."
                    )
                return dict(existing.receipt), True

        # BEGIN IMMEDIATE + in-lock credential revalidation + double-check + SAVEPOINT + atomic ledger write
        with self._tx.write() as uow:
            t_now = now_ms()
            _revalidate_actor_in_tx(
                uow,
                caller=caller,
                required_tool=effective_tool,
                current_ms=t_now,
            )

            existing = uow.ledger.get(cmd_id)
            if existing is not None:
                if existing.request_fingerprint != req_fp:
                    raise CommandConflictError(
                        f"operation_id '{operation_id}' was already used for '{command_name}' with different parameters."
                    )
                return dict(existing.receipt), True

            with uow.savepoint():
                receipt = action(uow, t_now)

            entry = CommandLedgerEntry(
                command_identity_sha256=cmd_id,
                actor_principal_key=caller.actor_key,
                command_name=command_name,
                operation_id=operation_id,
                request_fingerprint=req_fp,
                status="committed",
                receipt=receipt,
                created_at_ms=t_now,
            )
            uow.ledger.insert(entry)
            return dict(receipt), False
