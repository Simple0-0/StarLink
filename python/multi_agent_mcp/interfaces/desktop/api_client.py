"""Unified pure-Bearer REST API client shared by local self-hosted and remote desktop modes."""

from __future__ import annotations

import threading
import uuid
from typing import Any
from urllib.parse import urlparse

import httpx

from .local_transport import ConsoleAuthority, LocalTransport


def is_loopback_url(url: str) -> bool:
    """Return True if URL targets loopback so system HTTP_PROXY never hijacks local connections."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").strip().lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def generate_operation_id(prefix: str = "op_dt") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class ApiClientError(RuntimeError):
    """Structured error raised by DesktopApiClient with HTTP status and domain error code."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    @property
    def is_auth_failure(self) -> bool:
        return self.status_code == 401 or self.code in {
            "authentication_required",
            "ticket_invalid",
            "ticket_revoked",
            "ticket_expired",
            "operator_credential_invalid",
            "operator_credential_revoked",
        }


class DesktopApiClient:
    """Thread-safe pure-Bearer httpx client targeting `/api/v1` (zero browser cookies, loopback proxy-immune)."""

    def __init__(
        self,
        *,
        base_url: str,
        bearer_token: str,
        allow_system_proxy: bool = False,
        timeout_seconds: float = 30.0,
        authority: ConsoleAuthority | None = None,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        raw_tok = bearer_token.strip()
        if raw_tok.lower().startswith("bearer "):
            raw_tok = raw_tok[7:].strip()
        if raw_tok.startswith("mac1.") != (authority is not None):
            raise ApiClientError(
                401, "invalid_local_authority", "本机控制凭证必须使用已校验的父子通道。"
            )
        self._authority = authority
        self._closed = threading.Event()
        self._bearer_token = raw_tok
        self._allow_system_proxy = allow_system_proxy
        self._timeout_seconds = timeout_seconds
        self._trust_env = (not is_loopback_url(self._base_url)) and allow_system_proxy
        self._tls = threading.local()
        self._clients_lock = threading.Lock()
        self._all_clients: list[httpx.Client] = []

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def bearer_token(self) -> str:
        return self._bearer_token

    @property
    def trust_env(self) -> bool:
        return self._trust_env

    def transport(self) -> LocalTransport | None:
        if self._closed.is_set():
            raise httpx.ConnectError("连接已关闭。")
        if self._authority is not None:
            self._authority.check()
            return LocalTransport(self._authority)
        return None

    def _client(self) -> httpx.Client:
        if self._closed.is_set():
            raise httpx.ConnectError("连接已关闭。")
        cli: httpx.Client | None = getattr(self._tls, "client", None)
        if cli is None or cli.is_closed:
            cli = httpx.Client(
                base_url=self._base_url,
                transport=self.transport(),
                timeout=self._timeout_seconds,
                trust_env=self._trust_env,
                headers={"Authorization": f"Bearer {self._bearer_token}"},
            )
            self._tls.client = cli
            with self._clients_lock:
                if self._closed.is_set():
                    cli.close()
                    raise httpx.ConnectError("连接已关闭。")
                self._all_clients.append(cli)
        return cli

    def close(self) -> None:
        self._closed.set()
        self._bearer_token = ""
        with self._clients_lock:
            clients = list(self._all_clients)
            self._all_clients.clear()
        for cli in clients:
            try:
                cli.close()
            except Exception:
                pass

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> dict[str, Any]:
        clean_params = (
            {k: v for k, v in params.items() if v is not None}
            if params is not None
            else None
        )
        try:
            resp = self._client().request(
                method,
                path,
                params=clean_params,
                json=json_body,
                timeout=timeout or self._timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise ApiClientError(0, "network_error", f"网络请求失败：{exc}") from exc

        data: dict[str, Any] = {}
        if resp.content:
            try:
                parsed = resp.json()
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                data = {}

        if resp.status_code >= 400 or data.get("ok") is False:
            err_obj = data.get("error")
            if isinstance(err_obj, dict):
                code = str(err_obj.get("code") or f"http_{resp.status_code}")
                msg = str(
                    err_obj.get("message") or resp.reason_phrase or "Request failed"
                )
            else:
                detail = data.get("detail")
                code = f"http_{resp.status_code}"
                msg = (
                    str(detail)
                    if detail is not None
                    else (resp.text[:300] or f"HTTP {resp.status_code}")
                )
            raise ApiClientError(resp.status_code, code, msg)

        return data

    # --- Identity & System ---

    def healthz(self) -> dict[str, Any]:
        return self._request("GET", "/healthz", timeout=5.0)

    def auth_me(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/auth/me", timeout=10.0)

    def verify_console_me(self) -> dict[str, Any]:
        """Verify Control Plane Console identity (`local_console` mac1. or persistent `operator` mao1.; rejects AgentSession)."""
        me = self.auth_me()
        auth_mode = me.get("auth_mode")
        if auth_mode in {"local_console", "operator"}:
            return me
        raise ApiClientError(
            403,
            "agent_ticket_not_allowed",
            "本地桌面控制台仅接受本机免登录控制台密钥 (mac1.) 或远端维护凭证 (mao1.)；AgentSession 票据仅限对应 Agent 客户端使用。",
        )

    def system_info(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/system/info")

    # --- Collaboration: Chats, Messages, Attachments, Members, Invitations ---

    def list_chats(
        self,
        *,
        chat_kind: str | None = None,
        keyword: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/chats",
            params={
                "chat_kind": chat_kind,
                "keyword": keyword,
                "after_id": after_id,
                "limit": limit,
            },
        )

    def create_chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/chats", json_body=payload)

    def get_chat_detail(self, *, chat_id: str, name: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/chats/{chat_id}", params={"name": name})

    def update_chat(self, *, chat_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/api/v1/chats/{chat_id}", json_body=payload)

    def delete_chat(
        self, *, chat_id: str, name: str, operation_id: str
    ) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/api/v1/chats/{chat_id}",
            json_body={"operation_id": operation_id, "name": name},
        )

    def read_messages(self, payload: dict[str, Any]) -> dict[str, Any]:
        timeout = None
        if payload.get("action") == "incoming" and payload.get("wait") is True:
            # The caller's requested deadline belongs to the service. Keep only
            # the ordinary connection, write and pool limits on a long read.
            timeout = httpx.Timeout(self._timeout_seconds, read=None)
        return self._request(
            "POST", "/api/v1/messages/read", json_body=payload, timeout=timeout
        )

    def send_message(self, *, chat_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/chats/{chat_id}/messages", json_body=payload
        )

    def read_attachment(
        self, *, message_id: str, attachment_id: str, mode: str = "auto"
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v1/messages/{message_id}/attachments/{attachment_id}",
            params={"mode": mode},
            timeout=60.0,
        )

    def update_self_member(
        self, *, chat_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "PATCH", f"/api/v1/chats/{chat_id}/members/self", json_body=payload
        )

    def leave_chat(
        self, *, chat_id: str, name: str, operation_id: str
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/chats/{chat_id}/members/leave",
            json_body={"operation_id": operation_id, "name": name},
        )

    def manage_member(
        self, *, chat_id: str, member_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/chats/{chat_id}/members/{member_id}/manage",
            json_body=payload,
        )

    def list_invitations(
        self,
        *,
        chat_id: str | None = None,
        chat_name: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/invitations",
            params={
                "chat_id": chat_id,
                "chat_name": chat_name,
                "status": status,
                "limit": limit,
            },
        )

    def send_invitation(
        self, *, chat_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/chats/{chat_id}/invitations", json_body=payload
        )

    def respond_invitation(
        self, *, invitation_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/invitations/{invitation_id}/respond", json_body=payload
        )

    def cancel_invitation(
        self, *, invitation_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/invitations/{invitation_id}/cancel", json_body=payload
        )

    # --- Control Plane: Agents, Sessions, Tickets, Outbox ---

    def list_agents(
        self,
        *,
        include_disabled: bool = True,
        limit: int = 100,
        after_id: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/agents",
            params={
                "include_disabled": include_disabled,
                "limit": limit,
                "after_id": after_id,
            },
        )

    def refresh_agent_models(self, *, agent_id: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/agents/{agent_id}/models/refresh",
            json_body={},
            timeout=90.0,
        )

    # --- Control Plane Approvals ---

    def list_control_approvals(
        self,
        *,
        status: str | None = None,
        kind: str | None = None,
        after_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/control/approvals",
            params={
                "status": status,
                "kind": kind,
                "after_id": after_id,
                "limit": limit,
            },
        )

    def get_control_approval_detail(self, *, request_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/control/approvals/{request_id}")

    def probe_control_approval_draft(
        self, *, request_id: str, draft_payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/control/approvals/{request_id}/probe-draft",
            json_body={"draft_payload": draft_payload},
            timeout=60.0,
        )

    def approve_control_request(
        self, *, request_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/control/approvals/{request_id}/approve",
            json_body=payload,
            timeout=90.0,
        )

    def reject_control_request(
        self, *, request_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/control/approvals/{request_id}/reject",
            json_body=payload,
        )

    # --- Control Plane Operators (`mao1.`) ---

    def list_operators(
        self, *, status: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/control/operators",
            params={"status": status, "limit": limit},
        )

    def create_operator(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/control/operators", json_body=payload)

    def revoke_operator(
        self, *, credential_id: str, operation_id: str
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/control/operators/{credential_id}/revoke",
            json_body={"operation_id": operation_id},
        )

    def register_agent(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/agents", json_body=payload)

    def update_agent(self, *, agent_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/api/v1/agents/{agent_id}", json_body=payload)

    def set_agent_status(
        self, *, agent_id: str, name: str, status: str, operation_id: str
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/agents/{agent_id}/status",
            json_body={"operation_id": operation_id, "name": name, "status": status},
        )

    def delete_agent(
        self, *, agent_id: str, name: str, operation_id: str
    ) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/api/v1/agents/{agent_id}",
            json_body={"operation_id": operation_id, "name": name},
        )

    def probe_agent(self, *, agent_id: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/agents/{agent_id}/probe", json_body={}, timeout=60.0
        )

    def list_agent_conversations(
        self,
        *,
        agent_id: str,
        workspace_root: str | None = None,
        external_session_id: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v1/agents/{agent_id}/conversations",
            params={
                "workspace_root": workspace_root,
                "external_session_id": external_session_id,
            },
            timeout=60.0,
        )

    def list_sessions(
        self,
        *,
        agent_id: str | None = None,
        discoverable_only: bool = False,
        active_only: bool = False,
        keyword: str | None = None,
        after_id: str | None = None,
        project_scope: str = "all",
        project_id: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "agent_id": agent_id,
            "discoverable_only": discoverable_only,
            "active_only": active_only,
            "keyword": keyword,
            "after_id": after_id,
            "project_scope": project_scope,
            "limit": limit,
        }
        if project_scope == "project":
            params["project_id"] = project_id
        return self._request("GET", "/api/v1/sessions", params=params)

    def native_connection(
        self, session_id: str, *, port: int, secret: str
    ) -> dict[str, Any]:
        path = f"/api/v1/sessions/{session_id}/native-connection"
        if port == 0:
            return self._request("DELETE", path)
        return self._request("PUT", path, json_body={"port": port, "secret": secret})

    def import_conversation(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/sessions/import", json_body=payload)

    def create_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/sessions", json_body=payload)

    def update_session(
        self, *, session_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "PATCH", f"/api/v1/sessions/{session_id}", json_body=payload
        )

    def delete_session(
        self, *, session_id: str, name: str, operation_id: str
    ) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/api/v1/sessions/{session_id}",
            json_body={"operation_id": operation_id, "name": name},
        )

    def probe_session(self, *, session_id: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/sessions/{session_id}/probe", json_body={}, timeout=60.0
        )

    def reset_session_resume_secret(
        self,
        *,
        session_id: str,
        operation_id: str,
        link_enrollment_id: str | None = None,
        verify_host_namespace: str | None = None,
        verify_client_identity_key: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"operation_id": operation_id}
        if link_enrollment_id is not None:
            body["link_enrollment_id"] = link_enrollment_id
        if verify_host_namespace is not None:
            body["verify_host_namespace"] = verify_host_namespace
        if verify_client_identity_key is not None:
            body["verify_client_identity_key"] = verify_client_identity_key
        return self._request(
            "POST",
            f"/api/v1/sessions/{session_id}/reset-resume-secret",
            json_body=body,
        )

    def verify_session_resume(
        self,
        *,
        session_id: str,
        resume_secret: str,
        session_mode: str,
        host_namespace: str,
        client_identity_key: str,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/sessions/{session_id}/verify-resume",
            json_body={
                "client_identity_key": client_identity_key,
                "host_namespace": host_namespace,
                "resume_secret": resume_secret,
                "session_mode": session_mode,
            },
        )

    def read_private_history(
        self, *, session_id: str, limit: int = 100
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v1/sessions/{session_id}/private-history",
            params={"limit": limit},
            timeout=60.0,
        )

    def list_tickets(
        self, *, status: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        return self._request(
            "GET", "/api/v1/tickets", params={"status": status, "limit": limit}
        )

    def issue_ticket(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/tickets", json_body=payload)

    def revoke_ticket(self, *, ticket_id: str, operation_id: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/tickets/{ticket_id}/revoke",
            json_body={"operation_id": operation_id},
        )

    def delete_ticket(self, *, ticket_id: str, operation_id: str) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/api/v1/tickets/{ticket_id}",
            json_body={"operation_id": operation_id},
        )

    # --- Agent Enrollment Tokens (`mae1.`) ---

    def list_enrollment_tokens(
        self,
        *,
        agent_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/enrollment-tokens",
            params={"agent_id": agent_id, "status": status, "limit": limit},
        )

    def issue_enrollment_token(
        self, *, agent_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/agents/{agent_id}/enrollment-tokens",
            json_body=payload,
        )

    def update_enrollment_token(
        self, *, enrollment_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "PATCH",
            f"/api/v1/enrollment-tokens/{enrollment_id}",
            json_body=payload,
        )

    def rotate_enrollment_token(
        self,
        *,
        enrollment_id: str,
        operation_id: str,
        revoke_active_tickets: bool = True,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/enrollment-tokens/{enrollment_id}/rotate",
            json_body={
                "operation_id": operation_id,
                "revoke_active_tickets": revoke_active_tickets,
            },
        )

    def revoke_enrollment_token(
        self, *, enrollment_id: str, operation_id: str
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/enrollment-tokens/{enrollment_id}/revoke",
            json_body={"operation_id": operation_id},
        )

    def delete_enrollment_token(
        self, *, enrollment_id: str, operation_id: str
    ) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/api/v1/enrollment-tokens/{enrollment_id}",
            json_body={"operation_id": operation_id},
        )

    # --- Control-Plane Projects (Human-Only Flat 1-Level Many-to-Many Grouping) ---

    def list_control_projects(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/control/projects")

    def create_control_project(
        self,
        *,
        operation_id: str,
        name: str,
        chat_ids: list[str] | None = None,
        session_ids: list[str] | None = None,
        members: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"operation_id": operation_id, "name": name}
        if chat_ids:
            body["chat_ids"] = list(chat_ids)
        if session_ids:
            body["session_ids"] = list(session_ids)
        if members:
            body["members"] = list(members)
        return self._request("POST", "/api/v1/control/projects", json_body=body)

    def rename_control_project(
        self,
        *,
        project_id: str,
        operation_id: str,
        expected_version: int,
        name: str,
    ) -> dict[str, Any]:
        return self._request(
            "PATCH",
            f"/api/v1/control/projects/{project_id}",
            json_body={
                "operation_id": operation_id,
                "expected_version": expected_version,
                "name": name,
            },
        )

    def delete_control_project(
        self,
        *,
        project_id: str,
        operation_id: str,
        expected_version: int,
    ) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/api/v1/control/projects/{project_id}",
            json_body={
                "operation_id": operation_id,
                "expected_version": expected_version,
            },
        )

    def assign_control_projects(
        self,
        *,
        operation_id: str,
        add_project_ids: list[str] | None = None,
        remove_project_ids: list[str] | None = None,
        chat_ids: list[str] | None = None,
        session_ids: list[str] | None = None,
        members: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"operation_id": operation_id}
        if add_project_ids:
            body["add_project_ids"] = list(add_project_ids)
        if remove_project_ids:
            body["remove_project_ids"] = list(remove_project_ids)
        if chat_ids:
            body["chat_ids"] = list(chat_ids)
        if session_ids:
            body["session_ids"] = list(session_ids)
        if members:
            body["members"] = list(members)
        return self._request("POST", "/api/v1/control/projects/assign", json_body=body)

    # --- Control-Plane Group/Direct Observation & Emergency Governance ---

    def list_control_groups(
        self,
        *,
        chat_kind: str | None = None,
        status: str | None = None,
        keyword: str | None = None,
        before_id: str | None = None,
        project_scope: str = "all",
        project_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "chat_kind": chat_kind,
            "status": status,
            "keyword": keyword,
            "before_id": before_id,
            "project_scope": project_scope,
            "limit": limit,
        }
        if project_scope == "project":
            params["project_id"] = project_id
        return self._request("GET", "/api/v1/control/groups", params=params)

    def get_control_group_detail(self, *, chat_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/control/groups/{chat_id}")

    def read_control_group_messages(
        self,
        *,
        chat_id: str,
        before_message_id: str | None = None,
        after_message_id: str | None = None,
        sender_name: str | None = None,
        keyword: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v1/control/groups/{chat_id}/messages",
            params={
                "before_message_id": before_message_id,
                "after_message_id": after_message_id,
                "sender_name": sender_name,
                "keyword": keyword,
                "limit": limit,
            },
        )

    def read_control_group_attachment(
        self,
        *,
        chat_id: str,
        message_id: str,
        attachment_id: str,
        mode: str = "text",
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v1/control/groups/{chat_id}/messages/{message_id}/attachments/{attachment_id}",
            params={"mode": mode},
            timeout=60.0,
        )

    def emergency_transfer_group_owner(
        self, *, chat_id: str, target_member_id: str, operation_id: str
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/control/groups/{chat_id}/emergency-transfer-owner",
            json_body={
                "operation_id": operation_id,
                "target_member_id": target_member_id,
            },
        )

    def emergency_dissolve_group(
        self, *, chat_id: str, operation_id: str
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/control/groups/{chat_id}/emergency-dissolve",
            json_body={"operation_id": operation_id},
        )

    def list_delivery_tasks(
        self,
        *,
        chat_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/delivery/tasks",
            params={"chat_id": chat_id, "status": status, "limit": limit},
        )

    def reset_group_wakeup_guard(self, *, chat_id: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/control/groups/{chat_id}/wakeup-guard/reset"
        )

    # --- Control Plane Runtime Interactions (Ask & Approve) ---

    def list_runtime_interactions(
        self,
        *,
        session_id: str | None = None,
        kind: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/api/v1/control/runtime-interactions",
            params={
                "cursor": cursor,
                "kind": kind,
                "limit": limit,
                "session_id": session_id,
            },
        )

    def get_runtime_interaction_detail(self, *, interaction_id: str) -> dict[str, Any]:
        return self._request(
            "GET", f"/api/v1/control/runtime-interactions/{interaction_id}"
        )

    def submit_runtime_interaction_response(
        self,
        *,
        interaction_id: str,
        operation_id: str,
        expected_version: int,
        response: dict[str, Any],
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/control/runtime-interactions/{interaction_id}/responses",
            json_body={
                "expected_version": expected_version,
                "operation_id": operation_id,
                "response": response,
            },
        )
