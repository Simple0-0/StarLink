"""Model catalog refresh (Control Plane CAS writeback) and zero-process read-only projection query."""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Mapping
from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    ControlActor,
    LocalConsoleContext,
    OperatorContext,
)
from multi_agent_mcp.application.common.entity_qualifier import EntityQualifier
from multi_agent_mcp.domain.canonical import format_entity_id, now_ms, require_identity
from multi_agent_mcp.domain.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentWakeupMode,
    ModelCatalogMatch,
    ModelCatalogProjection,
    RegisteredAgent,
    SshProcessTransport,
)
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.ports.driver import AgentDriverRegistry
from multi_agent_mcp.domain.ports.repositories import TransactionManager


def resolve_agent_secret_env(
    agent: RegisteredAgent,
    secret_references: Mapping[str, str],
) -> dict[str, str]:
    """Collect resolved secret values referenced by an agent for provenance fingerprinting (never logged)."""
    resolved: dict[str, str] = {}
    if (
        isinstance(agent.transport, SshProcessTransport)
        and agent.transport.credential_ref is not None
        and agent.transport.credential_ref in secret_references
    ):
        resolved[f"__ssh_cred__:{agent.transport.credential_ref}"] = secret_references[
            agent.transport.credential_ref
        ]
    if agent.launch_spec is not None:
        for env_key, ref_name in agent.launch_spec.env_secret_refs.items():
            if ref_name in secret_references:
                resolved[env_key] = secret_references[ref_name]
    return resolved


def validate_session_model_and_effort(
    *,
    agent: RegisteredAgent,
    model: str | None,
    effort: str | None,
    require_model_for_managed: bool = False,
) -> tuple[str | None, ModelCatalogMatch, str | None]:
    """Validate explicit `model` and `effort` against RegisteredAgent's ModelCatalogProjection.

    Never auto-fills `agent.default_model`. Records truthful `ModelCatalogMatch` and `refresh_id`.
    """
    cleaned_model: str | None = None
    if model is not None and str(model).strip():
        cleaned_model = require_identity(
            str(model).strip(), field_name="model", max_length=128
        )

    cleaned_effort: str | None = None
    if effort is not None and str(effort).strip():
        cleaned_effort = require_identity(
            str(effort).strip(), field_name="effort", max_length=64
        )

    if agent.wakeup_mode is AgentWakeupMode.HTTP_PUSH:
        if cleaned_model is not None:
            raise ValidationError("http_push sessions must not specify model.")
        if cleaned_effort is not None:
            raise ValidationError("http_push sessions must not specify effort.")
        return None, ModelCatalogMatch.NOT_APPLICABLE, None

    if agent.wakeup_mode is AgentWakeupMode.PULL_ONLY:
        if cleaned_effort is not None:
            raise ValidationError("pull_only sessions do not accept effort.")
        return cleaned_model, ModelCatalogMatch.NOT_APPLICABLE, None

    # SDK_DRIVER
    if cleaned_model is None:
        if require_model_for_managed:
            raise ValidationError(
                "`model` is required when creating a managed AgentSession; default_model is never auto-filled."
            )
        return None, ModelCatalogMatch.NOT_APPLICABLE, None

    catalog = agent.model_catalog
    entry = catalog.find_model(cleaned_model)

    if catalog.status == "ok" and catalog.completeness == "authoritative":
        if entry is None:
            known = [m.model_id for m in catalog.models[:15]]
            raise ValidationError(
                f"Model '{cleaned_model}' is not present in the authoritative model catalog for agent '{agent.name}'. "
                f"Available models: {known}."
            )
        match = ModelCatalogMatch.MATCHED
        verified_refresh_id = catalog.refresh_id
    elif catalog.status == "ok" and entry is not None:
        match = ModelCatalogMatch.MATCHED
        verified_refresh_id = catalog.refresh_id
    else:
        match = ModelCatalogMatch.UNVERIFIED
        verified_refresh_id = None

    if cleaned_effort is not None and entry is not None:
        if entry.effort_support == "unsupported":
            raise ValidationError(
                f"Model '{cleaned_model}' on agent '{agent.name}' does not support reasoning effort."
            )
        if entry.effort_support == "known_set" and (
            cleaned_effort not in entry.supported_efforts
        ):
            raise ValidationError(
                f"Effort '{cleaned_effort}' is not supported by model '{cleaned_model}'; "
                f"supported values: {list(entry.supported_efforts)}."
            )

    return cleaned_model, match, verified_refresh_id


class ModelCatalogHandler:
    """Zero-process collaboration projection reader + Control Plane CAS model catalog refresher."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        drivers: AgentDriverRegistry,
        secret_references: Mapping[str, str] | None = None,
    ) -> None:
        self._tx = tx
        self._drivers = drivers
        self._secrets: Mapping[str, str] = secret_references or {}

    def read_for_caller(
        self,
        *,
        caller: CallerContext,
        agent_ref: NamedEntityRef,
    ) -> dict[str, Any]:
        """`collab_query(action='models')`: strictly reads persisted projection; ZERO subprocesses or SSH."""
        caller.require_tool("collab_query:models")
        with self._tx.read() as uow:
            agent = EntityQualifier.qualify_agent(uow, agent_ref, require_active=True)
        driver = self._drivers.get(agent.driver_kind)
        supports_listing = bool(
            driver is not None and driver.capabilities.supports_model_listing
        )
        supports_exec = bool(
            driver is not None and driver.capabilities.supports_managed_execution
        )
        return {
            "environment": NamedEntityRef.of(
                agent.name, agent.agent_id, entity_kind="environment"
            ).to_dict(),
            "default_model": agent.default_model,
            "driver_kind": agent.driver_kind.value,
            "model_catalog": agent.model_catalog.to_dict(),
            "supports_managed_execution": supports_exec,
            "supports_model_listing": supports_listing,
        }

    async def refresh(
        self,
        *,
        caller: ControlActor,
        agent_id: int,
    ) -> dict[str, Any]:
        if not isinstance(caller, (LocalConsoleContext, OperatorContext)):
            raise PermissionDeniedError(
                "Refreshing model catalog requires Control Plane console or operator authorization."
            )
        return await self.refresh_internal(agent_id=agent_id)

    async def refresh_internal(self, *, agent_id: int) -> dict[str, Any]:
        """Probe target environment outside DB lock and commit with env-fingerprint CAS (never bumps agent.version)."""

        def load_environment():
            with self._tx.read() as uow:
                agent = uow.agents.get_by_id(agent_id)
                if agent is None:
                    raise NotFoundError(
                        f"RegisteredAgent id '{format_entity_id(agent_id, entity_kind='agent')}' was not found."
                    )
            return agent

        agent = await self._tx.run(load_environment)

        pre_version = agent.version
        pre_fp = agent.catalog_source_fingerprint(
            resolved_secret_env=resolve_agent_secret_env(agent, self._secrets)
        )
        refresh_id = f"mc_{uuid.uuid4().hex[:16]}"

        if agent.wakeup_mode is not AgentWakeupMode.SDK_DRIVER:
            projection = ModelCatalogProjection(
                status="unsupported",
                completeness="unknown",
                fetched_at_ms=now_ms(),
                refresh_id=refresh_id,
                source_agent_version=pre_version,
                source_env_fingerprint=pre_fp,
                models=(),
                error=f"wakeup_mode='{agent.wakeup_mode.value}' does not support model catalog probing.",
            )
        else:
            driver = self._drivers.get(agent.driver_kind)
            if driver is None or not driver.capabilities.supports_model_listing:
                projection = ModelCatalogProjection(
                    status="unsupported",
                    completeness="unknown",
                    fetched_at_ms=now_ms(),
                    refresh_id=refresh_id,
                    source_agent_version=pre_version,
                    source_env_fingerprint=pre_fp,
                    models=(),
                    error=f"Driver '{agent.driver_kind.value}' does not support model catalog probing.",
                )
            else:
                try:
                    raw = await driver.list_models(agent=agent)
                    projection = dataclasses.replace(
                        raw,
                        fetched_at_ms=raw.fetched_at_ms or now_ms(),
                        refresh_id=raw.refresh_id or refresh_id,
                        source_agent_version=pre_version,
                        source_env_fingerprint=pre_fp,
                    )
                except Exception as exc:
                    projection = ModelCatalogProjection(
                        status="probe_failed",
                        completeness="unknown",
                        fetched_at_ms=now_ms(),
                        refresh_id=refresh_id,
                        source_agent_version=pre_version,
                        source_env_fingerprint=pre_fp,
                        models=(),
                        error=str(exc)[:900] or "Model catalog probe failed.",
                    )

        def save_catalog():
            with self._tx.write() as uow:
                current = uow.agents.get_by_id(agent_id)
                if current is None:
                    raise NotFoundError(
                        f"RegisteredAgent id '{format_entity_id(agent_id, entity_kind='agent')}' was not found."
                    )
                current_fp = current.catalog_source_fingerprint(
                    resolved_secret_env=resolve_agent_secret_env(current, self._secrets)
                )
                if current_fp != pre_fp:
                    raise ConflictError(
                        "RegisteredAgent execution environment changed during model catalog probe; "
                        "stale probe result was discarded."
                    )
                written = uow.agents.update_model_catalog_cas(
                    agent_id=agent_id,
                    catalog=projection,
                    expected_version=current.version,
                )
                if not written:
                    raise ConflictError(
                        "RegisteredAgent changed concurrently during model catalog writeback; retry refresh."
                    )
            return current

        current = await self._tx.run(save_catalog)

        return {
            "agent": NamedEntityRef.of(
                current.name, current.agent_id, entity_kind="agent"
            ).to_dict(),
            "model_catalog": projection.to_dict(),
        }
