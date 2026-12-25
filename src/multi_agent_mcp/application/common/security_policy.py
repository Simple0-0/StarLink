"""Service-wide outer-frame allowlists, attachment/delivery budgets, approval TTL, and runtime ticket TTL policy."""

from __future__ import annotations

import ntpath
import posixpath
from dataclasses import dataclass
from urllib.parse import urlparse

from multi_agent_mcp.domain.canonical import (
    extract_url_hostname,
    is_loopback_host,
    normalize_workspace_path,
    workspace_path_compare_key,
)
from multi_agent_mcp.domain.errors import PermissionDeniedError, ValidationError
from multi_agent_mcp.domain.model.agent import (
    AgentWakeupMode,
    McpCallbackMode,
    RegisteredAgent,
    SshProcessTransport,
    TransportKind,
    normalize_session_workspaces_for_agent,
)


@dataclass(frozen=True)
class ServerSecurityPolicy:
    max_ticket_ttl_seconds: int = 86400 * 30
    approval_request_ttl_hours: int = 72
    max_attachment_bytes: int = 10 * 1024 * 1024
    max_attachments_per_message: int = 10
    max_total_attachment_bytes_per_message: int = 20 * 1024 * 1024
    wakeup_guard_enabled: bool = True
    wakeup_window_seconds: int = 300
    max_agent_wakeups_per_window: int = 12
    wakeup_cooldown_seconds: int = 60
    allow_control_plane_direct_chat_audit: bool = True
    delivery_page_limit: int = 20
    delivery_page_max_chars: int = 200_000
    delivery_lease_ms: int = 60_000
    delivery_execution_timeout_seconds: int = 600
    delivery_max_attempts: int = 5
    max_in_flight_inputs_per_session: int = 16
    runtime_ticket_ttl_seconds: int = 3600
    runtime_ticket_refresh_margin_seconds: int = 600
    runtime_ticket_max_lifetime_seconds: int = 28800
    runtime_idle_ttl_seconds: int = 1800
    allow_remote_operator_runtime_interactions: bool = False
    runtime_interaction_wait_timeout_seconds: int = 900
    max_pending_interactions_per_runtime: int = 32
    runtime_interaction_receipt_ttl_seconds: int = 600
    max_runtime_interaction_receipts: int = 1024
    allowed_workspace_roots: tuple[str, ...] = ()
    allowed_http_callback_hosts: tuple[str, ...] = ()
    allowed_ssh_hosts: tuple[str, ...] = ()
    allowed_launch_executables: tuple[str, ...] = ()
    allowed_mcp_callback_urls: tuple[str, ...] = ()
    require_https_for_non_loopback_direct_url: bool = True

    def __post_init__(self) -> None:
        if type(self.approval_request_ttl_hours) is not int or not (
            1 <= self.approval_request_ttl_hours <= 720
        ):
            raise ValidationError(
                "approval_request_ttl_hours must be between 1 and 720."
            )
        if type(self.wakeup_guard_enabled) is not bool:
            raise ValidationError("wakeup_guard_enabled must be a bool.")
        if type(self.allow_control_plane_direct_chat_audit) is not bool:
            raise ValidationError(
                "allow_control_plane_direct_chat_audit must be a bool."
            )
        if type(self.wakeup_window_seconds) is not int or not (
            10 <= self.wakeup_window_seconds <= 86400
        ):
            raise ValidationError("wakeup_window_seconds must be between 10 and 86400.")
        if type(self.max_agent_wakeups_per_window) is not int or not (
            1 <= self.max_agent_wakeups_per_window <= 1000
        ):
            raise ValidationError(
                "max_agent_wakeups_per_window must be between 1 and 1000."
            )
        if type(self.wakeup_cooldown_seconds) is not int or not (
            1 <= self.wakeup_cooldown_seconds <= 3600
        ):
            raise ValidationError("wakeup_cooldown_seconds must be between 1 and 3600.")
        if type(self.delivery_page_max_chars) is not int or not (
            1024 <= self.delivery_page_max_chars <= 262_144
        ):
            raise ValidationError(
                "delivery_page_max_chars must be between 1024 and 262144."
            )
        if type(self.max_in_flight_inputs_per_session) is not int or not (
            1 <= self.max_in_flight_inputs_per_session <= 64
        ):
            raise ValidationError(
                "max_in_flight_inputs_per_session must be between 1 and 64."
            )
        if type(self.runtime_ticket_ttl_seconds) is not int or not (
            2 <= self.runtime_ticket_ttl_seconds <= 86400
        ):
            raise ValidationError(
                "runtime_ticket_ttl_seconds must be between 2 and 86400."
            )
        if (
            type(self.runtime_ticket_refresh_margin_seconds) is not int
            or self.runtime_ticket_refresh_margin_seconds < 1
            or self.runtime_ticket_refresh_margin_seconds
            >= self.runtime_ticket_ttl_seconds
        ):
            raise ValidationError(
                "runtime_ticket_refresh_margin_seconds must be >= 1 and < runtime_ticket_ttl_seconds."
            )
        if (
            type(self.runtime_ticket_max_lifetime_seconds) is not int
            or self.runtime_ticket_max_lifetime_seconds
            < self.runtime_ticket_ttl_seconds
            or self.runtime_ticket_max_lifetime_seconds > 86400 * 7
        ):
            raise ValidationError(
                "runtime_ticket_max_lifetime_seconds must be >= runtime_ticket_ttl_seconds and <= 604800."
            )
        if type(self.runtime_idle_ttl_seconds) is not int or not (
            1 <= self.runtime_idle_ttl_seconds <= 86400
        ):
            raise ValidationError(
                "runtime_idle_ttl_seconds must be between 1 and 86400."
            )
        if type(self.delivery_execution_timeout_seconds) is not int or (
            self.delivery_execution_timeout_seconds < 1
        ):
            raise ValidationError("delivery_execution_timeout_seconds must be >= 1.")
        if type(self.allow_remote_operator_runtime_interactions) is not bool:
            raise ValidationError(
                "allow_remote_operator_runtime_interactions must be a bool."
            )
        if type(self.runtime_interaction_wait_timeout_seconds) is not int or not (
            1 <= self.runtime_interaction_wait_timeout_seconds <= 86400
        ):
            raise ValidationError(
                "runtime_interaction_wait_timeout_seconds must be between 1 and 86400."
            )
        if type(self.max_pending_interactions_per_runtime) is not int or not (
            1 <= self.max_pending_interactions_per_runtime <= 256
        ):
            raise ValidationError(
                "max_pending_interactions_per_runtime must be between 1 and 256."
            )
        if type(self.runtime_interaction_receipt_ttl_seconds) is not int or not (
            1 <= self.runtime_interaction_receipt_ttl_seconds <= 86400
        ):
            raise ValidationError(
                "runtime_interaction_receipt_ttl_seconds must be between 1 and 86400."
            )
        if type(self.max_runtime_interaction_receipts) is not int or not (
            16 <= self.max_runtime_interaction_receipts <= 10000
        ):
            raise ValidationError(
                "max_runtime_interaction_receipts must be between 16 and 10000."
            )

    @property
    def approval_request_ttl_ms(self) -> int:
        return self.approval_request_ttl_hours * 3600 * 1000

    @property
    def stop_accept_buffer_seconds(self) -> int:
        """Drain window before hard ticket expiry where no new mid-turn inputs are accepted."""
        return max(
            1,
            min(
                self.runtime_ticket_max_lifetime_seconds // 4,
                self.delivery_execution_timeout_seconds + 60,
            ),
        )

    @property
    def runtime_monitor_interval_seconds(self) -> float:
        """Adaptive heartbeat interval matching lease renewal and active ticket refresh cadence."""
        return max(
            0.05,
            min(
                self.delivery_lease_ms / 3000.0,
                self.runtime_ticket_refresh_margin_seconds / 2.0,
                20.0,
            ),
        )

    def is_workspace_path_allowed(
        self,
        normalized_path: str,
        *,
        is_posix: bool,
    ) -> bool:
        """Check whether an already-normalized absolute workspace path falls within `allowed_workspace_roots`."""
        if not self.allowed_workspace_roots:
            return True
        cand_key = workspace_path_compare_key(normalized_path, is_posix=is_posix)
        for root in self.allowed_workspace_roots:
            try:
                norm_root = normalize_workspace_path(
                    root,
                    field_name="allowed_workspace_roots",
                    require_posix=is_posix,
                )
            except ValidationError:
                continue
            root_key = workspace_path_compare_key(norm_root, is_posix=is_posix)
            if cand_key == root_key:
                return True
            if root_key == "/" and cand_key.startswith("/"):
                return True
            if root_key.endswith("/"):
                if cand_key.startswith(root_key):
                    return True
            elif cand_key.startswith(root_key + "/"):
                return True
        return False

    def validate_workspace_path_allowed(
        self,
        normalized_path: str,
        *,
        is_posix: bool,
        field_name: str = "workspace_root",
    ) -> None:
        if not self.is_workspace_path_allowed(normalized_path, is_posix=is_posix):
            raise PermissionDeniedError(
                f"{field_name} '{normalized_path}' is outside allowed_workspace_roots."
            )

    def validate_session_workspaces(
        self,
        *,
        agent: RegisteredAgent,
        workspace_root: str | None,
        additional_workspaces: tuple[str, ...] | list[str] | None,
    ) -> tuple[str | None, tuple[str, ...]]:
        """Validate & normalize AgentSession workspaces against domain rules and instance outer-frame."""
        norm_primary, norm_extras = normalize_session_workspaces_for_agent(
            agent=agent,
            workspace_root=workspace_root,
            additional_workspaces=additional_workspaces,
        )
        if (
            agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER
            and self.allowed_workspace_roots
            and norm_primary is not None
        ):
            is_posix = agent.transport_kind is TransportKind.SSH_PROCESS
            self.validate_workspace_path_allowed(
                norm_primary, is_posix=is_posix, field_name="workspace_root"
            )
            for idx, extra_dir in enumerate(norm_extras):
                self.validate_workspace_path_allowed(
                    extra_dir,
                    is_posix=is_posix,
                    field_name=f"additional_workspaces[{idx}]",
                )
        return norm_primary, norm_extras

    def validate_agent_registration_constraints(self, agent: RegisteredAgent) -> None:
        if (
            agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER
            and agent.launch_spec is not None
            and self.allowed_launch_executables
        ):
            exe = agent.launch_spec.command[0]
            exe_norm = exe.replace("\\", "/").lower()
            exe_base = posixpath.basename(exe_norm)
            allowed_set = {
                item.replace("\\", "/").lower()
                for item in self.allowed_launch_executables
            }
            if exe_norm not in allowed_set and exe_base not in allowed_set:
                raise PermissionDeniedError(
                    f"Launch executable '{exe}' is not permitted by allowed_launch_executables."
                )

        if isinstance(agent.transport, SshProcessTransport) and self.allowed_ssh_hosts:
            target_host = agent.transport.host.strip().lower()
            allowed_ssh = {h.strip().lower() for h in self.allowed_ssh_hosts}
            if target_host not in allowed_ssh:
                raise PermissionDeniedError(
                    f"SSH host '{agent.transport.host}' is not in allowed_ssh_hosts."
                )

        if (
            agent.wakeup_mode is AgentWakeupMode.SDK_DRIVER
            and self.allowed_workspace_roots
        ):
            is_posix = agent.transport_kind is TransportKind.SSH_PROCESS
            for ws in agent.workspaces:
                self.validate_workspace_path_allowed(
                    ws.path,
                    is_posix=is_posix,
                    field_name=f"workspace['{ws.name}'].path",
                )

        if (
            agent.mcp_callback is not None
            and agent.mcp_callback.mode is McpCallbackMode.DIRECT_URL
            and agent.mcp_callback.direct_url is not None
        ):
            url = agent.mcp_callback.direct_url
            host = extract_url_hostname(url)
            if (
                self.require_https_for_non_loopback_direct_url
                and not is_loopback_host(host)
                and not url.startswith("https://")
            ):
                raise PermissionDeniedError(
                    f"Non-loopback mcp_callback.direct_url '{url}' must use https://."
                )
            if self.allowed_mcp_callback_urls:
                normalized_url = url.rstrip("/")
                permitted = any(
                    normalized_url == entry.rstrip("/")
                    or normalized_url.startswith(entry.rstrip("/") + "/")
                    for entry in self.allowed_mcp_callback_urls
                )
                if not permitted:
                    raise PermissionDeniedError(
                        f"mcp_callback.direct_url '{url}' is not in allowed_mcp_callback_urls."
                    )

        if (
            agent.transport.kind is TransportKind.HTTP
            and self.allowed_http_callback_hosts
        ):
            parsed = urlparse(agent.transport.callback_url)
            host = (parsed.hostname or "").lower()
            allowed_hosts = {h.lower() for h in self.allowed_http_callback_hosts}
            if host not in allowed_hosts:
                raise PermissionDeniedError(
                    f"callback_url host '{host}' is not in allowed_http_callback_hosts."
                )

    def validate_attachment_size(self, byte_size: int) -> None:
        if byte_size > self.max_attachment_bytes:
            raise ValidationError(
                f"Attachment size {byte_size} bytes exceeds limit {self.max_attachment_bytes} bytes."
            )

    @staticmethod
    def normalize_path_prefix_safe(path: str) -> str:
        return (
            posixpath.normpath(path) if posixpath.isabs(path) else ntpath.normpath(path)
        )
