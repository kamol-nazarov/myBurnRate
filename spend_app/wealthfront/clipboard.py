"""Win32 PNG clipboard encoding, demo fixtures, and icon lookup helpers."""

from __future__ import annotations

import struct
import sys
import time
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from spend_app import __version__
from spend_app.wealthfront import _wf_attr


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _png_to_cf_dib(png_bytes: bytes) -> bytes:
    """Decode an 8-bit RGB/RGBA PNG into Windows CF_DIB (32-bit BGRA)."""
    if len(png_bytes) < 24 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Invalid PNG signature.")
    pos = 8
    width = height = bit_depth = color_type = 0
    saw_ihdr = False
    idat_parts: list[bytes] = []
    while pos + 8 <= len(png_bytes):
        length, ctype = struct.unpack(">I4s", png_bytes[pos : pos + 8])
        pos += 8
        if pos + length + 4 > len(png_bytes):
            raise ValueError("Truncated PNG chunk.")
        cdata = png_bytes[pos : pos + length]
        pos += length + 4  # skip CRC
        if ctype == b"IHDR":
            if length != 13:
                raise ValueError("Invalid IHDR chunk.")
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(
                ">IIBBBBB", cdata
            )
            if width <= 0 or height <= 0 or bit_depth != 8 or color_type not in (2, 6):
                raise ValueError("Unsupported PNG format.")
            if comp != 0 or filt != 0 or interlace != 0:
                raise ValueError("Unsupported PNG compression or interlacing.")
            saw_ihdr = True
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            break
    if not saw_ihdr or not idat_parts:
        raise ValueError("Missing PNG image data.")

    bpp = 4 if color_type == 6 else 3
    stride = width * bpp
    expected = height * (1 + stride)
    max_clipboard_bytes = 64 * 1024 * 1024
    if expected > max_clipboard_bytes or width * height * 4 > max_clipboard_bytes:
        raise ValueError("The PNG is too large for the clipboard.")
    inflater = zlib.decompressobj()
    raw = inflater.decompress(b"".join(idat_parts), expected + 1)
    if len(raw) != expected or not inflater.eof or inflater.unused_data:
        raise ValueError("Corrupt PNG scanline length.")

    rows: list[bytes] = []
    prev = bytes(stride)
    idx = 0
    for _ in range(height):
        ftype = raw[idx]
        idx += 1
        scan = bytearray(raw[idx : idx + stride])
        idx += stride
        if ftype == 0:
            pass
        elif ftype == 1:
            for i in range(bpp, stride):
                scan[i] = (scan[i] + scan[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                scan[i] = (scan[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = scan[i - bpp] if i >= bpp else 0
                scan[i] = (scan[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                left = scan[i - bpp] if i >= bpp else 0
                up = prev[i]
                up_left = prev[i - bpp] if i >= bpp else 0
                scan[i] = (scan[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG filter type {ftype}.")
        row_bytes = bytes(scan)
        rows.append(row_bytes)
        prev = row_bytes

    pixels = bytearray(width * height * 4)
    out_pos = 0
    for y in range(height - 1, -1, -1):
        row = rows[y]
        if bpp == 4:
            for x in range(0, stride, 4):
                pixels[out_pos] = row[x + 2]
                pixels[out_pos + 1] = row[x + 1]
                pixels[out_pos + 2] = row[x]
                pixels[out_pos + 3] = row[x + 3]
                out_pos += 4
        else:
            for x in range(0, stride, 3):
                pixels[out_pos] = row[x + 2]
                pixels[out_pos + 1] = row[x + 1]
                pixels[out_pos + 2] = row[x]
                pixels[out_pos + 3] = 255
                out_pos += 4

    header = struct.pack(
        "<IiiHHIIiiII",
        40,
        width,
        height,
        1,
        32,
        0,
        len(pixels),
        0,
        0,
        0,
        0,
    )
    return header + bytes(pixels)


def _alloc_hglobal(kernel32, data: bytes) -> int:
    import ctypes

    hglobal = kernel32.GlobalAlloc(0x0042, len(data))  # GMEM_MOVEABLE | GMEM_ZEROINIT
    if not hglobal:
        raise OSError("GlobalAlloc failed for clipboard image.")
    ptr = kernel32.GlobalLock(hglobal)
    if not ptr:
        kernel32.GlobalFree(hglobal)
        raise OSError("GlobalLock failed for clipboard image.")
    try:
        ctypes.memmove(ptr, data, len(data))
    finally:
        kernel32.GlobalUnlock(hglobal)
    return hglobal


def _write_win32_clipboard(png_bytes: bytes, dib_bytes: bytes) -> None:
    if sys.platform != "win32":
        raise RuntimeError("Clipboard image copy is only supported on Windows.")
    import ctypes
    from ctypes import wintypes

    windll = getattr(ctypes, "windll", None)
    loader = getattr(ctypes, "LibraryLoader", None)
    if windll is not None and (loader is None or not isinstance(windll, loader)):
        kernel32 = windll.kernel32
        user32 = windll.user32
    else:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32 = ctypes.WinDLL("user32", use_last_error=True)

        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = wintypes.BOOL
        kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        kernel32.GlobalFree.restype = ctypes.c_void_p

        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = wintypes.BOOL
        user32.EmptyClipboard.argtypes = []
        user32.EmptyClipboard.restype = wintypes.BOOL
        user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterClipboardFormatW.restype = wintypes.UINT

    opened = False
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
        _wf_attr("time", time).sleep(0.01)
    if not opened:
        raise OSError("Could not open Windows clipboard.")
    try:
        user32.EmptyClipboard()
        h_dib = _alloc_hglobal(kernel32, dib_bytes)
        if not user32.SetClipboardData(8, h_dib):  # CF_DIB
            kernel32.GlobalFree(h_dib)
            raise OSError("SetClipboardData(CF_DIB) failed.")
        png_fmt = user32.RegisterClipboardFormatW("PNG")
        if png_fmt:
            h_png = _alloc_hglobal(kernel32, png_bytes)
            if not user32.SetClipboardData(png_fmt, h_png):
                kernel32.GlobalFree(h_png)
    finally:
        user32.CloseClipboard()


def _demo_activity() -> list[dict]:
    now = datetime.now(UTC)
    return [
        {
            "id": "demo-claude-1",
            "name": "Refactor HUD bridge and clipboard export",
            "state": "LIVE",
            "modelKey": "claude-opus-4-1",
            "machineId": "local",
            "machineName": "Desktop",
            "startedAt": (now - timedelta(minutes=34)).isoformat().replace("+00:00", "Z"),
        },
        {
            "id": "demo-codex-2",
            "name": "Run integration verification suite",
            "state": "LIVE",
            "modelKey": "gpt-5-codex",
            "machineId": "example-laptop",
            "machineName": "Laptop",
            "startedAt": (now - timedelta(minutes=14)).isoformat().replace("+00:00", "Z"),
        },
        {
            "id": "demo-gemini-3",
            "name": "Audit diagnostics pricing coverage",
            "state": "LIVE",
            "modelKey": "gemini-2.5-pro",
            "machineId": "local",
            "machineName": "Desktop",
            "startedAt": (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
        },
    ]


def _demo_health() -> dict:
    now = datetime.now(UTC)
    stamp = now.isoformat().replace("+00:00", "Z")
    return {
        "generatedAt": stamp,
        "ingest": [
            {
                "source": "claude_local",
                "status": "success",
                "eventsLast24h": 142,
                "lastSuccess": stamp,
            },
            {
                "source": "codex_local",
                "status": "success",
                "eventsLast24h": 98,
                "lastSuccess": stamp,
            },
        ],
        "quotas": [
            {
                "providerKey": "claude-code",
                "status": "ok",
                "lastPoll": stamp,
            },
            {
                "providerKey": "codex",
                "status": "ok",
                "lastPoll": stamp,
            },
        ],
        "sources": [],
        "pricingGaps": [],
        "providerVsComputedVariancePct": 1.4,
    }


def _demo_freshness() -> dict:
    now = datetime.now(UTC)
    stamp = now.isoformat().replace("+00:00", "Z")
    return {
        "generatedAt": stamp,
        "version": __version__,
        "status": "ok",
        "issues": [],
        "ingest": {"lastPassSeconds": 1.2, "lastPassAgeSeconds": 12},
        "machines": [
            {"key": "Desktop", "state": "online", "ageSeconds": 12, "lastSeenAt": stamp},
            {"key": "Laptop", "state": "online", "ageSeconds": 45, "lastSeenAt": stamp},
        ],
    }


def _demo_week_share() -> dict:
    now = datetime.now(UTC)
    start = now - timedelta(days=7)
    return {
        "from": start.isoformat().replace("+00:00", "Z"),
        "to": now.isoformat().replace("+00:00", "Z"),
        "days": 7,
        "usd": 127.34,
        "complete": True,
        "planUsd": 60.0,
        "tokens": 8_200_000,
        "sessions": 50,
        "cacheReusePct": 68.0,
        "tools": [
            {"name": "Claude Code", "usd": 52.10, "sharePct": 40.9},
            {"name": "Codex", "usd": 41.82, "sharePct": 32.8},
            {"name": "OpenCode", "usd": 18.60, "sharePct": 14.6},
            {"name": "Muse Code", "usd": 9.72, "sharePct": 7.6},
        ],
    }

def _find_icon() -> Path | None:
    resource_root = Path(__file__).resolve().parents[2]
    for candidate in (
        resource_root / "burnrate.ico",
        resource_root / "burnrate-assets" / "burnrate.ico",
        resource_root / "assets" / "icons" / "icon.ico",
    ):
        if candidate.is_file():
            return candidate
    return None
