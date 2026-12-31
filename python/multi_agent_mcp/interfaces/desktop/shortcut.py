"""Windows no-console desktop shortcut (.lnk) and native .ico icon generator for Multi-Agent MCP Desktop."""

from __future__ import annotations

import math
import struct
import subprocess
import sys
import zlib
from pathlib import Path


def resolve_pythonw_executable() -> Path:
    """Resolve `pythonw.exe` adjacent to current `sys.executable` for zero-console launch on Windows."""
    exe = Path(sys.executable).resolve()
    candidate = exe.with_name("pythonw.exe")
    if candidate.is_file():
        return candidate
    return exe


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def _dist_point_to_segment(
    px: float, py: float, ax: float, ay: float, bx: float, by: float
) -> float:
    dx, dy = bx - ax, by - ay
    denom = dx * dx + dy * dy
    if denom == 0.0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _render_icon_png(size: int = 64) -> bytes:
    """Render a crisp 64x64 RGBA PNG icon (rounded blue badge with 3 connected agent nodes) using stdlib only."""
    margin = 3.0
    radius = size * 0.22
    nodes = [
        (size * 0.50, size * 0.26),
        (size * 0.27, size * 0.70),
        (size * 0.73, size * 0.70),
    ]
    edges = [(nodes[0], nodes[1]), (nodes[1], nodes[2]), (nodes[2], nodes[0])]
    node_r = size * 0.115
    line_half_w = max(1.6, size * 0.035)

    rows = bytearray()
    for y in range(size):
        rows.append(0)  # PNG filter type 0
        py = y + 0.5
        for x in range(size):
            px = x + 0.5
            # Signed distance to rounded rectangle
            cx = max(margin + radius, min(size - margin - radius, px))
            cy = max(margin + radius, min(size - margin - radius, py))
            dist_rect = math.hypot(px - cx, py - cy) - radius
            if dist_rect > 0.75:
                rows.extend((0, 0, 0, 0))
                continue

            alpha = (
                255
                if dist_rect <= -0.5
                else int(255 * max(0.0, 1.0 - (dist_rect + 0.5) / 1.25))
            )
            r, g, b = 37, 99, 235  # #2563EB

            # Slight subtle vertical gradient for polish
            grad = y / max(1, size - 1)
            r = int(r * (1.0 - 0.14 * grad))
            g = int(g * (1.0 - 0.10 * grad))
            b = int(b * (1.0 - 0.05 * grad))

            # Draw connecting edges
            min_edge = min(
                _dist_point_to_segment(px, py, a[0], a[1], bpt[0], bpt[1])
                for a, bpt in edges
            )
            if min_edge <= line_half_w + 0.6:
                blend = (
                    1.0
                    if min_edge <= line_half_w - 0.4
                    else max(0.0, (line_half_w + 0.6 - min_edge))
                )
                r = int(r * (1 - blend) + 191 * blend)
                g = int(g * (1 - blend) + 219 * blend)
                b = int(b * (1 - blend) + 254 * blend)

            # Draw 3 white agent nodes
            min_node = min(math.hypot(px - nx, py - ny) for nx, ny in nodes)
            if min_node <= node_r + 0.7:
                blend = (
                    1.0
                    if min_node <= node_r - 0.4
                    else max(0.0, (node_r + 0.7 - min_node) / 1.1)
                )
                r = int(r * (1 - blend) + 255 * blend)
                g = int(g * (1 - blend) + 255 * blend)
                b = int(b * (1 - blend) + 255 * blend)

            rows.extend((r, g, b, alpha))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def write_app_ico(dest_path: Path) -> Path:
    """Write a valid Windows ICO file containing 64x64 and 32x32 PNG icon frames."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    frames = [(64, _render_icon_png(64)), (32, _render_icon_png(32))]
    header = struct.pack("<HHH", 0, 1, len(frames))
    dir_entries = bytearray()
    offset = 6 + 16 * len(frames)
    payload = bytearray()
    for sz, png_bytes in frames:
        w = 0 if sz >= 256 else sz
        h = 0 if sz >= 256 else sz
        dir_entries.extend(
            struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(png_bytes), offset)
        )
        payload.extend(png_bytes)
        offset += len(png_bytes)
    dest_path.write_bytes(header + bytes(dir_entries) + bytes(payload))
    return dest_path


def install_windows_desktop_shortcut(
    *,
    target_dir: Path | None = None,
    shortcut_name: str = "Multi-Agent MCP.lnk",
    db_path: Path | None = None,
    data_dir: Path | None = None,
    working_dir: Path | None = None,
) -> Path:
    """Create a Windows .lnk shortcut launching `pythonw.exe -m multi_agent_mcp desktop` with custom icon and zero console."""
    if sys.platform != "win32":
        raise RuntimeError(
            "Windows desktop shortcut installation is only supported on Windows."
        )

    dest_dir = (target_dir or (Path.home() / "Desktop")).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    lnk_path = dest_dir / shortcut_name

    from multi_agent_mcp.interfaces.desktop.config_store import default_desktop_data_dir

    icon_base = (data_dir or default_desktop_data_dir()).resolve()
    ico_path = write_app_ico(icon_base / "multi_agent_mcp.ico")

    pythonw = resolve_pythonw_executable()
    work_dir = (working_dir or icon_base).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    args: list[str] = ["-m", "multi_agent_mcp", "desktop"]
    if data_dir is not None:
        args.extend(["--data-dir", str(data_dir.resolve())])
    if db_path is not None:
        args.extend(["--db", str(db_path.resolve())])
    arg_str = " ".join(f'"{a}"' if (" " in a or "\t" in a) else a for a in args)

    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut({_ps_single_quote(str(lnk_path))}); "
        f"$sc.TargetPath = {_ps_single_quote(str(pythonw))}; "
        f"$sc.Arguments = {_ps_single_quote(arg_str)}; "
        f"$sc.WorkingDirectory = {_ps_single_quote(str(work_dir))}; "
        f"$sc.IconLocation = {_ps_single_quote(f'{ico_path},0')}; "
        "$sc.Description = 'Multi-Agent Collaboration MCP Desktop'; "
        "$sc.WindowStyle = 1; "
        "$sc.Save()"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if proc.returncode != 0 or not lnk_path.is_file():
        err = (proc.stderr or proc.stdout or "unknown PowerShell error").strip()
        raise RuntimeError(f"创建桌面快捷方式失败：{err}")
    return lnk_path
