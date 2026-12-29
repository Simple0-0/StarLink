"""One request fingerprint, read-only replay and atomic command publication."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class PreparedCommand:
    caller: CallerContext | ControlActor
    name: str
    operation_id: str
    identity: str
    fingerprint: str
    tool: str | None

    def replay(self, uow: UnitOfWork, at_ms: int) -> dict[str, Any] | None:
        _revalidate_actor_in_tx(
            uow, caller=self.caller, required_tool=self.tool, current_ms=at_ms
        )
        entry = uow.ledger.get(self.identity)
        if entry is None:
            return None
        if entry.request_fingerprint != self.fingerprint:
            raise CommandConflictError(
                f"operation_id '{self.operation_id}' was already used for '{self.tool or self.name}' with different parameters."
            )
        return dict(entry.receipt)


class IdempotencyExecutor:
    """A prepared miss may be raced, so every commit rechecks it under the writer lock."""

    def __init__(self, tx: TransactionManager) -> None:
        self._tx = tx

    def prepare(
        self,
        *,
        caller: CallerContext | ControlActor,
        command_name: str,
        operation_id: str,
        fingerprint_payload: dict[str, Any],
        required_tool: str | None = None,
    ) -> PreparedCommand | dict[str, Any]:
        require_identity(operation_id, field_name="operation_id")
        command = PreparedCommand(
            caller,
            command_name,
            operation_id,
            command_identity_sha256(
                actor_principal_key=caller.actor_key,
                command_name=command_name,
                operation_id=operation_id,
            ),
            canonical_sha256(fingerprint_payload),
            required_tool
            or (command_name if command_name in COLLAB_CAPABILITIES else None),
        )
        with self._tx.read() as uow:
            replay = command.replay(uow, now_ms())
        return command if replay is None else replay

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
        command = self.prepare(
            caller=caller,
            command_name=command_name,
            operation_id=operation_id,
            fingerprint_payload=fingerprint_payload,
            required_tool=required_tool,
        )
        if isinstance(command, dict):
            return command, True
        return self.commit(command, action=action)

    def commit(
        self,
        command: PreparedCommand,
        *,
        action: Callable[[UnitOfWork, int], dict[str, Any]],
    ) -> tuple[dict[str, Any], bool]:
        with self._tx.write() as uow:
            t_now = now_ms()
            replay = command.replay(uow, t_now)
            if replay is not None:
                return replay, True
            receipt = action(uow, t_now)
            uow.ledger.insert(
                CommandLedgerEntry(
                    command_identity_sha256=command.identity,
                    actor_principal_key=command.caller.actor_key,
                    command_name=command.name,
                    operation_id=command.operation_id,
                    request_fingerprint=command.fingerprint,
                    status="committed",
                    receipt=receipt,
                    created_at_ms=t_now,
                )
            )
            return dict(receipt), False
