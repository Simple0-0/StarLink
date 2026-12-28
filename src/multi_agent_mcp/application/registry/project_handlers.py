"""Common project membership operations and separate human and collaboration endpoints. Session, chat and delivery lifecycles are independent."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from multi_agent_mcp.application.common.caller import (
    CallerContext,
    ControlActor,
    LocalConsoleContext,
    OperatorContext,
    revalidate_live_operator,
    revalidate_live_ticket_and_lease,
)
from multi_agent_mcp.application.common.entity_qualifier import EntityQualifier
from multi_agent_mcp.application.common.idempotency import IdempotencyExecutor
from multi_agent_mcp.application.common.security_policy import ServerSecurityPolicy
from multi_agent_mcp.domain.canonical import (
    format_entity_id,
    now_ms,
    require_non_negative_int,
    require_positive_int,
)
from multi_agent_mcp.domain.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from multi_agent_mcp.domain.model.chat import (
    ChatKind,
    ChatStatus,
    MemberStatus,
)
from multi_agent_mcp.domain.model.common import IdGeneratorPort, NamedEntityRef
from multi_agent_mcp.domain.model.project import (
    ControlProject,
    ProjectDelta,
    ProjectItemKind,
    parse_directory_id,
)
from multi_agent_mcp.domain.policy.permission_guard import ChatPermissionGuard
from multi_agent_mcp.domain.ports.repositories import TransactionManager, UnitOfWork


@dataclass(frozen=True)
class ProjectSelection:
    """Exact control-plane selection. A selected member is a reference to a participation period."""

    chat_ids: tuple[int, ...] = ()
    session_ids: tuple[int, ...] = ()
    members: tuple[tuple[int, int], ...] = ()

    def __post_init__(self) -> None:
        if self.members and (len(self.chat_ids) != 1 or self.session_ids):
            raise ValidationError("选择群成员时请只提交一个群聊，不能混入独立会话。")
        if len({member for member, _ in self.members}) != len(self.members):
            raise ValidationError("同一成员存在多个参与期。")
        for member, epoch in self.members:
            require_positive_int(member, field_name="member_id")
            require_positive_int(epoch, field_name="joined_after_sequence")

    def resolve_sessions(self, uow: UnitOfWork) -> tuple[int, ...]:
        if not self.members:
            return self.session_ids
        chat_id = self.chat_ids[0]
        chat = uow.chats.get_by_id(chat_id)
        if chat is None or chat.chat_kind != ChatKind.GROUP:
            raise ValidationError("只有群聊可以同时选择成员会话。")
        if chat.status != ChatStatus.ACTIVE:
            raise ConflictError("群聊已关闭，请刷新后重试。")
        current = {
            m.member_id: m
            for m in uow.members.list_by_chat(chat_id=chat_id, active_only=True)
        }
        selected = []
        for member_id, epoch in self.members:
            member = current.get(member_id)
            if (
                member is None
                or member.status is not MemberStatus.ACTIVE
                or member.joined_after_sequence != epoch
            ):
                raise ConflictError("群成员已变化，请刷新并重新选择。")
            selected.append(member.principal.session_id_int)
        return tuple(selected)


class ControlProjectService:
    def __init__(
        self,
        *,
        tx: TransactionManager,
        ids: IdGeneratorPort,
        idempotency: IdempotencyExecutor,
        policy: ServerSecurityPolicy,
    ):
        self._tx = tx
        self._ids = ids
        self._commands = idempotency
        self._policy = policy

    @staticmethod
    def _require_control(caller: ControlActor) -> None:
        if not isinstance(caller, (LocalConsoleContext, OperatorContext)):
            raise PermissionDeniedError(
                "Project access requires control-plane credentials."
            )

    def directory(self, caller: ControlActor) -> dict[str, Any]:
        self._require_control(caller)
        with self._tx.read() as uow:
            if isinstance(caller, OperatorContext):
                revalidate_live_operator(
                    uow, credential_id=caller.credential.credential_id
                )
            directory = uow.projects.directory(
                include_direct=self._policy.allow_control_plane_direct_chat_audit
            )
        return {
            "projects": [
                {**p.reference(), "version": p.version, **asdict(counts)}
                for p, counts in directory.projects
            ],
            "total": asdict(directory.total),
            "unassigned": asdict(directory.unassigned),
        }

    def _validate_selection(
        self, caller: ControlActor, selection: ProjectSelection
    ) -> None:
        self._require_control(caller)
        if (
            selection.chat_ids
            and not self._policy.allow_control_plane_direct_chat_audit
        ):
            # Do not confirm a past direct-chat command via ledger replay after privacy was tightened.
            with self._tx.read() as uow:
                uow.projects.require_visible(
                    "chat", selection.chat_ids, include_direct=False
                )

    def _apply(
        self,
        uow: UnitOfWork,
        selection: ProjectSelection,
        add: tuple[int, ...],
        remove: tuple[int, ...],
    ) -> None:
        include_direct = self._policy.allow_control_plane_direct_chat_audit
        uow.projects.require_visible(
            "chat", selection.chat_ids, include_direct=include_direct
        )
        sessions = selection.resolve_sessions(uow)
        uow.projects.require_visible("session", sessions, include_direct=include_direct)
        uow.projects.assign("chat", selection.chat_ids, add=add, remove=remove)
        uow.projects.assign("session", sessions, add=add, remove=remove)

    def create(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        name: str,
        selection: ProjectSelection,
    ) -> tuple[dict[str, Any], bool]:
        self._validate_selection(caller, selection)
        name = ControlProject.clean_name(name)

        def commit(uow: UnitOfWork, _now: int) -> dict[str, Any]:
            project = ControlProject(self._ids.next_id(), name)
            uow.projects.insert(project)
            self._apply(uow, selection, (project.project_id,), ())
            return {"project_id": project.reference()["id"]}

        return self._commands.execute(
            caller=caller,
            command_name="control_project_create",
            operation_id=operation_id,
            fingerprint_payload={"name": name, **asdict(selection)},
            action=commit,
        )

    def rename(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        project_id: int,
        expected_version: int,
        name: str,
    ) -> tuple[dict[str, Any], bool]:
        self._require_control(caller)
        require_non_negative_int(expected_version, field_name="expected_version")
        name = ControlProject.clean_name(name)

        def commit(uow: UnitOfWork, _now: int) -> dict[str, Any]:
            uow.projects.rename(project_id, name, expected_version)
            return {"project_id": format_entity_id(project_id, entity_kind="project")}

        return self._commands.execute(
            caller=caller,
            command_name="control_project_rename",
            operation_id=operation_id,
            fingerprint_payload={
                "project_id": project_id,
                "expected_version": expected_version,
                "name": name,
            },
            action=commit,
        )

    def delete(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        project_id: int,
        expected_version: int,
    ) -> tuple[dict[str, Any], bool]:
        self._require_control(caller)
        require_non_negative_int(expected_version, field_name="expected_version")

        def commit(uow: UnitOfWork, _now: int) -> dict[str, Any]:
            uow.projects.delete(project_id, expected_version)
            return {"project_id": format_entity_id(project_id, entity_kind="project")}

        return self._commands.execute(
            caller=caller,
            command_name="control_project_delete",
            operation_id=operation_id,
            fingerprint_payload={
                "project_id": project_id,
                "expected_version": expected_version,
            },
            action=commit,
        )

    def assign(
        self,
        *,
        caller: ControlActor,
        operation_id: str,
        selection: ProjectSelection,
        add: tuple[int, ...],
        remove: tuple[int, ...],
    ) -> tuple[dict[str, Any], bool]:
        self._validate_selection(caller, selection)
        if not (selection.chat_ids or selection.session_ids) or not (add or remove):
            raise ValidationError("请选择对象和项目。")
        if set(add).intersection(remove):
            raise ValidationError("不能同时加入和移出同一项目。")
        if selection.members and (remove or len(add) != 1):
            raise ValidationError("群成员与群聊只能同时加入一个项目。")

        def commit(uow: UnitOfWork, _now: int) -> dict[str, Any]:
            require_projects(uow, (*add, *remove))
            self._apply(uow, selection, add, remove)
            return {}

        return self._commands.execute(
            caller=caller,
            command_name="control_project_assign",
            operation_id=operation_id,
            fingerprint_payload={"add": add, "remove": remove, **asdict(selection)},
            action=commit,
        )


def require_projects(
    uow: UnitOfWork, ids: tuple[int, ...], *, approval: bool = False
) -> None:
    for project_id in ids:
        try:
            uow.projects.require(project_id)
        except NotFoundError as exc:
            if approval:
                raise ConflictError(
                    "申请所选的项目已删除，请拒绝申请并重新提交。"
                ) from exc
            raise


def apply_projects(
    uow: UnitOfWork,
    kind: ProjectItemKind,
    target: int,
    *,
    add: tuple[int, ...],
    remove: tuple[int, ...] = (),
    approval: bool = False,
) -> bool:
    """Caller supplies an authorized target inside its own business transaction."""
    if not add and not remove:
        return False
    require_projects(uow, (*add, *remove), approval=approval)
    return uow.projects.assign(kind, (target,), add=add, remove=remove)


def project_refs(
    uow: UnitOfWork, kind: ProjectItemKind, target: int
) -> list[dict[str, str]]:
    return [p.reference() for p in uow.projects.affiliations(kind, (target,))[target]]


class CollaborationProjects:
    """Public names only. Chat ownership is rechecked under the command write lock."""

    def __init__(
        self,
        *,
        tx: TransactionManager,
        idempotency: IdempotencyExecutor,
        qualifier: EntityQualifier,
        guard: ChatPermissionGuard,
        on_change: Callable[[ChatKind | None], None],
    ):
        self._tx = tx
        self._commands = idempotency
        self._qualifier = qualifier
        self._guard = guard
        self._on_change = on_change

    def list_projects(
        self,
        *,
        caller: CallerContext,
        keyword: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        capability = "collab_query:projects"
        caller.require_tool(capability)
        if not 1 <= limit <= 200:
            raise ValidationError("limit must be between 1 and 200.")
        cursor = parse_directory_id(after_id, "project") if after_id is not None else 0
        with self._tx.read() as uow:
            revalidate_live_ticket_and_lease(
                uow,
                ticket_id=caller.ticket.ticket_id,
                required_tool=capability,
                current_ms=now_ms(),
            )
            rows = uow.projects.list_public(
                after_id=cursor, keyword=keyword, limit=limit + 1
            )
        return {
            "projects": [p.reference() for p in rows[:limit]],
            "next_after_id": rows[limit - 1].reference()["id"]
            if len(rows) > limit
            else None,
        }

    def update_chat(
        self,
        *,
        caller: CallerContext,
        operation_id: str,
        chat_ref: NamedEntityRef,
        add_project_ids: list[str] | tuple[str, ...] = (),
        remove_project_ids: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        capability = "chat_manage:update_projects"
        caller.require_tool(capability)
        delta = ProjectDelta.parse(add_project_ids, remove_project_ids)
        if not delta:
            raise ValidationError("Specify add_project_ids or remove_project_ids.")
        changed = None

        def commit(uow: UnitOfWork, _now: int) -> dict[str, Any]:
            nonlocal changed
            target = self._qualifier.qualify_chat_member_caller(
                uow, caller=caller, chat_ref=chat_ref, allow_closed=False
            )
            chat = target.chat
            self._guard.require_can_update_projects(chat=chat, actor=target.member)
            if apply_projects(
                uow, "chat", chat.chat_id, add=delta.add, remove=delta.remove
            ):
                changed = chat.chat_kind
            return {"changed": changed is not None}

        receipt, replayed = self._commands.execute(
            caller=caller,
            operation_id=operation_id,
            command_name=capability,
            required_tool=capability,
            fingerprint_payload={"chat": chat_ref.to_dict(), **delta.fingerprint()},
            action=commit,
        )
        if changed is not None and not replayed:
            self._on_change(changed)
        return receipt
