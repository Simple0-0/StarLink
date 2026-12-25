"""Modern polished native Qt6 stylesheet, table styling helper, programmatic vector icon, and PlainText guards."""

from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QBrush, QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QAbstractItemView, QLabel, QTableWidget

APP_STYLESHEET = """
QMainWindow, QDialog {
    background-color: #F4F7FB;
    color: #0F172A;
    font-family: "Segoe UI", "Microsoft YaHei UI", "PingFang SC", sans-serif;
    font-size: 13px;
}
QWidget#TopBar {
    background-color: #FFFFFF;
    border-bottom: 1px solid #E2E8F0;
}
QWidget#NavRail {
    background-color: #0F172A;
    border-right: 1px solid #1E293B;
}
QPushButton#NavBtn {
    background-color: transparent;
    color: #CBD5E1;
    border: none;
    border-radius: 8px;
    padding: 10px 14px;
    text-align: left;
    font-size: 13px;
    font-weight: 500;
}
QPushButton#NavBtn:hover {
    background-color: #1E293B;
    color: #F8FAFC;
}
QPushButton#NavBtn[active="true"] {
    background-color: #2563EB;
    color: #FFFFFF;
    font-weight: 600;
}
QFrame#Card, QFrame#CardPeer {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 10px;
}
QFrame#CardSelf {
    background-color: #EFF6FF;
    border: 1px solid #BFDBFE;
    border-radius: 10px;
}
QGroupBox {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 10px;
    margin-top: 16px;
    padding: 16px 14px 14px 14px;
    font-weight: 600;
    color: #1E293B;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 14px;
    padding: 0 8px;
    background-color: #FFFFFF;
    color: #1E293B;
}
QPushButton {
    background-color: #FFFFFF;
    color: #1E293B;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    padding: 7px 14px;
    font-weight: 500;
    min-height: 18px;
}
QPushButton:hover {
    background-color: #F1F5F9;
    border-color: #94A3B8;
}
QPushButton:pressed {
    background-color: #E2E8F0;
}
QPushButton:disabled {
    color: #94A3B8;
    background-color: #F8FAFC;
    border-color: #E2E8F0;
}
QPushButton[variant="primary"] {
    background-color: #2563EB;
    color: #FFFFFF;
    border: 1px solid #1D4ED8;
    font-weight: 600;
}
QPushButton[variant="primary"]:hover {
    background-color: #1D4ED8;
}
QPushButton[variant="primary"]:pressed {
    background-color: #1E40AF;
}
QPushButton[variant="danger"] {
    background-color: #FEF2F2;
    color: #DC2626;
    border: 1px solid #FECACA;
}
QPushButton[variant="danger"]:hover {
    background-color: #FEE2E2;
    border-color: #FCA5A5;
}
QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QSpinBox {
    background-color: #FFFFFF;
    color: #0F172A;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    padding: 6px 10px;
    selection-background-color: #BFDBFE;
    selection-color: #0F172A;
}
QLineEdit:hover, QPlainTextEdit:hover, QComboBox:hover, QSpinBox:hover {
    border-color: #94A3B8;
}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus {
    border: 1.5px solid #2563EB;
}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QPlainTextEdit:disabled {
    background-color: #F8FAFC;
    color: #94A3B8;
}
QComboBox::drop-down {
    border: none;
    width: 24px;
}
QComboBox QAbstractItemView {
    background-color: #FFFFFF;
    color: #0F172A;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    padding: 4px;
    selection-background-color: #DBEAFE;
    selection-color: #1E3A8A;
    outline: 0;
}
QCheckBox {
    spacing: 8px;
    color: #1E293B;
}
QTableWidget, QListWidget {
    background-color: #FFFFFF;
    alternate-background-color: #F8FAFC;
    border: 1px solid #E2E8F0;
    border-radius: 10px;
    gridline-color: #F1F5F9;
    selection-background-color: #DBEAFE;
    selection-color: #0F172A;
    outline: 0;
}
QTableWidget::item, QListWidget::item {
    padding: 6px 8px;
}
QTableWidget::item:selected {
    background-color: #DBEAFE;
    color: #0F172A;
}
QListWidget::item {
    border-bottom: 1px solid #F1F5F9;
    border-radius: 6px;
    margin: 2px 4px;
}
QListWidget::item:selected {
    background-color: #EFF6FF;
    color: #1D4ED8;
    font-weight: 600;
}
QHeaderView::section {
    background-color: #F8FAFC;
    color: #475569;
    font-weight: 600;
    font-size: 12px;
    border: none;
    border-bottom: 1px solid #E2E8F0;
    padding: 8px 10px;
}
QSplitter::handle {
    background-color: #E2E8F0;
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
QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 2px;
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
    height: 8px;
    margin: 2px;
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
QLabel#PageTitle {
    font-size: 17px;
    font-weight: 700;
    color: #0F172A;
}
QLabel#Muted {
    color: #64748B;
    font-size: 12px;
}
QLabel#StatusPillOk {
    background-color: #DCFCE7;
    color: #166534;
    border: 1px solid #BBF7D0;
    border-radius: 11px;
    padding: 3px 10px;
    font-weight: 600;
    font-size: 12px;
}
QLabel#StatusPillWarn {
    background-color: #FEF3C7;
    color: #92400E;
    border: 1px solid #FDE68A;
    border-radius: 11px;
    padding: 3px 10px;
    font-weight: 600;
    font-size: 12px;
}
QLabel#StatusPillInfo {
    background-color: #DBEAFE;
    color: #1E40AF;
    border: 1px solid #BFDBFE;
    border-radius: 11px;
    padding: 3px 10px;
    font-weight: 600;
    font-size: 12px;
}
QLabel#WarningBanner {
    background-color: #FFFBEB;
    color: #92400E;
    border: 1px solid #FCD34D;
    border-radius: 8px;
    padding: 10px 14px;
    font-weight: 500;
}
QTabWidget::pane {
    border: 1px solid #E2E8F0;
    border-radius: 8px;
    background-color: #FFFFFF;
}
QTabBar::tab {
    background-color: #F1F5F9;
    color: #475569;
    border: 1px solid #E2E8F0;
    border-bottom: none;
    border-top-left-radius: 7px;
    border-top-right-radius: 7px;
    padding: 7px 14px;
    margin-right: 4px;
    font-weight: 500;
}
QTabBar::tab:selected {
    background-color: #FFFFFF;
    color: #0F172A;
    font-weight: 600;
}
"""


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
    if selectable:
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return lbl


def style_table(table: QTableWidget) -> None:
    """Apply consistent clean desktop table ergonomics (no row indices, generous row height, zebra rows)."""
    table.verticalHeader().setVisible(False)
    table.verticalHeader().setDefaultSectionSize(36)
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setFocusPolicy(Qt.FocusPolicy.NoFocus)


def format_ts_ms(ts_ms: int | None, *, time_only: bool = False) -> str:
    if not ts_ms:
        return "-"
    try:
        dt = datetime.fromtimestamp(ts_ms / 1000.0)
        return dt.strftime("%H:%M:%S" if time_only else "%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts_ms)


def build_app_icon() -> QIcon:
    """Render a crisp multi-node collaboration icon purely via QPainter (zero external asset files)."""
    icon = QIcon()
    for size in (32, 64):
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor("#2563EB")))
        radius = size * 0.22
        painter.drawRoundedRect(2, 2, size - 4, size - 4, radius, radius)

        p1 = QPointF(size * 0.50, size * 0.26)
        p2 = QPointF(size * 0.27, size * 0.70)
        p3 = QPointF(size * 0.73, size * 0.70)
        pen = QPen(QColor("#BFDBFE"))
        pen.setWidthF(max(1.8, size * 0.06))
        painter.setPen(pen)
        painter.drawLine(p1, p2)
        painter.drawLine(p2, p3)
        painter.drawLine(p3, p1)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor("#FFFFFF")))
        r = size * 0.11
        for pt in (p1, p2, p3):
            painter.drawEllipse(pt, r, r)
        painter.end()
        icon.addPixmap(pm)
    return icon
