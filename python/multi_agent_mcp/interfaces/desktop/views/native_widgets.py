"""Modular UI widgets for NativeSpace: cross-message tool_call_id pairing, turn cards, and native context drawer."""

from __future__ import annotations

from collections import Counter
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.dialogs.driver_options_widget import (
    format_session_runtime_summary,
)
from multi_agent_mcp.interfaces.desktop.theme import (
    format_ts_ms,
    plain_label,
)
from multi_agent_mcp.interfaces.desktop.views.project_state import parse_project_refs
from multi_agent_mcp.interfaces.desktop.views.reader_primitives import (
    AccordionBlock,
    HighlightedPlainText,
    focus_safe_set_visible,
)
from multi_agent_mcp.interfaces.desktop.views.session_presentation import (
    format_driver_kind,
    format_execution_status,
    format_lifecycle_status,
    format_reachability,
    format_wakeup_mode,
)

_USER_FOLD_CHAR_LIMIT = 460
_USER_FOLD_LINE_LIMIT = 7

_ROLE_LABELS: dict[str, str] = {
    "user": "用户 / 唤醒输入",
    "assistant": "助手输出",
    "system": "系统提示",
    "tool": "工具输出",
}


def build_native_window_entries(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Pair `tool_use` and `tool_result` blocks across the entire loaded native window.

    Pairing rules:
    - Scans ALL blocks across ALL messages in the loaded window (handles Claude Code's
      standard shape where `assistant` emits `tool_use(id=x)` and the following `user`
      message carries `tool_result(tool_call_id=x)`).
    - Pairs ONLY when `tool_call_id` is non-empty AND appears exactly once as `tool_use`
      and exactly once as `tool_result` in the loaded window.
    - Consumes a paired `tool_result` into its matching `tool_use` card; if a `user`
      message contains ONLY consumed `tool_result` blocks, that empty wrapper turn is
      omitted so it is not mislabeled as user input.
    - Preserves any remaining text or unpaired/duplicate blocks inside `user` messages
      strictly by their real block kind (never flattening `tool_result` into user text).
    - Duplicate IDs, empty IDs, and orphaned blocks stay strictly unpaired and are
      annotated honestly.
    """
    use_counts: Counter[str] = Counter()
    res_counts: Counter[str] = Counter()
    res_by_id: dict[str, dict[str, Any]] = {}

    for msg in messages:
        for blk in msg.get("blocks") or []:
            if not isinstance(blk, dict):
                continue
            kind = str(blk.get("kind") or "")
            cid = str(blk.get("tool_call_id") or "").strip()
            if not cid:
                continue
            if kind == "tool_use":
                use_counts[cid] += 1
            elif kind == "tool_result":
                res_counts[cid] += 1
                res_by_id[cid] = blk

    paired_ids: set[str] = {
        cid
        for cid, cnt in use_counts.items()
        if cnt == 1 and res_counts.get(cid, 0) == 1
    }

    entries: list[dict[str, Any]] = []
    for msg_idx, msg in enumerate(messages):
        raw_blocks = [b for b in (msg.get("blocks") or []) if isinstance(b, dict)]
        role = str(msg.get("role") or "assistant").lower()
        items: list[dict[str, Any]] = []
        had_consumed_tool_result = False

        for blk in raw_blocks:
            kind = str(blk.get("kind") or "text")
            cid = str(blk.get("tool_call_id") or "").strip()
            if kind == "tool_use" and cid in paired_ids:
                res_blk = res_by_id[cid]
                items.append(
                    {
                        "item_kind": "tool_pair",
                        "tool_name": str(
                            blk.get("tool_name")
                            or res_blk.get("tool_name")
                            or "未命名工具"
                        ),
                        "tool_call_id": cid,
                        "input_content": str(blk.get("content") or ""),
                        "output_content": str(res_blk.get("content") or ""),
                    }
                )
                continue
            if kind == "tool_result" and cid in paired_ids:
                had_consumed_tool_result = True
                continue
            if kind in {"tool_use", "tool_result"}:
                is_dup = bool(
                    cid and (use_counts.get(cid, 0) > 1 or res_counts.get(cid, 0) > 1)
                )
                items.append(
                    {
                        "item_kind": kind,
                        "tool_name": str(blk.get("tool_name") or ""),
                        "tool_call_id": cid,
                        "content": str(blk.get("content") or ""),
                        "duplicate_id": is_dup,
                    }
                )
                continue
            items.append(
                {
                    "item_kind": kind,
                    "content": str(blk.get("content") or ""),
                }
            )

        # Omit pure paired tool_result carrier messages so they don't appear as fake user input
        if not items and had_consumed_tool_result:
            continue

        mid = str(msg.get("message_id") or "")
        entries.append(
            {
                "entry_key": f"e{msg_idx}:{mid}",
                "message_id": mid,
                "role": role,
                "created_at_ms": msg.get("created_at_ms"),
                "items": items,
            }
        )
    return entries


class NativeTurnWidget(QFrame):
    """Single native conversation turn rendered by exact block kind in strict PlainText."""

    def __init__(
        self,
        entry: dict[str, Any],
        *,
        show_new_divider: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._entry = entry
        self._entry_key = str(entry.get("entry_key") or "")
        self._message_id = str(entry.get("message_id") or "")
        self._role = str(entry.get("role") or "assistant").lower()
        self._items: list[dict[str, Any]] = list(entry.get("items") or [])

        self._has_text = any(
            it["item_kind"] not in {"thinking", "tool_pair", "tool_use", "tool_result"}
            for it in self._items
        )
        self._has_thinking = any(it["item_kind"] == "thinking" for it in self._items)
        self._has_tools = any(
            it["item_kind"] in {"tool_pair", "tool_use", "tool_result"}
            for it in self._items
        )

        self._accordions: list[tuple[AccordionBlock, list[HighlightedPlainText]]] = []
        self._text_blocks: list[dict[str, Any]] = []
        self._keyword = ""

        is_user = self._role == "user"
        self.setObjectName("UserPromptCard" if is_user else "AssistantTurnCard")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 11, 14, 11)
        outer.setSpacing(8)

        self._new_divider = plain_label(
            "── 以下为最新刷新到达的原生记录 ──", object_name="NewDividerLabel"
        )
        self._new_divider.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.addWidget(self._new_divider)
        self._new_divider.setVisible(show_new_divider)

        # Header
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(8)
        if is_user and self._has_tools and not self._has_text:
            role_text = "工具返回（未配对）"
        else:
            role_text = _ROLE_LABELS.get(self._role, f"角色: {self._role}")
        role_badge = plain_label(
            role_text,
            object_name="StatusPillNative" if is_user else "StatusPillInfo",
        )
        hdr.addWidget(role_badge)

        ts_ms = entry.get("created_at_ms")
        ts_str = format_ts_ms(ts_ms) if ts_ms else "无时间戳"
        hdr.addWidget(plain_label(ts_str, object_name="MessageMeta", selectable=True))
        if self._message_id:
            hdr.addWidget(
                plain_label(
                    f"· {self._message_id}", object_name="MessageMeta", selectable=True
                )
            )
        hdr.addStretch(1)

        copy_btn = QPushButton("复制本轮文本")
        copy_btn.setProperty("variant", "ghost")
        copy_btn.setProperty("compact", "true")
        copy_btn.clicked.connect(self._copy_turn_text)
        hdr.addWidget(copy_btn)
        outer.addLayout(hdr)

        self._build_items(outer, fold_long_text=is_user)

    @property
    def entry_key(self) -> str:
        return self._entry_key

    @property
    def message_id(self) -> str:
        return self._message_id

    @property
    def role(self) -> str:
        return self._role

    @property
    def has_text(self) -> bool:
        return self._has_text

    @property
    def has_thinking(self) -> bool:
        return self._has_thinking

    @property
    def has_tools(self) -> bool:
        return self._has_tools

    def set_new_divider(self, visible: bool) -> None:
        self._new_divider.setVisible(visible)

    def _copy_turn_text(self) -> None:
        parts: list[str] = []
        for it in self._items:
            if it["item_kind"] == "tool_pair":
                if it.get("input_content"):
                    parts.append(str(it["input_content"]))
                if it.get("output_content"):
                    parts.append(str(it["output_content"]))
            elif it.get("content"):
                parts.append(str(it["content"]))
        QApplication.clipboard().setText("\n\n".join(parts))

    def _build_items(self, outer: QVBoxLayout, *, fold_long_text: bool) -> None:
        if not self._items:
            outer.addWidget(plain_label("（本轮无结构化输出块）", object_name="Muted"))
            return

        for item in self._items:
            kind = item["item_kind"]
            if kind == "thinking":
                text = str(item.get("content") or "")
                acc = AccordionBlock(
                    title=f"思考过程（{len(text)} 字）",
                    subtitle="默认折叠",
                    object_name="ThinkingCard",
                    expanded=False,
                    parent=self,
                )
                hpt = HighlightedPlainText(text, parent=acc)
                acc.body_layout.addWidget(hpt)
                self._accordions.append((acc, [hpt]))
                outer.addWidget(acc)
            elif kind == "tool_pair":
                tname = str(item.get("tool_name") or "工具")
                cid = str(item.get("tool_call_id") or "")
                acc = AccordionBlock(
                    title=f"工具调用 · {tname}",
                    subtitle=f"ID: {cid}",
                    object_name="ToolCard",
                    expanded=False,
                    parent=self,
                )
                in_txt = str(item.get("input_content") or "")
                out_txt = str(item.get("output_content") or "")
                acc.body_layout.addWidget(
                    plain_label("调用入参 (tool_use)", object_name="Muted")
                )
                in_view = HighlightedPlainText(
                    in_txt or "（无入参内容）", mono=True, parent=acc
                )
                acc.body_layout.addWidget(in_view)

                acc.body_layout.addWidget(
                    plain_label("返回结果 (tool_result)", object_name="Muted")
                )
                out_view = HighlightedPlainText(
                    out_txt or "（无返回文本）", mono=True, parent=acc
                )
                acc.body_layout.addWidget(out_view)

                copy_row = QHBoxLayout()
                copy_row.addStretch(1)
                btn_cp_in = QPushButton("复制入参")
                btn_cp_in.setProperty("variant", "ghost")
                btn_cp_in.setProperty("compact", "true")
                btn_cp_in.clicked.connect(
                    lambda _c=False, t=in_txt: QApplication.clipboard().setText(t)
                )
                copy_row.addWidget(btn_cp_in)
                btn_cp_out = QPushButton("复制结果")
                btn_cp_out.setProperty("variant", "ghost")
                btn_cp_out.setProperty("compact", "true")
                btn_cp_out.clicked.connect(
                    lambda _c=False, t=out_txt: QApplication.clipboard().setText(t)
                )
                copy_row.addWidget(btn_cp_out)
                acc.body_layout.addLayout(copy_row)

                self._accordions.append((acc, [in_view, out_view]))
                outer.addWidget(acc)
            elif kind in {"tool_use", "tool_result"}:
                tname = str(item.get("tool_name") or "")
                cid = str(item.get("tool_call_id") or "")
                is_dup = bool(item.get("duplicate_id"))
                raw_txt = str(item.get("content") or "")
                prefix = "工具调用" if kind == "tool_use" else "工具输出"
                title = f"{prefix} · {tname}" if tname else prefix
                if is_dup:
                    title += "（重复 ID · 未自动合并）"
                elif kind == "tool_use":
                    title += "（无配对结果）"
                else:
                    title += "（独立输出）"
                sub = f"ID: {cid}" if cid else "无 tool_call_id"
                acc = AccordionBlock(
                    title=title,
                    subtitle=sub,
                    object_name="ToolCard",
                    expanded=False,
                    parent=self,
                )
                v = HighlightedPlainText(raw_txt or "（无内容）", mono=True, parent=acc)
                acc.body_layout.addWidget(v)
                self._accordions.append((acc, [v]))
                outer.addWidget(acc)
            else:
                text = str(item.get("content") or "")
                is_long = fold_long_text and (
                    len(text) > _USER_FOLD_CHAR_LIMIT
                    or text.count("\n") >= _USER_FOLD_LINE_LIMIT
                )
                box_widget = QWidget(self)
                box = QVBoxLayout(box_widget)
                box.setContentsMargins(0, 2, 0, 2)
                box.setSpacing(4)
                lbl = plain_label(
                    self._slice_text(text, folded=is_long),
                    object_name="ReadingBody",
                    word_wrap=True,
                    selectable=True,
                )
                box.addWidget(lbl)
                rec: dict[str, Any] = {
                    "container": box_widget,
                    "layout": box,
                    "label": lbl,
                    "edit": None,
                    "raw": text,
                    "is_long": is_long,
                    "folded": is_long,
                    "fold_btn": None,
                }
                if is_long:
                    line_cnt = text.count("\n") + 1
                    fbtn = QPushButton(
                        f"展开完整输入（共 {line_cnt} 行 / {len(text)} 字）"
                    )
                    fbtn.setProperty("variant", "ghost")
                    fbtn.setProperty("compact", "true")
                    fbtn.clicked.connect(
                        lambda _c=False, r=rec: self._toggle_text_fold(r)
                    )
                    frow = QHBoxLayout()
                    frow.setContentsMargins(0, 0, 0, 0)
                    frow.addWidget(fbtn)
                    frow.addStretch(1)
                    box.addLayout(frow)
                    rec["fold_btn"] = fbtn
                outer.addWidget(box_widget)
                self._text_blocks.append(rec)

    @staticmethod
    def _slice_text(raw: str, *, folded: bool) -> str:
        if not folded:
            return raw
        lines = raw.splitlines()
        if len(lines) >= _USER_FOLD_LINE_LIMIT:
            return "\n".join(lines[:5]) + "\n……"
        return raw[:340] + "\n……"

    def _toggle_text_fold(self, rec: dict[str, Any]) -> None:
        rec["folded"] = not rec["folded"]
        self._sync_text_block(rec)
        fbtn = rec.get("fold_btn")
        if isinstance(fbtn, QPushButton):
            raw = str(rec["raw"])
            if rec["folded"]:
                fbtn.setText(
                    f"展开完整输入（共 {raw.count(chr(10)) + 1} 行 / {len(raw)} 字）"
                )
            else:
                fbtn.setText("收起长输入")

    def _sync_text_block(self, rec: dict[str, Any]) -> int:
        raw = str(rec["raw"])
        lbl = rec["label"]
        kw = self._keyword
        if kw and kw.casefold() in raw.casefold():
            if rec["folded"]:
                rec["folded"] = False
                fbtn = rec.get("fold_btn")
                if isinstance(fbtn, QPushButton):
                    fbtn.setText("收起长输入")
            edit = rec["edit"]
            if edit is None:
                edit = HighlightedPlainText(raw, parent=rec["container"])
                rec["layout"].insertWidget(0, edit)
                rec["edit"] = edit
            lbl.setVisible(False)
            edit.set_plain_content(raw, keyword=kw)
            edit.setVisible(True)
            return len(edit.extraSelections())
        edit = rec["edit"]
        if edit is not None:
            edit.set_highlight("")
            edit.setVisible(False)
        lbl.setText(self._slice_text(raw, folded=bool(rec["folded"])))
        lbl.setVisible(True)
        return 0

    def set_all_accordions_expanded(self, expanded: bool) -> None:
        for acc, _views in self._accordions:
            acc.set_expanded(expanded)

    def apply_block_filter(self, mode: str) -> bool:
        """Apply block-level filter (`all` | `text_only` | `with_thinking` | `with_tools`)."""
        if mode == "text_only" and not self._has_text:
            focus_safe_set_visible(self, False)
            return False
        if mode == "with_thinking" and not self._has_thinking:
            focus_safe_set_visible(self, False)
            return False
        if mode == "with_tools" and not self._has_tools:
            focus_safe_set_visible(self, False)
            return False

        for rec in self._text_blocks:
            show_txt = mode in {"all", "text_only"}
            focus_safe_set_visible(rec["container"], show_txt)

        for acc, _views in self._accordions:
            is_thinking = acc.objectName() == "ThinkingCard"
            show_acc = (
                mode == "all"
                or (mode == "with_thinking" and is_thinking)
                or (mode == "with_tools" and not is_thinking)
            )
            focus_safe_set_visible(acc, show_acc)

        focus_safe_set_visible(self, True)
        return True

    def set_highlight(self, keyword: str) -> int:
        self._keyword = keyword.strip()
        hits = 0
        for rec in self._text_blocks:
            hits += self._sync_text_block(rec)
        for acc, views in self._accordions:
            acc_hits = 0
            for v in views:
                acc_hits += v.set_highlight(self._keyword)
            if acc_hits > 0 and self._keyword:
                acc.set_expanded(True)
            hits += acc_hits
        return hits


class NativeContextDrawer(QFrame):
    """On-demand right drawer for NativeSpace showing honest session metadata and management link."""

    close_requested = Signal()
    open_session_manage_requested = Signal(str)
    manage_projects_requested = Signal(str)

    def __init__(
        self,
        *,
        can_manage_projects: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("NativeInspectorDrawer")
        self._can_manage_projects = can_manage_projects
        self._session_id: str | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        hdr = QFrame()
        hdr.setObjectName("StageHeader")
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(14, 10, 12, 10)
        hl.setSpacing(8)
        hl.addWidget(plain_label("原生会话上下文", object_name="SectionTitle"), 1)
        btn_close = QPushButton("×")
        btn_close.setProperty("variant", "ghost")
        btn_close.setProperty("compact", "true")
        btn_close.setToolTip("关闭详情抽屉 (Esc)")
        btn_close.setFixedWidth(28)
        btn_close.clicked.connect(self.close_requested.emit)
        hl.addWidget(btn_close)
        root.addWidget(hdr)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(10)
        lay.setAlignment(Qt.AlignmentFlag.AlignTop)

        self._identity_card = QFrame()
        self._identity_card.setObjectName("CardMuted")
        id_lay = QVBoxLayout(self._identity_card)
        id_lay.setContentsMargins(12, 10, 12, 10)
        id_lay.setSpacing(6)
        id_lay.addWidget(plain_label("协作者与宿主身份", object_name="SectionTitle"))
        self._identity_lbl = plain_label(
            "请选择左侧协作者会话。",
            object_name="Muted",
            word_wrap=True,
            selectable=True,
        )
        id_lay.addWidget(self._identity_lbl)
        lay.addWidget(self._identity_card)

        self._status_card = QFrame()
        self._status_card.setObjectName("CardMuted")
        st_lay = QVBoxLayout(self._status_card)
        st_lay.setContentsMargins(12, 10, 12, 10)
        st_lay.setSpacing(6)
        st_lay.addWidget(
            plain_label("三维度运行状态（独立事实）", object_name="SectionTitle")
        )
        self._status_lbl = plain_label("-", object_name="Muted", word_wrap=True)
        st_lay.addWidget(self._status_lbl)
        lay.addWidget(self._status_card)

        self._ws_card = QFrame()
        self._ws_card.setObjectName("CardMuted")
        ws_lay = QVBoxLayout(self._ws_card)
        ws_lay.setContentsMargins(12, 10, 12, 10)
        ws_lay.setSpacing(6)
        ws_lay.addWidget(plain_label("工作目录与模型配置", object_name="SectionTitle"))
        self._ws_lbl = plain_label(
            "-", object_name="Muted", word_wrap=True, selectable=True
        )
        ws_lay.addWidget(self._ws_lbl)
        lay.addWidget(self._ws_card)

        self._projects_card = QFrame(body)
        self._projects_card.setObjectName("CardMuted")
        prj_lay = QVBoxLayout(self._projects_card)
        prj_lay.setContentsMargins(12, 10, 12, 10)
        prj_lay.setSpacing(6)
        prj_lay.addWidget(plain_label("所属项目", object_name="SectionTitle"))
        self._projects_lbl = plain_label(
            "未分组", object_name="Muted", word_wrap=True, selectable=True
        )
        prj_lay.addWidget(self._projects_lbl)
        self.btn_manage_projects = QPushButton("管理归属…", self._projects_card)
        self.btn_manage_projects.setProperty("variant", "native_subtle")
        self.btn_manage_projects.setProperty("compact", "true")
        self.btn_manage_projects.setEnabled(False)
        self.btn_manage_projects.setVisible(self._can_manage_projects)
        self.btn_manage_projects.clicked.connect(self._on_manage_projects)
        prj_lay.addWidget(self.btn_manage_projects)
        lay.addWidget(self._projects_card)

        lay.addStretch(1)

        self._btn_manage = QPushButton("前往协作者会话管理 ↗")
        self._btn_manage.setProperty("variant", "native_subtle")
        self._btn_manage.setEnabled(False)
        self._btn_manage.clicked.connect(self._on_open_manage)
        lay.addWidget(self._btn_manage)

        scroll.setWidget(body)
        root.addWidget(scroll, 1)

    def clear_session(self) -> None:
        self._session_id = None
        self._identity_lbl.setText("请选择左侧协作者会话。")
        self._status_lbl.setText("-")
        self._ws_lbl.setText("-")
        self._projects_lbl.setText("未分组")
        self.btn_manage_projects.setEnabled(False)
        self._btn_manage.setEnabled(False)

    def update_session(self, session_item: dict[str, Any]) -> None:
        sref = session_item.get("session") or {}
        aref = session_item.get("agent") or {}
        self._session_id = str(sref.get("id") or "")
        sname = str(sref.get("name") or "-")
        aname = str(aref.get("name") or session_item.get("agent_id") or "-")
        drv_lbl = (
            format_driver_kind(session_item.get("driver_kind")) or "非托管外部接入"
        )
        ext_id = str(session_item.get("external_session_id") or "尚未绑定")
        status_str = format_lifecycle_status(session_item.get("status"))

        self._identity_lbl.setText(
            f"协作者名称：{sname}\n"
            f"Session ID：{self._session_id or '-'}\n"
            f"执行环境：{aname}（{drv_lbl}）\n"
            f"外部原生 ID：{ext_id}\n"
            f"会话状态：{status_str}"
        )

        wakeup_lbl, _ = format_wakeup_mode(session_item.get("wakeup_mode"))
        reach_lbl, _ = format_reachability(
            session_item.get("reachability"),
            is_auto_enrolled=bool(session_item.get("is_auto_enrolled")),
            enrollment_identity_kind=session_item.get("enrollment_identity_kind"),
        )
        exec_lbl, _ = format_execution_status(session_item.get("execution_status"))
        self._status_lbl.setText(
            f"接收方式：{wakeup_lbl}\n"
            f"连接状态：{reach_lbl}\n"
            f"执行状态（只读）：{exec_lbl}"
        )

        rt = format_session_runtime_summary(
            session_item.get("driver_kind"),
            session_item.get("model"),
            session_item.get("runtime_config"),
        )
        ws = str(session_item.get("workspace_root") or "未指定")
        extras = list(session_item.get("additional_workspaces") or [])
        ws_lines = [f"模型 / 模式：{rt}", f"主工作目录：{ws}"]
        if extras:
            ws_lines.append("附加工作目录：\n" + "\n".join(str(x) for x in extras))
        desc = str(session_item.get("description") or "").strip()
        if desc:
            ws_lines.append(f"职责说明：{desc}")
        self._ws_lbl.setText("\n".join(ws_lines))
        proj_refs = parse_project_refs(session_item, context="原生会话")
        if proj_refs:
            self._projects_lbl.setText(" · ".join(p["name"] for p in proj_refs))
        else:
            self._projects_lbl.setText("未分组（暂未加入任何项目）")
        self.btn_manage_projects.setEnabled(
            self._can_manage_projects and bool(self._session_id)
        )
        self._btn_manage.setEnabled(bool(self._session_id))

    def _on_manage_projects(self) -> None:
        if self._session_id:
            self.manage_projects_requested.emit(self._session_id)

    def _on_open_manage(self) -> None:
        if self._session_id:
            self.open_session_manage_requested.emit(self._session_id)
