"""Crisp programmatic vector icons for the Multi-Agent MCP desktop console."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)


def build_app_icon() -> QIcon:
    """Render a crisp multi-node collaboration emblem via QPainter."""
    icon = QIcon()
    for size in (24, 32, 48, 64):
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        grad = QLinearGradient(0, 0, size, size)
        grad.setColorAt(0.0, QColor("#2563EB"))
        grad.setColorAt(1.0, QColor("#173DA6"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(grad))
        pad = max(1.0, size * 0.05)
        radius = size * 0.24
        painter.drawRoundedRect(
            QRectF(pad, pad, size - pad * 2, size - pad * 2), radius, radius
        )

        # Subtle inner rim for crisp definition on dark or light backgrounds
        rim_pen = QPen(QColor(255, 255, 255, 42))
        rim_pen.setWidthF(max(1.0, size * 0.03))
        painter.setPen(rim_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(
            QRectF(
                pad + 0.5, pad + 0.5, size - (pad + 0.5) * 2, size - (pad + 0.5) * 2
            ),
            radius * 0.92,
            radius * 0.92,
        )

        p1 = QPointF(size * 0.50, size * 0.27)
        p2 = QPointF(size * 0.28, size * 0.69)
        p3 = QPointF(size * 0.72, size * 0.69)
        link_pen = QPen(QColor("#BFDBFE"))
        link_pen.setWidthF(max(1.6, size * 0.058))
        link_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(link_pen)
        painter.drawLine(p1, p2)
        painter.drawLine(p2, p3)
        painter.drawLine(p3, p1)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor("#FFFFFF")))
        r = size * 0.105
        for pt in (p1, p2, p3):
            painter.drawEllipse(pt, r, r)
        painter.end()
        icon.addPixmap(pm)
    return icon


def _render_nav_pixmap(
    draw_fn: Callable[[QPainter, float], None],
    color: str,
    size: int,
) -> QPixmap:
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color))
    pen.setWidthF(max(1.35, size * 0.095))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    draw_fn(painter, float(size))
    painter.end()
    return pm


def _draw_approvals(p: QPainter, s: float) -> None:
    # Shield with checkmark
    path = QPainterPath()
    path.moveTo(s * 0.50, s * 0.14)
    path.lineTo(s * 0.82, s * 0.26)
    path.lineTo(s * 0.82, s * 0.52)
    path.cubicTo(s * 0.82, s * 0.72, s * 0.66, s * 0.82, s * 0.50, s * 0.88)
    path.cubicTo(s * 0.34, s * 0.82, s * 0.18, s * 0.72, s * 0.18, s * 0.52)
    path.lineTo(s * 0.18, s * 0.26)
    path.closeSubpath()
    p.drawPath(path)
    p.drawLine(QPointF(s * 0.37, s * 0.52), QPointF(s * 0.46, s * 0.61))
    p.drawLine(QPointF(s * 0.46, s * 0.61), QPointF(s * 0.65, s * 0.41))


def _draw_runtime_interactions(p: QPainter, s: float) -> None:
    # Lightning bolt inside rounded frame
    path = QPainterPath()
    path.moveTo(s * 0.56, s * 0.15)
    path.lineTo(s * 0.26, s * 0.55)
    path.lineTo(s * 0.50, s * 0.55)
    path.lineTo(s * 0.44, s * 0.85)
    path.lineTo(s * 0.74, s * 0.45)
    path.lineTo(s * 0.50, s * 0.45)
    path.closeSubpath()
    p.drawPath(path)


def _draw_groups(p: QPainter, s: float) -> None:
    # Two overlapping chat bubbles
    p.drawRoundedRect(
        QRectF(s * 0.14, s * 0.18, s * 0.54, s * 0.42), s * 0.10, s * 0.10
    )
    p.drawLine(QPointF(s * 0.26, s * 0.34), QPointF(s * 0.54, s * 0.34))
    p.drawLine(QPointF(s * 0.26, s * 0.46), QPointF(s * 0.46, s * 0.46))
    path = QPainterPath()
    path.moveTo(s * 0.72, s * 0.38)
    path.lineTo(s * 0.84, s * 0.38)
    path.cubicTo(s * 0.88, s * 0.38, s * 0.88, s * 0.42, s * 0.88, s * 0.46)
    path.lineTo(s * 0.88, s * 0.72)
    path.cubicTo(s * 0.88, s * 0.76, s * 0.84, s * 0.78, s * 0.78, s * 0.78)
    path.lineTo(s * 0.44, s * 0.78)
    path.cubicTo(s * 0.38, s * 0.78, s * 0.36, s * 0.74, s * 0.36, s * 0.68)
    p.drawPath(path)


def _draw_agents(p: QPainter, s: float) -> None:
    # Terminal / execution host box
    p.drawRoundedRect(
        QRectF(s * 0.14, s * 0.20, s * 0.72, s * 0.60), s * 0.11, s * 0.11
    )
    p.drawLine(QPointF(s * 0.28, s * 0.40), QPointF(s * 0.40, s * 0.50))
    p.drawLine(QPointF(s * 0.40, s * 0.50), QPointF(s * 0.28, s * 0.60))
    p.drawLine(QPointF(s * 0.48, s * 0.60), QPointF(s * 0.68, s * 0.60))


def _draw_sessions(p: QPainter, s: float) -> None:
    # Three connected session nodes
    p1 = QPointF(s * 0.50, s * 0.24)
    p2 = QPointF(s * 0.26, s * 0.72)
    p3 = QPointF(s * 0.74, s * 0.72)
    p.drawLine(QPointF(s * 0.44, s * 0.34), QPointF(s * 0.32, s * 0.61))
    p.drawLine(QPointF(s * 0.56, s * 0.34), QPointF(s * 0.68, s * 0.61))
    p.drawLine(QPointF(s * 0.37, s * 0.72), QPointF(s * 0.63, s * 0.72))
    r = s * 0.11
    for pt in (p1, p2, p3):
        p.drawEllipse(pt, r, r)


def _draw_tickets(p: QPainter, s: float) -> None:
    # Key icon
    p.drawEllipse(QPointF(s * 0.35, s * 0.48), s * 0.18, s * 0.18)
    p.drawLine(QPointF(s * 0.53, s * 0.48), QPointF(s * 0.86, s * 0.48))
    p.drawLine(QPointF(s * 0.72, s * 0.48), QPointF(s * 0.72, s * 0.63))
    p.drawLine(QPointF(s * 0.84, s * 0.48), QPointF(s * 0.84, s * 0.60))


def _draw_outbox(p: QPainter, s: float) -> None:
    # Paper plane / dispatch tray
    p.drawRoundedRect(
        QRectF(s * 0.15, s * 0.48, s * 0.70, s * 0.34), s * 0.08, s * 0.08
    )
    p.drawLine(QPointF(s * 0.50, s * 0.16), QPointF(s * 0.50, s * 0.56))
    p.drawLine(QPointF(s * 0.35, s * 0.30), QPointF(s * 0.50, s * 0.16))
    p.drawLine(QPointF(s * 0.65, s * 0.30), QPointF(s * 0.50, s * 0.16))


def _draw_native_conversations(p: QPainter, s: float) -> None:
    # Isolated native transcript terminal frame with prompt chevron & line
    p.drawRoundedRect(
        QRectF(s * 0.16, s * 0.18, s * 0.68, s * 0.64), s * 0.12, s * 0.12
    )
    p.drawLine(QPointF(s * 0.30, s * 0.39), QPointF(s * 0.43, s * 0.50))
    p.drawLine(QPointF(s * 0.43, s * 0.50), QPointF(s * 0.30, s * 0.61))
    p.drawLine(QPointF(s * 0.52, s * 0.61), QPointF(s * 0.70, s * 0.61))


def _draw_settings(p: QPainter, s: float) -> None:
    # Clean sliders icon (more crisp at 16px than a toothed gear)
    for y, knob_x in ((0.28, 0.36), (0.50, 0.64), (0.72, 0.42)):
        p.drawLine(QPointF(s * 0.16, s * y), QPointF(s * (knob_x - 0.10), s * y))
        p.drawLine(QPointF(s * (knob_x + 0.10), s * y), QPointF(s * 0.84, s * y))
        p.drawEllipse(QPointF(s * knob_x, s * y), s * 0.09, s * 0.09)


_NAV_DRAWERS: dict[str, Callable[[QPainter, float], None]] = {
    "approvals": _draw_approvals,
    "runtime_interactions": _draw_runtime_interactions,
    "groups": _draw_groups,
    "native_conversations": _draw_native_conversations,
    "agents": _draw_agents,
    "sessions": _draw_sessions,
    "tickets": _draw_tickets,
    "outbox": _draw_outbox,
    "settings": _draw_settings,
}


def build_nav_icon(key: str, *, active: bool = False) -> QIcon:
    """Build a crisp 16px/24px vector icon for a left navigation rail item."""
    drawer = _NAV_DRAWERS.get(key)
    if drawer is None:
        return QIcon()
    color = "#FFFFFF" if active else "#94A3B8"
    icon = QIcon()
    for sz in (16, 24, 32):
        icon.addPixmap(_render_nav_pixmap(drawer, color, sz))
    return icon
