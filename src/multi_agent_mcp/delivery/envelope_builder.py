"""Dual-layer delivery rendering: lean machine Webhook JSON (http_push) vs clean isolated Agent prompt text (sdk_driver)."""

from __future__ import annotations

from typing import Any

from multi_agent_mcp.application.messaging.projector import VisibleMessageView
from multi_agent_mcp.domain.canonical import (
    format_clock_time,
    format_entity_id,
    sanitize_single_line_output,
)
from multi_agent_mcp.domain.model.approval import ApprovalRequest
from multi_agent_mcp.domain.model.chat import Chat, ChatKind
from multi_agent_mcp.domain.model.common import NamedEntityRef
from multi_agent_mcp.domain.model.invitation import ChatInvitation


def _format_byte_size(byte_size: int) -> str:
    if byte_size < 1024:
        return f"{byte_size} B"
    if byte_size < 1024 * 1024:
        return f"{byte_size / 1024:.1f} KB"
    return f"{byte_size / (1024 * 1024):.1f} MB"


def _quote_body_lines(text: str) -> list[str]:
    """Prefix every line with `> ` so user/operator free text can never impersonate server metadata headers."""
    lines = text.splitlines()
    if not lines:
        return [">"]
    return [f"> {line}" if line else ">" for line in lines]


class DeliveryEnvelopeBuilder:
    """Renders consumer-specific bounded delivery views for chat_messages, group_invitation, and approval_result."""

    @staticmethod
    def build_chat_messages_webhook_payload(
        *,
        delivery_id: str,
        chat: Chat,
        views: tuple[VisibleMessageView, ...],
        page_index: int | None = None,
        total_pages: int | None = None,
        has_more_pages: bool = False,
        member_prompt_update: str | None = None,
        member_prompt_cleared: bool = False,
    ) -> dict[str, Any]:
        """Lean machine-to-machine JSON payload for HTTP Push (no Bearer credentials, no sequence, no empty bloat)."""
        payload: dict[str, Any] = {
            "chat": NamedEntityRef.of(
                chat.title, chat.chat_id, entity_kind="chat"
            ).to_dict(),
            "chat_kind": chat.chat_kind.value,
            "delivery_id": delivery_id,
            "event": "chat_messages_delivered",
            "messages": [v.to_mcp_dict() for v in views],
        }
        if page_index is not None and total_pages is not None and total_pages > 1:
            payload["page"] = {"current": page_index, "total": total_pages}
        elif page_index is not None and total_pages is None:
            if has_more_pages:
                payload["page"] = {"current": page_index, "has_more": True}
            elif page_index > 1:
                payload["page"] = {"current": page_index, "total": page_index}
        if member_prompt_update:
            payload["advisory_member_prompt"] = member_prompt_update
        elif member_prompt_cleared:
            payload["member_prompt_cleared"] = True
        return payload

    @staticmethod
    def render_chat_messages_prompt(
        *,
        chat: Chat,
        views: tuple[VisibleMessageView, ...],
        page_index: int | None = None,
        total_pages: int | None = None,
        has_more_pages: bool = False,
        member_prompt_update: str | None = None,
        member_prompt_cleared: bool = False,
    ) -> str:
        """Render concise, human-like Agent inbound message with strict `> ` body isolation."""
        kind_label = "单聊" if chat.chat_kind is ChatKind.DIRECT else "群聊"
        safe_title = sanitize_single_line_output(chat.title)
        chat_wire_id = format_entity_id(chat.chat_id, entity_kind="chat")
        header = f"[{kind_label}] {safe_title} (chat_id: {chat_wire_id})"
        if page_index is not None and total_pages is not None and total_pages > 1:
            header = f"{header} [第 {page_index}/{total_pages} 页]"
        elif page_index is not None and total_pages is None:
            if has_more_pages:
                header = f"{header} [第 {page_index} 页 · 仍有更多待投递消息]"
            elif page_index > 1:
                header = f"{header} [第 {page_index}/{page_index} 页]"

        blocks: list[str] = [header]
        if member_prompt_update:
            prompt_lines = ["[群职责参考]", *_quote_body_lines(member_prompt_update)]
            blocks.append("\n".join(prompt_lines))
        elif member_prompt_cleared:
            blocks.append("[群职责已清除]")

        for view in views:
            clock = format_clock_time(view.sent_at_ms)
            safe_sender = sanitize_single_line_output(view.sender.name)
            msg_lines = [
                f"[{clock}] {safe_sender} (id: {view.sender.id}) [message_id: {view.message_id}]"
            ]
            if view.reply_to is not None:
                if view.reply_to.readable and view.reply_to.sender is not None:
                    safe_reply_sender = sanitize_single_line_output(
                        view.reply_to.sender.name
                    )
                    msg_lines.append(
                        f"[回复] {safe_reply_sender} (id: {view.reply_to.sender.id}) "
                        f"[message_id: {view.reply_to.message_id}]"
                    )
                else:
                    msg_lines.append(
                        f"[回复] [不可见历史消息 message_id: {view.reply_to.message_id}]"
                    )
            if view.content:
                msg_lines.extend(_quote_body_lines(view.content))
            for att in view.attachments:
                safe_filename = sanitize_single_line_output(att.filename)
                safe_mime = sanitize_single_line_output(att.mime_type)
                msg_lines.append(
                    f"[附件] {safe_filename} (id: {att.attachment_id}, {safe_mime}, {_format_byte_size(att.byte_size)})"
                )
            blocks.append("\n".join(msg_lines))

        return "\n\n".join(blocks)

    @staticmethod
    def build_invitation_webhook_payload(
        *,
        delivery_id: str,
        chat: Chat,
        invitation: ChatInvitation,
    ) -> dict[str, Any]:
        inv_obj: dict[str, Any] = {
            "invitation_id": format_entity_id(
                invitation.invitation_id, entity_kind="invitation"
            ),
            "inviter": NamedEntityRef.of(
                invitation.inviter_name,
                invitation.inviter_member_id,
                entity_kind="member",
            ).to_dict(),
            "proposed_display_name": invitation.proposed_display_name,
            "suggested_notification_mode": invitation.suggested_notification_mode.value,
        }
        if invitation.invite_message:
            inv_obj["invite_message"] = invitation.invite_message
        if invitation.member_prompt:
            inv_obj["advisory_member_prompt"] = invitation.member_prompt
        chat_obj: dict[str, Any] = {
            **NamedEntityRef.of(chat.title, chat.chat_id, entity_kind="chat").to_dict(),
            "chat_kind": chat.chat_kind.value,
        }
        if chat.description:
            chat_obj["description"] = chat.description
        return {
            "chat": chat_obj,
            "delivery_id": delivery_id,
            "event": "group_invitation_received",
            "invitation": inv_obj,
        }

    @staticmethod
    def render_invitation_prompt(
        *,
        chat: Chat,
        invitation: ChatInvitation,
    ) -> str:
        safe_title = sanitize_single_line_output(chat.title)
        safe_inviter = sanitize_single_line_output(invitation.inviter_name)
        safe_proposed = sanitize_single_line_output(invitation.proposed_display_name)
        chat_wire_id = format_entity_id(chat.chat_id, entity_kind="chat")
        inviter_wire_id = format_entity_id(
            invitation.inviter_member_id, entity_kind="member"
        )
        inv_wire_id = format_entity_id(
            invitation.invitation_id, entity_kind="invitation"
        )
        lines = [
            f"[群聊邀请] {safe_title} (chat_id: {chat_wire_id})",
            f"邀请人: {safe_inviter} (id: {inviter_wire_id})",
            f"invitation_id: {inv_wire_id} | 建议昵称: {safe_proposed} | 建议通知模式: {invitation.suggested_notification_mode.value}",
        ]
        if chat.description:
            lines.append("[群简介]")
            lines.extend(_quote_body_lines(chat.description))
        if invitation.invite_message:
            lines.append("[邀请附言]")
            lines.extend(_quote_body_lines(invitation.invite_message))
        if invitation.member_prompt:
            lines.append("[群职责参考]")
            lines.extend(_quote_body_lines(invitation.member_prompt))
        lines.append(
            "请调用 `group_membership` 处理此邀请（`action='accept_invite'` 或 `'reject_invite'`）。"
        )
        return "\n".join(lines)

    @staticmethod
    def build_approval_result_webhook_payload(
        *,
        delivery_id: str,
        approval: ApprovalRequest,
    ) -> dict[str, Any]:
        """Chatless sanitized approval result payload (ZERO command/env/SSH/secret leakage)."""
        return {
            "delivery_id": delivery_id,
            "event": "approval_request_settled",
            "request": approval.to_requester_dict(),
        }

    @staticmethod
    def render_approval_result_prompt(
        *,
        approval: ApprovalRequest,
    ) -> str:
        """Chatless sanitized Agent prompt for settled approval_request (never exposes secrets/commands/paths)."""
        req_dict = approval.to_requester_dict()
        safe_name = sanitize_single_line_output(approval.display_name)
        lines = [
            f"[审批结果] {approval.kind.value} (request_id: {approval.request_id}) -> {approval.status.value}",
            f"申请项: {safe_name}",
        ]
        res_agent = req_dict.get("resulting_agent")
        if isinstance(res_agent, dict):
            lines.append(
                f"生效执行环境: {sanitize_single_line_output(str(res_agent.get('name', '')))} (id: {res_agent.get('id', '')})"
            )
        if approval.resulting_session is not None:
            session = approval.resulting_session
            lines.append(
                f"已自动创建协作会话 {sanitize_single_line_output(session['name'])} (id: {session['id']})"
            )
        if approval.resulting_workspace_name:
            lines.append(
                f"新增共享工作区: {sanitize_single_line_output(approval.resulting_workspace_name)}"
            )
        summary = req_dict.get("final_summary")
        if isinstance(summary, dict):
            if approval.kind.value == "register_agent":
                ws_names = [
                    sanitize_single_line_output(str(w.get("name", "")))
                    for w in (summary.get("workspaces") or ())
                ]
                modes = summary.get("allowed_permission_modes") or []
                lines.append(
                    f"批准配置摘要: driver={summary.get('driver_kind')} | max_live_sessions={summary.get('max_live_sessions')} | "
                    f"allowed_permission_modes={modes} | workspaces={ws_names}"
                )
            else:
                ws_desc = str(summary.get("workspace_description") or "")
                if ws_desc:
                    lines.append("[工作区说明]")
                    lines.extend(_quote_body_lines(ws_desc))
        if approval.decision_reason:
            lines.append("[审批说明]")
            lines.extend(_quote_body_lines(approval.decision_reason))
        return "\n".join(lines)
