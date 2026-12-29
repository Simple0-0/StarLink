"""Modular UI widgets for CollaborationSpace (message rows, attachment preview, and on-demand right inspector drawer)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.theme import (
    apply_mono_style,
    format_ts_ms,
    plain_label,
)
from multi_agent_mcp.interfaces.desktop.views.delivery_diagnostics import (
    MemberDeliveryFacts,
    validate_control_group_detail_members,
)
from multi_agent_mcp.interfaces.desktop.views.project_state import parse_project_refs
from multi_agent_mcp.interfaces.desktop.views.reader_primitives import (
    HighlightedPlainText,
    focus_safe_set_visible,
)
from multi_agent_mcp.interfaces.desktop.views.session_presentation import (
    format_lifecycle_status,
)

_AVATAR_PALETTE: tuple[tuple[str, str], ...] = (
    ("#E0E7FF", "#3730A3"),
    ("#DCFCE7", "#166534"),
    ("#FEF3C7", "#92400E"),
    ("#E0F2FE", "#075985"),
    ("#F3E8FF", "#6B21A8"),
    ("#FCE7F3", "#9D174D"),
    ("#F1F5F9", "#334155"),
)

_MODE_LABELS: dict[str, str] = {
    "all_messages": "全部消息",
    "mentions_only": "仅 @ 提醒",
    "manual_only": "仅手动读取",
}

_HISTORY_VISIBILITY_LABELS: dict[str, str] = {
    "since_join": "仅入群后可见",
    "all": "全量历史可见",
}

_INV_STATUS_LABELS: dict[str, tuple[str, str]] = {
    "pending": ("待处理", "StatusPillWarn"),
    "accepted": ("已接受", "StatusPillOk"),
    "declined": ("已拒绝", "StatusPillDanger"),
    "cancelled": ("已取消", "StatusPillMuted"),
    "expired": ("已过期", "StatusPillMuted"),
}

_LONG_TEXT_CHAR_LIMIT = 1200
_LONG_TEXT_LINE_LIMIT = 18


def _avatar_colors(seed: str) -> tuple[str, str]:
    total = sum(ord(ch) for ch in seed)
    return _AVATAR_PALETTE[total % len(_AVATAR_PALETTE)]


def _format_byte_size(size_bytes: int | None) -> str:
    if size_bytes is None or size_bytes < 0:
        return ""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


class AttachmentPreviewDialog(QDialog):
    """Read-only PlainText preview dialog for Control Plane text attachments (`mode='text'`)."""

    def __init__(
        self,
        *,
        filename: str,
        mime_type: str,
        text_content: str,
        on_save: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"附件纯文本预览 · {filename}")
        self.resize(720, 520)
        self.setMinimumSize(520, 380)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        meta = f"文件名：{filename}  ·  类型：{mime_type}"
        root.addWidget(plain_label(meta, object_name="Muted", word_wrap=True))

        viewer = QPlainTextEdit()
        viewer.setReadOnly(True)
        apply_mono_style(viewer, read_only=True)
        viewer.setPlainText(text_content)
        root.addWidget(viewer, 1)

        btns = QHBoxLayout()
        btn_copy = QPushButton("复制全文")
        btn_copy.clicked.connect(
            lambda: QApplication.clipboard().setText(viewer.toPlainText())
        )
        btns.addWidget(btn_copy)
        if on_save is not None:
            btn_save = QPushButton("另存为...")
            btn_save.setProperty("variant", "subtle")
            btn_save.clicked.connect(on_save)
            btns.addWidget(btn_save)
        btns.addStretch(1)
        btn_close = QPushButton("关闭")
        btn_close.setProperty("variant", "primary")
        btn_close.clicked.connect(self.accept)
        btns.addWidget(btn_close)
        root.addLayout(btns)


class CollabMessageRow(QFrame):
    """Single message row in CollaborationSpace with PlainText rendering, safe search highlight, reply jump, and attachments."""

    reply_clicked = Signal(str)
    attachment_preview_requested = Signal(str, str)
    attachment_save_requested = Signal(str, str, str)

    def __init__(
        self,
        msg: dict[str, Any],
        *,
        show_new_divider: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("CardPeer")
        self._msg = msg
        self._message_id = str(msg.get("message_id") or "")
        self._raw_content = str(msg.get("content") or "")
        self._is_long = (
            len(self._raw_content) > _LONG_TEXT_CHAR_LIMIT
            or self._raw_content.count("\n") > _LONG_TEXT_LINE_LIMIT
        )
        self._expanded = not self._is_long
        self._highlight_edit: HighlightedPlainText | None = None
        self._keyword = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 11, 14, 11)
        outer.setSpacing(7)

        self._new_divider = plain_label(
            "── 以下为实时新到达消息 ──", object_name="NewDividerLabel"
        )
        self._new_divider.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.addWidget(self._new_divider)
        self._new_divider.setVisible(show_new_divider)

        # Header row: avatar + sender + agent badge + identity note + timestamp + copy
        sender = msg.get("sender") or {}
        sname = str(sender.get("name") or "unknown")
        sid = str(sender.get("id") or "")
        s_sess = msg.get("sender_session")
        s_agent = msg.get("sender_agent")
        ag_name = (
            str(s_agent.get("name"))
            if isinstance(s_agent, dict) and s_agent.get("name")
            else ""
        )
        identity_note = ""
        if isinstance(s_sess, dict) and s_sess.get("name"):
            real_sname = str(s_sess["name"])
            if real_sname != sname:
                identity_note = f"（当前协作者: {real_sname} · {s_sess.get('id')}）"
        elif msg.get("sender_session_deleted"):
            identity_note = f"（原会话已删除: {msg.get('sender_principal') or ''}）"
        sent_at = str(msg.get("sent_at") or "")

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(8)

        bg_hex, fg_hex = _avatar_colors(sid or sname)
        avatar = plain_label((sname[:1] or "?").upper())
        avatar.setFixedSize(26, 26)
        avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        avatar.setStyleSheet(
            f"background-color: {bg_hex}; color: {fg_hex};"
            " border-radius: 7px; font-weight: 700; font-size: 12px;"
        )
        hdr.addWidget(avatar, 0, Qt.AlignmentFlag.AlignTop)

        name_col = QVBoxLayout()
        name_col.setContentsMargins(0, 0, 0, 0)
        name_col.setSpacing(1)
        sender_text = f"{sname}{f' [{ag_name}]' if ag_name else ''}{identity_note}"
        sender_lbl = plain_label(
            sender_text,
            object_name="MessageSender",
            word_wrap=True,
            selectable=True,
        )
        name_col.addWidget(sender_lbl)
        meta_lbl = plain_label(
            f"{sid}  ·  {self._message_id}",
            object_name="MessageMeta",
            word_wrap=True,
            selectable=True,
        )
        name_col.addWidget(meta_lbl)
        hdr.addLayout(name_col, 1)

        if sent_at:
            ts_lbl = plain_label(sent_at, object_name="MessageMeta", selectable=True)
            hdr.addWidget(ts_lbl, 0, Qt.AlignmentFlag.AlignTop)

        btn_copy = QPushButton("复制")
        btn_copy.setProperty("variant", "ghost")
        btn_copy.setProperty("compact", "true")
        btn_copy.setToolTip("复制该条消息纯文本")
        btn_copy.clicked.connect(
            lambda: QApplication.clipboard().setText(self._raw_content)
        )
        hdr.addWidget(btn_copy, 0, Qt.AlignmentFlag.AlignTop)
        outer.addLayout(hdr)

        # Reply quote bar (clickable to jump/locate)
        reply = msg.get("reply_to")
        if isinstance(reply, dict):
            rs = (reply.get("sender") or {}).get("name") or "历史消息"
            rmid = str(reply.get("message_id") or "")
            quote_row = QFrame()
            quote_row.setObjectName("MessageReplyQuote")
            ql = QHBoxLayout(quote_row)
            ql.setContentsMargins(8, 4, 8, 4)
            ql.setSpacing(8)
            ql.addWidget(
                plain_label(
                    f"回复 {rs} ({rmid})",
                    object_name="Muted",
                    word_wrap=True,
                ),
                1,
            )
            if rmid:
                btn_jump = QPushButton("定位原消息")
                btn_jump.setProperty("variant", "ghost")
                btn_jump.setProperty("compact", "true")
                btn_jump.clicked.connect(
                    lambda _c=False, target=rmid: self.reply_clicked.emit(target)
                )
                ql.addWidget(btn_jump)
            outer.addWidget(quote_row)

        # Safe mention tags
        mentions = list(msg.get("resolved_mentions") or [])
        mention_all = bool(msg.get("mention_all"))
        if mention_all or mentions:
            mrow = QHBoxLayout()
            mrow.setContentsMargins(0, 0, 0, 0)
            mrow.setSpacing(6)
            if mention_all:
                mrow.addWidget(plain_label("@全体成员", object_name="StatusPillWarn"))
            for m_item in mentions[:8]:
                m_nm = str(
                    m_item.get("name") if isinstance(m_item, dict) else m_item or ""
                )
                if m_nm:
                    mrow.addWidget(
                        plain_label(f"@{m_nm}", object_name="StatusPillInfo")
                    )
            mrow.addStretch(1)
            outer.addLayout(mrow)

        # PlainText body container (uses QLabel PlainText normally; HighlightedPlainText when search matches)
        self._body_box = QVBoxLayout()
        self._body_box.setContentsMargins(0, 2, 0, 2)
        self._body_box.setSpacing(4)
        self._body_label = plain_label(
            self._display_text(),
            object_name="ReadingBody",
            word_wrap=True,
            selectable=True,
        )
        self._body_box.addWidget(self._body_label)
        outer.addLayout(self._body_box)

        self._fold_btn: QPushButton | None = None
        if self._is_long:
            line_cnt = self._raw_content.count("\n") + 1
            self._fold_btn = QPushButton(
                f"展开完整消息（共 {line_cnt} 行 / {len(self._raw_content)} 字）"
            )
            self._fold_btn.setProperty("variant", "ghost")
            self._fold_btn.clicked.connect(self._toggle_long_fold)
            fold_row = QHBoxLayout()
            fold_row.setContentsMargins(0, 0, 0, 0)
            fold_row.addWidget(self._fold_btn)
            fold_row.addStretch(1)
            outer.addLayout(fold_row)

        # Attachments
        atts = list(msg.get("attachments") or [])
        if atts:
            arow = QVBoxLayout()
            arow.setContentsMargins(0, 2, 0, 0)
            arow.setSpacing(8)
            for att in atts:
                aid = str(att.get("attachment_id") or "")
                fname = str(att.get("filename") or aid)
                size_str = _format_byte_size(att["byte_size"])
                chip = QFrame()
                chip.setObjectName("CardMuted")
                cl = QHBoxLayout(chip)
                cl.setContentsMargins(8, 4, 8, 4)
                cl.setSpacing(6)
                lbl_txt = f"{fname} ({size_str})" if size_str else fname
                cl.addWidget(
                    plain_label(lbl_txt, object_name="Muted", word_wrap=True), 1
                )
                btn_prev = QPushButton("预览")
                btn_prev.setProperty("variant", "subtle")
                btn_prev.clicked.connect(
                    lambda _c=False, m_id=self._message_id, a_id=aid: (
                        self.attachment_preview_requested.emit(m_id, a_id)
                    )
                )
                cl.addWidget(btn_prev)
                btn_save = QPushButton("另存为")
                btn_save.clicked.connect(
                    lambda _c=False, m_id=self._message_id, a_id=aid, fn=fname: (
                        self.attachment_save_requested.emit(m_id, a_id, fn)
                    )
                )
                cl.addWidget(btn_save)
                arow.addWidget(chip)
            outer.addLayout(arow)

    @property
    def message_id(self) -> str:
        return self._message_id

    @property
    def message_data(self) -> dict[str, Any]:
        return self._msg

    def set_new_divider(self, visible: bool) -> None:
        self._new_divider.setVisible(visible)

    def _display_text(self) -> str:
        if self._expanded or not self._is_long:
            return self._raw_content
        lines = self._raw_content.splitlines()
        if len(lines) > _LONG_TEXT_LINE_LIMIT:
            snippet = "\n".join(lines[:14])
        else:
            snippet = self._raw_content[:900]
        return snippet + "\n……"

    def _toggle_long_fold(self) -> None:
        self._expanded = not self._expanded
        self._sync_body_widget()
        if self._fold_btn is not None:
            if self._expanded:
                self._fold_btn.setText("收起长消息")
            else:
                line_cnt = self._raw_content.count("\n") + 1
                self._fold_btn.setText(
                    f"展开完整消息（共 {line_cnt} 行 / {len(self._raw_content)} 字）"
                )

    def _sync_body_widget(self) -> None:
        kw = self._keyword
        has_match = bool(kw and kw.casefold() in self._raw_content.casefold())
        if has_match:
            if not self._expanded and self._is_long:
                self._expanded = True
                if self._fold_btn is not None:
                    self._fold_btn.setText("收起长消息")
            if self._highlight_edit is None:
                self._highlight_edit = HighlightedPlainText(
                    self._raw_content, parent=self
                )
                self._body_box.addWidget(self._highlight_edit)
            self._body_label.setVisible(False)
            self._highlight_edit.set_plain_content(self._raw_content, keyword=kw)
            self._highlight_edit.setVisible(True)
        else:
            if self._highlight_edit is not None:
                self._highlight_edit.set_highlight("")
                self._highlight_edit.setVisible(False)
            self._body_label.setText(self._display_text())
            self._body_label.setVisible(True)

    def set_highlight(self, keyword: str) -> int:
        self._keyword = keyword.strip()
        self._sync_body_widget()
        if not self._keyword:
            return 0
        return self._raw_content.casefold().count(self._keyword.casefold())

    def flash_locate(self) -> None:
        self.setStyleSheet(
            "QFrame#CardPeer { background-color: #EEF4FF; border: 2px solid #2356D8; border-radius: 10px; }"
        )
        QTimer.singleShot(1600, self._clear_locate_style)

    def _clear_locate_style(self) -> None:
        self.setStyleSheet("")


class CollabInspectorDrawer(QFrame):
    """On-demand right drawer for CollaborationSpace: members & watermarks, invitations, and overview/governance."""

    close_requested = Signal()
    open_native_requested = Signal(str)
    transfer_owner_requested = Signal()
    reset_wakeup_requested = Signal()
    dissolve_group_requested = Signal()
    manage_projects_requested = Signal()
    join_group_with_members_requested = Signal()

    def __init__(
        self,
        *,
        can_operate_runtime: bool,
        can_inspect_private_history: bool,
        can_manage_projects: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("InspectorDrawer")
        self._can_operate = can_operate_runtime
        self._can_inspect_private = can_inspect_private_history
        self._can_manage_projects = can_manage_projects
        self._session_labels: dict[str, QLabel] = {}
        self._session_status: dict[str, str] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        hdr = QFrame()
        hdr.setObjectName("StageHeader")
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(14, 10, 12, 10)
        hl.setSpacing(8)
        self._hdr_title = plain_label("成员与详情", object_name="SectionTitle")
        hl.addWidget(self._hdr_title, 1)
        self._btn_close = QPushButton("×")
        self._btn_close.setProperty("variant", "ghost")
        self._btn_close.setProperty("compact", "true")
        self._btn_close.setToolTip("关闭详情抽屉 (Esc)")
        self._btn_close.setFixedWidth(28)
        self._btn_close.clicked.connect(self.close_requested.emit)
        hl.addWidget(self._btn_close)
        root.addWidget(hdr)

        self._tabs = QTabWidget()
        self._tabs.setDocumentMode(True)

        # Tab 1: Members & Watermarks
        self._members_scroll = QScrollArea()
        self._members_scroll.setWidgetResizable(True)
        self._members_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._members_container = QWidget()
        self._members_layout = QVBoxLayout(self._members_container)
        self._members_layout.setContentsMargins(12, 12, 12, 12)
        self._members_layout.setSpacing(8)
        self._members_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._members_scroll.setWidget(self._members_container)
        self._tabs.addTab(self._members_scroll, "成员与水位")

        # Tab 2: Invitations (auto-hidden for DirectChat)
        self._inv_scroll = QScrollArea()
        self._inv_scroll.setWidgetResizable(True)
        self._inv_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._inv_container = QWidget()
        self._inv_layout = QVBoxLayout(self._inv_container)
        self._inv_layout.setContentsMargins(12, 12, 12, 12)
        self._inv_layout.setSpacing(8)
        self._inv_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._inv_scroll.setWidget(self._inv_container)
        self._tabs.addTab(self._inv_scroll, "入群邀请")

        # Tab 3: Overview & Emergency Governance
        self._gov_scroll = QScrollArea()
        self._gov_scroll.setWidgetResizable(True)
        self._gov_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._gov_container = QWidget()
        gov_outer = QVBoxLayout(self._gov_container)
        gov_outer.setContentsMargins(12, 12, 12, 12)
        gov_outer.setSpacing(10)
        gov_outer.setAlignment(Qt.AlignmentFlag.AlignTop)

        self._overview_card = QFrame()
        self._overview_card.setObjectName("CardMuted")
        ov_lay = QVBoxLayout(self._overview_card)
        ov_lay.setContentsMargins(12, 10, 12, 10)
        ov_lay.setSpacing(6)
        ov_lay.addWidget(plain_label("会话概况与权限策略", object_name="SectionTitle"))
        self._overview_lbl = plain_label(
            "请选择左侧会话查看详情。",
            object_name="Muted",
            word_wrap=True,
            selectable=True,
        )
        ov_lay.addWidget(self._overview_lbl)
        gov_outer.addWidget(self._overview_card)

        self._projects_card = QFrame(self._gov_container)
        self._projects_card.setObjectName("CardMuted")
        prj_lay = QVBoxLayout(self._projects_card)
        prj_lay.setContentsMargins(12, 10, 12, 10)
        prj_lay.setSpacing(6)
        prj_lay.addWidget(plain_label("所属项目", object_name="SectionTitle"))
        self._projects_lbl = plain_label(
            "未分组",
            object_name="Muted",
            word_wrap=True,
            selectable=True,
        )
        prj_lay.addWidget(self._projects_lbl)
        prj_btn_row = QHBoxLayout()
        prj_btn_row.setContentsMargins(0, 2, 0, 0)
        prj_btn_row.setSpacing(6)
        self.btn_manage_projects = QPushButton("管理归属…", self._projects_card)
        self.btn_manage_projects.setProperty("variant", "subtle")
        self.btn_manage_projects.setProperty("compact", "true")
        self.btn_manage_projects.setEnabled(False)
        self.btn_manage_projects.clicked.connect(self.manage_projects_requested.emit)
        prj_btn_row.addWidget(self.btn_manage_projects)
        self.btn_join_with_members = QPushButton(
            "本群+成员加入项目…", self._projects_card
        )
        self.btn_join_with_members.setProperty("compact", "true")
        self.btn_join_with_members.setEnabled(False)
        self.btn_join_with_members.setVisible(False)
        self.btn_join_with_members.clicked.connect(
            self.join_group_with_members_requested.emit
        )
        prj_btn_row.addWidget(self.btn_join_with_members)
        prj_btn_row.addStretch(1)
        self._projects_btn_host = QWidget(self._projects_card)
        self._projects_btn_host.setLayout(prj_btn_row)
        prj_lay.addWidget(self._projects_btn_host)
        self._projects_btn_host.setVisible(self._can_manage_projects)
        gov_outer.addWidget(self._projects_card)

        self._wakeup_card = QFrame()
        self._wakeup_card.setObjectName("CardMuted")
        wk_lay = QVBoxLayout(self._wakeup_card)
        wk_lay.setContentsMargins(12, 10, 12, 10)
        wk_lay.setSpacing(6)
        wk_lay.addWidget(plain_label("唤醒保护与节流状态", object_name="SectionTitle"))
        self._wakeup_lbl = plain_label("-", object_name="Muted", word_wrap=True)
        wk_lay.addWidget(self._wakeup_lbl)
        gov_outer.addWidget(self._wakeup_card)

        gov_outer.addStretch(1)

        self._danger_zone = QFrame(self._gov_container)
        self._danger_zone.setObjectName("DangerZone")
        dz_lay = QVBoxLayout(self._danger_zone)
        dz_lay.setContentsMargins(12, 12, 12, 12)
        dz_lay.setSpacing(8)
        dz_lay.addWidget(
            plain_label("控制面紧急治理（警戒区）", object_name="SectionTitle")
        )
        dz_lay.addWidget(
            plain_label(
                "仅在异常卡死或需运维介入时使用；本控制台不替代成员发言。",
                object_name="Muted",
                word_wrap=True,
            )
        )
        self.btn_reset_wg = QPushButton("重置唤醒冷却", self._danger_zone)
        self.btn_reset_wg.clicked.connect(self.reset_wakeup_requested.emit)
        dz_lay.addWidget(self.btn_reset_wg)

        self.btn_transfer = QPushButton("紧急转让群主", self._danger_zone)
        self.btn_transfer.clicked.connect(self.transfer_owner_requested.emit)
        dz_lay.addWidget(self.btn_transfer)

        self.btn_dissolve = QPushButton("强制解散群聊", self._danger_zone)
        self.btn_dissolve.setProperty("variant", "danger")
        self.btn_dissolve.clicked.connect(self.dissolve_group_requested.emit)
        dz_lay.addWidget(self.btn_dissolve)
        gov_outer.addWidget(self._danger_zone)
        self._danger_zone.setVisible(self._can_operate)

        self._gov_scroll.setWidget(self._gov_container)
        self._tabs.addTab(self._gov_scroll, "概况与治理")

        root.addWidget(self._tabs, 1)
        self.set_gov_buttons_enabled(False)

    def set_gov_buttons_enabled(self, enabled: bool, *, is_group: bool = True) -> None:
        self.btn_transfer.setEnabled(enabled and is_group)
        self.btn_dissolve.setEnabled(enabled and is_group)
        self.btn_reset_wg.setEnabled(enabled)
        if enabled and not is_group:
            tip = "单聊无群主概念，由参与双方自主退出关闭。"
            self.btn_transfer.setToolTip(tip)
            self.btn_dissolve.setToolTip(tip)
        else:
            self.btn_transfer.setToolTip("")
            self.btn_dissolve.setToolTip("")

    def show_session_status(self, status: dict[str, str]) -> None:
        self._session_status = status
        for sid, label in self._session_labels.items():
            label.setText(status.get(sid, ""))
            label.setVisible(sid in status)

    def clear_detail(self) -> None:
        self._session_labels.clear()
        self._session_status.clear()
        self._clear_layout(self._members_layout)
        self._clear_layout(self._inv_layout)
        self._members_layout.addWidget(
            plain_label("当前未选中会话。", object_name="Muted")
        )
        self._inv_layout.addWidget(plain_label("当前无邀请记录。", object_name="Muted"))
        self._overview_lbl.setText("请选择左侧会话查看概况。")
        self._projects_lbl.setText("未分组")
        self.btn_manage_projects.setEnabled(False)
        self.btn_join_with_members.setEnabled(False)
        self.btn_join_with_members.setVisible(False)
        self._wakeup_lbl.setText("-")
        self.set_gov_buttons_enabled(False)

    def update_detail(self, detail: dict[str, Any]) -> None:
        chat = detail.get("chat") or {}
        is_group = detail.get("chat_kind") != "direct"
        event_seq = max(0, int(detail.get("event_sequence") or 0))
        members = list(detail.get("members") or [])
        invs = list(detail.get("invitations") or [])

        self._tabs.setTabText(0, f"成员 ({len(members)})")
        self._tabs.setTabVisible(1, is_group)
        if is_group:
            pending_invs = sum(1 for inv in invs if inv.get("status") == "pending")
            self._tabs.setTabText(
                1, f"邀请 ({pending_invs})" if pending_invs else f"邀请 ({len(invs)})"
            )
        elif self._tabs.currentIndex() == 1:
            self._tabs.setCurrentIndex(0)

        self.set_gov_buttons_enabled(
            detail.get("status") == "active", is_group=is_group
        )

        member_facts = validate_control_group_detail_members(detail, context="会话详情")
        self._session_labels.clear()
        self._clear_layout(self._members_layout)
        if not members:
            self._members_layout.addWidget(
                plain_label("暂无成员记录。", object_name="Muted")
            )
        for m, facts in zip(members, member_facts, strict=True):
            self._members_layout.addWidget(self._build_member_card(m, facts, event_seq))

        # Render invitations
        self._clear_layout(self._inv_layout)
        if not invs:
            self._inv_layout.addWidget(
                plain_label("当前无入群邀请记录。", object_name="Muted")
            )
        for inv in invs:
            self._inv_layout.addWidget(self._build_invitation_card(inv))

        # Render overview & settings
        profile = detail.get("profile") or {}
        settings = detail.get("settings") or {}
        vis = _HISTORY_VISIBILITY_LABELS.get(
            str(settings.get("history_visibility") or ""),
            str(settings.get("history_visibility") or "-"),
        )
        ov_lines = [
            f"会话名称：{chat.get('name') or '-'}",
            f"会话 ID：{chat.get('id') or '-'}",
            f"类型：{'群聊 (GroupChat)' if is_group else '单聊 (DirectChat)'} · 状态：{format_lifecycle_status(detail.get('status'))}",
            f"事件总序号：{event_seq}",
            f"历史可见性：{vis}",
        ]
        if is_group:
            ov_lines.append(
                f"成员邀人：{'允许' if settings.get('allow_member_invites') else '仅群主'} · "
                f"@全体：{'允许' if settings.get('allow_member_mention_all') else '仅群主'}"
            )
        desc = str(profile.get("description") or "").strip()
        if desc:
            ov_lines.append(f"简介：{desc}")
        self._overview_lbl.setText("\n".join(ov_lines))

        proj_refs = parse_project_refs(detail, context="会话详情")
        if proj_refs:
            self._projects_lbl.setText(" · ".join(p["name"] for p in proj_refs))
        else:
            self._projects_lbl.setText("未分组（暂未加入任何项目）")
        self.btn_manage_projects.setEnabled(self._can_manage_projects)
        can_join_members = (
            self._can_manage_projects and is_group and detail.get("status") == "active"
        )
        self.btn_join_with_members.setVisible(can_join_members)
        self.btn_join_with_members.setEnabled(can_join_members)

        ws = detail.get("wakeup_state") or {}
        if ws.get("in_cooldown"):
            wk_txt = (
                f"处于唤醒冷却中（至 {format_ts_ms(ws.get('cooldown_until_ms'))}）\n"
                f"窗口内 Agent 消息计数：{ws.get('window_agent_messages', 0)}"
            )
        else:
            wk_txt = (
                f"正常（未触发冷却）\n"
                f"窗口内 Agent 消息计数：{ws.get('window_agent_messages', 0)}"
            )
        self._wakeup_lbl.setText(wk_txt)

    def _build_member_card(
        self, m: dict[str, Any], facts: MemberDeliveryFacts, event_seq: int
    ) -> QFrame:
        card = QFrame()
        card.setObjectName("Card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 9, 10, 9)
        lay.setSpacing(6)

        mref = m.get("member") or {}
        mname = str(mref.get("name") or "?")
        mid = str(mref.get("id") or "")
        sref = m.get("session")
        aref = m.get("agent")
        sess_id = str(sref.get("id") or "") if isinstance(sref, dict) else ""
        sess_name = str(sref.get("name") or "") if isinstance(sref, dict) else ""
        ag_name = str(aref.get("name") or "") if isinstance(aref, dict) else ""

        top = QHBoxLayout()
        top.setSpacing(6)
        disp_name = "[已删除会话]" if m.get("session_deleted") else mname
        if m.get("status") and m.get("status") != "active":
            disp_name += " [已退出]"
        top.addWidget(
            plain_label(disp_name, object_name="MessageSender", word_wrap=True), 1
        )
        mode_pill_obj = (
            "StatusPillInfo"
            if facts.delivery_mode == "auto_receive"
            else "StatusPillMuted"
        )
        top.addWidget(plain_label(facts.delivery_mode_label, object_name=mode_pill_obj))
        role_str = str(m.get("role") or "member")
        top.addWidget(
            plain_label(
                "群主" if role_str == "owner" else "成员",
                object_name="StatusPillInfo"
                if role_str == "owner"
                else "StatusPillMuted",
            )
        )
        can_speak = bool(m.get("can_speak", True))
        if not can_speak:
            top.addWidget(plain_label("禁言", object_name="StatusPillDanger"))
        lay.addLayout(top)

        sub_parts = [f"成员 ID: {mid}"]
        if sess_name and sess_name != mname:
            sub_parts.append(f"协作者: {sess_name}")
        if ag_name:
            sub_parts.append(f"环境: {ag_name}")
        raw_nm = str(m.get("notification_mode") or "")
        if raw_nm:
            sub_parts.append(f"通知: {_MODE_LABELS.get(raw_nm, raw_nm)}")
        lay.addWidget(
            plain_label(" · ".join(sub_parts), object_name="Muted", word_wrap=True)
        )

        if sess_id and not m.get("session_deleted"):
            status_label = plain_label(
                self._session_status.get(sess_id, ""),
                object_name="Muted",
                word_wrap=True,
            )
            self._session_labels[sess_id] = status_label
            lay.addWidget(status_label)
            status_label.setVisible(bool(status_label.text()))

        # Separate v16 facts: R (read_through), D (delivered_through), H (latest_delivered), unread_count
        read_seq = facts.read_through_sequence
        deliv_seq = facts.delivered_through_sequence
        latest_seq = facts.latest_delivered_sequence
        unread = facts.unread_count
        latest_txt = str(latest_seq) if latest_seq is not None else "无"
        scale = max(1, event_seq, read_seq, deliv_seq, latest_seq or 0)

        unread_txt = f"实际未读 {unread} 条" if unread > 0 else "实际未读 0（已追平）"
        wm_read_lbl = plain_label(
            f"连续已读 {read_seq} / 总序 {event_seq} · {unread_txt}",
            object_name="MessageMeta",
            word_wrap=True,
        )
        lay.addWidget(wm_read_lbl)

        if facts.delivery_mode == "active_fetch":
            deliv_summary = f"主动获取（不安排自动投递）· 连续投递 {deliv_seq} · 最高已确认 {latest_txt}"
            deliv_tip = "主动获取不安排自动投递，未读仅统计待获取的他人消息。"
        elif facts.delivery_mode == "auto_receive":
            gap_note = (
                f"（后续批次已确认至 {latest_seq}，不代表全部失败）"
                if facts.has_confirmed_gap
                else ""
            )
            deliv_summary = f"连续投递 {deliv_seq} · 最高已确认 {latest_txt}{gap_note}"
            deliv_tip = (
                f"连续投递 {deliv_seq} / {event_seq} · 最高已确认 {latest_txt}；"
                "具体投递状态见投递 Outbox。"
            )
        else:
            deliv_summary = (
                f"接收方式不可判 · 连续投递 {deliv_seq} · 最高已确认 {latest_txt}"
            )
            deliv_tip = "主体已删除或接收方式不可判，仅显示已记录进度。"

        wm_deliv_lbl = plain_label(
            deliv_summary,
            object_name="Muted",
            word_wrap=True,
        )
        wm_deliv_lbl.setToolTip(deliv_tip)
        lay.addWidget(wm_deliv_lbl)

        bar_read = QProgressBar()
        bar_read.setRange(0, scale)
        bar_read.setValue(min(scale, read_seq))
        bar_read.setTextVisible(False)
        bar_read.setFixedHeight(6)
        bar_read.setToolTip(f"连续已读：{read_seq} / {event_seq} · 实际未读：{unread}")
        bar_read.setStyleSheet(
            "QProgressBar { background: #E2E8F0; border: none; border-radius: 3px; }"
            "QProgressBar::chunk { background: #2356D8; border-radius: 3px; }"
        )
        lay.addWidget(bar_read)

        if facts.delivery_mode == "auto_receive":
            bar_deliv = QProgressBar()
            bar_deliv.setRange(0, scale)
            bar_deliv.setValue(min(scale, deliv_seq))
            bar_deliv.setTextVisible(False)
            bar_deliv.setFixedHeight(5)
            bar_deliv.setToolTip(deliv_tip)
            bar_deliv.setStyleSheet(
                "QProgressBar { background: #F1F5F9; border: none; border-radius: 2px; }"
                "QProgressBar::chunk { background: #10B981; border-radius: 2px; }"
            )
            lay.addWidget(bar_deliv)

        if self._can_inspect_private and sess_id and not m.get("session_deleted"):
            btn_row = QHBoxLayout()
            btn_row.addStretch(1)
            btn_native = QPushButton("原生对话 ↗")
            btn_native.setProperty("variant", "native_subtle")
            btn_native.setToolTip(f"跳转至协作者「{sess_name or mname}」的原生对话空间")
            btn_native.clicked.connect(
                lambda _c=False, target_sid=sess_id: self.open_native_requested.emit(
                    target_sid
                )
            )
            btn_row.addWidget(btn_native)
            lay.addLayout(btn_row)

        return card

    def _build_invitation_card(self, inv: dict[str, Any]) -> QFrame:
        card = QFrame()
        card.setObjectName("Card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 9, 10, 9)
        lay.setSpacing(4)

        target_name = str((inv.get("target_session") or {}).get("name") or "已删除会话")
        st_raw = str(inv.get("status") or "")
        st_lbl, st_obj = _INV_STATUS_LABELS.get(st_raw, (st_raw, "StatusPillMuted"))

        top = QHBoxLayout()
        top.addWidget(
            plain_label(target_name, object_name="MessageSender", word_wrap=True), 1
        )
        top.addWidget(plain_label(st_lbl, object_name=st_obj))
        lay.addLayout(top)

        raw_snm = str(inv.get("suggested_notification_mode") or "")
        meta = f"建议通知：{_MODE_LABELS.get(raw_snm, raw_snm or '-')}"
        if inv.get("inviter_name"):
            meta = f"邀请人：{inv['inviter_name']} · " + meta
        lay.addWidget(plain_label(meta, object_name="Muted", word_wrap=True))

        note = str(
            inv.get("decision_reason") or inv.get("invite_message") or ""
        ).strip()
        if note:
            lay.addWidget(plain_label(note, object_name="Muted", word_wrap=True))
        return card

    @staticmethod
    def _clear_layout(layout: QVBoxLayout) -> None:
        while layout.count():
            child = layout.takeAt(0)
            w = child.widget()
            if w is not None:
                focus_safe_set_visible(w, False)
                w.deleteLater()
