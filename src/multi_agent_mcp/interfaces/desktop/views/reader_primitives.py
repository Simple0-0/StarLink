"""Shared PySide6 reading-space primitives for CollaborationSpace and NativeSpace.

Provides strict PlainText rendering, UTF-16 safe Qt document search highlighting,
keyboard focus isolation on hide/collapse, responsive wide-docked / narrow-overlay
inspector drawers, layout-settled scroll positioning, explicit pagination bars,
and collapsible plain-text accordions.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from PySide6.QtCore import QEvent, QObject, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QMouseEvent,
    QResizeEvent,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.theme import apply_mono_style, plain_label

NARROW_BREAKPOINT_PX = 1080
DIR_WIDTH_WIDE_PX = 296
DIR_WIDTH_NARROW_PX = 256
DRAWER_WIDTH_WIDE_PX = 344
DRAWER_WIDTH_NARROW_PX = 332
READING_MAX_WIDTH_PX = 760


@dataclass(frozen=True)
class ReturnOrigin:
    """Tracks where a reading space was entered from for accurate one-click return."""

    root: Literal["workbench", "collab"]
    tab: str | None = None
    chat_id: str | None = None
    label: str = "工作台"


def focus_safe_set_visible(
    widget: QWidget,
    visible: bool,
    *,
    fallback_focus: QWidget | None = None,
) -> None:
    """Toggle widget visibility while strictly preventing keyboard focus from remaining inside a hidden subtree."""
    if not visible:
        focused = QApplication.focusWidget()
        if focused is not None and (focused is widget or widget.isAncestorOf(focused)):
            if (
                fallback_focus is not None
                and fallback_focus.isVisible()
                and fallback_focus.isEnabled()
            ):
                fallback_focus.setFocus(Qt.FocusReason.OtherFocusReason)
            else:
                focused.clearFocus()
    widget.setVisible(visible)


def format_short_ts_ms(ts_ms: int | None) -> str:
    """Format timestamp compactly for directory rows (HH:MM today, MM-DD HH:MM otherwise)."""
    if not ts_ms:
        return ""
    try:
        dt = datetime.fromtimestamp(ts_ms / 1000.0)
        now = datetime.now()
        if dt.date() == now.date():
            return dt.strftime("%H:%M")
        if dt.year == now.year:
            return dt.strftime("%m-%d %H:%M")
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return ""


class _ClickableScrim(QWidget):
    """Semi-transparent overlay backdrop behind narrow-screen floating inspector drawers."""

    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("DrawerScrim")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setVisible(False)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class ResponsiveDrawerShell(QWidget):
    """Three-region reading shell: single left directory + wide reading stage + on-demand right drawer.

    - Wide (> 1080px): left directory 296px, right drawer docked at 344px when open.
    - Narrow (<= 1080px, incl. 980x620): left directory 256px, right drawer floats over the right edge
      with a clickable scrim so the reading stage never gets crushed and no second nav layer appears.
    - All hidden panes/drawers use `focus_safe_set_visible(False)` to stay completely outside Tab order.
    """

    directory_toggled = Signal(bool)
    drawer_toggled = Signal(bool)

    def __init__(
        self,
        *,
        directory_pane: QWidget,
        reading_stage: QWidget,
        inspector_drawer: QWidget,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._dir_pane = directory_pane
        self._reading_stage = reading_stage
        self._drawer = inspector_drawer
        self._dir_visible = True
        self._drawer_open = False
        self._drawer_is_overlay = False
        self._dir_fallback_focus: QWidget | None = None
        self._drawer_fallback_focus: QWidget | None = None

        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(0)

        self._dir_pane.setFixedWidth(DIR_WIDTH_WIDE_PX)
        self._row.addWidget(self._dir_pane)
        self._row.addWidget(self._reading_stage, 1)

        self._drawer.setFixedWidth(DRAWER_WIDTH_WIDE_PX)
        self._drawer.setVisible(False)
        self._row.addWidget(self._drawer)

        self._scrim = _ClickableScrim(self)
        self._scrim.clicked.connect(lambda: self.set_drawer_open(False))

    def set_focus_fallbacks(
        self,
        *,
        directory_fallback: QWidget | None = None,
        drawer_fallback: QWidget | None = None,
    ) -> None:
        self._dir_fallback_focus = directory_fallback
        self._drawer_fallback_focus = drawer_fallback

    @property
    def directory_visible(self) -> bool:
        return self._dir_visible

    @property
    def drawer_open(self) -> bool:
        return self._drawer_open

    @property
    def is_narrow(self) -> bool:
        return self.width() > 0 and self.width() <= NARROW_BREAKPOINT_PX

    def set_directory_visible(self, visible: bool) -> None:
        if self._dir_visible == visible:
            return
        self._dir_visible = visible
        focus_safe_set_visible(
            self._dir_pane,
            visible,
            fallback_focus=self._dir_fallback_focus or self._reading_stage,
        )
        self.directory_toggled.emit(visible)

    def toggle_directory(self) -> None:
        self.set_directory_visible(not self._dir_visible)

    def set_drawer_open(self, open_state: bool) -> None:
        if self._drawer_open == open_state:
            self._sync_responsive_geometry()
            return
        self._drawer_open = open_state
        self._sync_responsive_geometry()
        self.drawer_toggled.emit(open_state)

    def toggle_drawer(self) -> None:
        self.set_drawer_open(not self._drawer_open)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_responsive_geometry()

    def _sync_responsive_geometry(self) -> None:
        narrow = self.is_narrow
        target_dir_w = DIR_WIDTH_NARROW_PX if narrow else DIR_WIDTH_WIDE_PX
        if self._dir_pane.width() != target_dir_w:
            self._dir_pane.setFixedWidth(target_dir_w)

        if narrow:
            if not self._drawer_is_overlay:
                self._row.removeWidget(self._drawer)
                self._drawer.setParent(self)
                self._drawer_is_overlay = True
            drawer_w = min(DRAWER_WIDTH_NARROW_PX, max(260, self.width() - 48))
            self._drawer.setFixedWidth(drawer_w)
            self._scrim.setGeometry(self.rect())
            self._drawer.setGeometry(
                QRect(self.width() - drawer_w, 0, drawer_w, self.height())
            )
            if self._drawer_open:
                self._scrim.setVisible(True)
                self._scrim.raise_()
                focus_safe_set_visible(self._drawer, True)
                self._drawer.raise_()
            else:
                focus_safe_set_visible(
                    self._drawer,
                    False,
                    fallback_focus=self._drawer_fallback_focus or self._reading_stage,
                )
                self._scrim.setVisible(False)
        else:
            self._scrim.setVisible(False)
            if self._drawer_is_overlay:
                self._drawer_is_overlay = False
                self._drawer.setFixedWidth(DRAWER_WIDTH_WIDE_PX)
                self._row.addWidget(self._drawer)
            else:
                self._drawer.setFixedWidth(DRAWER_WIDTH_WIDE_PX)
            focus_safe_set_visible(
                self._drawer,
                self._drawer_open,
                fallback_focus=self._drawer_fallback_focus or self._reading_stage,
            )


class ScrollPositionTracker(QObject):
    """Keep a requested row or the tail in view while Qt lays out wrapped text."""

    def __init__(self, scroll_area: QScrollArea) -> None:
        super().__init__(scroll_area)
        self._scroll = scroll_area
        self._target: QWidget | None = None
        self._active: bool = False
        self._settle = QTimer(self, singleShot=True, interval=180)
        self._settle.timeout.connect(self._finish)
        bar = scroll_area.verticalScrollBar()
        bar.rangeChanged.connect(self._on_range_changed)
        bar.actionTriggered.connect(self.cancel)
        bar.sliderPressed.connect(self.cancel)

    def is_near_bottom(self, threshold_px: int = 48) -> bool:
        bar = self._scroll.verticalScrollBar()
        return bar.maximum() - bar.value() <= threshold_px

    def cancel(self) -> None:
        self._active = False
        self._settle.stop()
        self._target = None

    def _apply(self) -> None:
        content = self._scroll.widget()
        if content is not None and content.layout() is not None:
            content.layout().activate()
        if self._target is None:
            bar = self._scroll.verticalScrollBar()
            bar.setValue(bar.maximum())
        elif self._target.isVisibleTo(self._scroll):
            self._scroll.ensureWidgetVisible(self._target, 0, 48)

    def _apply_after_layout(self) -> None:
        if not self._active:
            return
        self._apply()
        self._settle.start()

    def _finish(self) -> None:
        if self._active:
            self._apply()
        self._active = False
        self._target = None

    def _on_range_changed(self) -> None:
        if self._active:
            self._apply()
            self._settle.start()

    def scroll_to_bottom(self) -> None:
        self._target = None
        self._active = True
        self._settle.stop()
        self._apply()
        QTimer.singleShot(0, self._apply_after_layout)

    def scroll_to_widget(self, widget: QWidget) -> None:
        self._target = widget
        self._active = True
        self._settle.stop()
        self._apply()
        QTimer.singleShot(0, self._apply_after_layout)

    def set_value(self, value: int) -> None:
        self.cancel()
        self._scroll.verticalScrollBar().setValue(value)

    def scroll_to_top(self) -> None:
        self.set_value(0)


class HighlightedPlainText(QPlainTextEdit):
    """Frameless auto-height read-only plain text block with UTF-16 safe Qt `ExtraSelection` highlighting.

    - Strictly uses `setPlainText()` — zero HTML or RichText parsing.
    - Height measurement NEVER mutates the active `QTextDocument` (`setTextWidth` is never called),
      eliminating any `documentSizeChanged` re-entrancy cycle.
    - Highlight search uses `QTextDocument.find()` directly so non-BMP emoji / surrogate pairs
      produce exact UTF-16 `QTextCursor` ranges.
    """

    def __init__(
        self,
        text: str = "",
        *,
        mono: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("PlainHighlightBody")
        self.setReadOnly(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.document().setDocumentMargin(0)
        if mono:
            apply_mono_style(self, read_only=True)
        self._keyword = ""
        self._last_measured_h = -1
        self.setPlainText(text)
        self.document().documentLayout().documentSizeChanged.connect(
            self._schedule_height_update
        )
        self._update_height_readonly()

    def set_plain_content(self, text: str, *, keyword: str = "") -> None:
        if self.toPlainText() != text:
            self.setPlainText(text)
        self.set_highlight(keyword)
        self._update_height_readonly()

    def set_highlight(self, keyword: str) -> int:
        """Highlight all case-insensitive occurrences using Qt's native UTF-16 document finder."""
        self._keyword = keyword.strip()
        selections: list[QTextEdit.ExtraSelection] = []
        if self._keyword:
            doc = self.document()
            fmt = QTextCharFormat()
            fmt.setBackground(QColor("#FDE68A"))
            fmt.setForeground(QColor("#0F172A"))
            cursor = QTextCursor(doc)
            cursor.movePosition(QTextCursor.MoveOperation.Start)
            flags = QTextDocument.FindFlag(0)
            while True:
                found = doc.find(self._keyword, cursor, flags)
                if found.isNull() or not found.hasSelection():
                    break
                sel = QTextEdit.ExtraSelection()
                sel.cursor = found
                sel.format = fmt
                selections.append(sel)
                if found.selectionEnd() <= cursor.position():
                    break
                cursor = found
        self.setExtraSelections(selections)
        return len(selections)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._schedule_height_update()

    def _schedule_height_update(self, *_args: object) -> None:
        QTimer.singleShot(0, self._update_height_readonly)

    def _update_height_readonly(self) -> None:
        """Measure wrapped plain-text height without mutating the live QTextDocument layout."""
        doc = self.document()
        # QPlainTextDocumentLayout reports total wrapped visual lines in documentSize().height()
        # once laid out; when widget width hasn't been assigned yet, fall back to a detached QTextDocument.
        vp_w = self.viewport().width()
        line_h = max(18, self.fontMetrics().lineSpacing())
        if vp_w >= 80:
            visual_lines = max(
                1, int(round(doc.documentLayout().documentSize().height()))
            )
            target_h = int(visual_lines * line_h + self.frameWidth() * 2 + 8)
        else:
            probe = QTextDocument()
            probe.setDefaultFont(self.font())
            probe.setDocumentMargin(0)
            probe.setPlainText(self.toPlainText())
            probe.setTextWidth(float(max(160, self.width() or 480)))
            target_h = max(line_h + 8, int(probe.size().height() + 8))

        if target_h != self._last_measured_h:
            self._last_measured_h = target_h
            self.setFixedHeight(target_h)


class ExplicitPagerBar(QFrame):
    """Unified explicit bottom pagination bar used by both CollaborationSpace and NativeSpace."""

    prev_clicked = Signal()
    next_clicked = Signal()
    latest_clicked = Signal()
    page_size_changed = Signal(int)

    def __init__(
        self,
        *,
        page_sizes: tuple[int, ...] = (20, 30, 50),
        default_size: int = 30,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("PagerBar")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(6)

        self._range_lbl = plain_label("暂无记录", object_name="Muted")
        lay.addWidget(self._range_lbl)

        self._size_combo = QComboBox()
        for sz in page_sizes:
            self._size_combo.addItem(f"{sz}条/页", sz)
        default_idx = self._size_combo.findData(default_size)
        if default_idx >= 0:
            self._size_combo.setCurrentIndex(default_idx)
        self._size_combo.currentIndexChanged.connect(self._on_size_changed)
        lay.addWidget(self._size_combo)

        lay.addStretch(1)

        self._btn_prev = QPushButton("‹ 上一页")
        self._btn_prev.setProperty("compact", "true")
        self._btn_prev.setToolTip("查看更早一页消息 (Alt+Left)")
        self._btn_prev.clicked.connect(self.prev_clicked.emit)
        lay.addWidget(self._btn_prev)

        self._page_lbl = plain_label("第 1 / 1 页", object_name="Muted")
        lay.addWidget(self._page_lbl)

        self._btn_next = QPushButton("下一页 ›")
        self._btn_next.setProperty("compact", "true")
        self._btn_next.setToolTip("查看更新一页消息 (Alt+Right)")
        self._btn_next.clicked.connect(self.next_clicked.emit)
        lay.addWidget(self._btn_next)

        self._btn_latest = QPushButton("最新 ↓")
        self._btn_latest.setProperty("variant", "subtle")
        self._btn_latest.setProperty("compact", "true")
        self._btn_latest.setToolTip("直达最新一页")
        self._btn_latest.clicked.connect(self.latest_clicked.emit)
        lay.addWidget(self._btn_latest)

    @property
    def page_size(self) -> int:
        return int(self._size_combo.currentData() or 30)

    def _on_size_changed(self) -> None:
        self.page_size_changed.emit(self.page_size)

    def set_state(
        self,
        *,
        range_text: str,
        page_text: str,
        can_prev: bool,
        can_next: bool,
        can_latest: bool,
    ) -> None:
        self._range_lbl.setText(range_text)
        self._page_lbl.setText(page_text)
        self._btn_prev.setEnabled(can_prev)
        self._btn_next.setEnabled(can_next)
        self._btn_latest.setEnabled(can_latest)


class AccordionBlock(QFrame):
    """Collapsible plain-text card for thinking traces, tool calls/results, and long prompts."""

    toggled = Signal(bool)

    def __init__(
        self,
        *,
        title: str,
        subtitle: str = "",
        object_name: str = "ThinkingCard",
        expanded: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName(object_name)
        self._expanded = expanded

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 7, 10, 7)
        outer.setSpacing(6)

        hdr_row = QHBoxLayout()
        hdr_row.setContentsMargins(0, 0, 0, 0)
        hdr_row.setSpacing(8)

        self._toggle_btn = QPushButton()
        self._toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; padding: 2px 4px;"
            " text-align: left; font-weight: 600; color: #334155; }"
            "QPushButton:hover { color: #0F172A; }"
            "QPushButton:focus { border: 1px solid #2356D8; border-radius: 5px; }"
        )
        self._title_base = title
        self._toggle_btn.clicked.connect(self.toggle)
        hdr_row.addWidget(self._toggle_btn, 1)

        if subtitle:
            sub_lbl = plain_label(subtitle, object_name="Muted")
            hdr_row.addWidget(sub_lbl)
        outer.addLayout(hdr_row)

        self._body = QWidget()
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(4, 2, 4, 2)
        self._body_layout.setSpacing(6)
        outer.addWidget(self._body)

        self._sync_ui()

    @property
    def body_layout(self) -> QVBoxLayout:
        return self._body_layout

    @property
    def expanded(self) -> bool:
        return self._expanded

    def toggle(self) -> None:
        self.set_expanded(not self._expanded)

    def set_expanded(self, expanded: bool) -> None:
        if self._expanded == expanded:
            return
        self._expanded = expanded
        self._sync_ui()
        self.toggled.emit(expanded)

    def _sync_ui(self) -> None:
        prefix = "−" if self._expanded else "+"
        self._toggle_btn.setText(f"[{prefix}] {self._title_base}")
        focus_safe_set_visible(
            self._body,
            self._expanded,
            fallback_focus=self._toggle_btn,
        )


class BoundaryStateCard(QFrame):
    """Centered state card for privacy shields, unsupported drivers, unbound sessions, empty or error states."""

    def __init__(
        self,
        *,
        title: str,
        description: str,
        variant: Literal["neutral", "shield", "error"] = "neutral",
        action_label: str | None = None,
        on_action: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        obj_map = {
            "neutral": "BoundaryStateCard",
            "shield": "BoundaryStateShield",
            "error": "BoundaryStateError",
        }
        self.setObjectName(obj_map[variant])
        self.setMaximumWidth(480)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 24, 24, 24)
        lay.setSpacing(10)

        title_lbl = plain_label(title, object_name="PageTitle", word_wrap=True)
        title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(title_lbl)

        desc_lbl = plain_label(description, object_name="Muted", word_wrap=True)
        desc_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(desc_lbl)

        if action_label and on_action is not None:
            btn_row = QHBoxLayout()
            btn_row.addStretch(1)
            btn = QPushButton(action_label)
            btn.setProperty(
                "variant", "native_subtle" if variant == "shield" else "subtle"
            )
            btn.clicked.connect(on_action)
            btn_row.addWidget(btn)
            btn_row.addStretch(1)
            lay.addLayout(btn_row)


class FloatingOverlayPositioner(QObject):
    """Keeps a floating continuity pill centered near the bottom of a scroll viewport."""

    def __init__(self, viewport: QWidget, pill: QPushButton) -> None:
        super().__init__(viewport)
        self._viewport = viewport
        self._pill = pill
        viewport.installEventFilter(self)

    def reposition(self) -> None:
        if not self._pill.isVisible():
            return
        self._pill.adjustSize()
        pw = self._pill.sizeHint().width()
        ph = self._pill.sizeHint().height()
        x = max(12, (self._viewport.width() - pw) // 2)
        y = max(12, self._viewport.height() - ph - 14)
        self._pill.setGeometry(x, y, pw, ph)
        self._pill.raise_()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._viewport and event.type() == QEvent.Type.Resize:
            self.reposition()
        return super().eventFilter(watched, event)
