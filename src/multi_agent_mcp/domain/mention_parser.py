"""Pure domain inline @mention parser (code-safe, escape-safe, strict {name,id} validation, zero cross-chat lookup)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from multi_agent_mcp.domain.canonical import parse_entity_id
from multi_agent_mcp.domain.errors import (
    DomainError,
    DomainErrorCode,
    NameIdMismatchError,
)
from multi_agent_mcp.domain.model.common import NamedEntityRef

_FENCED_CODE_RE = re.compile(
    r"(^|\n)([ \t]{0,3}(`{3,}|~{3,})[^\n]*\n.*?\n[ \t]{0,3}\3[ \t]*(?=\n|$))",
    re.DOTALL,
)
_INLINE_CODE_RE = re.compile(r"(`+)([^`]|(?<!`)\1)*?\1")
_ESCAPED_AT_RE = re.compile(r"\\@")
_EXPLICIT_MENTION_RE = re.compile(r"@\[([^\r\n]{1,128}?)\]\((mbr_[1-9][0-9]{0,18})\)")
_BROADCAST_RE = re.compile(
    r"@(all|everyone|所有人|全体成员)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedMentions:
    mentions: tuple[NamedEntityRef, ...]
    mention_all: bool


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch in {"_", "-"}


def _has_valid_prefix(text: str, at_pos: int) -> bool:
    """Reject email addresses and identifiers like `user@all.com` or `foo@Claude`."""
    if at_pos == 0:
        return True
    prev = text[at_pos - 1]
    return not (prev.isalnum() or prev in {"_", ".", "-", "\\"})


def _has_valid_suffix(text: str, end_pos: int) -> bool:
    """Reject prefix truncation like `@Claude` inside `@Claude-Code-CLI` or `@all` inside `@allow`."""
    if end_pos >= len(text):
        return True
    nxt = text[end_pos]
    return not _is_word_char(nxt)


def _blank_span(chars: list[str], start: int, end: int) -> None:
    for idx in range(start, end):
        if chars[idx] != "\n":
            chars[idx] = " "


def _mask_non_mention_regions(text: str) -> list[str]:
    """Produce a mutable scan buffer masking fenced code, inline code, and `\\@` escapes."""
    chars = list(text)
    for m in _FENCED_CODE_RE.finditer(text):
        _blank_span(chars, m.start(2), m.end(2))
    masked = "".join(chars)
    for m in _INLINE_CODE_RE.finditer(masked):
        _blank_span(chars, m.start(), m.end())
    masked = "".join(chars)
    for m in _ESCAPED_AT_RE.finditer(masked):
        _blank_span(chars, m.start(), m.end())
    return chars


def parse_inline_mentions(
    text: str,
    *,
    member_names: Mapping[int, str],
) -> ParsedMentions:
    """Use only active identities of this chat, resolved in the message transaction."""
    scan_chars = _mask_non_mention_regions(text)
    resolved: list[NamedEntityRef] = []
    seen_ids: set[int] = set()

    # Pass 1: Explicit `@[name](member_id)`
    scan_str = "".join(scan_chars)
    for match in _EXPLICIT_MENTION_RE.finditer(scan_str):
        start, end = match.span()
        if not _has_valid_prefix(scan_str, start):
            continue
        raw_name = match.group(1)
        raw_id_str = match.group(2)
        target_id = parse_entity_id(raw_id_str, entity_kind="member")
        target_name = member_names.get(target_id)
        if target_name is None:
            # Unknown, left, or cross-chat member_id -> plain text (zero cross-chat oracle!)
            _blank_span(scan_chars, start, end)
            continue
        if raw_name != target_name:
            raise NameIdMismatchError(
                f"Mention name '{raw_name}' does not match active member id '{raw_id_str}' "
                f"(authoritative name: '{target_name}')."
            )
        if target_id not in seen_ids:
            seen_ids.add(target_id)
            resolved.append(
                NamedEntityRef.of(
                    target_name,
                    target_id,
                    entity_kind="member",
                )
            )
        _blank_span(scan_chars, start, end)

    # Pass 2: Broadcast `@all` / `@everyone` / `@所有人` / `@全体成员`
    mention_all = False
    scan_str = "".join(scan_chars)
    for match in _BROADCAST_RE.finditer(scan_str):
        start, end = match.span()
        if not _has_valid_prefix(scan_str, start):
            continue
        token = match.group(1)
        if token.isascii() and not _has_valid_suffix(scan_str, end):
            continue
        mention_all = True
        _blank_span(scan_chars, start, end)

    # Resolve longest names first. An ambiguous bare name must never notify an arbitrary peer.
    by_name: dict[str, list[int]] = {}
    for member_id, name in member_names.items():
        by_name.setdefault(name, []).append(member_id)
    for name in sorted(by_name, key=len, reverse=True):
        needle = f"@{name}"
        scan_str = "".join(scan_chars)
        start = 0
        while (pos := scan_str.find(needle, start)) >= 0:
            start = pos + len(needle)
            if not (
                _has_valid_prefix(scan_str, pos) and _has_valid_suffix(scan_str, start)
            ):
                continue
            ids = by_name[name]
            if len(ids) > 1:
                raise DomainError(
                    DomainErrorCode.AMBIGUOUS_MENTION,
                    f"Multiple members named '{name}'. Use @[name](mbr_...) with the exact member ID from collab_query(chat_detail).",
                    details={
                        "candidates": [
                            NamedEntityRef.of(name, i, entity_kind="member").to_dict()
                            for i in ids
                        ]
                    },
                )
            if ids[0] not in seen_ids:
                resolved.append(NamedEntityRef.of(name, ids[0], entity_kind="member"))
                seen_ids.add(ids[0])
            _blank_span(scan_chars, pos, start)
    return ParsedMentions(mentions=tuple(resolved), mention_all=mention_all)
