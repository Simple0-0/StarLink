"""Shared request contract for collaboration reads over MCP and HTTP."""

from __future__ import annotations

from functools import partial
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from starlette.requests import Request

from multi_agent_mcp.application.common.caller import CallerContext
from multi_agent_mcp.bootstrap.container import ApplicationContainer
from multi_agent_mcp.domain.errors import ValidationError
from multi_agent_mcp.interfaces.mcp.schemas import NamedEntityRefSchema

READ_FIELDS = {
    "incoming": (
        "chats",
        "agents",
        "limit",
        "after_message_id",
        "sender_name",
        "keyword",
        "wait",
        "timeout_seconds",
    ),
    "history": (
        "chat",
        "message_id",
        "scope",
        "limit",
        "before_message_id",
        "after_message_id",
        "through_message_id",
        "sender_name",
        "keyword",
    ),
}


def invalid_selection(action: str, fields: set[str]) -> str:
    if action == "history":
        if "message_id" in fields:
            if fields - {"action", "message_id", "chat"}:
                return "Exact message_id excludes timeline parameters."
        elif "chat" not in fields:
            return "History requires chat or message_id."
    if (
        action == "incoming"
        and "after_message_id" in fields
        and fields.intersection({"agents", "chats"})
    ):
        return "after_message_id locates one chat. Omit chats and agents."
    return ""


class MessageReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["incoming", "history"]
    chat: NamedEntityRefSchema | None = None
    chats: list[NamedEntityRefSchema] | None = None
    agents: list[NamedEntityRefSchema] | None = None
    scope: Literal["all", "unread"] | None = None
    limit: int | None = None
    before_message_id: str | None = None
    after_message_id: str | None = None
    through_message_id: str | None = None
    sender_name: str | None = None
    keyword: str | None = None
    message_id: str | None = None
    wait: bool | None = None
    timeout_seconds: int | None = None

    def check_fields(self) -> None:
        fields = self.model_fields_set
        if fields.difference(("action", *READ_FIELDS[self.action])) or any(
            getattr(self, f) is None for f in fields
        ):
            raise ValidationError("Unexpected or null message read parameter.")
        problem = invalid_selection(self.action, fields)
        if problem:
            raise ValidationError(problem)

    async def execute(
        self, container: ApplicationContainer, caller: CallerContext, request: Request
    ) -> dict[str, Any]:
        if self.action == "incoming":
            return await container.read_incoming.receive(
                caller=caller,
                chats=None
                if self.chats is None
                else tuple(item.to_domain() for item in self.chats),
                agents=None
                if self.agents is None
                else tuple(item.to_domain() for item in self.agents),
                after_message_id=self.after_message_id,
                sender_name=self.sender_name,
                keyword=self.keyword,
                limit=self.limit if self.limit is not None else 20,
                wait=self.wait is True,
                timeout_seconds=self.timeout_seconds,
                disconnected=request.is_disconnected,
            )
        return await container.tx.run(
            partial(
                container.read_history.handle,
                caller=caller,
                chat_ref=self.chat.to_domain() if self.chat else None,
                message_id=self.message_id,
                limit=self.limit,
                scope=self.scope,
                before_message_id=self.before_message_id,
                after_message_id=self.after_message_id,
                through_message_id=self.through_message_id,
                sender_name=self.sender_name,
                keyword=self.keyword,
            )
        )
