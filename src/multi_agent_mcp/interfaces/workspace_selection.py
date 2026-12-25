"""One wire type for both MCP and the collaboration API."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from multi_agent_mcp.domain.model.workspace_selection import WorkspaceSelection


class WorkspaceSelectionSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["name", "path"]
    value: str = Field(
        min_length=1,
        max_length=1024,
        description="Registered name or absolute directory on the target host. New paths require approval.",
    )

    def to_domain(self) -> WorkspaceSelection:
        return WorkspaceSelection(self.kind, self.value)
