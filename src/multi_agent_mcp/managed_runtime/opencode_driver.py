"""OpenCode ACP stdio Driver (`opencode acp` + `opencode models --verbose`, Native-Default Launch, Permission-Only)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

from multi_agent_mcp.domain.canonical import now_ms
from multi_agent_mcp.domain.diagnostics import sanitize_diagnostic_text
from multi_agent_mcp.domain.errors import (
    DriverExecutionError,
    NotFoundError,
)
from multi_agent_mcp.domain.model.agent import (
    AgentDriverKind,
    ModelCatalogProjection,
    ModelEntry,
    OpenCodeEnvConfig,
    OpenCodeSessionRuntimeConfig,
    ProcessLaunchSpec,
    RegisteredAgent,
    TransportKind,
)
from multi_agent_mcp.domain.model.delivery import (
    AgentConversationSummary,
    AgentPrivateHistoryBlock,
    AgentPrivateHistoryMessage,
    ExecutionStatus,
    NativeExecutionTarget,
    NativeWorkspaceResolution,
    RuntimeInputSubmission,
    RuntimeSubmitAck,
)
from multi_agent_mcp.domain.ports.driver import (
    EphemeralWorkspaceDir,
    ManagedProcessHandle,
    RuntimeEventCallbacks,
)
from multi_agent_mcp.managed_runtime.acp_protocol import (
    AcpJsonRpcError,
    AcpStdioConnection,
    flatten_config_option_choices,
    match_choice_value,
)
from multi_agent_mcp.managed_runtime.connected_input import (
    opencode_input,
    opencode_status,
    submit_connected_input,
)
from multi_agent_mcp.managed_runtime.serial_acp_driver import SerialAcpDriver


class OpenCodeDriver(SerialAcpDriver[OpenCodeSessionRuntimeConfig]):
    driver_kind = AgentDriverKind.OPENCODE
    driver_label = "OpenCode"

    async def observe_execution(
        self, *, agent: RegisteredAgent, targets: tuple[NativeExecutionTarget, ...]
    ) -> dict[str, ExecutionStatus]:
        if len(targets) == 1 and targets[0].connection is not None:
            return {targets[0].external_session_id: await opencode_status(targets[0])}
        return {t.external_session_id: ExecutionStatus.UNKNOWN for t in targets}

    @staticmethod
    def _parse_models_verbose_output(raw_output: str) -> list[ModelEntry]:
        """Parse `opencode models --verbose` (alternating `provider/model` header + JSON metadata block)."""
        entries: list[ModelEntry] = []
        seen: set[str] = set()
        text = raw_output.strip()
        if not text:
            return []

        # Support pure JSON array/object output too (for test stubs or future CLI JSON flag)
        if text[0] in "{[":
            try:
                parsed = json.loads(text)
                items = (
                    parsed
                    if isinstance(parsed, list)
                    else (
                        parsed.get("models") or parsed.get("data") or []
                        if isinstance(parsed, dict)
                        else []
                    )
                )
                for item in items:
                    if not isinstance(item, Mapping):
                        continue
                    mid = str(
                        item.get("model_id")
                        or item.get("id")
                        or item.get("model")
                        or ""
                    ).strip()
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    dname = (
                        str(item.get("name") or item.get("displayName") or mid).strip()
                        or mid
                    )
                    entries.append(
                        ModelEntry(
                            model_id=mid,
                            display_name=dname,
                            is_default=bool(item.get("isDefault", False)),
                            effort_support="unknown",
                        )
                    )
                if entries:
                    return entries
            except json.JSONDecodeError:
                pass

        lines = text.splitlines()
        idx = 0
        while idx < len(lines):
            header = lines[idx].strip()
            idx += 1
            if not header or header.startswith("{") or header.startswith("}"):
                continue
            # Check if next non-empty line starts a JSON block
            meta: dict[str, Any] = {}
            while idx < len(lines) and not lines[idx].strip():
                idx += 1
            if idx < len(lines) and lines[idx].lstrip().startswith("{"):
                buf: list[str] = []
                depth = 0
                while idx < len(lines):
                    chunk = lines[idx]
                    idx += 1
                    buf.append(chunk)
                    depth += chunk.count("{") - chunk.count("}")
                    if depth <= 0:
                        break
                try:
                    loaded = json.loads("\n".join(buf))
                    if isinstance(loaded, dict):
                        meta = loaded
                except json.JSONDecodeError:
                    meta = {}

            mid = header.split()[0].strip()
            if not mid or "/" not in mid or mid in seen or len(mid) > 128:
                continue
            seen.add(mid)
            dname = str(meta.get("name") or mid).strip() or mid
            caps = meta.get("capabilities")
            reasoning = bool(isinstance(caps, Mapping) and caps.get("reasoning"))
            variants = meta.get("variants")
            efforts: list[str] = []
            if isinstance(variants, Mapping):
                for vname, vobj in variants.items():
                    if isinstance(vobj, Mapping):
                        eff = str(vobj.get("reasoningEffort") or vname).strip()
                    else:
                        eff = str(vname).strip()
                    if eff and eff not in efforts:
                        efforts.append(eff)
            if efforts:
                effort_support = "known_set"
            elif caps is not None and not reasoning:
                effort_support = "unsupported"
            else:
                effort_support = "unknown"
            entries.append(
                ModelEntry(
                    model_id=mid,
                    display_name=dname,
                    is_default=False,
                    effort_support=effort_support,  # type: ignore[arg-type]
                    supported_efforts=tuple(efforts),
                    default_effort=None,
                )
            )
        return entries

    async def list_models(self, *, agent: RegisteredAgent) -> ModelCatalogProjection:
        """Probe OpenCode models via `opencode models --verbose` in neutral ephemeral dir (ZERO session/LLM cost)."""
        if agent.launch_spec is None:
            raise DriverExecutionError(
                "OpenCodeDriver requires launch_spec.",
                stage="opencode_model_list",
                retryable=False,
            )
        transport = self._require_transport(agent)
        secret_env = self._resolve_secret_env(agent.launch_spec)
        secret_values = list(self._secrets.values())
        argv = (*agent.launch_spec.command, "models", "--verbose")

        eph_dir: EphemeralWorkspaceDir | None = None
        handle: ManagedProcessHandle | None = None
        try:
            eph_dir = await transport.create_ephemeral_dir(
                agent=agent, prefix="mam_opencode_models_"
            )
            handle = await transport.spawn_process(
                agent=agent,
                argv=argv,
                cwd=eph_dir.dir_path,
                env_overrides=dict(agent.launch_spec.env),
                secret_env=secret_env,
                ephemeral_dir=eph_dir,
            )
            await handle.close_stdin()

            async def _collect_all() -> str:
                assert handle is not None
                lines: list[str] = []
                while True:
                    chunk = await handle.read_line()
                    if chunk is None:
                        break
                    lines.append(chunk)
                return "".join(lines)

            output = await asyncio.wait_for(_collect_all(), timeout=25.0)
            models = self._parse_models_verbose_output(output)
            if not models:
                stderr_tail = await handle.read_stderr_tail()
                raise DriverExecutionError(
                    sanitize_diagnostic_text(
                        f"opencode models --verbose returned no parseable models. stderr={stderr_tail}",
                        secret_values=secret_values,
                    ),
                    stage="opencode_model_list",
                    retryable=True,
                )
            return ModelCatalogProjection(
                status="ok",
                completeness="authoritative",
                fetched_at_ms=now_ms(),
                probe_protocol_version="opencode_models_verbose_v1",
                models=tuple(models),
                error=None,
            )
        finally:
            if handle is not None:
                try:
                    await handle.terminate()
                except Exception:
                    pass
            if eph_dir is not None:
                try:
                    await transport.remove_ephemeral_dir(agent=agent, directory=eph_dir)
                except Exception:
                    pass

    @staticmethod
    def build_cli_argv(
        *,
        launch_spec: ProcessLaunchSpec,
        cwd: str,
    ) -> tuple[str, ...]:
        argv: list[str] = list(launch_spec.command)
        if not argv or argv[-1] != "acp":
            argv.append("acp")
        argv.extend(["--cwd", cwd])
        argv.extend(launch_spec.extra_args)
        return tuple(argv)

    async def _apply_session_configuration(
        self,
        *,
        conn: AcpStdioConnection,
        session_resp: Mapping[str, Any],
        config: OpenCodeSessionRuntimeConfig,
        model: str | None,
        force_reapply: bool = False,
    ) -> None:
        """Apply ONLY explicitly specified model / mode / effort; always reapply on cold `session/load`."""
        raw_cfgs = session_resp.get("configOptions")
        config_options: list[dict[str, Any]] = (
            [c for c in raw_cfgs if isinstance(c, dict)]
            if isinstance(raw_cfgs, list)
            else []
        )

        def _refresh(resp: Mapping[str, Any]) -> None:
            nonlocal config_options
            upd = resp.get("configOptions")
            if isinstance(upd, list):
                config_options = [c for c in upd if isinstance(c, dict)]

        def _find(
            *, ids: tuple[str, ...], categories: tuple[str, ...]
        ) -> dict[str, Any] | None:
            for cfg in config_options:
                if (
                    str(cfg.get("id") or "").lower() in ids
                    or str(cfg.get("category") or "").lower() in categories
                ):
                    return cfg
            return None

        if config.mode is not None:
            desired_mode = config.mode.value
            mode_cfg = _find(ids=("mode",), categories=("mode",))
            if mode_cfg is not None:
                choices = flatten_config_option_choices(mode_cfg)
                resolved_mode = (
                    match_choice_value(desired_mode, choices) or desired_mode
                )
                if (
                    force_reapply
                    or str(mode_cfg.get("currentValue") or "") != resolved_mode
                ):
                    try:
                        res = await conn.send_rpc(
                            method="session/set_config_option",
                            params={
                                "configId": str(mode_cfg.get("id") or "mode"),
                                "sessionId": conn.external_session_id,
                                "value": resolved_mode,
                            },
                            stage="opencode_set_mode",
                        )
                        _refresh(res)
                    except AcpJsonRpcError as exc:
                        raise DriverExecutionError(
                            f"OpenCode ACP rejected mode '{resolved_mode}': {exc.message}",
                            stage="opencode_set_mode",
                            retryable=False,
                        ) from exc
            else:
                try:
                    res = await conn.send_rpc(
                        method="session/set_mode",
                        params={
                            "modeId": desired_mode,
                            "sessionId": conn.external_session_id,
                        },
                        stage="opencode_set_mode",
                    )
                    _refresh(res)
                except AcpJsonRpcError as exc:
                    raise DriverExecutionError(
                        f"OpenCode ACP rejected mode '{desired_mode}': {exc.message}",
                        stage="opencode_set_mode",
                        retryable=False,
                    ) from exc

        if model is not None:
            model_cfg = _find(ids=("model",), categories=("model",))
            if model_cfg is not None:
                choices = flatten_config_option_choices(model_cfg)
                resolved_model = match_choice_value(model, choices) or model
                if (
                    force_reapply
                    or str(model_cfg.get("currentValue") or "") != resolved_model
                ):
                    try:
                        res = await conn.send_rpc(
                            method="session/set_config_option",
                            params={
                                "configId": str(model_cfg.get("id") or "model"),
                                "sessionId": conn.external_session_id,
                                "value": resolved_model,
                            },
                            stage="opencode_set_model",
                        )
                        _refresh(res)
                    except AcpJsonRpcError as exc:
                        raise DriverExecutionError(
                            f"OpenCode ACP rejected model '{resolved_model}': {exc.message}",
                            stage="opencode_set_model",
                            retryable=False,
                        ) from exc
            else:
                try:
                    res = await conn.send_rpc(
                        method="session/set_model",
                        params={
                            "modelId": model,
                            "sessionId": conn.external_session_id,
                        },
                        stage="opencode_set_model",
                    )
                    _refresh(res)
                except AcpJsonRpcError as exc:
                    raise DriverExecutionError(
                        f"OpenCode ACP rejected model '{model}': {exc.message}",
                        stage="opencode_set_model",
                        retryable=False,
                    ) from exc

        if config.effort is not None:
            eff_cfg = _find(
                ids=("effort", "thought_level", "reasoning_effort"),
                categories=("thought_level", "effort"),
            )
            if eff_cfg is None:
                raise DriverExecutionError(
                    f"Explicit effort '{config.effort}' was requested, but OpenCode ACP did not expose an effort option.",
                    stage="opencode_set_effort",
                    retryable=False,
                )
            choices = flatten_config_option_choices(eff_cfg)
            matched = match_choice_value(config.effort, choices)
            if choices and matched is None:
                raise DriverExecutionError(
                    f"OpenCode ACP does not support effort '{config.effort}' (available: {[c[0] for c in choices]}).",
                    stage="opencode_set_effort",
                    retryable=False,
                )
            resolved_eff = matched or config.effort
            if force_reapply or str(eff_cfg.get("currentValue") or "") != resolved_eff:
                try:
                    res = await conn.send_rpc(
                        method="session/set_config_option",
                        params={
                            "configId": str(eff_cfg.get("id") or "effort"),
                            "sessionId": conn.external_session_id,
                            "value": resolved_eff,
                        },
                        stage="opencode_set_effort",
                    )
                    _refresh(res)
                except AcpJsonRpcError as exc:
                    raise DriverExecutionError(
                        f"OpenCode ACP rejected effort '{resolved_eff}': {exc.message}",
                        stage="opencode_set_effort",
                        retryable=False,
                    ) from exc

    async def submit_input(
        self,
        submission: RuntimeInputSubmission,
        *,
        callbacks: RuntimeEventCallbacks,
    ) -> RuntimeSubmitAck:
        if submission.native_connection is not None:
            return await submit_connected_input(submission, callbacks, opencode_input)
        env_cfg = submission.agent.driver_config
        if not isinstance(env_cfg, OpenCodeEnvConfig):
            raise DriverExecutionError(
                "OpenCodeDriver requires OpenCodeEnvConfig.",
                stage="driver_config",
                retryable=False,
            )
        rt_cfg = submission.session.runtime_config
        if not isinstance(rt_cfg, OpenCodeSessionRuntimeConfig):
            raise DriverExecutionError(
                "OpenCodeDriver requires OpenCodeSessionRuntimeConfig.",
                stage="driver_config",
                retryable=False,
            )
        return await self._submit_serial(submission, callbacks=callbacks, rt_cfg=rt_cfg)

    async def _inspect_json(self, agent: RegisteredAgent, *args: str) -> Any:
        import json

        spec = agent.launch_spec
        if spec is None:
            raise DriverExecutionError(
                "Missing OpenCode launch command.", stage="opencode_inspect"
            )
        transport = self._require_transport(agent)
        folder = await transport.create_ephemeral_dir(
            agent=agent, prefix="mam_oc_read_"
        )
        handle = None
        try:
            handle = await transport.spawn_process(
                agent=agent,
                argv=(*spec.command, *args),
                cwd=folder.dir_path,
                env_overrides=dict(spec.env),
                secret_env=self._resolve_secret_env(spec),
                ephemeral_dir=folder,
            )
            await handle.close_stdin()
            lines = []
            async with asyncio.timeout(35):
                while (line := await handle.read_line()) is not None:
                    lines.append(line)
            return json.loads("".join(lines))
        except (ValueError, TimeoutError) as exc:
            raise DriverExecutionError(
                "Could not read OpenCode native data.",
                stage="opencode_inspect",
                retryable=False,
            ) from exc
        finally:
            try:
                if handle is not None:
                    await handle.terminate()
            finally:
                await transport.remove_ephemeral_dir(agent=agent, directory=folder)

    def _same_directory(
        self, agent: RegisteredAgent, root: str | None, actual: str | None
    ) -> bool:
        from multi_agent_mcp.domain.canonical import workspace_path_compare_key

        posix = agent.transport_kind is TransportKind.SSH_PROCESS
        return not root or bool(
            actual
            and workspace_path_compare_key(actual, is_posix=posix)
            == workspace_path_compare_key(root, is_posix=posix)
        )

    async def list_conversations(
        self,
        *,
        agent: RegisteredAgent,
        workspace_root: str | None = None,
    ) -> tuple[AgentConversationSummary, ...]:
        rows = await self._inspect_json(agent, "session", "list", "--format", "json")
        if not isinstance(rows, list):
            raise DriverExecutionError(
                "Invalid OpenCode session list.",
                stage="opencode_inspect",
                retryable=False,
            )
        return tuple(
            AgentConversationSummary(
                external_session_id=row["id"],
                title=(row.get("title") or row["id"])[:128],
                updated_at_ms=int(row.get("updated") or row.get("created") or 0),
                workspace=NativeWorkspaceResolution.from_paths(
                    agent, [row.get("directory")]
                ),
            )
            for row in rows
            if self._same_directory(agent, workspace_root, row.get("directory"))
        )

    async def resolve_conversation_workspace(
        self, *, agent: RegisteredAgent, external_session_id: str
    ) -> AgentConversationSummary:
        import re

        if not re.fullmatch(r"ses_[A-Za-z0-9_-]+", external_session_id):
            raise DriverExecutionError(
                "Invalid OpenCode session ID.",
                stage="opencode_inspect",
                retryable=False,
            )
        rows = await self.list_conversations(agent=agent)
        matches = [
            row for row in rows if row.external_session_id == external_session_id
        ]
        paths = [p for item in matches for p in item.workspace.candidates]
        if not matches:
            raise NotFoundError("OpenCode session not found.")
        if not paths:
            data = await self._inspect_json(agent, "export", external_session_id)
            info = data.get("info") if isinstance(data, dict) else None
            if not isinstance(info, dict) or info.get("id") != external_session_id:
                raise DriverExecutionError(
                    "OpenCode export does not match the selected session.",
                    stage="opencode_inspect",
                    retryable=False,
                )
            paths.append(info.get("directory"))
        first = matches[0]
        return AgentConversationSummary(
            external_session_id=first.external_session_id,
            title=first.title,
            updated_at_ms=first.updated_at_ms,
            workspace=NativeWorkspaceResolution.from_paths(agent, paths),
        )

    async def read_private_history(
        self,
        *,
        agent: RegisteredAgent,
        external_session_id: str,
        workspace_root: str | None = None,
        limit: int = 100,
    ) -> tuple[AgentPrivateHistoryMessage, ...]:
        import re

        if not re.fullmatch(r"ses_[A-Za-z0-9_-]+", external_session_id):
            raise DriverExecutionError(
                "Invalid OpenCode session ID.",
                stage="opencode_inspect",
                retryable=False,
            )
        data = await self._inspect_json(agent, "export", external_session_id)
        info = data["info"]
        if info["id"] != external_session_id or not self._same_directory(
            agent, workspace_root, info.get("directory")
        ):
            raise DriverExecutionError(
                "OpenCode history does not match the binding.",
                stage="opencode_inspect",
                retryable=False,
            )
        messages = []
        for item in data["messages"]:
            m = item["info"]
            if m["sessionID"] != external_session_id:
                raise DriverExecutionError(
                    "Mismatched OpenCode message owner.",
                    stage="opencode_inspect",
                    retryable=False,
                )
            blocks = []
            for part in item["parts"]:
                if part.get("type") == "text" and part.get("text"):
                    blocks.append(
                        AgentPrivateHistoryBlock(kind="text", content=part["text"])
                    )
                elif part.get("type") == "tool":
                    blocks.append(
                        AgentPrivateHistoryBlock(
                            kind="tool_use",
                            tool_name=part.get("tool"),
                            tool_call_id=part.get("callID"),
                            content=str(part.get("state", {}).get("status", "")),
                        )
                    )
            if blocks:
                messages.append(
                    AgentPrivateHistoryMessage(
                        message_id=m["id"],
                        role=m["role"],
                        blocks=tuple(blocks),
                        created_at_ms=m.get("time", {}).get("created"),
                    )
                )
        return tuple(messages[-limit:])
