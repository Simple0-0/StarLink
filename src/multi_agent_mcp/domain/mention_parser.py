"""Pure domain inline @mention parser (code-safe, escape-safe, strict {name,id} validation, zero cross-chat lookup)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from multi_agent_mcp.domain.canonical import parse_entity_id
from multi_agent_mcp.domain.errors import NameIdMismatchError
from multi_agent_mcp.domain.model.chat import ChatMember
from multi_agent_mcp.domain.model.common import NamedEntityRef

_FENCED_CODE_RE = re.compile(
    r"(^|\n)([ \t]{0,3}(`{3,}|~{3,})[^\n]*\n.*?\n[ \t]{0,3}\3[ \t]*(?=\n|$))",
    re.DOTALL,
)
_INLINE_CODE_RE = re.compile(r"(`+)([^`]|(?<!`)\1)*?\1")
_ESCAPED_AT_RE = re.compile(r"\\@")
_EXPLICIT_MENTION_RE = re.compile(r"@\[([^\]\r\n]{1,128})\]\((mbr_[1-9][0-9]{0,18})\)")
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
    active_members: tuple[ChatMember, ...],
) -> ParsedMentions:
    """Parse explicit `@[name](member_id)`, `@all`/`@所有人`, and bare `@display_name` against active chat members.

    Invariants:
    - Never mutates caller's original `text`.
    - Skips fenced code blocks, inline code spans, and `\\@` escapes.
    - Explicit `@[name](member_id)`:
        - Only checks `active_members` of THIS chat (never leaks existence across chats).
        - If `member_id` is an active member of this chat, requires `name == member.display_name`
          (raises `NameIdMismatchError` otherwise to prevent spoofed identity vs notification target).
        - If `member_id` is not an active member of this chat, treats as plain text.
    - Broadcast `@all`/`@everyone`/`@所有人`/`@全体成员`: sets `mention_all=True` (authorization enforced by ChatPermissionGuard).
    - Bare `@display_name`: longest-match descending with prefix/suffix boundary checks.
    """
    scan_chars = _mask_non_mention_regions(text)
    members_by_id: dict[int, ChatMember] = {m.member_id: m for m in active_members}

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
        target_member = members_by_id.get(target_id)
        if target_member is None:
            # Unknown, left, or cross-chat member_id -> plain text (zero cross-chat oracle!)
            _blank_span(scan_chars, start, end)
            continue
        if raw_name != target_member.display_name:
            raise NameIdMismatchError(
                f"Mention name '{raw_name}' does not match active member id '{raw_id_str}' "
                f"(authoritative name: '{target_member.display_name}')."
            )
        if target_id not in seen_ids:
            seen_ids.add(target_id)
            resolved.append(
                NamedEntityRef.of(
                    target_member.display_name,
                    target_member.member_id,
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

    # Pass 3: Bare `@display_name` fallback sorted by descending display_name length (longest-match first)
    ordered_members = sorted(
        active_members, key=lambda m: len(m.display_name), reverse=True
    )
    for member in ordered_members:
        needle = f"@{member.display_name}"
        scan_str = "".join(scan_chars)
        search_from = 0
        while True:
            pos = scan_str.find(needle, search_from)
            if pos < 0:
                break
            end = pos + len(needle)
            if _has_valid_prefix(scan_str, pos) and _has_valid_suffix(scan_str, end):
                if member.member_id not in seen_ids:
                    seen_ids.add(member.member_id)
                    resolved.append(
                        NamedEntityRef.of(
                            member.display_name,
                            member.member_id,
                            entity_kind="member",
                        )
                    )
                _blank_span(scan_chars, pos, end)
                scan_str = "".join(scan_chars)
            search_from = end

    return ParsedMentions(mentions=tuple(resolved), mention_all=mention_all)
