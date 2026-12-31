"""Desktop launcher and protected local enrollment operations."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="multi-agent-mcp",
        description="StarLink desktop and enrollment client",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser(
        "probe-host",
        help="Privacy-safe host identity capability diagnostic (emits presence flags only, never secret or raw env values).",
    )
    p_probe.add_argument("--correlation-dir", default=None)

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

    if args.command == "probe-host":
        from multi_agent_mcp.client.host_probe import (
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

    parser.error("Unknown client operation.")


def main(argv: list[str] | None = None) -> None:
    result = run_cli(argv)
    if result is not None:
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
