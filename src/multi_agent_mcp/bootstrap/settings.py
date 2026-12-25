"""Strongly typed service configuration for standalone Multi-Agent MCP Service."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy


@dataclass(frozen=True)
class ServiceSettings:
    database_path: Path
    blob_root_dir: Path
    host: str = "127.0.0.1"
    port: int = 8765
    public_mcp_url: str = "http://127.0.0.1:8765/mcp/"
    mcp_server_name: str = "multi_agent_mcp"
    allowed_hosts: tuple[str, ...] = (
        "127.0.0.1:*",
        "localhost:*",
        "[::1]:*",
        "127.0.0.1",
        "localhost",
        "testserver",
    )
    # Dedicated loopback MCP-only listener port for SSH reverse tunnels (0 = auto-bind ephemeral port; None = disabled)
    mcp_only_port: int | None = 0
    enable_delivery_orchestrator: bool = True
    enable_managed_runtime: bool = True
    delivery_poll_interval_seconds: float = 0.25
    approval_sweep_interval_seconds: float = 30.0
    # Unified HTTP Streaming lease protocol parameters
    lease_stream_heartbeat_interval_seconds: float = 15.0
    lease_stream_default_wait_ms: int = 1000
    lease_stream_max_wait_ms: int = 5000
    security_policy: ServerSecurityPolicy = field(default_factory=ServerSecurityPolicy)
    # Credential lookup map for `credential_ref` / `signing_secret_ref` / `env_secret_refs`
    secret_references: dict[str, str] = field(default_factory=dict)
    # Process-local ephemeral `mac1.` secret populated ONLY by EmbeddedServerController (NEVER persisted!)
    local_console_secret: str | None = None

    def effective_allowed_hosts(self) -> tuple[str, ...]:
        """Always keep DNS rebinding protection enabled while auto-including public_mcp_url's hostname."""
        hosts: list[str] = list(self.allowed_hosts)
        parsed = urlparse(self.public_mcp_url)
        hostname = (parsed.hostname or "").strip().lower()
        if hostname:
            for candidate in (hostname, f"{hostname}:*"):
                if candidate not in hosts:
                    hosts.append(candidate)
        return tuple(hosts)
