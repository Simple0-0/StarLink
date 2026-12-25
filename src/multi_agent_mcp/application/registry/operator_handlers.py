"""Control Plane persistent OperatorCredential (`mao1.`) lifecycle handlers."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from multi_agent_mcp.application.common.caller import (
    ControlActor,
    LocalConsoleContext,
    OperatorContext,
    mint_operator_token,
)
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.domain.canonical import require_identity, require_single_line_name
from multi_agent_mcp.domain.errors import (
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.operator import OperatorCredential, OperatorStatus
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork


def serialize_operator_credential(cred: OperatorCredential) -> dict[str, Any]:
    return {
        "actor_key": cred.actor_key,
        "created_at_ms": cred.created_at_ms,
        "credential_id": cred.credential_id,
        "last_used_at_ms": cred.last_used_at_ms,
        "name": cred.name,
        "revoked_at_ms": cred.revoked_at_ms,
        "status": cred.status.value,
    }


def _require_control_actor(caller: ControlActor) -> None:
    if not isinstance(caller, (LocalConsoleContext, OperatorContext)):
        raise PermissionDeniedError(
            "Managing operator credentials requires Control Plane console or operator authorization."
        )


class CreateOperatorHandler:
    """Issues a persistent remote Control Plane OperatorCredential (`mao1.`), returning plaintext ONCE."""

    def __init__(self, *, idempotency: IdempotencyExecutor) -> None:
        self._idempotency = idempotency

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        name: str,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        cleaned_name = require_single_line_name(
            name, field_name="operator.name", max_length=128
        )
        fp_payload = {"name": cleaned_name}
        minted_once: list[str] = []

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            cred_id = f"op_{uuid.uuid4().hex[:20]}"
            raw_token, secret_hash = mint_operator_token(cred_id)
            minted_once.append(raw_token)
            cred = OperatorCredential(
                credential_id=cred_id,
                name=cleaned_name,
                secret_sha256=secret_hash,
                status=OperatorStatus.ACTIVE,
                created_at_ms=t_now,
                last_used_at_ms=None,
                revoked_at_ms=None,
            )
            uow.operators.insert(cred)
            return {"operator": serialize_operator_credential(cred)}

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="control_operator_create",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed and minted_once:
            return {
                **receipt,
                "operator_token": minted_once[0],
                "replayed": False,
                "secret_retrievable": True,
            }
        return {
            **receipt,
            "operator_token": None,
            "recovery_hint": "Secret is never persisted; create a new operator credential with a new operation_id.",
            "replayed": True,
            "secret_retrievable": False,
        }


class ListOperatorsHandler:
    def __init__(self, *, tx: TransactionManager) -> None:
        self._tx = tx

    def handle(
        self,
        *,
        caller: ControlActor,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        if limit < 1 or limit > 200:
            raise ValidationError("limit must be between 1 and 200.")
        status_enum = OperatorStatus(status) if status is not None else None
        with self._tx.read() as uow:
            creds = uow.operators.list_credentials(status=status_enum, limit=limit)
        return {"operators": [serialize_operator_credential(c) for c in creds]}


class RevokeOperatorHandler:
    """Revokes an OperatorCredential (`mao1.`) and immediately invalidates any active Control SSE streams."""

    def __init__(
        self,
        *,
        idempotency: IdempotencyExecutor,
        on_operator_revoked: Callable[[str], None] | None = None,
    ) -> None:
        self._idempotency = idempotency
        self._on_operator_revoked = on_operator_revoked

    def bind_revoked_notifier(self, callback: Callable[[str], None] | None) -> None:
        self._on_operator_revoked = callback

    def handle(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        credential_id: str,
    ) -> dict[str, Any]:
        _require_control_actor(caller)
        cleaned_id = require_identity(
            credential_id, field_name="credential_id", max_length=64
        )
        fp_payload = {"credential_id": cleaned_id}
        revoked_now = False

        def _exec(uow: UnitOfWork, t_now: int) -> dict[str, Any]:
            nonlocal revoked_now
            existing = uow.operators.get_by_id(cleaned_id)
            if existing is None:
                raise NotFoundError(f"OperatorCredential '{cleaned_id}' was not found.")
            if existing.status is OperatorStatus.ACTIVE:
                uow.operators.revoke(credential_id=cleaned_id, now_ms=t_now)
                revoked_now = True
            updated = uow.operators.get_by_id(cleaned_id)
            assert updated is not None
            return {
                "operator": serialize_operator_credential(updated),
                "revoked": updated.status is OperatorStatus.REVOKED,
            }

        receipt, replayed = self._idempotency.execute(
            caller=caller,
            command_name="control_operator_revoke",
            operation_id=operation_id,
            fingerprint_payload=fp_payload,
            action=_exec,
        )
        if not replayed and revoked_now and self._on_operator_revoked is not None:
            self._on_operator_revoked(cleaned_id)
        return receipt
