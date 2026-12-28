"""Stateless JSON MCPServer exposing the uniform 8-tool (31-action) collaboration catalog."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Annotated, Any, Literal

from anyio import from_thread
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
    parse_entity_id,
)
from multi_agent_mcp.domain.errors import DomainError, DomainErrorCode, ValidationError
from multi_agent_mcp.domain.model.chat import ChatKind
from multi_agent_mcp.domain.model.collaboration import (
    PROFILE_FIELDS,
    collaboration_subject,
    execution_environment,
)
from multi_agent_mcp.domain.model.ticket import (
    ALL_MCP_TOOL_NAMES,
    MCP_TOOL_ACTIONS,
    ChatManagementAction,
    CollaborationQueryAction,
)
from multi_agent_mcp.interfaces.mcp.interceptors import (
    McpGovernanceMiddleware,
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
from multi_agent_mcp.interfaces.workspace_selection import WorkspaceSelectionSchema

# Strict per-tool, per-action allowed parameter whitelist (enforced pre-dispatch by McpGovernanceMiddleware).
TOOL_ACTION_ALLOWED_ARGS: dict[str, dict[str | None, frozenset[str]]] = {
    "collab_query": {
        "self": frozenset({"action"}),
        "projects": frozenset({"action", "keyword", "after_id", "limit"}),
        "agents": frozenset({"action", "keyword", "after_id", "limit", "project_id"}),
        "environments": frozenset({"action", "keyword", "after_id", "limit"}),
        "models": frozenset({"action", "environment"}),
        "chats": frozenset(
            {"action", "chat_kind", "keyword", "after_id", "limit", "project_id"}
        ),
        "chat_detail": frozenset({"action", "chat"}),
        "invitations": frozenset({"action", "chat", "status", "after_id", "limit"}),
        "requests": frozenset({"action", "request_id", "status", "after_id", "limit"}),
    },
    "agent_instantiate": {
        None: frozenset(
            {
                "operation_id",
                "environment",
                "project_ids",
                "name",
                "role_description",
                "initial_prompt",
                "workspace",
                "additional_workspaces",
                "expected_workspaces_version",
                "model",
                "permission_mode",
                "effort",
                "sandbox",
            }
        ),
    },
    "agent_request": {
        "import_conversation": frozenset(
            {
                "project_ids",
                "action",
                "operation_id",
                "environment",
                "external_session_id",
                "name",
                "reason",
            }
        ),
        "register": frozenset(
            {
                "action",
                "operation_id",
                "name",
                "description",
                "driver_kind",
                "transport_kind",
                "ssh_host",
                "ssh_username",
                "ssh_port",
                "command",
                "extra_args",
                "env",
                "required_secret_names",
                "mcp_callback_mode",
                "mcp_direct_url",
                "workspaces",
                "allowed_permission_modes",
                "default_model",
                "max_live_agents",
                "reason",
            }
        ),
        "add_workspace": frozenset(
            {
                "action",
                "operation_id",
                "environment",
                "workspace_name",
                "workspace_path",
                "workspace_description",
                "reason",
            }
        ),
        "cancel": frozenset({"action", "operation_id", "request_id"}),
    },
    "self_profile": {
        None: PROFILE_FIELDS
        | {"operation_id", "add_project_ids", "remove_project_ids"},
    },
    "message_read": {
        "history": frozenset(
            {
                "action",
                "chat",
                "limit",
                "unread_only",
                "before_message_id",
                "after_message_id",
                "through_message_id",
                "sender_name",
                "keyword",
            }
        ),
        "message": frozenset({"action", "message_id", "chat"}),
        "attachment": frozenset(
            {"action", "message_id", "attachment_id", "chat", "mode"}
        ),
    },
    "message_send": {
        None: frozenset(
            {
                "operation_id",
                "chat",
                "text",
                "attachments",
                "reply_to_message_id",
                "delivery_timing",
            }
        ),
    },
    "chat_manage": {
        "update_projects": frozenset(
            {"action", "operation_id", "chat", "add_project_ids", "remove_project_ids"}
        ),
        "create": frozenset(
            {
                "project_ids",
                "action",
                "operation_id",
                "chat_kind",
                "title",
                "description",
                "initial_members",
                "history_visibility",
                "allow_member_invites",
                "allow_member_mention_all",
                "creator_notification_mode",
            }
        ),
        "update": frozenset(
            {
                "action",
                "operation_id",
                "chat",
                "title",
                "description",
                "history_visibility",
                "allow_member_invites",
                "allow_member_mention_all",
            }
        ),
        "delete": frozenset({"action", "operation_id", "chat"}),
        "leave": frozenset({"action", "operation_id", "chat"}),
        "update_my_settings": frozenset(
            {"action", "operation_id", "chat", "notification_mode"}
        ),
    },
    "group_membership": {
        "invite": frozenset(
            {
                "action",
                "operation_id",
                "chat",
                "target_agent",
                "notification_mode",
                "member_prompt",
                "reason",
            }
        ),
        "cancel_invite": frozenset(
            {"action", "operation_id", "chat", "invitation_id", "reason"}
        ),
        "accept_invite": frozenset(
            {
                "action",
                "operation_id",
                "chat",
                "invitation_id",
                "notification_mode",
            }
        ),
        "reject_invite": frozenset(
            {"action", "operation_id", "chat", "invitation_id", "reason"}
        ),
        "update_member": frozenset(
            {"action", "operation_id", "chat", "member", "role", "can_speak"}
        ),
        "remove": frozenset({"action", "operation_id", "chat", "member"}),
    },
}


def _require_param(value: Any, name: str, *, action: str) -> Any:
    if value is None:
        raise ValidationError(f"`{name}` is required for action '{action}'.")
    return value


def _json_tool_result(
    payload: dict[str, Any], *, is_error: bool = False
) -> CallToolResult:
    return CallToolResult(
        isError=is_error,
        content=[TextContent(type="text", text=canonical_json_str(payload))],
    )


def _resolve_chat_kind(
    container: ApplicationContainer,
    chat_id: int | None,
    data: dict[str, Any],
) -> ChatKind | None:
    raw_kind = data.get("chat_kind")
    if isinstance(raw_kind, str):
        try:
            return ChatKind(raw_kind)
        except ValueError:
            pass
    if chat_id is None:
        return None
    try:
        with container.tx.read() as uow:
            return uow.chats.get_chat_kind(chat_id)
    except Exception:
        return None


def _emit_ui_signal_after_mcp(
    container: ApplicationContainer,
    capability: str,
    data: dict[str, Any],
) -> None:
    if capability.startswith("collab_query:") or capability in (
        "self_profile",
        "agent_instantiate",
        "chat_manage:create",
        "chat_manage:update_projects",
    ):
        return
    broker = container.ui_event_broker
    if broker is None:
        return
    try:
        chat_obj = data.get("chat")
        chat_int = (
            parse_entity_id(chat_obj["id"], entity_kind="chat")
            if isinstance(chat_obj, dict) and isinstance(chat_obj.get("id"), str)
            else None
        )
        chat_kind = _resolve_chat_kind(container, chat_int, data)
        is_observable = (
            chat_kind is ChatKind.GROUP
            or container.policy.allow_control_plane_direct_chat_audit
        )

        if "message_id" in data and chat_int is not None:
            broker.publish_chat_updated(chat_int)
            if is_observable:
                broker.publish_delivery_updated(chat_int)
                broker.publish_workspace_group_updated(chat_int)
        elif "invitation" in data and isinstance(data["invitation"], dict):
            inv = data["invitation"]
            inv_chat = inv.get("chat")
            inv_chat_int = (
                parse_entity_id(inv_chat["id"], entity_kind="chat")
                if isinstance(inv_chat, dict) and isinstance(inv_chat.get("id"), str)
                else chat_int
            )
            if inv_chat_int is not None:
                inv_kind = _resolve_chat_kind(container, inv_chat_int, {})
                broker.publish_invitation_updated(
                    chat_id=inv_chat_int,
                    target_agent_id=inv.get("target_agent", {}).get("id"),
                )
                broker.publish_chat_updated(inv_chat_int)
                if (
                    inv_kind is ChatKind.GROUP
                    or container.policy.allow_control_plane_direct_chat_audit
                ):
                    broker.publish_directory_updated(chat_id=inv_chat_int)
                    broker.publish_workspace_group_updated(inv_chat_int)
        elif (
            "left_member" in data
            or "removed_member" in data
            or data.get("status") == "deleted"
        ):
            if chat_int is not None:
                broker.publish_chat_updated(chat_int)
                if is_observable:
                    broker.publish_workspace_group_updated(chat_int)
                if chat_kind is ChatKind.GROUP:
                    broker.publish_directory_updated(chat_id=chat_int)
        elif chat_int is not None and ("member" in data or "new_owner" in data):
            broker.publish_chat_updated(chat_int)
            if is_observable:
                broker.publish_workspace_group_updated(chat_int)
    except Exception:
        pass


def _execute_mcp_tool(
    container: ApplicationContainer,
    ctx: Context,
    capability: str,
    handler_call: Callable[[CallerContext], dict[str, Any]],
) -> CallToolResult:
    try:
        auth_header = ctx.headers.get("authorization") or ctx.headers.get(
            "Authorization"
        )
        caller = container.authenticator.authenticate(auth_header)
        data = handler_call(caller)
        _emit_ui_signal_after_mcp(container, capability, data)
        return _json_tool_result({"ok": True, **data}, is_error=False)
    except DomainError as exc:
        err_obj: dict[str, Any] = {"code": exc.code.value, "message": str(exc)}
        if exc.details is not None:
            err_obj["details"] = exc.details
        return _json_tool_result({"error": err_obj, "ok": False}, is_error=True)
    except (ValueError, TypeError) as exc:
        return _json_tool_result(
            {
                "error": {
                    "code": DomainErrorCode.INVALID_ARGUMENT.value,
                    "message": str(exc),
                },
                "ok": False,
            },
            is_error=True,
        )


def create_multi_agent_mcp_server(
    container: ApplicationContainer,
    *,
    name: str | None = None,
) -> MCPServer:
    """Build the uniform 8-tool JSON MCP server."""
    mcp = MCPServer(
        name=name or container.settings.mcp_server_name,
        instructions=(
            "Multi-Agent Collaboration MCP Service. "
            "Projects (prj_) are shared labels, never permissions. Use collab_query(projects) for IDs. Pass project_ids when creating, add_project_ids or remove_project_ids when organizing. "
            "An Agent (agt_) has one name across all chats. Names can repeat. Use IDs for identity. If a new conversation needs a name, call self_profile(operation_id, name) first. A role-based name is helpful. An environment (env_) runs software on a host. Use collab_query(agents) for collaborators (auto_receive gets push delivery; active_fetch reads messages). For an existing native conversation ID, use collab_query(environments) then agent_request(import_conversation); never guess by name or start a fresh conversation. "
            "Only explicit `message_send` calls publish to a chat; normal output stays private. "
            'Entity IDs use typed prefixes (`cht_`, `mbr_`, `msg_`, `att_`, `inv_`, `agt_`, `env_`, `apr_`); pass named refs as `{"name", "id"}` and a unique `operation_id` on writes.'
        ),
    )
    governance_mw = McpGovernanceMiddleware(container.authenticator)
    mcp.middleware.append(governance_mw)

    # =========================================================================
    # 1. collab_query (read-only discovery, models, chats, invitations, requests)
    # =========================================================================

    @mcp.tool(structured_output=False)
    def collab_query(
        action: Annotated[
            CollaborationQueryAction,
            Field(
                description="agents shows observed activity (idle, running, waiting_approval, waiting_input, waiting_interaction, unknown), independent of delivery or task completion. environments is for creation or import."
            ),
        ],
        ctx: Context,
        environment: Annotated[
            NamedEntityRefSchema | None,
            Field(description="Target environment `{name, id}` (models only)."),
        ] = None,
        chat: Annotated[
            NamedEntityRefSchema | None,
            Field(
                description="Target chat `{name, id}` (required for chat_detail; optional filter for invitations)."
            ),
        ] = None,
        chat_kind: Annotated[
            Literal["direct", "group"] | None,
            Field(description="Filter chats by kind (chats only)."),
        ] = None,
        request_id: Annotated[
            str | None,
            Field(description="Point lookup by request ID (requests only)."),
        ] = None,
        status: Annotated[
            Literal[
                "pending",
                "accepted",
                "approved",
                "rejected",
                "cancelled",
                "expired",
            ]
            | None,
            Field(description="Status filter (invitations or requests)."),
        ] = None,
        keyword: Annotated[
            str | None,
            Field(
                description="Keyword filter (projects, agents, environments, chats)."
            ),
        ] = None,
        after_id: Annotated[
            str | None,
            Field(
                description="Pagination cursor ID (projects, agents, environments, chats, invitations, requests)."
            ),
        ] = None,
        limit: Annotated[
            int,
            Field(description="Page size (1-200)."),
        ] = 50,
        project_id: Annotated[
            str | None,
            Field(description="Filter visible agents or chats by one prj_ ID."),
        ] = None,
    ) -> CallToolResult:
        """Query projects and collaborators. self/chat_detail show projects. Approved imports return requests[0].resulting_agent for chat_manage."""
        if action == "projects":
            return _execute_mcp_tool(
                container,
                ctx,
                "collab_query:projects",
                lambda caller: container.collaboration_projects.list_projects(
                    caller=caller, keyword=keyword, after_id=after_id, limit=limit
                ),
            )
        if action == "self":
            return _execute_mcp_tool(
                container,
                ctx,
                "collab_query:self",
                lambda caller: container.get_self_session.handle(caller=caller),
            )
        if action == "agents":
            return _execute_mcp_tool(
                container,
                ctx,
                "collab_query:agents",
                lambda caller: from_thread.run(
                    partial(
                        container.list_sessions.handle,
                        project_id=project_id,
                        caller=caller,
                        keyword=keyword,
                        after_id=after_id,
                        limit=limit,
                    )
                ),
            )
        if action == "environments":
            return _execute_mcp_tool(
                container,
                ctx,
                "collab_query:environments",
                lambda caller: container.instantiation.list_environments(
                    caller=caller, keyword=keyword, after_id=after_id, limit=limit
                ),
            )
        if action == "models":
            return _execute_mcp_tool(
                container,
                ctx,
                "collab_query:models",
                lambda caller: container.model_catalog.read_for_caller(
                    caller=caller,
                    agent_ref=execution_environment(
                        _require_param(
                            environment, "environment", action="models"
                        ).to_domain()
                    ),
                ),
            )
        if action == "chats":
            return _execute_mcp_tool(
                container,
                ctx,
                "collab_query:chats",
                lambda caller: container.list_chats.handle(
                    project_id=project_id,
                    caller=caller,
                    chat_kind=chat_kind,
                    keyword=keyword,
                    after_id=after_id,
                    limit=limit,
                ),
            )
        if action == "chat_detail":
            return _execute_mcp_tool(
                container,
                ctx,
                "collab_query:chat_detail",
                lambda caller: container.get_chat_detail.handle(
                    caller=caller,
                    chat_ref=_require_param(
                        chat, "chat", action="chat_detail"
                    ).to_domain(),
                ),
            )
        if action == "invitations":
            return _execute_mcp_tool(
                container,
                ctx,
                "collab_query:invitations",
                lambda caller: container.list_invitations.handle(
                    caller=caller,
                    chat_ref=chat.to_domain() if chat is not None else None,
                    status=status,
                    after_id=after_id,
                    limit=limit,
                ),
            )
        return _execute_mcp_tool(
            container,
            ctx,
            "collab_query:requests",
            lambda caller: container.list_my_approvals.handle(
                caller=caller,
                request_id=request_id,
                status=status,
                after_id=after_id,
                limit=limit,
            ),
        )

    # =========================================================================
    # 2. agent_instantiate (autonomous creation of an independent managed collaborator)
    # =========================================================================

    @mcp.tool(structured_output=False)
    def agent_instantiate(
        operation_id: Annotated[
            str,
            Field(description="Unique idempotency key per new Agent."),
        ],
        environment: Annotated[
            NamedEntityRefSchema,
            Field(
                description="Target managed environment `{name, id}` from collab_query(action='environments')."
            ),
        ],
        name: Annotated[
            str,
            Field(
                description="Required collaborator name. A name describing their role is helpful. Names may repeat."
            ),
        ],
        model: Annotated[
            str,
            Field(description="Explicit model ID for the new Agent."),
        ],
        ctx: Context,
        workspace: Annotated[
            WorkspaceSelectionSchema | None,
            Field(
                description="Omit for the environment's default or sole directory. To override it, select a registered name or an absolute path on the target host."
            ),
        ] = None,
        initial_prompt: Annotated[
            str,
            Field(
                max_length=16384,
                description="Private plain input delivered once with the first incoming message or invitation. Creation alone does not wake the Agent.",
            ),
        ] = "",
        role_description: Annotated[
            str,
            Field(description="Optional visible description for the new Agent."),
        ] = "",
        additional_workspaces: Annotated[
            list[WorkspaceSelectionSchema] | None,
            Field(
                description="Ordered additional directories using the same selection format."
            ),
        ] = None,
        expected_workspaces_version: Annotated[
            int | None,
            Field(
                description="Optional workspaces_version guard from collab_query(action='environments')."
            ),
        ] = None,
        permission_mode: Annotated[
            str | None,
            Field(
                description="Permission mode from the environment's allowed_permission_modes."
            ),
        ] = None,
        effort: Annotated[
            str | None,
            Field(
                description="Optional reasoning effort value supported by the model."
            ),
        ] = None,
        sandbox: Annotated[
            bool | None,
            Field(
                description="Optional sandbox tightening flag (true only; unsupported drivers reject)."
            ),
        ] = None,
        project_ids: Annotated[
            list[str] | None,
            Field(description="Optional initial prj_ IDs. No automatic inheritance."),
        ] = None,
    ) -> CallToolResult:
        """Create a NEW Agent with no prior history. For an existing native ID use agent_request(import_conversation). New paths require approval."""
        return _execute_mcp_tool(
            container,
            ctx,
            "agent_instantiate",
            lambda caller: container.instantiation.instantiate(
                project_ids=project_ids or (),
                caller=caller,
                operation_id=operation_id,
                agent_ref=execution_environment(environment.to_domain()),
                name=name,
                workspace=workspace.to_domain() if workspace is not None else None,
                model=model,
                description=role_description,
                initial_prompt=initial_prompt,
                additional_workspaces=[
                    w.to_domain() for w in additional_workspaces or ()
                ],
                expected_workspaces_version=expected_workspaces_version,
                permission_mode=permission_mode,
                effort=effort,
                sandbox=sandbox,
            ),
        )

    # =========================================================================
    # 3. agent_request (autonomous requests requiring human one-click approval)
    # =========================================================================

    @mcp.tool(structured_output=False)
    def agent_request(
        action: Annotated[
            Literal["register", "add_workspace", "import_conversation", "cancel"],
            Field(
                description="Register software, add a workspace, resolve/import an existing native conversation, or cancel a pending request."
            ),
        ],
        operation_id: Annotated[
            str,
            Field(description="Unique idempotency key."),
        ],
        ctx: Context,
        name: Annotated[
            str | None,
            Field(
                description="Required software name for register or collaborator name for import_conversation. A role-based collaborator name is helpful."
            ),
        ] = None,
        external_session_id: Annotated[
            str | None,
            Field(
                description="Exact native conversation/thread ID for import_conversation only. For conversation=<ID> pass just the ID. Never use an MCP Agent or chat ID."
            ),
        ] = None,
        description: Annotated[
            str | None,
            Field(description="Proposed environment description (register only)."),
        ] = None,
        driver_kind: Annotated[
            Literal["claude_code", "antigravity_cli", "codex", "opencode"] | None,
            Field(description="Managed driver kind (register only)."),
        ] = None,
        transport_kind: Annotated[
            Literal["local_process", "ssh_process"] | None,
            Field(description="Execution transport kind (register only)."),
        ] = None,
        ssh_host: Annotated[
            str | None,
            Field(description="Target SSH hostname (register + ssh_process only)."),
        ] = None,
        ssh_username: Annotated[
            str | None,
            Field(description="Target SSH username (register + ssh_process only)."),
        ] = None,
        ssh_port: Annotated[
            int | None,
            Field(description="Target SSH port (register + ssh_process only)."),
        ] = None,
        command: Annotated[
            list[str] | None,
            Field(
                description="CLI executable and fixed prefix tokens (register only)."
            ),
        ] = None,
        extra_args: Annotated[
            list[str] | None,
            Field(description="Optional extra CLI flags (register only)."),
        ] = None,
        env: Annotated[
            list[EnvEntrySchema] | None,
            Field(
                description="Optional non-secret environment variables `{key, value}` (register only)."
            ),
        ] = None,
        required_secret_names: Annotated[
            list[str] | None,
            Field(
                description="Names of secrets the operator should bind during approval (register only)."
            ),
        ] = None,
        mcp_callback_mode: Annotated[
            Literal["service_default", "direct_url", "ssh_reverse_tunnel"] | None,
            Field(description="Proposed MCP callback mode (register only)."),
        ] = None,
        mcp_direct_url: Annotated[
            str | None,
            Field(
                description="Direct MCP callback URL when mcp_callback_mode='direct_url' (register only)."
            ),
        ] = None,
        workspaces: Annotated[
            list[WorkspaceRequestDraftSchema] | None,
            Field(description="Optional proposed named workspaces (register only)."),
        ] = None,
        allowed_permission_modes: Annotated[
            list[str] | None,
            Field(
                description="Optional proposed allowed permission modes (register only)."
            ),
        ] = None,
        default_model: Annotated[
            str | None,
            Field(description="Optional recommended default model (register only)."),
        ] = None,
        max_live_agents: Annotated[
            int | None,
            Field(
                description="Optional max simultaneous live Agents 1-256 (register only; defaults to 4)."
            ),
        ] = None,
        environment: Annotated[
            NamedEntityRefSchema | None,
            Field(
                description="Target {name,id} from collab_query(environments). Required for add_workspace and import_conversation."
            ),
        ] = None,
        workspace_name: Annotated[
            str | None,
            Field(description="Logical workspace name to add (add_workspace only)."),
        ] = None,
        workspace_path: Annotated[
            str | None,
            Field(
                description="Optional target absolute path (add_workspace only; omit if unknown so operator fills it)."
            ),
        ] = None,
        workspace_description: Annotated[
            str | None,
            Field(description="Workspace purpose description (add_workspace only)."),
        ] = None,
        reason: Annotated[
            str | None,
            Field(
                description="Explanation shown to the human operator (required for register, add_workspace and import_conversation)."
            ),
        ] = None,
        request_id: Annotated[
            str | None,
            Field(description="Pending approval request ID to cancel (cancel only)."),
        ] = None,
        project_ids: Annotated[
            list[str] | None,
            Field(
                description="Only for imports creating a new identity. Omit for an existing identity."
            ),
        ] = None,
    ) -> CallToolResult:
        """Use import_conversation to find or request an existing native conversation. Also register environments, add workspaces or cancel requests."""
        if action == "register":
            payload: dict[str, Any] = {
                "command": _require_param(command, "command", action="register"),
                "description": description if description is not None else "",
                "driver_kind": _require_param(
                    driver_kind, "driver_kind", action="register"
                ),
                "name": _require_param(name, "name", action="register"),
                "reason": _require_param(reason, "reason", action="register"),
                "transport_kind": _require_param(
                    transport_kind, "transport_kind", action="register"
                ),
            }
            if ssh_host is not None:
                payload["ssh_host"] = ssh_host
            if ssh_username is not None:
                payload["ssh_username"] = ssh_username
            if ssh_port is not None:
                payload["ssh_port"] = ssh_port
            if extra_args is not None:
                payload["extra_args"] = extra_args
            if env is not None:
                payload["env"] = [e.model_dump() for e in env]
            if required_secret_names is not None:
                payload["required_secret_names"] = required_secret_names
            if mcp_callback_mode is not None:
                payload["mcp_callback_mode"] = mcp_callback_mode
            if mcp_direct_url is not None:
                payload["mcp_direct_url"] = mcp_direct_url
            if workspaces is not None:
                payload["workspaces"] = [w.model_dump() for w in workspaces]
            if allowed_permission_modes is not None:
                payload["allowed_permission_modes"] = allowed_permission_modes
            if default_model is not None:
                payload["default_model"] = default_model
            if max_live_agents is not None:
                payload["max_live_sessions"] = max_live_agents
            return _execute_mcp_tool(
                container,
                ctx,
                "agent_request:register",
                lambda caller: container.submit_approval.submit_register_agent(
                    caller=caller,
                    operation_id=operation_id,
                    payload=payload,
                ),
            )

        if action == "import_conversation":
            return _execute_mcp_tool(
                container,
                ctx,
                "agent_request:import_conversation",
                lambda caller: container.submit_approval.submit_import_conversation(
                    caller=caller,
                    operation_id=operation_id,
                    target_agent_ref=execution_environment(
                        _require_param(
                            environment, "environment", action=action
                        ).to_domain()
                    ),
                    payload={
                        **({"project_ids": project_ids} if project_ids else {}),
                        "external_session_id": _require_param(
                            external_session_id, "external_session_id", action=action
                        ),
                        "reason": _require_param(reason, "reason", action=action),
                        "name": _require_param(name, "name", action=action),
                    },
                ),
            )
        if action == "add_workspace":
            ws_payload: dict[str, Any] = {
                "reason": _require_param(reason, "reason", action="add_workspace"),
                "workspace_description": (
                    workspace_description if workspace_description is not None else ""
                ),
                "workspace_name": _require_param(
                    workspace_name, "workspace_name", action="add_workspace"
                ),
                "workspace_path": workspace_path,
            }
            return _execute_mcp_tool(
                container,
                ctx,
                "agent_request:add_workspace",
                lambda caller: container.submit_approval.submit_add_workspace(
                    caller=caller,
                    operation_id=operation_id,
                    target_agent_ref=execution_environment(
                        _require_param(
                            environment, "environment", action="add_workspace"
                        ).to_domain()
                    ),
                    payload=ws_payload,
                ),
            )

        return _execute_mcp_tool(
            container,
            ctx,
            "agent_request:cancel",
            lambda caller: container.cancel_approval.handle(
                caller=caller,
                operation_id=operation_id,
                request_id=_require_param(request_id, "request_id", action="cancel"),
            ),
        )

    # =========================================================================
    # 4. self_profile (Agent global profile self-maintenance)
    # =========================================================================

    @mcp.tool(structured_output=False)
    def self_profile(
        operation_id: Annotated[
            str,
            Field(description="Unique idempotency key for this update."),
        ],
        ctx: Context,
        name: Annotated[
            str | None,
            Field(
                description="Required on first registration. A role-based name is helpful. Changes apply to every chat. Omit on later updates to keep your name."
            ),
        ] = None,
        role_description: Annotated[
            str | None,
            Field(
                description="New global Agent description (omit to keep current; '' clears)."
            ),
        ] = None,
        workspace_root: Annotated[
            str | None,
            Field(
                description="Optional display workspace path (active_fetch Agents only; '' clears)."
            ),
        ] = None,
        model: Annotated[
            str | None,
            Field(
                description="Optional display model name (active_fetch Agents only; '' clears)."
            ),
        ] = None,
        add_project_ids: Annotated[
            list[str] | None, Field(description="Project IDs to add (prj_).")
        ] = None,
        remove_project_ids: Annotated[
            list[str] | None, Field(description="Project IDs to remove (prj_).")
        ] = None,
    ) -> CallToolResult:
        """Register with a name, update your profile, or adjust your own projects. Only active_fetch Agents may set display workspace/model."""
        return _execute_mcp_tool(
            container,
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

    # =========================================================================
    # 5. message_read (chat message history, point lookup, and attachments)
    # =========================================================================

    @mcp.tool(structured_output=False)
    def message_read(
        action: Annotated[
            Literal["history", "message", "attachment"],
            Field(
                description="Read target: paginated chat history/unread, one message by ID, or a message attachment."
            ),
        ],
        ctx: Context,
        chat: Annotated[
            NamedEntityRefSchema | None,
            Field(
                description="Target chat `{name, id}` (required for history; optional check for message/attachment)."
            ),
        ] = None,
        limit: Annotated[
            int,
            Field(description="Max messages to return (1-100, history only)."),
        ] = 20,
        unread_only: Annotated[
            bool,
            Field(
                description="Read only unread messages; sequential unread reads advance read position automatically (history only)."
            ),
        ] = False,
        before_message_id: Annotated[
            str | None,
            Field(description="Return messages before this message ID (history only)."),
        ] = None,
        after_message_id: Annotated[
            str | None,
            Field(description="Return messages after this message ID (history only)."),
        ] = None,
        through_message_id: Annotated[
            str | None,
            Field(description="Upper message ID boundary (history only)."),
        ] = None,
        sender_name: Annotated[
            str | None,
            Field(description="Filter by sender display name (history only)."),
        ] = None,
        keyword: Annotated[
            str | None,
            Field(description="Filter by text substring (history only)."),
        ] = None,
        message_id: Annotated[
            str | None,
            Field(description="Target message ID (required for message, attachment)."),
        ] = None,
        attachment_id: Annotated[
            str | None,
            Field(description="Target attachment ID (required for attachment)."),
        ] = None,
        mode: Annotated[
            Literal["auto", "text", "base64", "metadata_only"],
            Field(description="Attachment output encoding (attachment only)."),
        ] = "auto",
    ) -> CallToolResult:
        """Read paginated MCP chat history/unread messages, a single message, or an attachment. Private native transcripts are not chat history."""
        if action == "history":
            return _execute_mcp_tool(
                container,
                ctx,
                "message_read:history",
                lambda caller: container.read_history.handle(
                    caller=caller,
                    chat_ref=_require_param(chat, "chat", action="history").to_domain(),
                    limit=limit,
                    unread_only=unread_only,
                    before_message_id=before_message_id,
                    after_message_id=after_message_id,
                    through_message_id=through_message_id,
                    sender_name=sender_name,
                    keyword=keyword,
                ),
            )
        if action == "message":
            return _execute_mcp_tool(
                container,
                ctx,
                "message_read:message",
                lambda caller: container.read_history.handle(
                    caller=caller,
                    chat_ref=chat.to_domain() if chat is not None else None,
                    message_id=_require_param(
                        message_id, "message_id", action="message"
                    ),
                ),
            )
        return _execute_mcp_tool(
            container,
            ctx,
            "message_read:attachment",
            lambda caller: container.read_attachment.handle(
                caller=caller,
                message_id=_require_param(
                    message_id, "message_id", action="attachment"
                ),
                attachment_id=_require_param(
                    attachment_id, "attachment_id", action="attachment"
                ),
                chat_ref=chat.to_domain() if chat is not None else None,
                mode=mode,
            ),
        )

    # =========================================================================
    # 6. message_send (actionless high-frequency write hot path)
    # =========================================================================

    @mcp.tool(structured_output=False)
    def message_send(
        chat: Annotated[
            NamedEntityRefSchema,
            Field(description="Target direct or group chat `{name, id}`."),
        ],
        operation_id: Annotated[
            str,
            Field(description="Unique idempotency key for this send."),
        ],
        ctx: Context,
        text: Annotated[
            str | None,
            Field(
                description="Message text. Prefer `@[Name](mbr_...)` using chat_detail. Bare `@Name` requires a unique name. `@all`/`@所有人` broadcasts to the group. Required unless attachments is non-empty."
            ),
        ] = None,
        attachments: Annotated[
            list[InlineAttachmentSchema] | None,
            Field(
                description="Optional inline attachments uploaded atomically with this message."
            ),
        ] = None,
        reply_to_message_id: Annotated[
            str | None,
            Field(description="Optional message ID to reply to."),
        ] = None,
        delivery_timing: Annotated[
            Literal["next", "later"],
            Field(
                description="Recipient delivery timing: 'next' (earliest, incl. mid-turn) or 'later' (after current turn)."
            ),
        ] = "next",
    ) -> CallToolResult:
        """Send a direct or group message or reply with optional attachments. For long text, you can write a document and send its absolute path."""
        return _execute_mcp_tool(
            container,
            ctx,
            "message_send",
            lambda caller: container.send_message.handle(
                caller=caller,
                operation_id=operation_id,
                chat_ref=chat.to_domain(),
                text=text,
                attachments=[a.to_input() for a in attachments]
                if attachments is not None
                else None,
                reply_to_message_id=reply_to_message_id,
                delivery_timing=delivery_timing,
            ),
        )

    # =========================================================================
    # 7. chat_manage (chat lifecycle & caller's own per-chat settings)
    # =========================================================================

    @mcp.tool(structured_output=False)
    def chat_manage(
        action: Annotated[
            ChatManagementAction,
            Field(
                description="Create, update, delete, leave, change notifications or adjust projects."
            ),
        ],
        operation_id: Annotated[
            str,
            Field(description="Unique idempotency key."),
        ],
        ctx: Context,
        chat: Annotated[
            NamedEntityRefSchema | None,
            Field(
                description="Target chat `{name, id}` (required for update, delete, leave, update_my_settings)."
            ),
        ] = None,
        chat_kind: Annotated[
            Literal["direct", "group"] | None,
            Field(description="Chat type (required for create)."),
        ] = None,
        title: Annotated[
            str | None,
            Field(
                description="Group title (required for group create; optional for update)."
            ),
        ] = None,
        description: Annotated[
            str | None,
            Field(description="Chat description (create, update)."),
        ] = None,
        initial_members: Annotated[
            list[InitialMemberSpecSchema] | None,
            Field(
                description="Direct chat: exactly 1 peer; group chat: optional initial invitees (create only)."
            ),
        ] = None,
        history_visibility: Annotated[
            Literal["all", "since_join"] | None,
            Field(
                description="History visibility for new group members (create, update)."
            ),
        ] = None,
        allow_member_invites: Annotated[
            bool | None,
            Field(description="Whether non-owner members may invite (create, update)."),
        ] = None,
        allow_member_mention_all: Annotated[
            bool | None,
            Field(
                description="Whether non-owner members may use @all (create, update)."
            ),
        ] = None,
        creator_notification_mode: Annotated[
            Literal["all_messages", "mentions_only", "manual_only"] | None,
            Field(
                description="Creator notification mode in the new chat (create only)."
            ),
        ] = None,
        notification_mode: Annotated[
            Literal["all_messages", "mentions_only", "manual_only"] | None,
            Field(
                description="Caller's notification mode in the chat (update_my_settings only)."
            ),
        ] = None,
        project_ids: Annotated[
            list[str] | None,
            Field(
                description="Create only. Initial prj_ IDs, appended if a direct chat is reused."
            ),
        ] = None,
        add_project_ids: Annotated[
            list[str] | None,
            Field(description="Project IDs to add (update_projects only)."),
        ] = None,
        remove_project_ids: Annotated[
            list[str] | None,
            Field(description="Project IDs to remove (update_projects only)."),
        ] = None,
    ) -> CallToolResult:
        """Manage chats. update_projects is for either direct peer or the current group owner only."""
        if action == "update_projects":
            return _execute_mcp_tool(
                container,
                ctx,
                "chat_manage:update_projects",
                lambda caller: container.collaboration_projects.update_chat(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=_require_param(chat, "chat", action=action).to_domain(),
                    add_project_ids=add_project_ids or (),
                    remove_project_ids=remove_project_ids or (),
                ),
            )
        if action == "create":
            return _execute_mcp_tool(
                container,
                ctx,
                "chat_manage:create",
                lambda caller: container.create_chat.handle(
                    project_ids=project_ids or (),
                    caller=caller,
                    operation_id=operation_id,
                    chat_kind=_require_param(chat_kind, "chat_kind", action="create"),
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
                container,
                ctx,
                "chat_manage:update",
                lambda caller: container.update_chat.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=_require_param(chat, "chat", action="update").to_domain(),
                    title=title,
                    description=description,
                    history_visibility=history_visibility,
                    allow_member_invites=allow_member_invites,
                    allow_member_mention_all=allow_member_mention_all,
                ),
            )
        if action == "delete":
            return _execute_mcp_tool(
                container,
                ctx,
                "chat_manage:delete",
                lambda caller: container.delete_chat.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=_require_param(chat, "chat", action="delete").to_domain(),
                ),
            )
        if action == "leave":
            return _execute_mcp_tool(
                container,
                ctx,
                "chat_manage:leave",
                lambda caller: container.leave_chat.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=_require_param(chat, "chat", action="leave").to_domain(),
                ),
            )
        return _execute_mcp_tool(
            container,
            ctx,
            "chat_manage:update_my_settings",
            lambda caller: container.update_self_member.handle(
                caller=caller,
                operation_id=operation_id,
                chat_ref=_require_param(
                    chat, "chat", action="update_my_settings"
                ).to_domain(),
                notification_mode=notification_mode,
            ),
        )

    # =========================================================================
    # 8. group_membership (GroupChat-only invitations & 2-role member governance)
    # =========================================================================

    @mcp.tool(structured_output=False)
    def group_membership(
        action: Annotated[
            Literal[
                "invite",
                "cancel_invite",
                "accept_invite",
                "reject_invite",
                "update_member",
                "remove",
            ],
            Field(
                description="Group membership operation: invite, cancel/accept/reject invite, transfer owner or toggle speaking, or remove member."
            ),
        ],
        operation_id: Annotated[
            str,
            Field(description="Unique idempotency key."),
        ],
        chat: Annotated[
            NamedEntityRefSchema,
            Field(description="Target group chat `{name, id}`."),
        ],
        ctx: Context,
        target_agent: Annotated[
            NamedEntityRefSchema | None,
            Field(description="Peer Agent `{name, id}` to invite (invite only)."),
        ] = None,
        invitation_id: Annotated[
            str | None,
            Field(
                description="Target invitation ID (cancel_invite, accept_invite, reject_invite)."
            ),
        ] = None,
        member: Annotated[
            NamedEntityRefSchema | None,
            Field(description="Target member `{name, id}` (update_member, remove)."),
        ] = None,
        notification_mode: Annotated[
            Literal["all_messages", "mentions_only", "manual_only"] | None,
            Field(
                description="Suggested or chosen notification mode (invite, accept_invite)."
            ),
        ] = None,
        member_prompt: Annotated[
            str | None,
            Field(
                description="Optional role hint attached to the invitation (invite only)."
            ),
        ] = None,
        reason: Annotated[
            str | None,
            Field(
                description="Invitation note or cancel/reject reason (invite, cancel_invite, reject_invite)."
            ),
        ] = None,
        role: Annotated[
            Literal["owner"] | None,
            Field(
                description="Pass 'owner' to transfer ownership to member (update_member only)."
            ),
        ] = None,
        can_speak: Annotated[
            bool | None,
            Field(
                description="Allow or mute a non-owner member (update_member only; cannot combine with role='owner')."
            ),
        ] = None,
    ) -> CallToolResult:
        """Manage group invitations and member permissions (group chats only)."""
        if action == "invite":
            return _execute_mcp_tool(
                container,
                ctx,
                "group_membership:invite",
                lambda caller: container.send_invitation.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=chat.to_domain(),
                    target_session_ref=collaboration_subject(
                        _require_param(
                            target_agent, "target_agent", action="invite"
                        ).to_domain()
                    ),
                    suggested_notification_mode=notification_mode or "mentions_only",
                    member_prompt=member_prompt or "",
                    invite_message=reason or "",
                ),
            )
        if action == "cancel_invite":
            return _execute_mcp_tool(
                container,
                ctx,
                "group_membership:cancel_invite",
                lambda caller: container.cancel_invitation.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=chat.to_domain(),
                    invitation_id=_require_param(
                        invitation_id, "invitation_id", action="cancel_invite"
                    ),
                    reason=reason,
                ),
            )
        if action == "accept_invite":
            return _execute_mcp_tool(
                container,
                ctx,
                "group_membership:accept_invite",
                lambda caller: container.respond_invitation.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=chat.to_domain(),
                    invitation_id=_require_param(
                        invitation_id, "invitation_id", action="accept_invite"
                    ),
                    decision="accept",
                    notification_mode=notification_mode,
                ),
            )
        if action == "reject_invite":
            return _execute_mcp_tool(
                container,
                ctx,
                "group_membership:reject_invite",
                lambda caller: container.respond_invitation.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=chat.to_domain(),
                    invitation_id=_require_param(
                        invitation_id, "invitation_id", action="reject_invite"
                    ),
                    decision="reject",
                    reason=reason,
                ),
            )
        if action == "update_member":
            return _execute_mcp_tool(
                container,
                ctx,
                "group_membership:update_member",
                lambda caller: container.update_member.handle(
                    caller=caller,
                    operation_id=operation_id,
                    chat_ref=chat.to_domain(),
                    member_ref=_require_param(
                        member, "member", action="update_member"
                    ).to_domain(),
                    role=role,
                    can_speak=can_speak,
                ),
            )
        return _execute_mcp_tool(
            container,
            ctx,
            "group_membership:remove",
            lambda caller: container.remove_member.handle(
                caller=caller,
                operation_id=operation_id,
                chat_ref=chat.to_domain(),
                member_ref=_require_param(
                    member, "member", action="remove"
                ).to_domain(),
            ),
        )

    # Verify the uniform 8-tool catalog, flat schemas, and strict per-action parameter whitelists.
    registered_tools = mcp._tool_manager.list_tools()  # noqa: SLF001
    registered_names = {t.name for t in registered_tools}
    assert registered_names == ALL_MCP_TOOL_NAMES, (
        f"MCP tool registry drift: missing={ALL_MCP_TOOL_NAMES - registered_names}, "
        f"extra={registered_names - ALL_MCP_TOOL_NAMES}"
    )
    for tool_def in registered_tools:
        if isinstance(getattr(tool_def, "parameters", None), dict):
            simplified = simplify_tool_json_schema(tool_def.parameters)
            if isinstance(simplified, dict) and simplified.get("type") == "object":
                simplified["additionalProperties"] = False
            tool_def.parameters = simplified
        params_schema = getattr(tool_def, "parameters", None) or {}
        props = (
            params_schema.get("properties") if isinstance(params_schema, dict) else {}
        )
        declared_prop_names = frozenset(props.keys() if isinstance(props, dict) else ())
        expected_actions = MCP_TOOL_ACTIONS[tool_def.name]
        action_map = TOOL_ACTION_ALLOWED_ARGS[tool_def.name]
        expected_keys: frozenset[str | None] = (
            frozenset(expected_actions) if expected_actions else frozenset({None})
        )
        assert frozenset(action_map.keys()) == expected_keys, (
            f"Action whitelist drift for '{tool_def.name}'"
        )
        for act_key, allowed_args in action_map.items():
            undeclared = allowed_args - declared_prop_names
            assert not undeclared, (
                f"Whitelist for '{tool_def.name}' action={act_key!r} references undeclared args: {sorted(undeclared)}"
            )
    governance_mw.set_tool_action_allowed_args(TOOL_ACTION_ALLOWED_ARGS)
    return mcp


def project_mcp_tools(mcp: MCPServer) -> list[dict[str, Any]]:
    """Single authoritative uniform MCP tool catalog projection reused by `/mcp/` and `GET /api/v1/agent-auth/tools`."""
    raw_descriptors = [
        {
            "description": tool_def.description or "",
            "inputSchema": getattr(tool_def, "parameters", None),
            "name": tool_def.name,
        }
        for tool_def in mcp._tool_manager.list_tools()  # noqa: SLF001
    ]
    return project_uniform_tool_descriptors(raw_descriptors)


def compute_mcp_catalog_version(mcp: MCPServer) -> str:
    """Deterministic SHA-256 version fingerprint of the registered authoritative MCP tool catalog."""
    return canonical_sha256(project_mcp_tools(mcp))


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
