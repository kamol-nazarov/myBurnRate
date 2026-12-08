"""One browser-discovery contract for optional local and required release tests."""

from __future__ import annotations

import atexit
import base64
import contextlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

CHROME = Path(
    os.environ.get(
        "BURNRATE_CHROME",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    )
)


def base_chrome_flags(
    profile: Path, width: int, height: int, budget_ms: int
) -> list[str]:
    return [
        str(CHROME),
        "--headless=new",
        "--disable-gpu",
        "--disable-gpu-sandbox",
        "--no-sandbox",
        "--hide-scrollbars",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-component-update",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--disable-domain-reliability",
        "--disable-breakpad",
        "--disable-crash-reporter",
        "--no-pings",
        "--disable-sync",
        "--mute-audio",
        "--disable-dev-shm-usage",
        f"--user-data-dir={profile}",
        f"--window-size={width},{height}",
        f"--virtual-time-budget={budget_ms}",
    ]


def run_chrome_command(
    cmd: list[str], tmp: Path, *, timeout: int = 60
) -> tuple[int, str, str]:
    # Write stdout/stderr to files rather than OS pipes so Chrome helper
    # processes (e.g. crashpad/GPU) cannot hold pipe write-ends open on Windows.
    tmp.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="chrome-io-", dir=tmp))
    out_path = run_dir / "stdout.txt"
    err_path = run_dir / "stderr.txt"
    with out_path.open("wb") as out_file, err_path.open("wb") as err_file:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=out_file,
            stderr=err_file,
        )
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            else:
                proc.kill()
            proc.wait(timeout=10)
            raise
    return (
        proc.returncode,
        out_path.read_text(encoding="utf-8", errors="replace"),
        err_path.read_text(encoding="utf-8", errors="replace"),
    )


def _ws_connect(ws_url: str, timeout: float = 15.0) -> socket.socket:
    rest = ws_url.split("://", 1)[1]
    host_port, path = rest.split("/", 1)
    host, port_s = host_port.split(":", 1)
    sock = socket.create_connection((host, int(port_s)), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    request = (
        f"GET /{path} HTTP/1.1\r\n"
        f"Host: {host_port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")
    sock.sendall(request)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            sock.close()
            raise RuntimeError("WebSocket handshake failed")
        buf += chunk
    if b" 101 " not in buf.split(b"\r\n", 1)[0]:
        sock.close()
        raise RuntimeError(f"Unexpected WebSocket status: {buf[:200]!r}")
    return sock


def _ws_send_frame(sock: socket.socket, opcode: int, data: bytes) -> None:
    mask = os.urandom(4)
    header = bytearray([0x80 | opcode])
    n = len(data)
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", n))
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
    sock.sendall(bytes(header) + masked)


def _ws_recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("WebSocket connection closed")
        buf.extend(chunk)
    return bytes(buf)


def _ws_recv_text(sock: socket.socket) -> str:
    fragments: list[bytes] = []
    while True:
        b1, b2 = _ws_recv_exact(sock, 2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _ws_recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _ws_recv_exact(sock, 8))[0]
        mask = _ws_recv_exact(sock, 4) if masked else b""
        payload = _ws_recv_exact(sock, length)
        if masked:
            payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        if opcode == 0x8:
            raise EOFError("WebSocket close frame received")
        if opcode == 0x9:
            _ws_send_frame(sock, 0xA, payload)
            continue
        if opcode == 0xA:
            continue
        fragments.append(payload)
        if fin:
            return b"".join(fragments).decode("utf-8")


_PROBE_READY_JS = (
    "(() => {"
    " const t = document.title || '';"
    " if (t.startsWith('PROBE:')) return document.documentElement.outerHTML;"
    " const el = document.getElementById('probe-report');"
    " if (el && (el.textContent || '').trim()) return document.documentElement.outerHTML;"
    " return null;"
    "})()"
)


class _PersistentChrome:
    """One headless Chrome process per worker, isolating each run in its own BrowserContext."""

    def __init__(self) -> None:
        self._work_dir = Path(tempfile.mkdtemp(prefix="burnrate-chrome-worker-"))
        self._profile = self._work_dir / "profile"
        self._profile.mkdir(parents=True, exist_ok=True)
        self._err_path = self._work_dir / "stderr.txt"
        self._err_file = self._err_path.open("wb")
        cmd = [
            str(CHROME),
            "--headless=new",
            "--remote-debugging-port=0",
            "--disable-gpu",
            "--disable-gpu-sandbox",
            "--no-sandbox",
            "--hide-scrollbars",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-component-update",
            "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-domain-reliability",
            "--disable-breakpad",
            "--disable-crash-reporter",
            "--no-pings",
            "--disable-sync",
            "--mute-audio",
            "--disable-dev-shm-usage",
            "--force-device-scale-factor=1",
            "--lang=en-US",
            "--disable-features=ForcedColors,Translate,OptimizationHints,MediaRouter",
            f"--user-data-dir={self._profile}",
            "about:blank",
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=self._err_file,
        )
        self._sock: socket.socket | None = None
        self._seq = 0
        ws_url: str | None = None
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                break
            txt = self._err_path.read_text(encoding="utf-8", errors="replace")
            match = re.search(r"DevTools listening on (ws://\S+)", txt)
            if match:
                ws_url = match.group(1)
                break
            time.sleep(0.02)
        if not ws_url:
            err_tail = self._err_path.read_text(encoding="utf-8", errors="replace")[
                -1500:
            ]
            self.close()
            raise RuntimeError(f"Headless Chrome failed to start CDP: {err_tail}")
        self._sock = _ws_connect(ws_url, timeout=30.0)

    def _call(
        self, method: str, params: dict | None = None, session_id: str | None = None
    ) -> dict:
        assert self._sock is not None
        self._seq += 1
        call_id = self._seq
        msg: dict[str, object] = {
            "id": call_id,
            "method": method,
            "params": params or {},
        }
        if session_id is not None:
            msg["sessionId"] = session_id
        _ws_send_frame(self._sock, 0x1, json.dumps(msg).encode("utf-8"))
        while True:
            raw = json.loads(_ws_recv_text(self._sock))
            if raw.get("id") == call_id:
                if "error" in raw:
                    raise RuntimeError(f"CDP {method} failed: {raw['error']}")
                return raw.get("result", {})

    def dump_dom(self, url: str, width: int, height: int, budget_ms: int) -> str:
        ctx_id = self._call(
            "Target.createBrowserContext", {"disposeOnDetach": True}
        )["browserContextId"]
        try:
            target_id = self._call(
                "Target.createTarget",
                {
                    "url": "about:blank",
                    "browserContextId": ctx_id,
                    "width": width,
                    "height": height,
                },
            )["targetId"]
            session_id = self._call(
                "Target.attachToTarget", {"targetId": target_id, "flatten": True}
            )["sessionId"]
            self._call(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": width,
                    "height": height,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
                session_id=session_id,
            )
            self._call(
                "Emulation.setFocusEmulationEnabled",
                {"enabled": True},
                session_id=session_id,
            )
            self._call("Page.navigate", {"url": url}, session_id=session_id)
            deadline = time.monotonic() + max(budget_ms / 1000.0, 20.0)
            while time.monotonic() < deadline:
                res = self._call(
                    "Runtime.evaluate",
                    {"expression": _PROBE_READY_JS, "returnByValue": True},
                    session_id=session_id,
                )
                val = res.get("result", {}).get("value")
                if isinstance(val, str):
                    return val
                time.sleep(0.01)
            res = self._call(
                "Runtime.evaluate",
                {
                    "expression": "document.documentElement ? document.documentElement.outerHTML : ''",
                    "returnByValue": True,
                },
                session_id=session_id,
            )
            return str(res.get("result", {}).get("value") or "")
        finally:
            with contextlib.suppress(EOFError, OSError, RuntimeError):
                self._call(
                    "Target.disposeBrowserContext", {"browserContextId": ctx_id}
                )

    def close(self) -> None:
        if self._sock is not None:
            with contextlib.suppress(EOFError, OSError, RuntimeError):
                self._call("Browser.close")
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._proc.poll() is None:
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(self._proc.pid), "/T", "/F"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                else:
                    self._proc.kill()
                try:
                    self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        try:
            self._err_file.close()
        except OSError:
            pass
        shutil.rmtree(self._work_dir, ignore_errors=True)


_CHROME_LOCK = threading.Lock()
_CHROME_CLIENT: _PersistentChrome | None = None


def _close_persistent_chrome() -> None:
    global _CHROME_CLIENT
    with _CHROME_LOCK:
        if _CHROME_CLIENT is not None:
            _CHROME_CLIENT.close()
            _CHROME_CLIENT = None


atexit.register(_close_persistent_chrome)


def cdp_dump_dom(url: str, width: int, height: int, budget_ms: int = 8000) -> str:
    global _CHROME_CLIENT
    with _CHROME_LOCK:
        for attempt in range(2):
            if _CHROME_CLIENT is None or _CHROME_CLIENT._proc.poll() is not None:
                if _CHROME_CLIENT is not None:
                    _CHROME_CLIENT.close()
                _CHROME_CLIENT = _PersistentChrome()
            try:
                return _CHROME_CLIENT.dump_dom(url, width, height, budget_ms)
            except (EOFError, OSError, RuntimeError):
                _CHROME_CLIENT.close()
                _CHROME_CLIENT = None
                if attempt == 1:
                    raise
    raise AssertionError("unreachable")


def _chrome_dump(url: str, width: int, tmp: Path, budget_ms: int = 8000) -> str:
    tmp.mkdir(parents=True, exist_ok=True)
    dump = tmp / f"dump-{width}.html"
    html = cdp_dump_dom(url, width, 1100, budget_ms)
    dump.write_text(html, encoding="utf-8")
    return html


def _probe(html: str) -> dict:
    marker = "PROBE:"
    if marker in html:
        raw = html.split(marker, 1)[1]
        raw = raw.split("</title>", 1)[0].split("<", 1)[0]
        return json.loads(raw)
    if 'id="probe-report"' in html:
        block = html.split('id="probe-report"', 1)[1].split("</pre>", 1)[0]
        text = block.split(">", 1)[1]
        return json.loads(text)
    raise AssertionError("probe report missing from dump-dom")
