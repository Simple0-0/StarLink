"""Render host configuration from a single native executable + arguments pair."""

from __future__ import annotations

import json
import os
import shlex
import sysconfig
from dataclasses import dataclass
from pathlib import Path


def installed_bridge() -> str:
    """Never resolve via the user's PATH or another environment's interpreter."""
    filename = "starlink-bridge.exe" if os.name == "nt" else "starlink-bridge"
    return str(Path(sysconfig.get_path("scripts")) / filename)


def _shell(argv: list[str]) -> str:
    if os.name == "nt":
        # Displayed commands run in PowerShell. Quote values, including paths,
        # without allowing variable expansion.
        return " ".join(
            arg
            if arg and all(c.isalnum() or c in "._-" for c in arg)
            else "'" + arg.replace("'", "''") + "'"
            for arg in argv
        )
    return shlex.join(argv)


@dataclass(frozen=True, slots=True)
class BridgeCommand:
    executable: str
    endpoint: str
    token_path: str

    def args(self, *selection: str) -> list[str]:
        return ["--url", self.endpoint, "--token-file", self.token_path, *selection]

    def stdio(self, *selection: str) -> dict[str, str | list[str]]:
        return {"command": self.executable, "args": self.args(*selection)}

    def add(self, host: str, *selection: str) -> str:
        return _shell(
            [
                host,
                "mcp",
                "add",
                "multi_agent_mcp",
                "--",
                self.executable,
                *self.args(*selection),
            ]
        )

    def codex(self, *, enroll: bool) -> str:
        selection = (
            (
                "--session-mode",
                "conversation",
                "--conversation-source",
                "meta-thread-id",
                "--host-namespace",
                "codex",
                "--lease-wait-ms",
                "1000",
            )
            if enroll
            else ()
        )
        return (
            "[mcp_servers.multi_agent_mcp]\n"
            f"command = {json.dumps(self.executable, ensure_ascii=False)}\n"
            f"args = {json.dumps(self.args(*selection), ensure_ascii=False)}\n\n"
            "# 或在终端运行以下命令，二选一\n"
            f"# {self.add('codex', *selection)}\n"
        )

    def persistent(self, namespace: str, key: str) -> dict[str, str | list[str]]:
        return self.stdio(
            "--session-mode",
            "persistent",
            "--identity-key",
            key,
            "--host-namespace",
            namespace,
        )

    def claude_hook(self) -> str:
        # PreToolUse is launched by the native shell, independently of PowerShell.
        return shlex.join([self.executable, "claude-tool-hook"])
