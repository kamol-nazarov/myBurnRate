"""Run one checkout's `python -m spend_app` under a fixed clock and no outside world.

    python launcher.py <checkout> <burnrate arguments...>

The harness starts every BURNRATE process through this file so a run cannot
depend on the day it happens, the network, or this PC's credential store.
It patches only the standard library and third-party packages (datetime,
time, socket, httpx, keyring), never a spend_app module, so it keeps working
while the checkout's own modules are renamed.

* ``datetime.now()`` is frozen at PARITY_NOW; ``time.time()`` starts there.
* Sockets may only connect to loopback.
* Requests to the two organisation-usage hosts are answered from the report
  files in PARITY_ADMIN_DIR (the same JSON shapes the test suite uses).
* The keyring Windows/macOS/Linux backends are replaced by an in-memory store.
"""

from __future__ import annotations

import datetime as _dt
import ipaddress
import json
import os
import socket
import sys
import time as _time
from pathlib import Path
from urllib.parse import parse_qs


def _freeze_clock() -> None:
    frozen = _dt.datetime.fromisoformat(os.environ["PARITY_NOW"].replace("Z", "+00:00"))
    real_datetime = _dt.datetime
    start = _time.perf_counter()
    epoch = frozen.timestamp()

    # isinstance() keeps accepting the untouched datetime objects that C code
    # (sqlite, json parsers) builds, so libraries that type-check still work.
    class _Meta(type):
        def __instancecheck__(cls, value):
            return isinstance(value, real_datetime)

    class FrozenDateTime(real_datetime, metaclass=_Meta):
        @classmethod
        def now(cls, tz=None):
            moment = frozen.astimezone(tz) if tz else frozen.astimezone().replace(tzinfo=None)
            return cls(moment.year, moment.month, moment.day, moment.hour, moment.minute, moment.second,
                       moment.microsecond, tzinfo=moment.tzinfo)

        @classmethod
        def utcnow(cls):
            return cls.now(_dt.timezone.utc).replace(tzinfo=None)

    _dt.datetime = FrozenDateTime
    _time.time = lambda: epoch + (_time.perf_counter() - start)


def _block_network() -> None:
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def check(address) -> None:
        if isinstance(address, tuple) and address:
            host = str(address[0])
            try:
                if ipaddress.ip_address(host).is_loopback:
                    return
            except ValueError:
                if host == "localhost":
                    return
        elif isinstance(address, (str, bytes)):
            return
        raise OSError(f"parity harness: blocked non-loopback connection to {address!r}")

    socket.socket.connect = lambda self, address: (check(address), real_connect(self, address))[1]
    socket.socket.connect_ex = lambda self, address: (check(address), real_connect_ex(self, address))[1]


def _serve_admin_reports() -> None:
    """Answer organisation-usage requests from PARITY_ADMIN_DIR/<host>/*.json."""
    import httpx

    directory = Path(os.environ["PARITY_ADMIN_DIR"])
    original = httpx.HTTPTransport.handle_request

    def handle(self, request):
        host = request.url.host
        if host in {"api.openai.com", "api.anthropic.com"}:
            path = request.url.path.strip("/").replace("/", "_")
            query = parse_qs(request.url.query.decode() if isinstance(request.url.query, bytes) else request.url.query)
            page = (query.get("page") or ["1"])[0]
            candidates = [directory / host / f"{path}.{page}.json", directory / host / f"{path}.json"]
            for candidate in candidates:
                if candidate.is_file():
                    headers = {"openai-organization": "org-parity"} if host == "api.openai.com" else {}
                    return httpx.Response(200, json=json.loads(candidate.read_text(encoding="utf-8")),
                                          headers=headers, request=request)
            return httpx.Response(404, json={"error": "no parity report for " + path}, request=request)
        return original(self, request)

    httpx.HTTPTransport.handle_request = handle


def _memory_keyring() -> None:
    store: dict[tuple[str, str], str] = {}

    class MemoryKeyring:
        priority = 1

        def get_password(self, service, name):
            return store.get((service, name))

        def set_password(self, service, name, password):
            store[(service, name)] = password

        def delete_password(self, service, name):
            store.pop((service, name), None)

    for module, name in (
        ("keyring.backends.Windows", "WinVaultKeyring"),
        ("keyring.backends.macOS", "Keyring"),
        ("keyring.backends.SecretService", "Keyring"),
    ):
        try:
            __import__(module)
            setattr(sys.modules[module], name, MemoryKeyring)
        except Exception:
            continue


def main(argv: list[str]) -> int:
    checkout = Path(argv[0]).resolve()
    _freeze_clock()
    _block_network()
    _memory_keyring()
    if os.environ.get("PARITY_ADMIN_DIR"):
        _serve_admin_reports()
    sys.path.insert(0, str(checkout))
    os.chdir(checkout)
    sys.argv = ["burnrate", *argv[1:]]
    import runpy

    try:
        runpy.run_module("spend_app", run_name="__main__", alter_sys=True)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else (0 if stop.code is None else 1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
