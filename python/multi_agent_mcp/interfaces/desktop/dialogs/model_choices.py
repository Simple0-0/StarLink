"""Read-only model menu derived from the execution environment's native catalogue."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from multi_agent_mcp.interfaces.desktop.contracts import AgentDriverKind, ModelEntry

# Only collapse confirmed sibling entries. A suffix alone is not evidence of an effort option.
_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class ModelChoice:
    label: str
    primary: ModelEntry
    variants: tuple[tuple[str, str], ...] = ()

    def contains(self, model_id: str) -> bool:
        return self.primary.model_id == model_id or any(
            mid == model_id for _, mid in self.variants
        )


def _variant(entry: ModelEntry) -> tuple[str, str, str] | None:
    if entry.effort_support != "unknown":
        return None
    base, _, level = entry.model_id.rpartition("-")
    label, _, suffix = entry.display_name.rpartition(" (")
    if (
        not base
        or not label
        or level not in _EFFORT_ORDER
        or suffix.casefold() != level + ")"
    ):
        return None
    return base, label, level


def model_choices(kind: str, entries: Iterable[ModelEntry]) -> tuple[ModelChoice, ...]:
    """Group Antigravity's concrete variants without inventing a model ID or overriding ACP effort."""
    rows = tuple(entries)
    variants = {}
    families = {}
    if kind == AgentDriverKind.ANTIGRAVITY_CLI.value:
        for entry in rows:
            match = _variant(entry)
            if match:
                base, label, level = match
                variants[entry.model_id] = (base, label)
                families.setdefault((base, label), {})[level] = entry
    result = []
    for entry in rows:
        key = variants.get(entry.model_id)
        members = families.get(key, {})
        if key is not None and len(members) > 1:
            if entry is not next(iter(members.values())):
                continue
            primary = next((m for m in members.values() if m.is_default), entry)
            result.append(
                ModelChoice(
                    key[1],
                    primary,
                    tuple(
                        (level, members[level].model_id)
                        for level in _EFFORT_ORDER
                        if level in members
                    ),
                )
            )
        else:
            name = entry.display_name
            # Harness returns an opaque JSON route. Its display name already includes the provider.
            if (
                name != entry.model_id
                and kind != AgentDriverKind.DEEPSEEK_HARNESS.value
            ):
                name += f"  ·  {entry.model_id}"
            result.append(ModelChoice(name, entry))
    return tuple(result)
