"""Read-only Control-Plane GroupChat observation & emergency governance view (ZERO DirectChat visibility, PlainText only)."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.api_client import (
    DesktopApiClient,
    generate_operation_id,
)
from multi_agent_mcp.interfaces.desktop.sse_worker import (
    AsyncTaskDispatcher,
    format_client_error,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    configure_table_columns,
    format_ts_ms,
    make_status_item,
    make_table_item,
    plain_label,
    style_table,
)


class GroupsMonitorView(QWidget):
    """Three-pane strictly read-only GroupChat monitor with PlainText timeline, watermarks, invitations, and emergency governance."""

    def __init__(
        self,
        *,
        api: DesktopApiClient,
        dispatcher: AsyncTaskDispatcher,
        capabilities: dict[str, bool],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api = api
        self._dispatcher = dispatcher
        self._caps = capabilities
        self._can_observe_direct = bool(capabilities.get("can_observe_direct_chats"))

        self._groups: list[dict[str, Any]] = []
        self._active_chat_id: str | None = None
        self._active_detail: dict[str, Any] | None = None
        self._messages: list[dict[str, Any]] = []
        self._has_more_before: bool = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(10)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        outer.addWidget(splitter, 1)

        # === Left Pane: Workspace Chat List ===
        left = QWidget()
        left.setMinimumWidth(176)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 8, 0)
        left_lay.setSpacing(8)

        ltop = QHBoxLayout()
        ltop.addWidget(
            plain_label(
                "协作观测" if self._can_observe_direct else "群聊观测",
                object_name="PageTitle",
            )
        )
        ltop.addStretch(1)
        btn_ref = QPushButton("刷新")
        btn_ref.clicked.connect(self.refresh_all)
        ltop.addWidget(btn_ref)
        left_lay.addLayout(ltop)

        left_lay.addWidget(
            plain_label(
                (
                    "只读观测工作区内的群聊 (GroupChat) 与单聊 (DirectChat)；如需隐藏单聊，可在「服务与设置」关闭单聊观测。"
                    if self._can_observe_direct
                    else "已启用单聊隐私模式：仅展示群聊 (GroupChat)；Agent 间单聊在桌面控制台不可见。"
                ),
                object_name="Muted",
                word_wrap=True,
            )
        )

        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText(
            "搜索聊天名称..." if self._can_observe_direct else "搜索群名称..."
        )
        self._search_edit.returnPressed.connect(self.refresh_all)
        left_lay.addWidget(self._search_edit)

        self._kind_combo = QComboBox()
        self._kind_combo.addItem("全部类型（群聊 + 单聊）", "all")
        self._kind_combo.addItem("仅群聊 (group)", "group")
        self._kind_combo.addItem("仅单聊 (direct)", "direct")
        self._kind_combo.currentIndexChanged.connect(lambda _i: self.refresh_all())
        self._kind_combo.setVisible(self._can_observe_direct)
        left_lay.addWidget(self._kind_combo)

        self._status_combo = QComboBox()
        self._status_combo.addItem("全部状态", None)
        self._status_combo.addItem("活跃 (active)", "active")
        self._status_combo.addItem("已关闭 (closed)", "closed")
        self._status_combo.currentIndexChanged.connect(lambda _i: self.refresh_all())
        left_lay.addWidget(self._status_combo)

        self._group_list = QListWidget()
        self._group_list.setWordWrap(True)
        self._group_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._group_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._group_list.currentRowChanged.connect(self._on_group_selected)
        left_lay.addWidget(self._group_list, 1)
        splitter.addWidget(left)

        # === Center Pane: Read-Only PlainText Message Timeline ===
        center = QWidget()
        center.setMinimumWidth(260)
        center_lay = QVBoxLayout(center)
        center_lay.setContentsMargins(10, 0, 10, 0)
        center_lay.setSpacing(8)

        header_card = QFrame()
        header_card.setObjectName("Card")
        hc_lay = QVBoxLayout(header_card)
        hc_lay.setContentsMargins(12, 10, 12, 10)
        hc_lay.setSpacing(6)

        ctop = QHBoxLayout()
        ctop.setSpacing(8)
        self._chat_title_lbl = plain_label(
            "请选择左侧会话开始观测", object_name="PageTitle", word_wrap=True
        )
        ctop.addWidget(self._chat_title_lbl, 1)

        btn_col = QHBoxLayout()
        btn_col.setSpacing(6)
        self._btn_older = QPushButton("加载更早")
        self._btn_older.setVisible(False)
        self._btn_older.clicked.connect(self._load_older_messages)
        btn_col.addWidget(self._btn_older, 0, Qt.AlignmentFlag.AlignTop)

        btn_ref_msg = QPushButton("刷新消息")
        btn_ref_msg.clicked.connect(self._reload_active_group)
        btn_col.addWidget(btn_ref_msg, 0, Qt.AlignmentFlag.AlignTop)
        ctop.addLayout(btn_col)
        hc_lay.addLayout(ctop)

        self._chat_meta_lbl = plain_label("", object_name="Muted", word_wrap=True)
        hc_lay.addWidget(self._chat_meta_lbl)

        cool_row = QHBoxLayout()
        cool_row.setContentsMargins(0, 0, 0, 0)
        self._cooldown_pill = plain_label("唤醒冷却中", object_name="StatusPillWarn")
        self._cooldown_pill.setVisible(False)
        cool_row.addWidget(self._cooldown_pill)
        cool_row.addStretch(1)
        hc_lay.addLayout(cool_row)

        hc_lay.addWidget(
            plain_label(
                "只读观测模式：本控制台不作为群成员发言，也不推进任何成员的已读水位 (read_through_sequence)。",
                object_name="Muted",
                word_wrap=True,
            )
        )
        center_lay.addWidget(header_card)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._msg_container = QWidget()
        self._msg_layout = QVBoxLayout(self._msg_container)
        self._msg_layout.setContentsMargins(0, 2, 4, 4)
        self._msg_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._msg_layout.setSpacing(10)
        self._scroll.setWidget(self._msg_container)
        center_lay.addWidget(self._scroll, 1)
        splitter.addWidget(center)

        # === Right Pane: Members, Invitations & Emergency Governance ===
        right = QWidget()
        right.setMinimumWidth(218)
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(8, 0, 0, 0)
        right_lay.setSpacing(8)

        right_lay.addWidget(plain_label("成员与独立水位", object_name="SectionTitle"))
        self._members_table = QTableWidget(0, 5)
        self._members_table.setHorizontalHeaderLabels(
            ["成员 / 真实会话 (注册项)", "角色", "发言", "通知", "水位"]
        )
        style_table(self._members_table)
        configure_table_columns(
            self._members_table,
            [
                ("interactive", 136),
                ("contents", None),
                ("contents", None),
                ("contents", None),
                ("stretch", None),
            ],
        )
        right_lay.addWidget(self._members_table, 2)

        self._inv_title_lbl = plain_label("入群邀请状态", object_name="SectionTitle")
        right_lay.addWidget(self._inv_title_lbl)
        self._inv_table = QTableWidget(0, 4)
        self._inv_table.setHorizontalHeaderLabels(
            ["受邀协作者", "状态", "通知", "说明"]
        )
        style_table(self._inv_table)
        configure_table_columns(
            self._inv_table,
            [
                ("interactive", 112),
                ("contents", None),
                ("contents", None),
                ("stretch", None),
            ],
        )
        right_lay.addWidget(self._inv_table, 2)

        gov_box = QFrame()
        gov_box.setObjectName("Card")
        gov_lay = QVBoxLayout(gov_box)
        gov_lay.setContentsMargins(12, 10, 12, 10)
        gov_lay.setSpacing(8)
        gov_lay.addWidget(plain_label("控制面紧急群治理", object_name="SectionTitle"))
        gov_row1 = QHBoxLayout()
        gov_row1.setSpacing(6)
        self._btn_transfer = QPushButton("紧急转让群主")
        self._btn_transfer.clicked.connect(self._emergency_transfer_owner)
        self._btn_reset_wg = QPushButton("重置唤醒冷却")
        self._btn_reset_wg.clicked.connect(self._reset_wakeup_guard)
        gov_row1.addWidget(self._btn_transfer, 1)
        gov_row1.addWidget(self._btn_reset_wg, 1)
        gov_lay.addLayout(gov_row1)

        self._btn_dissolve = QPushButton("强制解散群聊")
        self._btn_dissolve.setProperty("variant", "danger")
        self._btn_dissolve.clicked.connect(self._emergency_dissolve)
        gov_lay.addWidget(self._btn_dissolve)
        gov_box.setVisible(bool(capabilities.get("can_operate_runtime")))
        right_lay.addWidget(gov_box)

        splitter.addWidget(right)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 5)
        splitter.setStretchFactor(2, 3)
        splitter.setSizes([216, 470, 360])
        self._set_gov_buttons_enabled(False)

    def _set_gov_buttons_enabled(self, enabled: bool, *, is_group: bool = True) -> None:
        self._btn_transfer.setEnabled(enabled and is_group)
        self._btn_dissolve.setEnabled(enabled and is_group)
        self._btn_reset_wg.setEnabled(enabled)
        if enabled and not is_group:
            tip = "单聊无群主概念，由参与双方自主退出关闭。"
            self._btn_transfer.setToolTip(tip)
            self._btn_dissolve.setToolTip(tip)
        else:
            self._btn_transfer.setToolTip("")
            self._btn_dissolve.setToolTip("")

    def refresh_all(self) -> None:
        kind_val = (
            str(self._kind_combo.currentData()) if self._can_observe_direct else "group"
        )
        status_val = self._status_combo.currentData()
        keyword = self._search_edit.text().strip() or None

        def _work() -> dict[str, Any]:
            return self._api.list_control_groups(
                chat_kind=kind_val,
                status=status_val,
                keyword=keyword,
                limit=100,
            )

        def _ok(res: dict[str, Any]) -> None:
            self._apply_groups_list(res)

        def _err(exc: BaseException) -> None:
            self._chat_meta_lbl.setText(f"加载会话列表失败：{format_client_error(exc)}")

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _apply_groups_list(self, res: dict[str, Any]) -> None:
        self._groups = list(res.get("groups") or [])
        prev_id = self._active_chat_id
        self._group_list.blockSignals(True)
        self._group_list.clear()
        restore_row = -1
        for idx, g in enumerate(self._groups):
            chat = g.get("chat") or {}
            cid = str(chat.get("id") or "")
            title = str(chat.get("name") or cid)
            is_direct = g.get("chat_kind") == "direct"
            kind_badge = "[单聊]" if is_direct else "[群聊]"
            m_cnt = int(g.get("member_count") or 0)
            inv_cnt = int(g.get("pending_invitation_count") or 0)
            msg_cnt = int(g.get("message_count") or 0)
            cool = " · 冷却中" if g.get("in_wakeup_cooldown") else ""
            status_tag = " · 已关闭" if g.get("status") == "closed" else ""
            inv_tag = f" · {inv_cnt}待受邀" if inv_cnt > 0 else ""

            if is_direct and g.get("participants"):
                parts = list(g.get("participants") or [])
                raw_names: list[str] = []
                for p in parts:
                    sref = p.get("session")
                    mref = p.get("member") or {}
                    if isinstance(sref, dict) and sref.get("name"):
                        raw_names.append(str(sref["name"]))
                    elif p.get("session_deleted"):
                        raw_names.append(f"{mref.get('name') or '会话'}[已删除]")
                    else:
                        raw_names.append(
                            str(mref.get("name") or p.get("principal") or "?")
                        )
                same_names = len(raw_names) == 2 and raw_names[0] == raw_names[1]
                peer_labels: list[str] = []
                agent_labels: list[str] = []
                for p, base_nm in zip(parts, raw_names, strict=True):
                    sref = p.get("session")
                    if same_names and isinstance(sref, dict) and sref.get("id"):
                        tail = str(sref["id"])[-6:]
                        peer_labels.append(f"{base_nm} ({tail})")
                    else:
                        peer_labels.append(base_nm)
                    aref = p.get("agent")
                    if isinstance(aref, dict) and aref.get("name"):
                        agent_labels.append(str(aref["name"]))
                    elif p.get("session_deleted"):
                        agent_labels.append("已删除会话")
                    else:
                        agent_labels.append("会话")
                disp_title = " ↔ ".join(peer_labels) if peer_labels else title
                agents_line = " · ".join(agent_labels)
                line = f"{kind_badge} {disp_title}\n{agents_line} · {msg_cnt} 消息{status_tag}{cool}"
            else:
                line = f"{kind_badge} {title}\n{m_cnt} 成员 · {msg_cnt} 消息{inv_tag}{status_tag}{cool}"
            item = QListWidgetItem(line)
            item.setToolTip(f"{title} ({cid})")
            item.setData(Qt.ItemDataRole.UserRole, cid)
            self._group_list.addItem(item)
            if prev_id and cid == prev_id:
                restore_row = idx
        self._group_list.blockSignals(False)

        if restore_row >= 0:
            self._group_list.setCurrentRow(restore_row)
            self._reload_active_group()
        elif self._groups:
            self._group_list.setCurrentRow(0)
        else:
            self._active_chat_id = None
            self._active_detail = None
            self._messages = []
            self._chat_title_lbl.setText(
                "当前尚无协作会话" if self._can_observe_direct else "当前尚无群聊"
            )
            self._chat_meta_lbl.setText(
                "当任意 Agent 通过 MCP `chat_manage(action='create')` 创建单聊或群聊后，将自动出现在这里。"
                if self._can_observe_direct
                else "当任意 Agent 通过 MCP `chat_manage(action='create', chat_kind='group')` 建群后，将自动出现在这里。"
            )
            self._cooldown_pill.setVisible(False)
            self._set_gov_buttons_enabled(False)
            self._render_messages()
            self._members_table.setRowCount(0)
            self._inv_table.setRowCount(0)

    def handle_group_signal(self, chat_id: str) -> None:
        if not chat_id or chat_id == self._active_chat_id:
            self.refresh_all()
        else:
            # Refresh left list counts without disturbing current reading position
            self.refresh_all()

    def _on_group_selected(self, row: int) -> None:
        if 0 <= row < len(self._groups):
            chat = self._groups[row].get("chat") or {}
            self._active_chat_id = str(chat.get("id") or "")
            self._reload_active_group()
        else:
            self._active_chat_id = None
            self._set_gov_buttons_enabled(False)

    def _reload_active_group(self) -> None:
        cid = self._active_chat_id
        if not cid:
            return

        def _work() -> tuple[dict[str, Any], dict[str, Any]]:
            detail = self._api.get_control_group_detail(chat_id=cid)
            msgs = self._api.read_control_group_messages(chat_id=cid, limit=50)
            return detail, msgs

        def _ok(pair: tuple[dict[str, Any], dict[str, Any]]) -> None:
            if cid != self._active_chat_id:
                return
            detail, msgs_res = pair
            self._active_detail = detail
            self._messages = list(msgs_res.get("messages") or [])
            self._has_more_before = bool(msgs_res.get("has_more_before"))
            self._render_detail_and_messages()

        def _err(exc: BaseException) -> None:
            self._chat_meta_lbl.setText(f"加载失败：{format_client_error(exc)}")

        self._dispatcher.submit(_work, on_success=_ok, on_error=_err)

    def _load_older_messages(self) -> None:
        cid = self._active_chat_id
        if not cid or not self._messages:
            return
        oldest_id = str(self._messages[0].get("message_id") or "")
        if not oldest_id:
            return

        def _work() -> dict[str, Any]:
            return self._api.read_control_group_messages(
                chat_id=cid, before_message_id=oldest_id, limit=50
            )

        def _ok(res: dict[str, Any]) -> None:
            if cid != self._active_chat_id:
                return
            older = list(res.get("messages") or [])
            self._has_more_before = bool(res.get("has_more_before"))
            if older:
                self._messages = older + self._messages
                self._render_messages()

        self._dispatcher.submit(_work, on_success=_ok)

    def _render_detail_and_messages(self) -> None:
        detail = self._active_detail
        if detail is None:
            return
        chat = detail.get("chat") or {}
        is_group = detail.get("chat_kind") != "direct"
        kind_tag = "[群聊]" if is_group else "[单聊]"
        self._chat_title_lbl.setText(f"{kind_tag} {chat.get('name') or ''}")
        self._chat_meta_lbl.setText(
            f"({chat.get('id')}) · 状态: {detail.get('status')} · 序号: {detail.get('event_sequence')}"
        )
        ws = detail.get("wakeup_state") or {}
        in_cool = bool(ws.get("in_cooldown"))
        self._cooldown_pill.setVisible(in_cool)
        if in_cool:
            self._cooldown_pill.setText(
                f"唤醒冷却中（至 {format_ts_ms(ws.get('cooldown_until_ms'))}）"
            )
        self._btn_older.setVisible(self._has_more_before)
        self._set_gov_buttons_enabled(
            detail.get("status") == "active", is_group=is_group
        )
        self._inv_title_lbl.setVisible(is_group)
        self._inv_table.setVisible(is_group)

        _mode_short = {
            "all_messages": "全部",
            "mentions_only": "仅@",
            "manual_only": "手动",
        }
        members = list(detail.get("members") or [])
        self._members_table.setRowCount(len(members))
        for r, m in enumerate(members):
            mref = m.get("member") or {}
            mname = str(mref.get("name") or "")
            sref = m.get("session")
            aref = m.get("agent")
            ag_name = (
                str(aref.get("name"))
                if isinstance(aref, dict) and aref.get("name")
                else ""
            )
            if m.get("session_deleted"):
                disp_cell = "[已删除会话]"
            else:
                disp_cell = f"{mname} · {mref.get('id')}"
            if m.get("status") and m.get("status") != "active":
                disp_cell = f"{disp_cell} [已退出]"
            cell_item = QTableWidgetItem(disp_cell)
            cell_item.setToolTip(
                f"成员: {mname} ({mref.get('id')})\n"
                f"主体: {m.get('principal')}\n"
                f"当前协作者: {(sref or {}).get('name') or ('已删除' if m.get('session_deleted') else '-')}\n"
                f"所属注册项: {ag_name or '-'}"
            )
            self._members_table.setItem(r, 0, cell_item)
            role_str = str(m.get("role") or "")
            self._members_table.setItem(
                r,
                1,
                make_status_item(role_str, "info" if role_str == "owner" else "muted"),
            )
            can_speak = bool(m.get("can_speak"))
            self._members_table.setItem(
                r,
                2,
                make_status_item(
                    "允许" if can_speak else "禁言",
                    "ok" if can_speak else "danger",
                ),
            )
            raw_nm = str(m.get("notification_mode") or "-")
            self._members_table.setItem(
                r,
                3,
                make_table_item(
                    _mode_short.get(raw_nm, raw_nm),
                    tooltip=raw_nm,
                    align=Qt.AlignmentFlag.AlignCenter,
                ),
            )
            wm = f"{m.get('read_through_sequence', 0)}/{m.get('delivered_through_sequence', 0)}"
            self._members_table.setItem(
                r,
                4,
                make_table_item(
                    wm,
                    tooltip=f"已读水位 / 已投递水位: {wm}",
                    mono=True,
                    align=Qt.AlignmentFlag.AlignCenter,
                ),
            )

        invs = list(detail.get("invitations") or [])
        self._inv_table.setRowCount(len(invs))
        _inv_tones = {
            "pending": "warn",
            "accepted": "ok",
            "declined": "danger",
            "cancelled": "muted",
            "expired": "muted",
        }
        for r, inv in enumerate(invs):
            target_name = str((inv.get("target_session") or {}).get("name") or "已删除")
            self._inv_table.setItem(
                r, 0, make_table_item(target_name, tooltip=target_name)
            )
            inv_st = str(inv.get("status") or "")
            self._inv_table.setItem(
                r, 1, make_status_item(inv_st, _inv_tones.get(inv_st, "muted"))
            )
            raw_snm = str(inv.get("suggested_notification_mode") or "-")
            self._inv_table.setItem(
                r,
                2,
                make_table_item(
                    _mode_short.get(raw_snm, raw_snm),
                    tooltip=raw_snm,
                    align=Qt.AlignmentFlag.AlignCenter,
                ),
            )
            note = str(inv.get("decision_reason") or inv.get("invite_message") or "-")
            self._inv_table.setItem(r, 3, make_table_item(note, tooltip=note))

        self._render_messages()

    def _render_messages(self) -> None:
        while self._msg_layout.count():
            child = self._msg_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()

        if not self._messages:
            self._msg_layout.addWidget(
                plain_label("该会话暂无消息记录。", object_name="Muted", word_wrap=True)
            )
            return

        for msg in self._messages:
            card = QFrame()
            card.setObjectName("CardPeer")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(13, 10, 13, 10)
            cl.setSpacing(6)

            sender = msg.get("sender") or {}
            sname = str(sender.get("name") or "unknown")
            sid = str(sender.get("id") or "")
            s_sess = msg.get("sender_session")
            s_agent = msg.get("sender_agent")
            ag_tag = (
                f" [{s_agent.get('name')}]"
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
            mid = str(msg.get("message_id") or "")
            sender_lbl = plain_label(
                f"{sname}{ag_tag}{identity_note}",
                object_name="MessageSender",
                word_wrap=True,
                selectable=True,
            )
            cl.addWidget(sender_lbl)
            meta_lbl = plain_label(
                f"{sid}  ·  {sent_at}  ·  {mid}",
                object_name="MessageMeta",
                word_wrap=True,
                selectable=True,
            )
            cl.addWidget(meta_lbl)

            reply = msg.get("reply_to")
            if isinstance(reply, dict):
                rs = (reply.get("sender") or {}).get("name") or "历史消息"
                quote = QFrame()
                quote.setObjectName("MessageReplyQuote")
                ql = QVBoxLayout(quote)
                ql.setContentsMargins(8, 4, 8, 4)
                ql.addWidget(
                    plain_label(
                        f"↳ 回复 {rs} ({reply.get('message_id')})",
                        object_name="Muted",
                        word_wrap=True,
                    )
                )
                cl.addWidget(quote)

            body = plain_label(
                str(msg.get("content") or ""),
                word_wrap=True,
                selectable=True,
            )
            cl.addWidget(body)

            atts = list(msg.get("attachments") or [])
            if atts:
                arow = QHBoxLayout()
                arow.setSpacing(6)
                for att in atts:
                    aid = str(att.get("attachment_id") or "")
                    fname = str(att.get("filename") or aid)
                    btn = QPushButton(f"附件: {fname}")
                    btn.setProperty("variant", "subtle")
                    btn.clicked.connect(
                        lambda _c=False, m_id=mid, a_id=aid, fn=fname: (
                            self._save_attachment(m_id, a_id, fn)
                        )
                    )
                    arow.addWidget(btn)
                arow.addStretch(1)
                cl.addLayout(arow)

            self._msg_layout.addWidget(card)

    def _save_attachment(
        self, message_id: str, attachment_id: str, filename: str
    ) -> None:
        cid = self._active_chat_id
        if not cid:
            return
        dest, _ = QFileDialog.getSaveFileName(self, "另存群聊附件", filename)
        if not dest:
            return

        def _work() -> bytes:
            res = self._api.read_control_group_attachment(
                chat_id=cid,
                message_id=message_id,
                attachment_id=attachment_id,
                mode="base64",
            )
            return base64.b64decode(str(res.get("content_base64") or ""))

        def _ok(raw: bytes) -> None:
            Path(dest).write_bytes(raw)
            QMessageBox.information(self, "已保存", f"附件已保存到：\n{dest}")

        self._dispatcher.submit(
            _work,
            on_success=_ok,
            on_error=lambda e: QMessageBox.warning(
                self, "下载附件失败", format_client_error(e)
            ),
        )

    def _emergency_transfer_owner(self) -> None:
        cid = self._active_chat_id
        detail = self._active_detail
        if not cid or not detail:
            return
        candidates = [
            m for m in (detail.get("members") or []) if m.get("role") != "owner"
        ]
        if not candidates:
            QMessageBox.information(
                self,
                "无可转让成员",
                "群内目前没有其他活跃成员可接任群主；如需结束该群，请使用「强制解散群聊」。",
            )
            return
        labels = [
            f"{(m.get('member') or {}).get('name')} ({(m.get('member') or {}).get('id')})"
            for m in candidates
        ]
        chosen, ok = QInputDialog.getItem(
            self,
            "紧急转让群主",
            "选择接任群主的新成员：",
            labels,
            0,
            False,
        )
        if not ok or chosen not in labels:
            return
        target = candidates[labels.index(chosen)]
        target_mid = str((target.get("member") or {}).get("id") or "")
        self._dispatcher.submit(
            lambda: self._api.emergency_transfer_group_owner(
                chat_id=cid,
                target_member_id=target_mid,
                operation_id=generate_operation_id("op_emg_own"),
            ),
            on_success=lambda _r: self.refresh_all(),
            on_error=lambda e: QMessageBox.warning(
                self, "转让失败", format_client_error(e)
            ),
        )

    def _reset_wakeup_guard(self) -> None:
        cid = self._active_chat_id
        if not cid:
            return
        self._dispatcher.submit(
            lambda: self._api.reset_group_wakeup_guard(chat_id=cid),
            on_success=lambda res: (
                self.refresh_all(),
                QMessageBox.information(
                    self,
                    "已重置冷却",
                    f"群聊唤醒限流窗口已重置，已释放 {res.get('released_deferred_tasks', 0)} 条延迟投递任务。",
                ),
            ),
            on_error=lambda e: QMessageBox.warning(
                self, "重置失败", format_client_error(e)
            ),
        )

    def _emergency_dissolve(self) -> None:
        cid = self._active_chat_id
        detail = self._active_detail
        if not cid or not detail:
            return
        title = str((detail.get("chat") or {}).get("name") or cid)
        if (
            QMessageBox.question(
                self,
                "强制解散群聊",
                f"确定强制解散群聊「{title}」({cid}) 吗？\n\n"
                "此操作将立即取消全部待处理邀请与待投递任务、归档删除群聊，且不可撤销。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self._dispatcher.submit(
            lambda: self._api.emergency_dissolve_group(
                chat_id=cid,
                operation_id=generate_operation_id("op_emg_dis"),
            ),
            on_success=lambda _r: self.refresh_all(),
            on_error=lambda e: QMessageBox.warning(
                self, "解散失败", format_client_error(e)
            ),
        )
