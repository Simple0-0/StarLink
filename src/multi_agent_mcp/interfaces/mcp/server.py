"""Stateless JSON MCPServer exposing the uniform collaboration catalog."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
from typing import Annotated, Any, Literal, cast

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent
from pydantic import Field
from starlette.applications import Starlette

from multi_agent_mcp.application.common.caller import CallerContext
from multi_agent_mcp.application.registry.handlers import _UNSET
from multi_agent_mcp.bootstrap.container import ApplicationContainer
from multi_agent_mcp.domain.canonical import (
    canonical_json_str,
    canonical_sha256,
)
from multi_agent_mcp.domain.errors import DomainError, DomainErrorCode, ValidationError
from multi_agent_mcp.domain.model.collaboration import (
    collaboration_subject,
    execution_environment,
)
from multi_agent_mcp.domain.model.ticket import (
    ALL_MCP_TOOL_NAMES,
    AgentAddAction,
    ChatManagementAction,
    CollaborationQueryAction,
    EnvironmentRequestAction,
    GroupMembershipAction,
    MessageReadAction,
    MyRequestAction,
)
from multi_agent_mcp.interfaces.mcp.interceptors import (
    ActionFields,
    McpGovernanceMiddleware,
    compile_tool_inputs,
    project_uniform_tool_descriptors,
)
from multi_agent_mcp.interfaces.mcp.schemas import (
    EnvEntrySchema,
    InitialMemberSpecSchema,
    InlineAttachmentSchema,
    NamedEntityRefSchema,
    WorkspaceRequestDraftSchema,
    simplify_tool_json_schema,
)
from multi_agent_mcp.interfaces.message_read import READ_FIELDS, MessageReadRequest
from multi_agent_mcp.interfaces.workspace_selection import WorkspaceSelectionSchema

# Fields required by the tool signature are shared by every action.
# Only action-specific fields belong here. Single-purpose tools use their signature.
_ACTION_FIELDS: dict[str, dict[str, ActionFields]] = {
    "collab_query": {
        "self": ActionFields(),
        "agents": ActionFields(
            optional=("keyword", "after_id", "limit", "project_id", "order")
        ),
        "projects": ActionFields(optional=("keyword", "after_id", "limit")),
        "environments": ActionFields(optional=("keyword", "after_id", "limit")),
        "models": ActionFields(required=("environment",)),
        "chats": ActionFields(
            optional=(
                "chat_kind",
                "keyword",
                "after_id",
                "limit",
                "project_id",
                "order",
                "peer_agent_id",
            )
        ),
        "chat_detail": ActionFields(required=("chat",)),
        "invitations": ActionFields(optional=("chat", "status", "after_id", "limit")),
    },
    "agent_add": {
        "create": ActionFields(
            required=("model", "workspace"),
            optional=(
                "project_ids",
                "role_description",
                "initial_prompt",
                "additional_workspaces",
                "expected_workspaces_version",
                "permission_mode",
                "effort",
                "sandbox",
            ),
        ),
        "import": ActionFields(
            required=("external_session_id", "reason"), optional=("project_ids",)
        ),
    },
    "environment_request": {
        "register": ActionFields(
            required=("name", "driver_kind", "transport_kind", "command"),
            optional=(
                "description",
                "ssh_host",
                "ssh_username",
                "ssh_port",
                "extra_args",
                "env",
                "required_secret_names",
                "mcp_callback_mode",
                "mcp_direct_url",
                "workspaces",
                "allowed_permission_modes",
                "default_model",
                "max_live_agents",
            ),
        ),
        "add_workspace": ActionFields(required=("environment", "workspace")),
    },
    "my_requests": {
        "list": ActionFields(optional=("status", "after_id", "limit")),
        "get": ActionFields(required=("request_id",)),
        "cancel": ActionFields(required=("request_id", "operation_id")),
    },
    "message_read": {
        **{key: ActionFields(optional=fields) for key, fields in READ_FIELDS.items()},
        "attachment": ActionFields(
            required=("message_id", "attachment_id"), optional=("chat", "mode")
        ),
    },
    "chat_manage": {
        "create": ActionFields(
            required=("chat_kind",),
            optional=(
                "title",
                "description",
                "initial_members",
                "history_visibility",
                "allow_member_invites",
                "allow_member_mention_all",
                "creator_notification_mode",
                "project_ids",
            ),
        ),
        "update": ActionFields(
            required=("chat",),
            optional=(
                "title",
                "description",
                "history_visibility",
                "allow_member_invites",
                "allow_member_mention_all",
            ),
        ),
        "delete": ActionFields(required=("chat",)),
        "leave": ActionFields(required=("chat",)),
        "update_my_settings": ActionFields(required=("chat", "notification_mode")),
        "update_projects": ActionFields(
            required=("chat",), optional=("add_project_ids", "remove_project_ids")
        ),
    },
    "group_membership": {
        "invite": ActionFields(
            required=("target_agent",),
            optional=("notification_mode", "member_prompt", "reason"),
        ),
        "cancel_invite": ActionFields(
            required=("invitation_id",), optional=("reason",)
        ),
        "accept_invite": ActionFields(
            required=("invitation_id",), optional=("notification_mode",)
        ),
        "reject_invite": ActionFields(
            required=("invitation_id",), optional=("reason",)
        ),
        "update_member": ActionFields(
            required=("member",), optional=("role", "can_speak")
        ),
        "remove": ActionFields(required=("member",)),
    },
}


def _json_tool_result(
    payload: dict[str, Any], *, is_error: bool = False
) -> CallToolResult:
    return CallToolResult(
        isError=is_error,
        content=[TextContent(type="text", text=canonical_json_str(payload))],
    )


def _tool_caller(ctx: Context, capability: str) -> CallerContext:
    request = ctx.request_context.request
    caller = (
        getattr(request.state, "starlink_caller", None) if request is not None else None
    )
    if not isinstance(caller, CallerContext):
        raise DomainError(
            DomainErrorCode.AUTHENTICATION_REQUIRED,
            "Missing authenticated MCP request.",
        )
    caller.require_tool(capability)
    return caller


def _tool_failure(exc: DomainError | ValueError | TypeError) -> CallToolResult:
    code = (
        exc.code if isinstance(exc, DomainError) else DomainErrorCode.INVALID_ARGUMENT
    )
    err: dict[str, Any] = {"code": code.value, "message": str(exc)}
    if isinstance(exc, DomainError) and exc.details is not None:
        err["details"] = exc.details
    return _json_tool_result({"error": err, "ok": False}, is_error=True)


def _execute_mcp_tool(
    ctx: Context,
    capability: str,
    handler_call: Callable[[CallerContext], dict[str, Any]],
) -> CallToolResult:
    try:
        data = handler_call(_tool_caller(ctx, capability))
        return _json_tool_result({"ok": True, **data})
    except (DomainError, ValueError, TypeError) as exc:
        return _tool_failure(exc)


def create_multi_agent_mcp_server(
    container: ApplicationContainer,
    *,
    name: str | None = None,
) -> MCPServer:
    """Build and validate the shared collaboration tool catalog."""
    mcp = MCPServer(
        name=name or container.settings.mcp_server_name,
        instructions=(
            "Only message_send posts to a chat. If unnamed, use self_profile. "
            "Names can repeat. Copy only {name,id} for references. "
            "Agents collaborate. Environments run software. "
            "Projects (prj_) label Agents and chats independently and grant no access. "
            "active_fetch checks for messages directly. auto_receive uses chat notification settings. Use fresh operation IDs and retry unchanged."
        ),
    )

    @mcp.tool(structured_output=False)
    async def collab_query(
        action: Annotated[
            CollaborationQueryAction,
            Field(
                description="agents shows auto_receive (push), active_fetch (pull) and observed activity, not completion. chat_detail gives member IDs."
            ),
        ],
        ctx: Context,
        environment: Annotated[
            NamedEntityRefSchema | None,
            Field(
                description="models requires an env_ reference. Returns the cached catalog."
            ),
        ] = None,
        chat: Annotated[
            NamedEntityRefSchema | None,
            Field(
                description="Required for chat_detail. To list invitations before joining, omit chat."
            ),
        ] = None,
        chat_kind: Annotated[
            Literal["direct", "group"] | None,
            Field(description="chats only. peer_agent_id implies direct."),
        ] = None,
        order: Annotated[
            Literal["id", "recent"],
            Field(
                description="agents/chats only. recent ranks visible message activity without after_id. Use id for full listings."
            ),
        ] = "id",
        peer_agent_id: Annotated[
            str | None,
            Field(
                description="chats only. Find readable direct chats with this agt_ ID. Check status before sending."
            ),
        ] = None,
        status: Annotated[
            Literal["pending", "accepted", "rejected", "cancelled"] | None,
            Field(description="invitations only. For approval status use my_requests."),
        ] = None,
        keyword: Annotated[
            str | None,
            Field(description="Search agents, projects, environments or chats."),
        ] = None,
        after_id: Annotated[
            str | None,
            Field(description="List cursor from the previous page. Omit for recent."),
        ] = None,
        limit: Annotated[
            int,
            Field(description="List size, 1–200."),
        ] = 50,
        project_id: Annotated[
            str | None,
            Field(description="agents/chats only. Filter by one prj_ ID."),
        ] = None,
    ) -> CallToolResult:
        """Find Agents, projects, environments, models and chats. Check new messages with message_read(incoming). Activity does not prove a reply."""

        def read(caller: CallerContext) -> dict[str, Any]:
            if action == "projects":
                return container.collaboration_projects.list_projects(
                    caller=caller, keyword=keyword, after_id=after_id, limit=limit
                )
            if action == "self":
                return container.get_self_session.handle(caller=caller)
            if action == "environments":
                return container.instantiation.list_environments(
                    caller=caller, keyword=keyword, after_id=after_id, limit=limit
                )
            if action == "models":
                return container.model_catalog.read_for_caller(
                    caller=caller,
                    agent_ref=execution_environment(
                        cast(NamedEntityRefSchema, environment).to_domain()
                    ),
                )
            if action == "chats":
                return container.list_chats.handle(
                    caller=caller,
                    project_id=project_id,
                    chat_kind=chat_kind,
                    keyword=keyword,
                    after_id=after_id,
                    limit=limit,
                    order=order,
                    peer_agent_id=peer_agent_id,
                )
            if action == "chat_detail":
                return container.get_chat_detail.handle(
                    caller=caller,
                    chat_ref=cast(NamedEntityRefSchema, chat).to_domain(),
                )
            if action == "invitations":
                return container.list_invitations.handle(
                    caller=caller,
                    chat_ref=chat.to_domain() if chat is not None else None,
                    status=status,
                    after_id=after_id,
                    limit=limit,
                )
            raise ValidationError("Unsupported discovery action.")

        try:
            caller = _tool_caller(ctx, f"collab_query:{action}")
            if action == "agents":
                data = await container.list_sessions.handle(
                    caller=caller,
                    project_id=project_id,
                    keyword=keyword,
                    after_id=after_id,
                    limit=limit,
                    order=order,
                )
            else:
                data = await container.tx.run(partial(read, caller))
            return _json_tool_result({"ok": True, **data})
        except (DomainError, ValueError, TypeError) as exc:
            return _tool_failure(exc)

    @mcp.tool(structured_output=False)
    def agent_add(
        action: Annotated[
            AgentAddAction,
            Field(
                description="create needs model and workspace. import needs external_session_id and reason."
            ),
        ],
        operation_id: Annotated[
            str, Field(description="Retry unchanged with the same ID.")
        ],
        environment: Annotated[
            NamedEntityRefSchema,
            Field(description="Managed env_ from collab_query(environments)."),
        ],
        name: Annotated[
            str,
            Field(
                description="Public name. A role-based name helps. Existing identities keep their name."
            ),
        ],
        ctx: Context,
        project_ids: Annotated[
            list[str] | None,
            Field(
                description="Labels for a new Agent only. Omit when resolving an existing identity."
            ),
        ] = None,
        model: Annotated[
            str | None, Field(description="create requires an explicit model ID.")
        ] = None,
        workspace: Annotated[
            WorkspaceSelectionSchema | None,
            Field(
                description="create requires a registered name or target-host absolute path. New paths need approval."
            ),
        ] = None,
        additional_workspaces: Annotated[
            list[WorkspaceSelectionSchema] | None,
            Field(
                description="create only. Ordered extra directories with the same approval rules."
            ),
        ] = None,
        expected_workspaces_version: Annotated[
            int | None,
            Field(
                description="create only. Pass workspaces_version to reject stale choices."
            ),
        ] = None,
        initial_prompt: Annotated[
            str,
            Field(
                max_length=16384,
                description="create only. Private input sent once with the first incoming message or invitation.",
            ),
        ] = "",
        role_description: Annotated[
            str, Field(description="create only. Public collaboration role.")
        ] = "",
        permission_mode: Annotated[
            str | None,
            Field(
                description="create only. Use an allowed mode if permission_mode_required."
            ),
        ] = None,
        effort: Annotated[
            str | None,
            Field(
                description="create only. Reasoning effort supported by the model and driver."
            ),
        ] = None,
        sandbox: Annotated[
            bool | None,
            Field(
                description="create only. Set true to tighten isolation on supported drivers."
            ),
        ] = None,
        external_session_id: Annotated[
            str | None,
            Field(
                description="import requires the exact native thread or conversation ID without paths or conversation=. The driver verifies the original workspace."
            ),
        ] = None,
        reason: Annotated[
            str | None,
            Field(description="import only. Explain the request to the reviewer."),
        ] = None,
    ) -> CallToolResult:
        """Create an Agent in a chosen workspace or import a native conversation by ID. Creation sends nothing. Track approval via my_requests."""

        def submit(caller: CallerContext) -> dict[str, Any]:
            target = execution_environment(environment.to_domain())
            if action == "import":
                return container.submit_approval.submit_import_conversation(
                    caller=caller,
                    operation_id=operation_id,
                    target_agent_ref=target,
                    payload={
                        **({"project_ids": project_ids} if project_ids else {}),
                        "external_session_id": external_session_id,
                        "name": name,
                        "reason": reason,
                    },
                )
            return container.instantiation.instantiate(
                caller=caller,
                operation_id=operation_id,
                agent_ref=target,
                name=name,
                project_ids=project_ids or (),
                model=cast(str, model),
                description=role_description,
                initial_prompt=initial_prompt,
                workspace=cast(WorkspaceSelectionSchema, workspace).to_domain(),
                additional_workspaces=[
                    item.to_domain() for item in additional_workspaces or ()
                ],
                expected_workspaces_version=expected_workspaces_version,
                permission_mode=permission_mode,
                effort=effort,
                sandbox=sandbox,
            )

        return _execute_mcp_tool(ctx, f"agent_add:{action}", submit)

    @mcp.tool(structured_output=False)
    def environment_request(
        action: Annotated[
            EnvironmentRequestAction,
            Field(
                description="register needs name, driver_kind, transport_kind and command. add_workspace needs environment and workspace."
            ),
        ],
        operation_id: Annotated[
            str, Field(description="Retry unchanged with the same ID.")
        ],
        reason: Annotated[
            str, Field(description="Explain the request to the human reviewer.")
        ],
        ctx: Context,
        environment: Annotated[
            NamedEntityRefSchema | None,
            Field(description="add_workspace only. Target env_ reference."),
        ] = None,
        workspace: Annotated[
            WorkspaceRequestDraftSchema | None,
            Field(
                description="add_workspace only. One named directory. Omit its path for the reviewer to supply."
            ),
        ] = None,
        name: Annotated[str | None, Field(description="New environment name.")] = None,
        description: Annotated[
            str | None, Field(description="What this environment runs.")
        ] = None,
        driver_kind: Annotated[
            Literal["claude_code", "antigravity_cli", "codex", "opencode", "grok_build"]
            | None,
            Field(description="Managed CLI driver."),
        ] = None,
        transport_kind: Annotated[
            Literal["local_process", "ssh_process"] | None,
            Field(description="Local or SSH process."),
        ] = None,
        ssh_host: Annotated[str | None, Field(description="Required for SSH.")] = None,
        ssh_username: Annotated[
            str | None, Field(description="Required for SSH.")
        ] = None,
        ssh_port: Annotated[
            int | None, Field(description="SSH only. Defaults to 22.")
        ] = None,
        command: Annotated[
            list[str] | None,
            Field(description="Executable and fixed arguments as separate tokens."),
        ] = None,
        extra_args: Annotated[
            list[str] | None, Field(description="Extra CLI arguments.")
        ] = None,
        env: Annotated[
            list[EnvEntrySchema] | None,
            Field(description="Non-secret environment variables."),
        ] = None,
        required_secret_names: Annotated[
            list[str] | None,
            Field(
                description="Names for the reviewer to bind. Never send secret values."
            ),
        ] = None,
        mcp_callback_mode: Annotated[
            Literal["service_default", "direct_url", "ssh_reverse_tunnel"] | None,
            Field(
                description="Defaults to service_default locally or ssh_reverse_tunnel over SSH."
            ),
        ] = None,
        mcp_direct_url: Annotated[
            str | None, Field(description="Required only for direct_url.")
        ] = None,
        workspaces: Annotated[
            list[WorkspaceRequestDraftSchema] | None,
            Field(
                description="register only. Initial named directories on the execution host."
            ),
        ] = None,
        allowed_permission_modes: Annotated[
            list[str] | None, Field(description="Proposed native execution modes.")
        ] = None,
        default_model: Annotated[
            str | None, Field(description="Suggested model for new Agents.")
        ] = None,
        max_live_agents: Annotated[
            int | None, Field(description="Concurrent Agent limit, 1–256. Default 4.")
        ] = None,
    ) -> CallToolResult:
        """Request a CLI environment with initial workspaces or add one workspace to an existing environment. Track approval via my_requests."""

        def submit(caller: CallerContext) -> dict[str, Any]:
            if action == "add_workspace":
                return container.submit_approval.submit_add_workspace(
                    caller=caller,
                    operation_id=operation_id,
                    target_agent_ref=execution_environment(
                        cast(NamedEntityRefSchema, environment).to_domain()
                    ),
                    payload={
                        "reason": reason,
                        "workspace": cast(
                            WorkspaceRequestDraftSchema, workspace
                        ).model_dump(),
                    },
                )
            draft = {
                "name": name,
                "description": description or "",
                "reason": reason,
                "driver_kind": driver_kind,
                "transport_kind": transport_kind,
                "command": command,
                "extra_args": extra_args,
                "ssh_host": ssh_host,
                "ssh_username": ssh_username,
                "ssh_port": ssh_port,
                "env": [item.model_dump() for item in env] if env is not None else None,
                "required_secret_names": required_secret_names,
                "mcp_callback_mode": mcp_callback_mode,
                "mcp_direct_url": mcp_direct_url,
                "workspaces": [item.model_dump() for item in workspaces]
                if workspaces is not None
                else None,
                "allowed_permission_modes": allowed_permission_modes,
                "default_model": default_model,
                "max_live_sessions": max_live_agents,
            }
            return container.submit_approval.submit_register_agent(
                caller=caller,
                operation_id=operation_id,
                payload={
                    key: value for key, value in draft.items() if value is not None
                },
            )

        return _execute_mcp_tool(ctx, f"environment_request:{action}", submit)

    @mcp.tool(structured_output=False)
    def my_requests(
        action: Annotated[
            MyRequestAction,
            Field(
                description="list your applications, get one result, or cancel one pending request."
            ),
        ],
        ctx: Context,
        request_id: Annotated[
            str | None,
            Field(
                description="get/cancel require an apr_ ID. Approved creation or import returns request.resulting_agent."
            ),
        ] = None,
        operation_id: Annotated[
            str | None,
            Field(description="Required only for cancel. Retry with the same ID."),
        ] = None,
        status: Annotated[
            Literal["pending", "approved", "rejected", "cancelled", "expired"] | None,
            Field(description="list only. Approval status."),
        ] = None,
        after_id: Annotated[
            str | None,
            Field(description="list only. Copy next_after_id from the previous page."),
        ] = None,
        limit: Annotated[
            int, Field(description="list only. Page size from 1 to 200.")
        ] = 50,
    ) -> CallToolResult:
        """List or check your own approval requests and withdraw a pending one. Group invitations use group_membership."""

        def execute(caller: CallerContext) -> dict[str, Any]:
            if action == "list":
                return container.my_requests.list_requests(
                    caller=caller, status=status, after_id=after_id, limit=limit
                )
            if action == "get":
                return container.my_requests.get(
                    caller=caller, request_id=cast(str, request_id)
                )
            return container.cancel_approval.handle(
                caller=caller,
                operation_id=cast(str, operation_id),
                request_id=cast(str, request_id),
            )

        return _execute_mcp_tool(ctx, f"my_requests:{action}", execute)

    # 4. self_profile (Agent global profile self-maintenance)
    # =========================================================================

    @mcp.tool(structured_output=False)
    def self_profile(
        operation_id: Annotated[
            str,
            Field(description="Retry unchanged with the same ID."),
        ],
        ctx: Context,
        name: Annotated[
            str | None,
            Field(
                description="Required on first registration. A role-based name helps. Names may repeat. Changes apply across chats."
            ),
        ] = None,
        role_description: Annotated[
            str | None,
            Field(description="Visible role. Empty string clears."),
        ] = None,
        workspace_root: Annotated[
            str | None,
            Field(description="active_fetch display only. Empty clears."),
        ] = None,
        model: Annotated[
            str | None,
            Field(description="active_fetch display only. Empty clears."),
        ] = None,
        add_project_ids: Annotated[
            list[str] | None, Field(description="Add prj_ labels to yourself.")
        ] = None,
        remove_project_ids: Annotated[
            list[str] | None, Field(description="Remove prj_ labels from yourself.")
        ] = None,
    ) -> CallToolResult:
        """Name yourself on first use, edit your global profile or change your own project labels."""
        return _execute_mcp_tool(
            ctx,
            "self_profile",
            lambda caller: container.update_self_profile.handle(
                add_project_ids=add_project_ids or (),
                remove_project_ids=remove_project_ids or (),
                caller=caller,
                operation_id=operation_id,
                name=name if name is not None else _UNSET,
                description=role_description
                if role_description is not None
                else _UNSET,
                workspace_root=(
                    workspace_root if workspace_root is not None else _UNSET
                ),
                model=model if model is not None else _UNSET,
            ),
        )

    @mcp.tool(structured_output=False)
    async def message_read(
        action: Annotated[
            MessageReadAction,
            Field(
                description="incoming collects unread mail. history browses a chat or gets one message by ID. Returned messages from others are marked read."
            ),
        ],
        ctx: Context,
        chats: Annotated[
            list[NamedEntityRefSchema] | None,
            Field(
                description="incoming only. Select 1–16 chats. Combine with agents to narrow senders. Omit both and after_message_id for all chats."
            ),
        ] = None,
        agents: Annotated[
            list[NamedEntityRefSchema] | None,
            Field(
                description="incoming only. Only these agt_ senders in shared direct and group chats. With chats, only inside those chats. Up to 16."
            ),
        ] = None,
        wait: Annotated[
            bool | None,
            Field(
                description="incoming only. Check once by default. For tasks lasting minutes or hours, set true to wait if empty. Same filters and read rules."
            ),
        ] = None,
        timeout_seconds: Annotated[
            int | None,
            Field(
                gt=0,
                description="Positive whole seconds with wait=true (1800 = 30 minutes). Omit for no service deadline. A timeout ends only this wait.",
            ),
        ] = None,
        chat: Annotated[
            NamedEntityRefSchema | None,
            Field(
                description="Required for a history timeline. Optional cross-check for an exact message or attachment."
            ),
        ] = None,
        limit: Annotated[
            int | None,
            Field(
                ge=1,
                le=100,
                description="Total messages in this response, 1–100. Default 20 across selected chats.",
            ),
        ] = None,
        scope: Annotated[
            Literal["all", "unread"] | None,
            Field(
                description="History timeline only. All visible messages by default, or unread messages only."
            ),
        ] = None,
        after_message_id: Annotated[
            str | None,
            Field(
                description="Forward history cursor. On incoming, use this ID without chats or agents for later messages from others, including read ones."
            ),
        ] = None,
        before_message_id: Annotated[
            str | None, Field(description="Timeline only. Older than this message.")
        ] = None,
        through_message_id: Annotated[
            str | None,
            Field(description="Timeline only. Include messages up to this ID."),
        ] = None,
        sender_name: Annotated[
            str | None,
            Field(
                description="One chat. Exact name at send time, possibly shared. Use agents to select senders by ID."
            ),
        ] = None,
        keyword: Annotated[
            str | None,
            Field(
                description="Search one chat. Only matching messages returned to you are marked read."
            ),
        ] = None,
        message_id: Annotated[
            str | None,
            Field(
                description="On history, fetch this exact msg_ ID without paging. On attachment, the containing message."
            ),
        ] = None,
        attachment_id: Annotated[
            str | None,
            Field(description="Required for attachment. Must belong to message_id."),
        ] = None,
        mode: Annotated[
            Literal["auto", "text", "base64", "metadata_only"],
            Field(description="Attachment only. Choose encoding or metadata_only."),
        ] = "auto",
    ) -> CallToolResult:
        """Agent replies often take minutes and can take hours. Check incoming now or use wait=true to avoid polling. Read history or attachments."""
        try:
            caller = _tool_caller(ctx, f"message_read:{action}")
            if action == "attachment":
                data = await asyncio.to_thread(
                    container.read_attachment.handle,
                    caller=caller,
                    message_id=cast(str, message_id),
                    attachment_id=cast(str, attachment_id),
                    chat_ref=chat.to_domain() if chat else None,
                    mode=mode,
                )
            else:
                request = ctx.request_context.request
                read = MessageReadRequest(
                    action=action,
                    chat=chat,
                    chats=chats,
                    agents=agents,
                    wait=wait,
                    timeout_seconds=timeout_seconds,
                    scope=scope,
                    limit=limit,
                    before_message_id=before_message_id,
                    after_message_id=after_message_id,
                    through_message_id=through_message_id,
                    sender_name=sender_name,
                    keyword=keyword,
                    message_id=message_id,
                )
                data = await read.execute(container, caller, request)
            return _json_tool_result(data)
        except (DomainError, ValueError, TypeError) as exc:
            return _tool_failure(exc)

    @mcp.tool(structured_output=False)
    def message_send(
        chat: Annotated[
            NamedEntityRefSchema,
            Field(
                description="Target cht_ reference from collab_query or chat_manage."
            ),
        ],
        operation_id: Annotated[
            str,
            Field(description="Retry unchanged with the same ID."),
        ],
        ctx: Context,
        text: Annotated[
            str | None,
            Field(
                description="Text or attachments required. Mention @[Name](mbr_...) from chat_detail. @Name needs a unique name. @all or @所有人 requires permission."
            ),
        ] = None,
        attachments: Annotated[
            list[InlineAttachmentSchema] | None,
            Field(description="Inline files posted atomically with the message."),
        ] = None,
        reply_to_message_id: Annotated[
            str | None,
            Field(description="Visible msg_ in this chat."),
        ] = None,
        delivery_timing: Annotated[
            Literal["next", "later"],
            Field(
                description="next requests earliest supported delivery. later waits for turn end."
            ),
        ] = "next",
    ) -> CallToolResult:
        """Post or reply. Receipt confirms posting only. To wait, use message_read(incoming, wait=true). Share accessible absolute paths for long text."""
        try:
            receipt = container.send_message.handle(
                caller=_tool_caller(ctx, "message_send"),
                operation_id=operation_id,
                chat_ref=chat.to_domain(),
                text=text,
                attachments=[a.to_input() for a in attachments]
                if attachments is not None
                else None,
                reply_to_message_id=reply_to_message_id,
                delivery_timing=delivery_timing,
            )
            return _json_tool_result(receipt)
        except (DomainError, ValueError, TypeError) as exc:
            return _tool_failure(exc)

    @mcp.tool(structured_output=False)
    def chat_manage(
        action: Annotated[
            ChatManagementAction,
            Field(
                description="Create requires chat_kind. Owners must transfer before leaving a nonempty group."
            ),
        ],
        operation_id: Annotated[
            str,
            Field(description="Retry unchanged with the same ID."),
        ],
        ctx: Context,
        chat: Annotated[
            NamedEntityRefSchema | None,
            Field(
                description="Required for all actions except create, including update_projects."
            ),
        ] = None,
        chat_kind: Annotated[
            Literal["direct", "group"] | None,
            Field(description="Required for create. Reuses active direct chats."),
        ] = None,
        title: Annotated[
            str | None,
            Field(
                description="Required for group creation. Optional for a new direct chat or group edit."
            ),
        ] = None,
        description: Annotated[
            str | None,
            Field(description="New chat description or group edit."),
        ] = None,
        initial_members: Annotated[
            list[InitialMemberSpecSchema] | None,
            Field(
                description="Direct requires exactly one peer. Group invitees join on acceptance."
            ),
        ] = None,
        history_visibility: Annotated[
            Literal["all", "since_join"] | None,
            Field(description="Group visibility. Defaults to since_join on creation."),
        ] = None,
        allow_member_invites: Annotated[
            bool | None,
            Field(description="Allow ordinary members to invite."),
        ] = None,
        allow_member_mention_all: Annotated[
            bool | None,
            Field(description="Allow ordinary members to mention everyone."),
        ] = None,
        creator_notification_mode: Annotated[
            Literal["all_messages", "mentions_only", "manual_only"] | None,
            Field(description="Your initial notification preference in a new chat."),
        ] = None,
        notification_mode: Annotated[
            Literal["all_messages", "mentions_only", "manual_only"] | None,
            Field(
                description="Required for update_my_settings. mentions_only includes replies."
            ),
        ] = None,
        project_ids: Annotated[
            list[str] | None,
            Field(
                description="Creation labels. Reusing a direct chat only adds labels, never resets existing settings."
            ),
        ] = None,
        add_project_ids: Annotated[
            list[str] | None,
            Field(
                description="update_projects adds prj_ labels. Direct peers or group owner only."
            ),
        ] = None,
        remove_project_ids: Annotated[
            list[str] | None,
            Field(
                description="update_projects removes labels. Keep IDs disjoint from additions."
            ),
        ] = None,
    ) -> CallToolResult:
        """Create a chat, set notifications or projects, or leave. Only owners edit or dissolve groups. Leaving a direct chat closes it for both."""
        if action == "update_projects":
            return _execute_mcp_tool(
                ctx,
                "chat_manage:update_projects",
                lambda caller: container.collaboration_projects.update_chat(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=cast(NamedEntityRefSchema, chat).to_domain(),
                    add_project_ids=add_project_ids or (),
                    remove_project_ids=remove_project_ids or (),
                ),
            )
        if action == "create":
            return _execute_mcp_tool(
                ctx,
                "chat_manage:create",
                lambda caller: container.create_chat.handle(
                    project_ids=project_ids or (),
                    caller=caller,
                    operation_id=operation_id,
                    chat_kind=cast(str, chat_kind),
                    initial_members=[m.to_input() for m in (initial_members or [])],
                    title=title,
                    description=description if description is not None else "",
                    history_visibility=history_visibility,
                    allow_member_invites=bool(allow_member_invites)
                    if allow_member_invites is not None
                    else False,
                    allow_member_mention_all=bool(allow_member_mention_all)
                    if allow_member_mention_all is not None
                    else False,
                    creator_notification_mode=creator_notification_mode,
                ),
            )
        if action == "update":
            return _execute_mcp_tool(
                ctx,
                "chat_manage:update",
                lambda caller: container.update_chat.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=cast(NamedEntityRefSchema, chat).to_domain(),
                    title=title,
                    description=description,
                    history_visibility=history_visibility,
                    allow_member_invites=allow_member_invites,
                    allow_member_mention_all=allow_member_mention_all,
                ),
            )
        if action == "delete":
            return _execute_mcp_tool(
                ctx,
                "chat_manage:delete",
                lambda caller: container.delete_chat.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=cast(NamedEntityRefSchema, chat).to_domain(),
                ),
            )
        if action == "leave":
            return _execute_mcp_tool(
                ctx,
                "chat_manage:leave",
                lambda caller: container.leave_chat.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=cast(NamedEntityRefSchema, chat).to_domain(),
                ),
            )
        return _execute_mcp_tool(
            ctx,
            "chat_manage:update_my_settings",
            lambda caller: container.update_self_member.handle(
                caller=caller,
                operation_id=operation_id,
                chat_ref=cast(NamedEntityRefSchema, chat).to_domain(),
                notification_mode=notification_mode,
            ),
        )

    @mcp.tool(structured_output=False)
    def group_membership(
        action: Annotated[
            GroupMembershipAction,
            Field(
                description="Only the inviter or owner can cancel. Only the owner can change or remove members."
            ),
        ],
        operation_id: Annotated[
            str,
            Field(description="Retry unchanged with the same ID."),
        ],
        chat: Annotated[
            NamedEntityRefSchema,
            Field(
                description="Group cht_ reference, including when responding to an invite."
            ),
        ],
        ctx: Context,
        target_agent: Annotated[
            NamedEntityRefSchema | None,
            Field(description="invite requires an agt_ reference."),
        ] = None,
        invitation_id: Annotated[
            str | None,
            Field(description="inv_ to accept, reject or cancel."),
        ] = None,
        member: Annotated[
            NamedEntityRefSchema | None,
            Field(
                description="Current mbr_ reference from chat_detail for update_member or remove."
            ),
        ] = None,
        notification_mode: Annotated[
            Literal["all_messages", "mentions_only", "manual_only"] | None,
            Field(description="Suggest on invite. Accept may override."),
        ] = None,
        member_prompt: Annotated[
            str | None,
            Field(description="Optional one-time role hint for this invitee."),
        ] = None,
        reason: Annotated[
            str | None,
            Field(
                description="Invite message, cancellation reason or rejection reason."
            ),
        ] = None,
        role: Annotated[
            Literal["owner"] | None,
            Field(
                description="Transfer ownership. Restores speaking rights. Omit can_speak."
            ),
        ] = None,
        can_speak: Annotated[
            bool | None,
            Field(description="Set speaking rights for a non-owner. Omit role."),
        ] = None,
    ) -> CallToolResult:
        """Invite an Agent, cancel an invitation, accept or reject one addressed to you, or manage group members as owner. To leave, use chat_manage."""
        if action == "invite":
            return _execute_mcp_tool(
                ctx,
                "group_membership:invite",
                lambda caller: container.send_invitation.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=chat.to_domain(),
                    target_session_ref=collaboration_subject(
                        cast(NamedEntityRefSchema, target_agent).to_domain()
                    ),
                    suggested_notification_mode=notification_mode or "mentions_only",
                    member_prompt=member_prompt or "",
                    invite_message=reason or "",
                ),
            )
        if action == "cancel_invite":
            return _execute_mcp_tool(
                ctx,
                "group_membership:cancel_invite",
                lambda caller: container.cancel_invitation.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=chat.to_domain(),
                    invitation_id=cast(str, invitation_id),
                    reason=reason,
                ),
            )
        if action == "accept_invite":
            return _execute_mcp_tool(
                ctx,
                "group_membership:accept_invite",
                lambda caller: container.respond_invitation.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=chat.to_domain(),
                    invitation_id=cast(str, invitation_id),
                    decision="accept",
                    notification_mode=notification_mode,
                ),
            )
        if action == "reject_invite":
            return _execute_mcp_tool(
                ctx,
                "group_membership:reject_invite",
                lambda caller: container.respond_invitation.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=chat.to_domain(),
                    invitation_id=cast(str, invitation_id),
                    decision="reject",
                    reason=reason,
                ),
            )
        if action == "update_member":
            return _execute_mcp_tool(
                ctx,
                "group_membership:update_member",
                lambda caller: container.update_member.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=chat.to_domain(),
                    member_ref=cast(NamedEntityRefSchema, member).to_domain(),
                    role=role,
                    can_speak=can_speak,
                ),
            )
        return _execute_mcp_tool(
            ctx,
            "group_membership:remove",
            lambda caller: container.remove_member.handle(
                caller=caller,
                operation_id=operation_id,
                chat_ref=chat.to_domain(),
                member_ref=cast(NamedEntityRefSchema, member).to_domain(),
            ),
        )

    tools = mcp._tool_manager.list_tools()  # noqa: SLF001
    names = {tool.name for tool in tools}
    if (
        names != ALL_MCP_TOOL_NAMES
        or len(tools) != len(names)
        or _ACTION_FIELDS.keys() - names
    ):
        raise RuntimeError("MCP registry does not match the collaboration catalog")
    inputs = {}
    for tool in tools:
        schema = simplify_tool_json_schema(tool.parameters)
        if schema.get("type") != "object":
            raise RuntimeError(f"Expected object arguments for {tool.name}")
        schema["additionalProperties"] = False
        tool.parameters = schema
        inputs[tool.name] = compile_tool_inputs(
            tool.name,
            schema,
            tool.fn_metadata.arg_model,
            _ACTION_FIELDS.get(tool.name, {}),
        )
    mcp.middleware.append(McpGovernanceMiddleware(container.authenticator, inputs))
    return mcp


def project_mcp_tools(mcp: MCPServer) -> list[dict[str, Any]]:
    """Single authoritative uniform MCP tool catalog projection reused by `/mcp/` and `GET /api/v1/agent-auth/tools`."""
    raw_descriptors = [
        {
            "description": tool_def.description or "",
            "inputSchema": tool_def.parameters,
            "name": tool_def.name,
        }
        for tool_def in mcp._tool_manager.list_tools()  # noqa: SLF001
    ]
    return project_uniform_tool_descriptors(raw_descriptors)


def compute_mcp_catalog_version(mcp: MCPServer) -> str:
    """Deterministic SHA-256 version fingerprint of the registered authoritative MCP tool catalog."""
    return canonical_sha256(
        {
            "instructions": mcp.instructions,
            "tools": project_mcp_tools(mcp),
            "actions": {
                name: {
                    action: {
                        "required": sorted(fields.required),
                        "optional": sorted(fields.optional),
                    }
                    for action, fields in variants.items()
                }
                for name, variants in _ACTION_FIELDS.items()
            },
        }
    )


def build_mcp_http_app(
    container: ApplicationContainer,
    *,
    path: str = "/mcp",
    mcp_server: MCPServer | None = None,
) -> Starlette:
    mcp = (
        mcp_server
        if mcp_server is not None
        else create_multi_agent_mcp_server(container)
    )
    return mcp.streamable_http_app(
        streamable_http_path=path,
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(container.settings.effective_allowed_hosts()),
        ),
    )
