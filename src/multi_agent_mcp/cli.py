"""Operator CLI for standalone Multi-Agent MCP Service (`init-admin`, `issue-ticket`, `serve`, `stdio-bridge`, `claude-tool-hook`, `probe-host`, `reset-resume-secret`, `import-resume-secret`, `forget-resume-binding`, `desktop`, `install-shortcut`).

Zero plaintext credential argv flags for operator or recovery operations (strictly file / env / stdin).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.bootstrap.app_factory import (
    build_application_container,
    create_combined_asgi_app,
)
from multi_agent_mcp.bootstrap.container import ApplicationContainer
from multi_agent_mcp.bootstrap.settings import ServiceSettings
from multi_agent_mcp.bootstrap.uvicorn_server import MultiAgentUvicornServer
from multi_agent_mcp.domain.model.common import NamedEntityRef


def _load_secret_references_from_env() -> dict[str, str]:
    """Load `MAM_SECRET_<REF>=<value>` environment variables into secret_references."""
    prefix = "MAM_SECRET_"
    secrets: dict[str, str] = {}
    for k, v in os.environ.items():
        if k.startswith(prefix) and v:
            secrets[k[len(prefix) :]] = v
    return secrets


def _add_secure_admin_token_args(subparser: argparse.ArgumentParser) -> None:
    """Register strictly non-argv Control Plane credential sources (`--admin-token-file`, `--admin-token-env`, `--admin-token-stdin`)."""
    subparser.add_argument(
        "--admin-token-file",
        default=None,
        help="Path to a UTF-8 file containing a Control Plane operator Bearer token (mao1.* or mac1.*).",
    )
    subparser.add_argument(
        "--admin-token-env",
        default=None,
        help="Environment variable name holding the Control Plane operator Bearer token.",
    )
    subparser.add_argument(
        "--admin-token-stdin",
        action="store_true",
        help="Read the Control Plane operator Bearer token from stdin.",
    )


def _resolve_secure_admin_token(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> str:
    sources = [
        bool(getattr(args, "admin_token_file", None)),
        bool(getattr(args, "admin_token_env", None)),
        bool(getattr(args, "admin_token_stdin", False)),
    ]
    if sum(sources) != 1:
        parser.error(
            "Provide exactly one of --admin-token-file, --admin-token-env, or --admin-token-stdin "
            "(plaintext --admin-token argv is forbidden)."
        )
    if getattr(args, "admin_token_file", None):
        raw = Path(args.admin_token_file).read_text(encoding="utf-8").strip()
        if not raw:
            parser.error(f"Admin token file is empty: {args.admin_token_file}")
        return raw
    if getattr(args, "admin_token_env", None):
        env_name = str(args.admin_token_env).strip()
        raw = os.environ.get(env_name, "").strip()
        if not raw:
            parser.error(
                f"Environment variable '{env_name}' is empty or unset for --admin-token-env."
            )
        return raw
    raw = sys.stdin.read().strip()
    if not raw:
        parser.error("No admin token received on stdin (--admin-token-stdin).")
    return raw


def _build_settings_from_args(args: argparse.Namespace) -> ServiceSettings:
    db_path = Path(args.db).resolve()
    blob_dir = (
        Path(args.blobs).resolve()
        if getattr(args, "blobs", None)
        else db_path.parent / f"{db_path.stem}_blobs"
    )
    host = getattr(args, "host", "127.0.0.1")
    port = getattr(args, "port", 8765)
    public_url = getattr(args, "public_mcp_url", None) or f"http://{host}:{port}/mcp/"
    pull_only = bool(getattr(args, "pull_only", False))
    no_managed = bool(getattr(args, "no_managed_runtime", False))
    extra_hosts = tuple(getattr(args, "allowed_host", None) or ())
    base_hosts = ServiceSettings(
        database_path=db_path, blob_root_dir=blob_dir
    ).allowed_hosts
    merged_hosts = tuple(dict.fromkeys([*base_hosts, *extra_hosts]))
    mcp_only_port_raw = getattr(args, "mcp_only_port", 0)
    mcp_only_port = (
        None
        if (
            pull_only
            or no_managed
            or mcp_only_port_raw is None
            or mcp_only_port_raw < 0
        )
        else int(mcp_only_port_raw)
    )
    return ServiceSettings(
        database_path=db_path,
        blob_root_dir=blob_dir,
        host=host,
        port=port,
        public_mcp_url=public_url,
        allowed_hosts=merged_hosts,
        mcp_only_port=mcp_only_port,
        enable_delivery_orchestrator=not pull_only,
        enable_managed_runtime=(not pull_only) and (not no_managed),
        security_policy=ServerSecurityPolicy(
            approval_request_ttl_hours=int(getattr(args, "approval_ttl_hours", 72)),
            wakeup_guard_enabled=not bool(getattr(args, "disable_wakeup_guard", False)),
            wakeup_window_seconds=int(getattr(args, "wakeup_window_seconds", 300)),
            max_agent_wakeups_per_window=int(getattr(args, "max_agent_wakeups", 12)),
            wakeup_cooldown_seconds=int(getattr(args, "wakeup_cooldown_seconds", 60)),
            runtime_idle_ttl_seconds=int(
                getattr(args, "runtime_idle_ttl_seconds", 1800)
            ),
            allow_control_plane_direct_chat_audit=not bool(
                getattr(args, "hide_direct_chats_in_control_plane", False)
            ),
            allowed_workspace_roots=tuple(
                getattr(args, "allowed_workspace_root", None) or ()
            ),
            allowed_ssh_hosts=tuple(getattr(args, "allowed_ssh_host", None) or ()),
            allowed_launch_executables=tuple(
                getattr(args, "allowed_launch_executable", None) or ()
            ),
            allowed_mcp_callback_urls=tuple(
                getattr(args, "allowed_mcp_callback_url", None) or ()
            ),
        ),
        secret_references=_load_secret_references_from_env(),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="multi-agent-mcp",
        description="Standalone Multi-Agent Collaboration MCP Service Operator CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser(
        "init-admin",
        help="Initialize SQLite schema and mint a persistent Control Plane OperatorCredential (`mao1.`).",
    )
    p_init.add_argument("--db", default="./multi_agent_mcp.sqlite")
    p_init.add_argument("--blobs", default=None)
    p_init.add_argument(
        "--name",
        default="root_operator",
        help="Operator credential display name (default: root_operator).",
    )

    p_issue = sub.add_parser(
        "issue-ticket",
        help="Issue an active manual AccessTicket (`mam1.`) for a non-enrolled pull_only or http_push AgentSession.",
    )
    p_issue.add_argument("--db", default="./multi_agent_mcp.sqlite")
    p_issue.add_argument("--blobs", default=None)
    _add_secure_admin_token_args(p_issue)
    p_issue.add_argument("--operation-id", required=True)
    p_issue.add_argument("--target-session-id", required=True)
    p_issue.add_argument("--target-session-name", required=True)
    p_issue.add_argument("--ttl-seconds", type=int, default=None)

    p_serve = sub.add_parser(
        "serve",
        help="Start standalone single-instance HTTP server exposing /mcp and /api/v1 Control Plane.",
    )
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--db", default="./multi_agent_mcp.sqlite")
    p_serve.add_argument("--blobs", default=None)
    p_serve.add_argument("--public-mcp-url", default=None)
    p_serve.add_argument(
        "--pull-only",
        action="store_true",
        help="Run pure Pull-only Core Chat Kernel with zero Delivery/Managed Runtime loaded.",
    )
    p_serve.add_argument(
        "--no-managed-runtime",
        action="store_true",
        help="Enable HTTP Push delivery without local/SSH managed CLI runtime.",
    )
    p_serve.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        help="Additional Host header pattern permitted by DNS rebinding protection (repeatable).",
    )
    p_serve.add_argument(
        "--allowed-workspace-root",
        action="append",
        default=[],
        help="Permitted workspace root directory prefix for sdk_driver agents/sessions (repeatable).",
    )
    p_serve.add_argument(
        "--allowed-ssh-host",
        action="append",
        default=[],
        help="Permitted SSH target hostname for ssh_process agents (repeatable).",
    )
    p_serve.add_argument(
        "--allowed-launch-executable",
        action="append",
        default=[],
        help="Permitted executable path/basename for sdk_driver launch specs (repeatable).",
    )
    p_serve.add_argument(
        "--allowed-mcp-callback-url",
        action="append",
        default=[],
        help="Permitted direct_url prefix for managed MCP callbacks (repeatable).",
    )
    p_serve.add_argument(
        "--mcp-only-port",
        type=int,
        default=0,
        help="Loopback port for dedicated MCP-only SSH reverse-tunnel target (0 = ephemeral, -1 = disable).",
    )
    p_serve.add_argument("--approval-ttl-hours", type=int, default=72)
    p_serve.add_argument("--disable-wakeup-guard", action="store_true")
    p_serve.add_argument("--wakeup-window-seconds", type=int, default=300)
    p_serve.add_argument("--max-agent-wakeups", type=int, default=12)
    p_serve.add_argument("--wakeup-cooldown-seconds", type=int, default=60)
    p_serve.add_argument("--runtime-idle-ttl-seconds", type=int, default=1800)
    p_serve.add_argument("--hide-direct-chats-in-control-plane", action="store_true")

    p_bridge = sub.add_parser(
        "stdio-bridge",
        help="Bridge stdio MCP clients (e.g. Codex Desktop, Codex CLI, Claude Code, Claude Desktop) to an authenticated HTTP /mcp/ server.",
    )
    p_bridge.add_argument(
        "--url",
        default="http://127.0.0.1:8765/mcp/",
        help="Target Multi-Agent MCP HTTP endpoint URL.",
    )
    p_bridge.add_argument(
        "--token-file",
        default=None,
        help="Path to a UTF-8 file containing a Session AccessTicket (mam1.*) or Agent Enrollment Token (mae1.*).",
    )
    p_bridge.add_argument(
        "--token-env",
        default="MAM_ACCESS_TOKEN",
        help="Fallback environment variable holding the token when --token-file is omitted.",
    )
    p_bridge.add_argument(
        "--session-mode",
        choices=["ephemeral", "conversation", "persistent", "workspace"],
        default=None,
        help="Required explicit identity mode when using an mae1.* enrollment token (never silently defaults to ephemeral).",
    )
    p_bridge.add_argument(
        "--conversation-source",
        choices=["explicit", "env", "meta-thread-id", "claude-tool-hook"],
        default="explicit",
        help="Authoritative native conversation ID source when --session-mode=conversation.",
    )
    p_bridge.add_argument(
        "--host-namespace",
        default=None,
        help="Canonical lowercase host namespace (e.g. codex, claude_code, client, workspace).",
    )
    p_bridge.add_argument("--conversation-id", default=None)
    p_bridge.add_argument("--conversation-id-env", default=None)
    p_bridge.add_argument("--identity-key", default=None)
    p_bridge.add_argument(
        "--session-name",
        default=None,
        help="Explicit initial name. If omitted, a new conversation first calls self_profile with name.",
    )
    p_bridge.add_argument("--role-description", default="")
    p_bridge.add_argument(
        "--initial-prompt-file",
        type=Path,
        help="Private UTF-8 introduction for new identities only",
    )
    p_bridge.add_argument(
        "--workspace-root",
        default=None,
        help="Optional explicit display workspace path for pull_only enrollment (never auto-guessed).",
    )
    p_bridge.add_argument(
        "--model",
        default=None,
        help="Optional explicit display model name for pull_only enrollment.",
    )
    p_bridge.add_argument("--state-dir", default=None)
    p_bridge.add_argument("--correlation-dir", default=None)
    p_bridge.add_argument(
        "--handle-idle-release-seconds",
        type=float,
        default=300.0,
        help="Idle seconds before multi-handle bridge releases inactive handle leases (0 disables).",
    )
    p_bridge.add_argument(
        "--lease-wait-ms",
        type=int,
        default=1000,
        help="Bounded handover wait budget in milliseconds when reconnecting immediately after prior client exit (default: 1000).",
    )
    p_bridge.add_argument("--timeout", type=float, default=60.0)

    p_hook = sub.add_parser(
        "claude-tool-hook",
        help="Claude Code PreToolUse command hook recording exact `tool_use_id -> session_id` correlation (no argument rewrite).",
    )
    p_hook.add_argument("--correlation-dir", default=None)

    p_probe = sub.add_parser(
        "probe-host",
        help="Privacy-safe host identity capability diagnostic (emits presence flags only, never secret or raw env values).",
    )
    p_probe.add_argument("--correlation-dir", default=None)

    p_reset = sub.add_parser(
        "reset-resume-secret",
        help="High-trust operator command to reset a lost AgentSession resume secret (mar1.) and revoke enrollment-lease tickets.",
    )
    p_reset.add_argument("--db", required=True)
    p_reset.add_argument("--blobs", default="./multi_agent_mcp_blobs")
    _add_secure_admin_token_args(p_reset)
    p_reset.add_argument("--session-id", required=True)
    p_reset.add_argument("--operation-id", required=True)
    p_reset.add_argument(
        "--verify-host-namespace",
        default=None,
        help="Verify already-bound session host_namespace BEFORE invalidating old mar1.",
    )
    p_reset.add_argument(
        "--verify-identity-key",
        default=None,
        help="Verify already-bound session client_identity_key BEFORE invalidating old mar1.",
    )

    p_imp = sub.add_parser(
        "import-resume-secret",
        help="Verify against server and atomically import a reset `mar1.` resume secret into local protected v2 storage.",
    )
    p_imp.add_argument("--url", default="http://127.0.0.1:8765")
    p_imp.add_argument("--enrollment-id", required=True)
    p_imp.add_argument("--session-id", required=True)
    p_imp.add_argument(
        "--session-mode",
        choices=["conversation", "persistent", "workspace"],
        required=True,
    )
    p_imp.add_argument("--host-namespace", required=True)
    p_imp.add_argument("--identity-key", required=True)
    p_imp.add_argument("--state-dir", default=None)
    p_imp.add_argument(
        "--token-file",
        default=None,
        help="Path to `mae1.` enrollment token file for server-side verify-resume check before writing.",
    )
    p_imp.add_argument(
        "--token-env",
        default=None,
        help="Environment variable holding `mae1.` enrollment token for server-side verify-resume check.",
    )
    _add_secure_admin_token_args(p_imp)
    p_imp.add_argument("--secret-file", default=None)
    p_imp.add_argument("--secret-stdin", action="store_true")
    p_imp.add_argument(
        "--delete-secret-file",
        action="store_true",
        help="Delete --secret-file ONLY AFTER server verification and atomic local write both succeed.",
    )

    p_forget = sub.add_parser(
        "forget-resume-binding",
        help="Explicitly remove ONE local protected v2 resume binding after closing/abandoning its server AgentSession.",
    )
    p_forget.add_argument("--url", default="http://127.0.0.1:8765")
    p_forget.add_argument("--enrollment-id", required=True)
    p_forget.add_argument(
        "--session-mode",
        choices=["conversation", "persistent", "workspace"],
        required=True,
    )
    p_forget.add_argument("--host-namespace", required=True)
    p_forget.add_argument("--identity-key", required=True)
    p_forget.add_argument("--state-dir", default=None)

    p_desktop = sub.add_parser(
        "desktop",
        help="Launch the pure-Python PySide6 native desktop application.",
    )
    p_desktop.add_argument("--data-dir", default=None)
    p_desktop.add_argument("--db", default=None)
    p_desktop.add_argument("--blobs", default=None)
    p_desktop.add_argument("--host", default="127.0.0.1")
    p_desktop.add_argument("--port", type=int, default=8765)
    p_desktop.add_argument("--token-file", default=None)
    p_desktop.add_argument("--remote-url", default=None)
    p_desktop.add_argument("--pull-only", action="store_true")
    p_desktop.add_argument("--no-managed-runtime", action="store_true")
    p_desktop.add_argument("--disable-wakeup-guard", action="store_true")
    p_desktop.add_argument("--wakeup-window-seconds", type=int, default=None)
    p_desktop.add_argument("--max-agent-wakeups", type=int, default=None)
    p_desktop.add_argument("--wakeup-cooldown-seconds", type=int, default=None)
    p_desktop.add_argument("--runtime-idle-ttl-seconds", type=int, default=None)
    p_desktop.add_argument("--hide-direct-chats-in-control-plane", action="store_true")

    p_sc = sub.add_parser(
        "install-shortcut",
        help="Create a Windows no-console desktop shortcut (.lnk) launching `multi-agent-mcp desktop`.",
    )
    p_sc.add_argument("--target-dir", default=None)
    p_sc.add_argument("--name", default="Multi-Agent MCP.lnk")
    p_sc.add_argument("--db", default=None)
    p_sc.add_argument("--data-dir", default=None)

    return parser


def run_cli(argv: list[str] | None = None) -> dict[str, Any] | None:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "stdio-bridge":
        from multi_agent_mcp.interfaces.mcp.stdio_bridge import (
            StdioToHttpMcpBridge,
            resolve_bearer_token,
        )

        token = resolve_bearer_token(
            token_file=Path(args.token_file) if args.token_file else None,
            token_env=args.token_env,
        )
        if token.startswith("mae1.") and not args.session_mode:
            parser.error(
                "--session-mode (conversation|persistent|workspace|ephemeral) is required when using an mae1. enrollment token."
            )
        conv_source = args.conversation_source
        if (
            args.session_mode == "conversation"
            and conv_source == "explicit"
            and not args.conversation_id
            and args.conversation_id_env
        ):
            conv_source = "env"
        bridge = StdioToHttpMcpBridge(
            mcp_url=args.url,
            bearer_token=token,
            timeout_seconds=args.timeout,
            session_mode=args.session_mode,
            conversation_source=conv_source,
            host_namespace=args.host_namespace,
            conversation_id=args.conversation_id,
            conversation_id_env=args.conversation_id_env,
            identity_key=args.identity_key,
            session_name=args.session_name,
            role_description=args.role_description,
            initial_prompt=args.initial_prompt_file.read_text(encoding="utf-8")
            if args.initial_prompt_file
            else "",
            workspace_root=args.workspace_root,
            model=args.model,
            state_dir=Path(args.state_dir) if args.state_dir else None,
            correlation_dir=(
                Path(args.correlation_dir) if args.correlation_dir else None
            ),
            handle_idle_release_seconds=args.handle_idle_release_seconds,
            lease_wait_ms=args.lease_wait_ms,
        )
        asyncio.run(bridge.serve_streams())
        return None

    if args.command == "claude-tool-hook":
        from multi_agent_mcp.interfaces.mcp.tool_use_correlator import (
            handle_claude_pre_tool_use_hook,
        )

        raw_stdin = sys.stdin.read()
        return handle_claude_pre_tool_use_hook(
            raw_stdin,
            correlation_dir=(
                Path(args.correlation_dir) if args.correlation_dir else None
            ),
        )

    if args.command == "probe-host":
        from multi_agent_mcp.interfaces.mcp.tool_use_correlator import (
            probe_host_diagnostics,
        )

        return probe_host_diagnostics(
            correlation_dir=(
                Path(args.correlation_dir) if args.correlation_dir else None
            )
        )

    if args.command == "import-resume-secret":
        from multi_agent_mcp.client.enrollment_client import (
            AgentEnrollmentClient,
            _is_loopback_url,
            _normalize_api_base_url,
            _parse_server_error,
            default_bridge_state_dir,
            verified_import_resume_secret,
        )

        if bool(args.secret_file) == bool(args.secret_stdin):
            parser.error(
                "Provide exactly one of --secret-file or --secret-stdin (never pass mar1. on the command line)."
            )
        has_enr_tok = bool(args.token_file) or bool(args.token_env)
        has_adm_tok = (
            bool(args.admin_token_file)
            or bool(args.admin_token_env)
            or bool(args.admin_token_stdin)
        )
        if has_enr_tok == has_adm_tok:
            parser.error(
                "Provide either (--token-file/--token-env for mae1.) OR (--admin-token-file/--admin-token-env/--admin-token-stdin) "
                "so the server can verify the binding before writing local state."
            )
        if args.secret_stdin and args.admin_token_stdin:
            parser.error(
                "Cannot read both --secret-stdin and --admin-token-stdin from stdin."
            )

        if args.secret_file:
            raw_secret = Path(args.secret_file).read_text(encoding="utf-8").strip()
        else:
            raw_secret = sys.stdin.read().strip()

        state_dir = (
            Path(args.state_dir) if args.state_dir else default_bridge_state_dir()
        )
        norm_url = _normalize_api_base_url(args.url)

        if has_enr_tok:
            if args.token_file:
                mae_tok = Path(args.token_file).read_text(encoding="utf-8").strip()
            else:
                mae_tok = os.environ.get(str(args.token_env).strip(), "").strip()
            if not mae_tok:
                parser.error("Enrollment token is empty for import-resume-secret.")
            sdk = AgentEnrollmentClient(
                api_base_url=norm_url,
                enrollment_token=mae_tok,
                state_dir=state_dir,
                enable_background_renew=False,
            )
            try:
                saved_path = sdk.import_resume_secret(
                    session_id=args.session_id,
                    resume_secret=raw_secret,
                    session_mode=args.session_mode,
                    host_namespace=args.host_namespace,
                    client_identity_key=args.identity_key,
                )
            finally:
                sdk.close_all()
        else:
            adm_tok = _resolve_secure_admin_token(args, parser)
            with httpx.Client(
                timeout=30.0,
                follow_redirects=True,
                trust_env=not _is_loopback_url(norm_url),
            ) as cli:

                def _verify_ctrl() -> dict[str, Any]:
                    resp = cli.post(
                        f"{norm_url}/api/v1/sessions/{args.session_id.strip()}/verify-resume",
                        headers={
                            "Authorization": f"Bearer {adm_tok}",
                            "Content-Type": "application/json",
                            "Accept": "application/json",
                        },
                        json={
                            "client_identity_key": args.identity_key,
                            "host_namespace": args.host_namespace,
                            "resume_secret": raw_secret,
                            "session_mode": args.session_mode,
                        },
                    )
                    if resp.status_code >= 400:
                        raise _parse_server_error(
                            resp,
                            path=f"/api/v1/sessions/{args.session_id.strip()}/verify-resume",
                        )
                    return dict(resp.json())

                saved_path = verified_import_resume_secret(
                    api_base_url=norm_url,
                    enrollment_id=args.enrollment_id,
                    session_id=args.session_id,
                    resume_secret=raw_secret,
                    session_mode=args.session_mode,
                    host_namespace=args.host_namespace,
                    client_identity_key=args.identity_key,
                    verify_fn=_verify_ctrl,
                    state_dir=state_dir,
                )

        # ONLY delete --secret-file AFTER server verification AND atomic disk write BOTH succeeded.
        if args.secret_file and args.delete_secret_file:
            Path(args.secret_file).unlink(missing_ok=True)
        return {
            "ok": True,
            "session_id": args.session_id,
            "state_path": str(saved_path),
        }

    if args.command == "forget-resume-binding":
        from multi_agent_mcp.client.enrollment_client import (
            ProtectedResumeStore,
            compute_local_store_key_hash,
            default_bridge_state_dir,
        )

        state_dir = (
            Path(args.state_dir) if args.state_dir else default_bridge_state_dir()
        )
        key_hash = compute_local_store_key_hash(
            api_base_url=args.url,
            enrollment_id=args.enrollment_id,
            session_mode=args.session_mode,
            host_namespace=args.host_namespace,
            client_identity_key=args.identity_key,
        )
        store = ProtectedResumeStore(state_dir=state_dir, key_hash=key_hash)
        with store.locked():
            removed = store.delete_binding()
        return {
            "ok": True,
            "removed": removed,
            "state_path": str(store.state_path),
        }

    if args.command == "desktop":
        try:
            from multi_agent_mcp.interfaces.desktop.app import launch_desktop_app
        except ImportError as exc:
            raise SystemExit(
                'PySide6 desktop runtime is not installed. Run: pip install "multi-agent-mcp[desktop]"'
            ) from exc
        code = launch_desktop_app(
            data_dir=Path(args.data_dir) if args.data_dir else None,
            db_path=Path(args.db) if args.db else None,
            blob_dir=Path(args.blobs) if args.blobs else None,
            host=args.host,
            port=args.port,
            token_file=Path(args.token_file) if args.token_file else None,
            remote_url=args.remote_url,
            pull_only=bool(args.pull_only),
            no_managed_runtime=bool(args.no_managed_runtime),
            disable_wakeup_guard=bool(args.disable_wakeup_guard),
            wakeup_window_seconds=args.wakeup_window_seconds,
            max_agent_wakeups=args.max_agent_wakeups,
            wakeup_cooldown_seconds=args.wakeup_cooldown_seconds,
            runtime_idle_ttl_seconds=args.runtime_idle_ttl_seconds,
            hide_direct_chats=bool(args.hide_direct_chats_in_control_plane),
        )
        if code != 0:
            raise SystemExit(code)
        return None

    if args.command == "install-shortcut":
        from multi_agent_mcp.interfaces.desktop.shortcut import (
            install_windows_desktop_shortcut,
        )

        lnk = install_windows_desktop_shortcut(
            target_dir=Path(args.target_dir) if args.target_dir else None,
            shortcut_name=args.name,
            db_path=Path(args.db) if args.db else None,
            data_dir=Path(args.data_dir) if args.data_dir else None,
        )
        return {"ok": True, "shortcut_path": str(lnk)}

    settings = _build_settings_from_args(args)

    if args.command == "init-admin":
        container = ApplicationContainer(settings)
        try:
            return container.bootstrap_operator_credential(name=args.name)
        finally:
            container.tx.close()

    if args.command == "issue-ticket":
        admin_token = _resolve_secure_admin_token(args, parser)
        container = ApplicationContainer(settings)
        try:
            admin = container.authenticator.authenticate_control_plane(
                f"Bearer {admin_token}"
            )
            sess_ref = NamedEntityRef(
                name=args.target_session_name, id=args.target_session_id
            )
            return container.issue_ticket.handle(
                caller=admin,
                operation_id=args.operation_id,
                target_session_ref=sess_ref,
                ttl_seconds=args.ttl_seconds,
            )
        finally:
            container.tx.close()

    if args.command == "reset-resume-secret":
        admin_token = _resolve_secure_admin_token(args, parser)
        container = ApplicationContainer(settings)
        try:
            admin = container.authenticator.authenticate_control_plane(
                f"Bearer {admin_token}"
            )
            return container.reset_session_resume_secret.handle(
                caller=admin,
                operation_id=args.operation_id,
                session_id=args.session_id,
                verify_host_namespace=args.verify_host_namespace,
                verify_client_identity_key=args.verify_identity_key,
            )
        finally:
            container.tx.close()

    if args.command == "serve":
        container = build_application_container(settings)
        app = create_combined_asgi_app(container)
        config = uvicorn.Config(app, host=settings.host, port=settings.port)
        server = MultiAgentUvicornServer(
            config, on_begin_shutdown=container.begin_shutdown
        )
        server.run()
        return None

    parser.error(f"Unknown command: {args.command}")
    return None


def main(argv: list[str] | None = None) -> None:
    result = run_cli(argv)
    if result is not None:
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
