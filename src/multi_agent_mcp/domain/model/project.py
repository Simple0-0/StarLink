"""Shared workspace organization. Project membership never grants collaboration access."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    parse_entity_id,
    require_non_negative_int,
    require_positive_int,
    require_single_line_name,
)
from multi_agent_mcp.domain.errors import ValidationError

ProjectItemKind = Literal["chat", "session"]


def parse_directory_id(value: object, kind: str) -> int:
    """Project commands accept canonical typed IDs only, including in batch inputs."""
    if not isinstance(value, str) or not value.isascii() or len(value) > 23:
        raise ValidationError(f"Invalid {kind} ID.")
    number = parse_entity_id(value, entity_kind=kind)
    if value != format_entity_id(number, entity_kind=kind):
        raise ValidationError(f"Expected a canonical {kind} ID.")
    return number


def parse_project_ids(values: list[str] | tuple[str, ...]) -> tuple[int, ...]:
    if not isinstance(values, (list, tuple)):
        raise ValidationError("Project IDs must be an array.")
    return tuple(sorted({parse_directory_id(item, "project") for item in values}))


def public_project_ids(ids: tuple[int, ...]) -> list[str]:
    return [format_entity_id(i, entity_kind="project") for i in ids]


def project_ids_field(ids: tuple[int, ...]) -> dict[str, list[str]]:
    """An empty selection carries no instruction, including in the command fingerprint."""
    return {"project_ids": public_project_ids(ids)} if ids else {}


@dataclass(frozen=True)
class ProjectDelta:
    add: tuple[int, ...]
    remove: tuple[int, ...]

    @classmethod
    def parse(
        cls, add: list[str] | tuple[str, ...], remove: list[str] | tuple[str, ...]
    ) -> ProjectDelta:
        change = cls(parse_project_ids(add), parse_project_ids(remove))
        if set(change.add).intersection(change.remove):
            raise ValidationError("The same project cannot be added and removed.")
        return change

    def __bool__(self) -> bool:
        return bool(self.add or self.remove)

    def fingerprint(self) -> dict[str, tuple[int, ...]]:
        return (
            {"add_project_ids": self.add, "remove_project_ids": self.remove}
            if self
            else {}
        )


@dataclass(frozen=True)
class ProjectScope:
    mode: Literal["all", "unassigned", "project"] = "all"
    project_id: int | None = None

    def __post_init__(self) -> None:
        if self.mode not in ("all", "unassigned", "project"):
            raise ValidationError("Unknown project scope.")
        if self.mode == "project":
            require_positive_int(self.project_id, field_name="project_id")
        elif self.project_id is not None:
            raise ValidationError("Only a single project scope accepts project_id.")


@dataclass(frozen=True)
class ControlProject:
    project_id: int
    name: str
    version: int = 0

    def __post_init__(self) -> None:
        require_positive_int(self.project_id, field_name="project_id")
        require_non_negative_int(self.version, field_name="version")
        object.__setattr__(self, "name", self.clean_name(self.name))

    @staticmethod
    def clean_name(value: str) -> str:
        return require_single_line_name(value, field_name="project.name", max_length=64)

    def reference(self) -> dict[str, str]:
        return {
            "id": format_entity_id(self.project_id, entity_kind="project"),
            "name": self.name,
        }


@dataclass(frozen=True)
class ProjectCounts:
    session_count: int
    chat_count: int


@dataclass(frozen=True)
class ProjectDirectory:
    projects: tuple[tuple[ControlProject, ProjectCounts], ...]
    total: ProjectCounts
    unassigned: ProjectCounts
