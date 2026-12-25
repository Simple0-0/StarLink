"""Strongly typed Pydantic schemas for the uniform 8-tool MCP collaboration catalog."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from multi_agent_mcp.application.chat.handlers import InitialMemberInput
from multi_agent_mcp.application.messaging.handlers import InlineAttachmentInput
from multi_agent_mcp.domain.model.chat import NotificationMode
from multi_agent_mcp.domain.model.common import NamedEntityRef


def simplify_tool_json_schema(node: Any) -> Any:
    """Eliminate Pydantic v2 `anyOf: [T, {"type": "null"}]` wrappers for cross-client MCP compatibility."""
    if isinstance(node, list):
        return [simplify_tool_json_schema(item) for item in node]
    if not isinstance(node, dict):
        return node

    transformed: dict[str, Any] = {
        k: simplify_tool_json_schema(v) for k, v in node.items()
    }
    if "const" in transformed and "enum" not in transformed:
        const_val = transformed.pop("const")
        transformed["enum"] = [const_val]
    any_of = transformed.get("anyOf")
    if isinstance(any_of, list):
        non_null = [
            branch
            for branch in any_of
            if not (isinstance(branch, dict) and branch == {"type": "null"})
        ]
        if len(non_null) == 1 and isinstance(non_null[0], dict):
            merged: dict[str, Any] = dict(non_null[0])
            for k, v in transformed.items():
                if k == "anyOf":
                    continue
                if k == "default" and v is None:
                    continue
                merged.setdefault(k, v)
            return merged
    return transformed


class NamedEntityRefSchema(BaseModel):
    """Named entity reference (`{name, id}`)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255, description="Entity name.")
    id: str = Field(..., min_length=1, max_length=64, description="Entity ID.")

    def to_domain(self) -> NamedEntityRef:
        return NamedEntityRef(name=self.name, id=self.id)


class InlineAttachmentSchema(BaseModel):
    """Inline attachment uploaded atomically with a message."""

    model_config = ConfigDict(extra="forbid")

    filename: str = Field(
        ..., min_length=1, max_length=255, description="File basename."
    )
    mime_type: str | None = Field(
        default=None, max_length=128, description="Optional MIME type."
    )
    content_text: str | None = Field(
        default=None, description="UTF-8 text content (exclusive with content_base64)."
    )
    content_base64: str | None = Field(
        default=None,
        description="Base64 binary content (exclusive with content_text).",
    )

    def to_input(self) -> InlineAttachmentInput:
        return InlineAttachmentInput(
            filename=self.filename,
            mime_type=self.mime_type,
            content_text=self.content_text,
            content_base64=self.content_base64,
        )


class InitialMemberSpecSchema(BaseModel):
    """Initial participant for chat creation (direct: 1 peer; group: optional initial invitees)."""

    model_config = ConfigDict(extra="forbid")

    session: NamedEntityRefSchema = Field(
        ..., description="Target AgentSession `{name, id}`."
    )
    display_name: str | None = Field(
        default=None, min_length=1, max_length=128, description="Display name in chat."
    )
    notification_mode: (
        Literal["all_messages", "mentions_only", "manual_only"] | None
    ) = Field(default=None, description="Initial or suggested notification mode.")
    member_prompt: str = Field(
        default="", description="Optional role hint for a group invitee."
    )
    invite_message: str = Field(
        default="", description="Optional invitation note for a group invitee."
    )

    def to_input(self) -> InitialMemberInput:
        return InitialMemberInput(
            session_ref=self.session.to_domain(),
            display_name=self.display_name,
            notification_mode=(
                NotificationMode(self.notification_mode)
                if self.notification_mode is not None
                else None
            ),
            member_prompt=self.member_prompt,
            invite_message=self.invite_message,
        )


class EnvEntrySchema(BaseModel):
    """Non-secret environment variable `{key, value}` proposed in an agent registration request."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(
        ..., min_length=1, max_length=128, description="Environment variable name."
    )
    value: str = Field(
        ..., max_length=4096, description="Non-secret environment variable value."
    )


class WorkspaceRequestDraftSchema(BaseModel):
    """Named workspace draft proposed in an agent registration request (`path` optional for operator fill)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        ..., min_length=1, max_length=64, description="Short logical workspace name."
    )
    path: str | None = Field(
        default=None,
        description="Optional target absolute path (operator can supply or edit during review).",
    )
    description: str = Field(
        default="",
        max_length=500,
        description="Purpose of this workspace.",
    )
