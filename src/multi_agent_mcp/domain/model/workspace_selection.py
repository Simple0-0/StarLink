"""Resolve a managed session's ordered directories against one registered environment."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, NotRequired, TypedDict

from multi_agent_mcp.domain.canonical import (
    normalize_workspace_path,
    require_single_line_name,
    workspace_path_compare_key,
)
from multi_agent_mcp.domain.errors import ConflictError, ValidationError
from multi_agent_mcp.domain.model.agent import (
    MAX_WORKSPACES_PER_AGENT,
    RegisteredAgent,
    TransportKind,
    WorkspaceEntry,
)


class ReviewedWorkspace(TypedDict):
    name: str
    path: str
    add: bool


class SessionCreationIntent(TypedDict):
    """Private, immutable approval payload. The reserved identity is published only on commit."""

    session: dict[str, str]
    description: str
    initial_prompt: str
    model: str
    runtime_config: dict[str, Any]
    environment: str
    expected_workspaces_version: int | None
    workspaces: list[ReviewedWorkspace]
    project_ids: NotRequired[list[str]]
    workspace_source: NotRequired[str]


@dataclass(frozen=True)
class WorkspaceSelection:
    kind: Literal["name", "path"]
    value: str

    def __post_init__(self) -> None:
        if self.kind not in ("name", "path"):
            raise ValidationError("Workspace kind must be name or path.")
        object.__setattr__(
            self,
            "value",
            require_single_line_name(
                self.value,
                field_name="workspace.value",
                max_length=64 if self.kind == "name" else 1024,
            ),
        )

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "value": self.value}


def _available_name(leaf: str, taken: set[str]) -> str:
    stem = leaf.strip()[:64].strip() or "workspace"
    name = stem
    index = 1
    while name.casefold() in taken:
        index += 1
        suffix = f"-{index}"
        name = stem[: 64 - len(suffix)] + suffix
    return name


@dataclass(frozen=True)
class SessionWorkspaces:
    """Primary first. Only entries marked as additions may extend the directory."""

    entries: tuple[WorkspaceEntry, ...]
    additions: tuple[WorkspaceEntry, ...]
    source: str

    @classmethod
    def resolve(
        cls,
        agent: RegisteredAgent,
        *,
        primary: WorkspaceSelection,
        additional: tuple[WorkspaceSelection, ...],
    ) -> SessionWorkspaces:
        ssh = agent.transport_kind is TransportKind.SSH_PROCESS
        by_path: dict[str, WorkspaceEntry] = {}
        names = {e.canonical_name_key for e in agent.workspaces}
        for entry in agent.workspaces:
            by_path.setdefault(
                workspace_path_compare_key(entry.path, is_posix=ssh), entry
            )

        selected: list[WorkspaceEntry] = []
        source = "explicit_name" if primary.kind == "name" else "explicit_path"
        choices = (primary, *additional)
        additions: list[WorkspaceEntry] = []
        for choice in choices:
            if choice.kind == "name":
                existing = agent.find_workspace(choice.value)
                if existing is None:
                    raise ValidationError(
                        "Unknown workspace name. Choose a registered name or request a new directory by path.",
                        details=agent.workspace_choices(),
                    )
                selected.append(existing)
                continue
            path = normalize_workspace_path(
                choice.value, field_name="workspace.value", require_posix=ssh
            )
            target = PurePosixPath(path) if ssh else Path(path)
            if not target.is_absolute() or (ssh and path.startswith("//")):
                raise ValidationError(
                    "Expected an absolute path on the target execution host."
                )
            key = workspace_path_compare_key(path, is_posix=ssh)
            entry = by_path.get(key)
            if entry is None:
                entry = WorkspaceEntry(
                    name=_available_name(target.name, names), path=path
                )
                names.add(entry.canonical_name_key)
                additions.append(entry)
                by_path[key] = entry
            selected.append(entry)
        if len(agent.workspaces) + len(additions) > MAX_WORKSPACES_PER_AGENT:
            raise ValidationError(
                "Adding these directories exceeds the environment workspace limit."
            )
        return cls(tuple(selected), tuple(additions), source)

    def to_review(self) -> list[ReviewedWorkspace]:
        return [
            {"name": e.name, "path": e.path, "add": e in self.additions}
            for e in self.entries
        ]

    @staticmethod
    def reviewed_additions(
        agent: RegisteredAgent, rows: list[ReviewedWorkspace]
    ) -> tuple[WorkspaceEntry, ...]:
        """A concurrent approval can satisfy an addition, but may never redirect a binding."""
        ssh = agent.transport_kind is TransportKind.SSH_PROCESS
        paths = {
            workspace_path_compare_key(e.path, is_posix=ssh) for e in agent.workspaces
        }
        pending = []
        for row in rows:
            bound = agent.find_workspace(row["name"])
            if bound and (bound.name, bound.path) == (row["name"], row["path"]):
                continue
            if (
                bound
                or not row["add"]
                or workspace_path_compare_key(row["path"], is_posix=ssh) in paths
            ):
                raise ConflictError(
                    "Workspace mapping changed. Cancel and resubmit the session request."
                )
            pending.append(WorkspaceEntry(name=row["name"], path=row["path"]))
        return tuple(pending)
