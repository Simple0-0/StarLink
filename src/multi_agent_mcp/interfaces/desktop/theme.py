"""Cohesive native Qt6 visual theme, typography, status helpers, FlowLayout, and PlainText guards."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QResizeEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHeaderView,
    QLabel,
    QLayout,
    QLayoutItem,
    QSizePolicy,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from multi_agent_mcp.interfaces.desktop.icons import build_app_icon

UI_FONT_FAMILIES: tuple[str, ...] = (
    "Microsoft YaHei UI",
    "Segoe UI",
    "PingFang SC",
    "Noto Sans SC",
    "Noto Sans CJK SC",
    "Helvetica Neue",
    "Arial",
)

MONO_FONT_FAMILIES: tuple[str, ...] = (
    "Cascadia Mono",
    "Consolas",
    "JetBrains Mono",
    "SFMono-Regular",
    "Menlo",
    "Courier New",
)

_DESKTOP_DIR = Path(__file__).resolve().parent
_CHEVRON_DOWN_URL = (_DESKTOP_DIR / "chevron_down.svg").as_posix()
_CHEVRON_UP_URL = (_DESKTOP_DIR / "chevron_up.svg").as_posix()
_CHECK_WHITE_URL = (_DESKTOP_DIR / "check_white.svg").as_posix()

_STATUS_PALETTE: dict[str, tuple[str, str]] = {
    # tone -> (foreground, soft_background)
    "ok": ("#15803D", "#ECFDF5"),
    "info": ("#1D4ED8", "#EFF6FF"),
    "warn": ("#B45309", "#FFFBEB"),
    "danger": ("#B91C1C", "#FEF2F2"),
    "muted": ("#475569", "#F1F5F9"),
}

APP_STYLESHEET = (
    """
QWidget {
    color: #0F172A;
    font-family: "Microsoft YaHei UI", "Segoe UI", "PingFang SC", "Noto Sans SC", "Noto Sans CJK SC", sans-serif;
    font-size: 13px;
}
QMainWindow, QDialog {
    background-color: #F3F5F8;
}
QToolTip {
    background-color: #0F172A;
    color: #F8FAFC;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 6px 9px;
    font-size: 12px;
}
QMenu {
    background-color: #FFFFFF;
    color: #0F172A;
    border: 1px solid #CBD5E1;
    border-radius: 8px;
    padding: 4px;
}
QMenu::item {
    padding: 6px 14px;
    border-radius: 5px;
}
QMenu::item:selected {
    background-color: #EFF6FF;
    color: #1D4ED8;
}
QMenu::separator {
    height: 1px;
    background-color: #E2E8F0;
    margin: 4px 6px;
}

/* === Top Bar & Left Navigation Rail === */
QWidget#TopBar {
    background-color: #FFFFFF;
    border-bottom: 1px solid #E2E8F0;
}
QFrame#TopBarDivider {
    background-color: #E2E8F0;
    max-width: 1px;
    min-width: 1px;
}
QWidget#NavRail {
    background-color: #0E131D;
    border-right: 1px solid #1C2536;
}
QWidget#NavBrand {
    background-color: transparent;
    border-bottom: 1px solid #1C2536;
}
QLabel#NavBrandTitle {
    color: #F8FAFC;
    font-size: 14px;
    font-weight: 700;
}
QLabel#NavBrandSub {
    color: #94A3B8;
    font-size: 11px;
    font-weight: 500;
}
QLabel#NavSectionLabel {
    color: #64748B;
    font-size: 11px;
    font-weight: 600;
    padding: 8px 10px 3px 10px;
}
QPushButton#NavBtn {
    background-color: transparent;
    color: #CBD5E1;
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 8px 11px;
    text-align: left;
    font-size: 13px;
    font-weight: 500;
    min-height: 20px;
}
QPushButton#NavBtn:hover {
    background-color: #172031;
    color: #F8FAFC;
}
QPushButton#NavBtn:focus {
    border: 1px solid #60A5FA;
    outline: none;
}
QPushButton#NavBtn[active="true"] {
    background-color: #2356D8;
    color: #FFFFFF;
    border: 1px solid #3B82F6;
    font-weight: 600;
}
QPushButton#NavBtn[active="true"]:hover {
    background-color: #1B46B5;
}
QPushButton#NavBtn[spaceEntry="collab"] {
    background-color: #131D30;
    border: 1px solid #1E2E4D;
    color: #E2E8F0;
    font-weight: 600;
}
QPushButton#NavBtn[spaceEntry="collab"]:hover {
    background-color: #1B2A45;
    border-color: #3B82F6;
    color: #FFFFFF;
}
QPushButton#NavBtn[spaceEntry="native"] {
    background-color: #18142B;
    border: 1px solid #2D2354;
    color: #E9E2FF;
    font-weight: 600;
}
QPushButton#NavBtn[spaceEntry="native"]:hover {
    background-color: #231C40;
    border-color: #7C3AED;
    color: #FFFFFF;
}

/* === V2 Mutually Exclusive Reading Spaces & Drawers === */
QWidget#DirPane {
    background-color: #F5F7FA;
    border-right: 1px solid #E3E8F0;
}
QWidget#NativeDirPane {
    background-color: #F7F6FC;
    border-right: 1px solid #E4E0F5;
}
QWidget#DirReturnBar {
    background-color: transparent;
    border-bottom: 1px solid #E3E8F0;
}
QWidget#NativeDirReturnBar {
    background-color: transparent;
    border-bottom: 1px solid #E4E0F5;
}
QPushButton#BtnReturn {
    background-color: #FFFFFF;
    color: #1E293B;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 600;
    min-height: 18px;
}
QPushButton#BtnReturn:hover {
    background-color: #EEF4FF;
    border-color: #93C5FD;
    color: #1D4ED8;
}
QPushButton#BtnReturn:focus {
    border: 1.5px solid #2356D8;
    outline: none;
}
QPushButton#BtnReturnNative {
    background-color: #FFFFFF;
    color: #4C1D95;
    border: 1px solid #DDD6FE;
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 600;
    min-height: 18px;
}
QPushButton#BtnReturnNative:hover {
    background-color: #F5F3FF;
    border-color: #A78BFA;
    color: #3B0764;
}
QPushButton#BtnReturnNative:focus {
    border: 1.5px solid #5B3FD1;
    outline: none;
}
QPushButton[variant="native_subtle"] {
    background-color: #F5F3FF;
    color: #5B3FD1;
    border: 1px solid #DDD6FE;
    font-weight: 600;
}
QPushButton[variant="native_subtle"]:hover {
    background-color: #EDE9FE;
    border-color: #C4B5FD;
    color: #4C1D95;
}
QPushButton[variant="seg"] {
    background-color: #EEF2F7;
    color: #475569;
    border: 1px solid #E2E8F0;
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 12px;
    font-weight: 500;
    min-height: 18px;
}
QPushButton[variant="seg"]:hover {
    background-color: #E2E8F0;
    color: #0F172A;
}
QPushButton[variant="seg"][selected="true"] {
    background-color: #2356D8;
    color: #FFFFFF;
    border-color: #1B46B5;
    font-weight: 600;
}
QPushButton[variant="seg_native"] {
    background-color: #EFEBF9;
    color: #4C1D95;
    border: 1px solid #DDD6FE;
    border-radius: 6px;
    padding: 4px 9px;
    font-size: 12px;
    font-weight: 500;
    min-height: 18px;
}
QPushButton[variant="seg_native"]:hover {
    background-color: #E4DCFA;
}
QPushButton[variant="seg_native"][selected="true"] {
    background-color: #5B3FD1;
    color: #FFFFFF;
    border-color: #4C1D95;
    font-weight: 600;
}
QPushButton[compact="true"] {
    padding: 4px 8px;
    min-width: 24px;
}
QPushButton#ProjectScopeTrigger {
    background-color: #FFFFFF;
    color: #1E293B;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    padding: 4px 28px 4px 10px;
    text-align: left;
    font-weight: 500;
    min-height: 22px;
}
QPushButton#ProjectScopeTrigger:hover {
    border-color: #94A3B8;
    background-color: #F8FAFC;
}
QPushButton#ProjectScopeTrigger[filtered="true"] {
    background-color: #EFF6FF;
    border-color: #93C5FD;
    color: #1E40AF;
    font-weight: 600;
}
QPushButton#ProjectScopeTrigger[tone="native"][filtered="true"] {
    background-color: #F5F3FF;
    border-color: #C4B5FD;
    color: #4C1D95;
    font-weight: 600;
}
QFrame#ProjectScopePopover {
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 10px;
}
QFrame#ProjectScopeNoticeBar {
    background-color: #FFFBEB;
    border-bottom: 1px solid #FDE68A;
}
QFrame#ProjectScopeNoticeBar[tone="info"] {
    background-color: #EFF6FF;
    border-bottom: 1px solid #BFDBFE;
}
QFrame#DirBatchBar {
    background-color: #EFF6FF;
    border-top: 1px solid #BFDBFE;
}
QFrame#DirBatchBar[tone="native"] {
    background-color: #F5F3FF;
    border-top: 1px solid #DDD6FE;
}
QLabel#DirBatchCount {
    color: #0F172A;
    font-size: 12px;
    font-weight: 600;
}
QLabel#DirBatchCount[cross_page="true"] {
    color: #B45309;
    font-size: 12px;
    font-weight: 700;
}
QFrame#DirBatchBar QPushButton {
    padding: 3px 6px;
    min-height: 24px;
    font-size: 12px;
}
QFrame#DirPagerBar {
    background-color: #F8FAFC;
    border-top: 1px solid #E2E8F0;
}
QFrame#DirPagerBar QPushButton {
    padding: 2px 5px;
    min-height: 24px;
    font-size: 12px;
}
QLabel#ProjectChip {
    background-color: #F1F5F9;
    border: 1px solid #E2E8F0;
    border-radius: 5px;
    color: #334155;
    padding: 1px 6px;
    font-size: 11px;
    font-weight: 500;
}
QLabel#ProjectChipMulti {
    background-color: #EEF2FF;
    border: 1px solid #C7D2FE;
    border-radius: 5px;
    color: #3730A3;
    padding: 1px 6px;
    font-size: 11px;
    font-weight: 600;
}
QWidget#ReadingStage {
    background-color: #FFFFFF;
}
QWidget#StageHeader {
    background-color: #FFFFFF;
    border-bottom: 1px solid #E3E8F0;
}
QFrame#IsolationStrip {
    background-color: #F5F3FF;
    border-bottom: 1px solid #DDD6FE;
}
QLabel#IsolationStripText {
    color: #4C1D95;
    font-size: 12px;
    font-weight: 600;
}
QFrame#CapStrip {
    background-color: #FAF9FF;
    border-bottom: 1px solid #EAE5FA;
}
QFrame#SearchBarStrip {
    background-color: #F8FAFC;
    border-bottom: 1px solid #E3E8F0;
}
QFrame#PagerBar {
    background-color: #F8FAFC;
    border-top: 1px solid #E3E8F0;
}
QPushButton#ContinuityPill {
    background-color: #2356D8;
    color: #FFFFFF;
    border: 1px solid #1B46B5;
    border-radius: 15px;
    padding: 6px 14px;
    font-size: 12px;
    font-weight: 600;
}
QPushButton#ContinuityPill:hover {
    background-color: #1B46B5;
}
QPushButton#ContinuityPillNative {
    background-color: #5B3FD1;
    color: #FFFFFF;
    border: 1px solid #4C1D95;
    border-radius: 15px;
    padding: 6px 14px;
    font-size: 12px;
    font-weight: 600;
}
QPushButton#ContinuityPillNative:hover {
    background-color: #4C1D95;
}
QWidget#DrawerScrim {
    background-color: rgba(15, 23, 42, 64);
}
QFrame#InspectorDrawer {
    background-color: #F5F7FA;
    border-left: 1px solid #CBD5E1;
}
QFrame#NativeInspectorDrawer {
    background-color: #F7F6FC;
    border-left: 1px solid #DDD6FE;
}
QFrame#DangerZone {
    background-color: #FFF8F8;
    border: 1px solid #FECDD3;
    border-radius: 9px;
}
QFrame#UserPromptCard {
    background-color: #F4F7FC;
    border: 1px solid #DBE6F5;
    border-left: 3px solid #2356D8;
    border-radius: 8px;
}
QFrame#ThinkingCard {
    background-color: #FAF8FF;
    border: 1px solid #E6E0FA;
    border-radius: 8px;
}
QFrame#ToolCard {
    background-color: #F8FAFC;
    border: 1px solid #E2E8F0;
    border-radius: 8px;
}
QFrame#AssistantTurnCard {
    background-color: #FFFFFF;
    border: 1px solid #EDF2F7;
    border-radius: 9px;
}
QFrame#BoundaryStateCard {
    background-color: #F8FAFC;
    border: 1px solid #E2E8F0;
    border-radius: 12px;
}
QFrame#BoundaryStateShield {
    background-color: #FAF8FF;
    border: 1px solid #DDD6FE;
    border-radius: 12px;
}
QFrame#BoundaryStateError {
    background-color: #FFF8F8;
    border: 1px solid #FECDD3;
    border-radius: 12px;
}
QLabel#StatusPillNative {
    background-color: #F5F3FF;
    color: #5B3FD1;
    border: 1px solid #DDD6FE;
    border-radius: 11px;
    padding: 2px 10px;
    font-weight: 600;
    font-size: 12px;
}
QLabel#UrgentBadge {
    background-color: #FEF3C7;
    color: #B45309;
    border: 1px solid #FCD34D;
    border-radius: 9px;
    padding: 1px 6px;
    font-weight: 700;
    font-size: 11px;
}
QLabel#ReadingBody {
    color: #1E293B;
    font-size: 14px;
}
QPlainTextEdit#PlainHighlightBody {
    background-color: transparent;
    color: #1E293B;
    border: none;
    padding: 0px;
    font-size: 14px;
}
QPlainTextEdit#PlainHighlightBody:focus {
    border: none;
}
QLabel#NewDividerLabel {
    color: #2356D8;
    font-size: 11px;
    font-weight: 600;
}
QLabel#DateDividerLabel {
    color: #64748B;
    background-color: #F1F5F9;
    border: 1px solid #E2E8F0;
    border-radius: 10px;
    padding: 2px 10px;
    font-size: 11px;
    font-weight: 600;
}

/* === Surfaces & Cards === */
QFrame#Card, QFrame#CardPeer, QFrame#ToolbarCard {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 10px;
}
QFrame#CardPeer {
    border-radius: 9px;
}
QFrame#CardSelf {
    background-color: #EFF6FF;
    border: 1px solid #BFDBFE;
    border-radius: 9px;
}
QFrame#MessageReplyQuote {
    background-color: #F8FAFC;
    border-left: 3px solid #93C5FD;
    border-radius: 4px;
}
QGroupBox {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 10px;
    margin-top: 22px;
    padding: 12px 14px 12px 14px;
    font-weight: 600;
    color: #1E293B;
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 4px;
    top: 2px;
    padding: 0 2px;
    background-color: transparent;
    color: #334155;
    font-size: 12px;
    font-weight: 700;
}

/* === Buttons === */
QPushButton {
    background-color: #FFFFFF;
    color: #1E293B;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    padding: 6px 13px;
    font-weight: 500;
    min-height: 18px;
}
QPushButton:hover {
    background-color: #F8FAFC;
    border-color: #94A3B8;
    color: #0F172A;
}
QPushButton:pressed {
    background-color: #EEF2F7;
    border-color: #64748B;
}
QPushButton:focus {
    border: 1.5px solid #2563EB;
    outline: none;
}
QPushButton[variant="primary"] {
    background-color: #1E50C8;
    color: #FFFFFF;
    border: 1px solid #1842A8;
    font-weight: 600;
}
QPushButton[variant="primary"]:hover {
    background-color: #1842A8;
    border-color: #13368C;
    color: #FFFFFF;
}
QPushButton[variant="primary"]:pressed {
    background-color: #13368C;
}
QPushButton[variant="primary"]:focus {
    border: 1.5px solid #93C5FD;
    outline: none;
}
QPushButton[variant="subtle"] {
    background-color: #EFF6FF;
    color: #1D4ED8;
    border: 1px solid #BFDBFE;
    font-weight: 600;
}
QPushButton[variant="subtle"]:hover {
    background-color: #DBEAFE;
    border-color: #93C5FD;
    color: #1E40AF;
}
QPushButton[variant="subtle"]:pressed {
    background-color: #BFDBFE;
}
QPushButton[variant="danger"] {
    background-color: #FEF2F2;
    color: #B91C1C;
    border: 1px solid #FECACA;
    font-weight: 500;
}
QPushButton[variant="danger"]:hover {
    background-color: #FEE2E2;
    border-color: #F87171;
    color: #991B1B;
}
QPushButton[variant="danger"]:pressed {
    background-color: #FECACA;
}
QPushButton[variant="danger"]:focus {
    border: 1.5px solid #DC2626;
    outline: none;
}
QPushButton:disabled,
QPushButton[variant="primary"]:disabled,
QPushButton[variant="subtle"]:disabled,
QPushButton[variant="danger"]:disabled {
    color: #94A3B8;
    background-color: #F1F5F9;
    border: 1px solid #E2E8F0;
    font-weight: 500;
}

/* === Inputs, Combos, SpinBoxes === */
QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QSpinBox {
    background-color: #FFFFFF;
    color: #0F172A;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    padding: 6px 10px;
    selection-background-color: #BFDBFE;
    selection-color: #0F172A;
}
QLineEdit {
    min-height: 20px;
}
QLineEdit:hover, QPlainTextEdit:hover, QTextEdit:hover, QComboBox:hover, QSpinBox:hover {
    border-color: #94A3B8;
}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QComboBox:focus, QSpinBox:focus {
    border: 1.5px solid #2563EB;
}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QPlainTextEdit:disabled, QTextEdit:disabled {
    background-color: #F8FAFC;
    color: #94A3B8;
    border-color: #E2E8F0;
}
QLineEdit[readOnly="true"], QPlainTextEdit[readOnly="true"] {
    background-color: #F8FAFC;
    color: #1E293B;
    border-color: #E2E8F0;
}
QLineEdit[mono="true"], QPlainTextEdit[mono="true"], QLabel[mono="true"] {
    font-family: "Cascadia Mono", "Consolas", "JetBrains Mono", "Courier New", monospace;
    font-size: 12px;
}
QComboBox {
    padding-right: 32px;
    min-height: 20px;
}
QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 30px;
    border: none;
    border-top-right-radius: 7px;
    border-bottom-right-radius: 7px;
}
QComboBox::down-arrow {
    image: url("__CHEVRON_DOWN__");
    width: 14px;
    height: 14px;
}
QComboBox QAbstractItemView {
    background-color: #FFFFFF;
    color: #0F172A;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    padding: 4px;
    selection-background-color: #EBF2FF;
    selection-color: #1E3A8A;
    outline: 0;
}
QComboBox QAbstractItemView::item {
    min-height: 26px;
    padding: 4px 8px;
    border-radius: 4px;
}
QSpinBox {
    padding-right: 26px;
    min-height: 20px;
}
QSpinBox::up-button {
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 24px;
    border-left: 1px solid #E2E8F0;
    border-bottom: 1px solid #E2E8F0;
    border-top-right-radius: 6px;
    background-color: #F8FAFC;
}
QSpinBox::down-button {
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 24px;
    border-left: 1px solid #E2E8F0;
    border-bottom-right-radius: 6px;
    background-color: #F8FAFC;
}
QSpinBox::up-button:hover, QSpinBox::down-button:hover {
    background-color: #EBF2FF;
}
QSpinBox::up-button:pressed, QSpinBox::down-button:pressed {
    background-color: #DBEAFE;
}
QSpinBox::up-arrow {
    image: url("__CHEVRON_UP__");
    width: 11px;
    height: 11px;
}
QSpinBox::down-arrow {
    image: url("__CHEVRON_DOWN__");
    width: 11px;
    height: 11px;
}

/* === CheckBox & RadioButton === */
QCheckBox, QRadioButton {
    spacing: 8px;
    color: #1E293B;
    padding: 2px 2px;
}
QCheckBox:disabled, QRadioButton:disabled {
    color: #94A3B8;
}
QCheckBox:focus, QRadioButton:focus {
    outline: none;
    color: #0F172A;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border-radius: 4px;
    border: 1.5px solid #94A3B8;
    background-color: #FFFFFF;
}
QCheckBox::indicator:hover {
    border-color: #1E50C8;
}
QCheckBox:focus::indicator {
    border-color: #2563EB;
}
QCheckBox::indicator:checked {
    background-color: #1E50C8;
    border-color: #1E50C8;
    image: url("__CHECK_WHITE__");
}
QCheckBox::indicator:checked:hover {
    background-color: #1842A8;
    border-color: #1842A8;
}
QCheckBox::indicator:disabled {
    background-color: #F1F5F9;
    border-color: #CBD5E1;
}
QRadioButton::indicator {
    width: 16px;
    height: 16px;
    border-radius: 8px;
    border: 1.5px solid #94A3B8;
    background-color: #FFFFFF;
}
QRadioButton::indicator:hover {
    border-color: #1E50C8;
}
QRadioButton:focus::indicator {
    border-color: #2563EB;
}
QRadioButton::indicator:checked {
    border: 5px solid #1E50C8;
    background-color: #FFFFFF;
}
QRadioButton::indicator:disabled {
    background-color: #F1F5F9;
    border-color: #CBD5E1;
}

/* === Tables & Lists === */
QTableWidget, QListWidget {
    background-color: #FFFFFF;
    alternate-background-color: #F9FAFC;
    border: 1px solid #E2E8F0;
    border-radius: 10px;
    gridline-color: #F1F5F9;
    selection-background-color: #EBF2FF;
    selection-color: #0F172A;
    outline: 0;
}
QTableWidget:focus, QListWidget:focus {
    border: 1.5px solid #2563EB;
}
QTableWidget::item {
    padding: 6px 10px;
    border-bottom: 1px solid #F1F5F9;
}
QTableWidget::item:hover {
    background-color: #F1F5F9;
}
QTableWidget::item:selected {
    background-color: #EBF2FF;
    color: #0F172A;
}
QListWidget::item {
    padding: 8px 10px;
    border-bottom: 1px solid #F1F5F9;
    border-radius: 7px;
    margin: 2px 4px;
    color: #1E293B;
}
QListWidget::item:hover {
    background-color: #F8FAFC;
}
QListWidget::item:selected {
    background-color: #EBF2FF;
    color: #1E40AF;
    font-weight: 600;
}
QHeaderView::section {
    background-color: #F8FAFC;
    color: #475569;
    font-weight: 600;
    font-size: 12px;
    border: none;
    border-bottom: 1px solid #E2E8F0;
    border-right: 1px solid #EEF2F7;
    padding: 8px 10px;
    text-align: left;
}
QHeaderView::section:last {
    border-right: none;
}

/* === Splitters & ScrollAreas === */
QSplitter::handle {
    background-color: #E2E8F0;
}
QSplitter::handle:hover {
    background-color: #93C5FD;
}
QSplitter::handle:horizontal {
    width: 1px;
}
QSplitter::handle:vertical {
    height: 1px;
}
QScrollArea {
    border: none;
    background-color: transparent;
}
QScrollArea > QWidget > QWidget {
    background-color: transparent;
}
QScrollBar:vertical {
    background: transparent;
    width: 9px;
    margin: 2px 1px;
}
QScrollBar::handle:vertical {
    background: #CBD5E1;
    border-radius: 4px;
    min-height: 28px;
}
QScrollBar::handle:vertical:hover {
    background: #94A3B8;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: none;
    height: 0px;
}
QScrollBar:horizontal {
    background: transparent;
    height: 9px;
    margin: 1px 2px;
}
QScrollBar::handle:horizontal {
    background: #CBD5E1;
    border-radius: 4px;
    min-width: 28px;
}
QScrollBar::handle:horizontal:hover {
    background: #94A3B8;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
    background: none;
    width: 0px;
}

/* === Typography & Semantic Pills/Banners === */
QLabel#PageTitle {
    font-size: 16px;
    font-weight: 700;
    color: #0F172A;
}
QLabel#SectionTitle {
    font-size: 14px;
    font-weight: 700;
    color: #0F172A;
}
QLabel#Muted {
    color: #526071;
    font-size: 12px;
}
QLabel#MessageSender {
    color: #0F172A;
    font-size: 13px;
    font-weight: 600;
}
QLabel#MessageMeta {
    color: #526071;
    font-size: 11px;
}
QLabel#StatusPillOk {
    background-color: #ECFDF5;
    color: #15803D;
    border: 1px solid #A7F3D0;
    border-radius: 11px;
    padding: 2px 10px;
    font-weight: 600;
    font-size: 12px;
}
QLabel#StatusPillWarn {
    background-color: #FFFBEB;
    color: #B45309;
    border: 1px solid #FDE68A;
    border-radius: 11px;
    padding: 2px 10px;
    font-weight: 600;
    font-size: 12px;
}
QLabel#StatusPillInfo {
    background-color: #EFF6FF;
    color: #1D4ED8;
    border: 1px solid #BFDBFE;
    border-radius: 11px;
    padding: 2px 10px;
    font-weight: 600;
    font-size: 12px;
}
QLabel#StatusPillDanger {
    background-color: #FEF2F2;
    color: #B91C1C;
    border: 1px solid #FECACA;
    border-radius: 11px;
    padding: 2px 10px;
    font-weight: 600;
    font-size: 12px;
}
QLabel#StatusPillNeutral {
    background-color: #F1F5F9;
    color: #475569;
    border: 1px solid #CBD5E1;
    border-radius: 11px;
    padding: 2px 10px;
    font-weight: 600;
    font-size: 12px;
}
QLabel#WarningBanner {
    background-color: #FFFBEB;
    color: #92400E;
    border: 1px solid #FCD34D;
    border-radius: 8px;
    padding: 9px 13px;
    font-weight: 500;
}
QLabel#DangerBanner {
    background-color: #FEF2F2;
    color: #991B1B;
    border: 1px solid #FCA5A5;
    border-radius: 8px;
    padding: 9px 13px;
    font-weight: 600;
}

/* === Tabs === */
QTabWidget::pane {
    border: 1px solid #E2E8F0;
    border-radius: 9px;
    background-color: #FFFFFF;
    top: -1px;
}
QTabBar::tab {
    background-color: #EEF2F7;
    color: #475569;
    border: 1px solid #E2E8F0;
    border-bottom: none;
    border-top-left-radius: 7px;
    border-top-right-radius: 7px;
    padding: 7px 15px;
    margin-right: 4px;
    font-weight: 500;
}
QTabBar::tab:hover:!selected {
    background-color: #E2E8F0;
    color: #0F172A;
}
QTabBar::tab:selected {
    background-color: #FFFFFF;
    color: #0F172A;
    font-weight: 600;
    border-color: #CBD5E1;
}
QTabBar::tab:focus {
    border-color: #2563EB;
    outline: none;
}
""".replace("__CHEVRON_DOWN__", _CHEVRON_DOWN_URL)
    .replace("__CHEVRON_UP__", _CHEVRON_UP_URL)
    .replace("__CHECK_WHITE__", _CHECK_WHITE_URL)
)


def make_ui_font(*, point_size: float = 9.75, bold: bool = False) -> QFont:
    """Build the unified CJK + Latin UI font."""
    font = QFont()
    font.setFamilies(list(UI_FONT_FAMILIES))
    font.setPointSizeF(point_size)
    if bold:
        font.setWeight(QFont.Weight.DemiBold)
    return font


def make_mono_font(*, point_size: float = 9.0) -> QFont:
    """Build a crisp monospace font for IDs, JSON, paths, tokens, and CLI commands."""
    font = QFont()
    font.setFamilies(list(MONO_FONT_FAMILIES))
    font.setPointSizeF(point_size)
    return font


def apply_app_theme(app: QApplication) -> None:
    """Apply the unified desktop font, window icon, and stylesheet to QApplication."""
    app.setFont(make_ui_font())
    app.setWindowIcon(build_app_icon())
    app.setStyleSheet(APP_STYLESHEET)


def apply_mono_style(widget: QWidget, *, read_only: bool | None = None) -> None:
    """Mark a widget for monospace technical rendering (IDs, JSON, commands, tokens)."""
    widget.setProperty("mono", "true")
    widget.setFont(make_mono_font())
    if read_only is not None:
        widget.setProperty("readOnly", "true" if read_only else "false")


def plain_label(
    text: str = "",
    *,
    object_name: str | None = None,
    word_wrap: bool = False,
    selectable: bool = False,
) -> QLabel:
    """Create a QLabel locked to Qt.TextFormat.PlainText to prevent Qt RichText/HTML injection."""
    lbl = QLabel()
    lbl.setTextFormat(Qt.TextFormat.PlainText)
    lbl.setText(text)
    if object_name:
        lbl.setObjectName(object_name)
    lbl.setWordWrap(word_wrap)
    if word_wrap:
        lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    if selectable:
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    if object_name and object_name.startswith("StatusPill"):
        lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    return lbl


class ElidedLabel(QLabel):
    """PlainText QLabel that renders full text when space allows and elides with `…` when constrained."""

    def __init__(
        self,
        text: str = "",
        *,
        object_name: str | None = None,
        elide_mode: Qt.TextElideMode = Qt.TextElideMode.ElideRight,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self._full_text = text
        self._elide_mode = elide_mode
        if object_name:
            self.setObjectName(object_name)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        super().setText(text)

    def fullText(self) -> str:
        return self._full_text

    def setText(self, text: str) -> None:
        self._full_text = text
        self._update_elided_text()
        self.updateGeometry()

    def sizeHint(self) -> QSize:
        fm = self.fontMetrics()
        m = self.contentsMargins()
        w = fm.horizontalAdvance(self._full_text) + m.left() + m.right() + 2
        h = max(super().sizeHint().height(), fm.height() + m.top() + m.bottom())
        return QSize(w, h)

    def minimumSizeHint(self) -> QSize:
        fm = self.fontMetrics()
        m = self.contentsMargins()
        min_w = min(
            fm.horizontalAdvance("…") + m.left() + m.right() + 4,
            self.sizeHint().width(),
        )
        min_h = max(
            super().minimumSizeHint().height(), fm.height() + m.top() + m.bottom()
        )
        return QSize(min_w, min_h)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._update_elided_text()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
            QEvent.Type.ContentsRectChange,
        ):
            self._update_elided_text()

    def _update_elided_text(self) -> None:
        avail = max(0, self.contentsRect().width())
        if avail <= 0:
            super().setText(self._full_text)
            return
        elided = self.fontMetrics().elidedText(self._full_text, self._elide_mode, avail)
        super().setText(elided)


def style_table(table: QTableWidget) -> None:
    """Apply consistent desktop table ergonomics with keyboard focus, elide, and clean density."""
    table.verticalHeader().setVisible(False)
    table.verticalHeader().setDefaultSectionSize(38)
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.setWordWrap(False)
    table.setTextElideMode(Qt.TextElideMode.ElideRight)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    hdr = table.horizontalHeader()
    hdr.setHighlightSections(False)
    hdr.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    hdr.setMinimumSectionSize(54)


def configure_table_columns(
    table: QTableWidget,
    specs: Sequence[tuple[str, int | None]],
    *,
    stretch_last: bool = False,
) -> None:
    """Apply bounded column resize policies so long names elide cleanly without pushing other columns off-screen.

    Each spec is `(mode, width)` where `mode` is one of:
    - `"interactive"`: user-resizable with initial `width`
    - `"contents"`: ResizeToContents (for short badges/timestamps/counters)
    - `"fixed"`: Fixed with `width`
    - `"stretch"`: Stretch to fill remaining viewport width
    """
    hdr = table.horizontalHeader()
    hdr.setStretchLastSection(stretch_last)
    for col, (mode, width) in enumerate(specs):
        if mode == "interactive":
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            if width is not None:
                table.setColumnWidth(col, width)
        elif mode == "contents":
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        elif mode == "fixed":
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
            if width is not None:
                table.setColumnWidth(col, width)
        elif mode == "stretch":
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        else:
            raise ValueError(f"Unknown column resize mode: {mode}")


def make_table_item(
    text: str,
    *,
    tooltip: str | None = None,
    mono: bool = False,
    align: Qt.AlignmentFlag | None = None,
    muted: bool = False,
) -> QTableWidgetItem:
    """Create a table item with automatic hover tooltip for long values and optional monospace styling."""
    item = QTableWidgetItem(text)
    if tooltip is not None:
        item.setToolTip(tooltip)
    elif len(text) >= 16:
        item.setToolTip(text)
    if mono:
        item.setFont(make_mono_font())
    if muted:
        item.setForeground(QBrush(QColor("#526071")))
    if align is not None:
        item.setTextAlignment(align)
    return item


def make_status_item(
    text: str,
    tone: str,
    *,
    tooltip: str | None = None,
    align: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignCenter,
) -> QTableWidgetItem:
    """Create a table item preserving exact text while applying high-contrast semantic tone."""
    item = QTableWidgetItem(text)
    fg, bg = _STATUS_PALETTE.get(tone, _STATUS_PALETTE["muted"])
    item.setForeground(QBrush(QColor(fg)))
    item.setBackground(QBrush(QColor(bg)))
    font = make_ui_font(point_size=9.25, bold=True)
    item.setFont(font)
    item.setTextAlignment(align)
    if tooltip is not None:
        item.setToolTip(tooltip)
    elif len(text) >= 12:
        item.setToolTip(text)
    return item


class FlowLayout(QLayout):
    """Responsive wrapping layout for dense toolbars so action buttons never clip on narrow/scaled windows."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        margin: int = 0,
        h_spacing: int = 8,
        v_spacing: int = 6,
    ) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._h_space = h_spacing
        self._v_space = v_spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def __del__(self) -> None:
        while self.count():
            self.takeAt(0)

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def horizontalSpacing(self) -> int:
        if self._h_space >= 0:
            return self._h_space
        return self._smart_spacing(QStyle.PixelMetric.PM_LayoutHorizontalSpacing)

    def verticalSpacing(self) -> int:
        if self._v_space >= 0:
            return self._v_space
        return self._smart_spacing(QStyle.PixelMetric.PM_LayoutVerticalSpacing)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            w = item.widget()
            if w is not None and w.isHidden():
                continue
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        size += QSize(m.left() + m.right(), m.top() + m.bottom())
        return size

    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        m = self.contentsMargins()
        effective = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x = effective.x()
        y = effective.y()
        line_height = 0
        h_space = self.horizontalSpacing()
        v_space = self.verticalSpacing()

        row_items: list[tuple[QLayoutItem, int, int]] = []

        def _flush_row(row_y: int, row_h: int) -> None:
            if test_only:
                return
            for it, ix, iw in row_items:
                ih = it.sizeHint().height()
                iy = row_y + max(0, (row_h - ih) // 2)
                it.setGeometry(QRect(QPoint(ix, iy), QSize(iw, ih)))

        for item in self._items:
            w = item.widget()
            if w is not None and w.isHidden():
                continue
            hint = item.sizeHint()
            next_x = x + hint.width()
            if row_items and next_x > effective.right() + 1:
                _flush_row(y, line_height)
                row_items.clear()
                x = effective.x()
                y += line_height + v_space
                line_height = 0
                next_x = x + hint.width()
            row_items.append((item, x, hint.width()))
            x = next_x + h_space
            line_height = max(line_height, hint.height())

        if row_items:
            _flush_row(y, line_height)
        return y + line_height - rect.y() + m.bottom()

    def _smart_spacing(self, pm: QStyle.PixelMetric) -> int:
        parent = self.parent()
        if isinstance(parent, QWidget):
            return parent.style().pixelMetric(pm, None, parent)
        return 6


def format_ts_ms(ts_ms: int | None, *, time_only: bool = False) -> str:
    if not ts_ms:
        return "-"
    try:
        dt = datetime.fromtimestamp(ts_ms / 1000.0)
        return dt.strftime("%H:%M:%S" if time_only else "%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts_ms)


__all__ = [
    "APP_STYLESHEET",
    "MONO_FONT_FAMILIES",
    "UI_FONT_FAMILIES",
    "ElidedLabel",
    "FlowLayout",
    "apply_app_theme",
    "apply_mono_style",
    "build_app_icon",
    "configure_table_columns",
    "format_ts_ms",
    "make_mono_font",
    "make_status_item",
    "make_table_item",
    "make_ui_font",
    "plain_label",
    "style_table",
]
