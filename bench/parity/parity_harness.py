"""Process control for the parity replay: one checkout, driven only from outside.

Every BURNRATE process starts through ``launcher.py`` with a scrubbed
environment, so a run reads nothing from this PC: no real home folder,
%LOCALAPPDATA%, credential store, network or clock.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import parity_fixtures as fixtures

LAUNCHER = Path(__file__).with_name("launcher.py")
HUB_OWNER_TOKEN = "parity-hub-owner-token"
_KEEP = ("SYSTEMROOT", "SystemDrive", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE")


def checkout_python(repo: Path) -> str:
    """The checkout's own interpreter when it has one (its dependencies), else this one."""
    for candidate in (repo / ".venv" / "Scripts" / "python.exe", repo / ".venv" / "bin" / "python"):
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Computer:
    """One BURNRATE data folder (a spoke, the hub, or a replay copy) inside the work folder."""

    def __init__(self, harness: "Harness", name: str, *, central: bool = False, source: str | None = None):
        self.harness, self.name, self.central = harness, name, central
        self.root = harness.work / name
        self.home = harness.work / "computers" / (source or name) / "home"
        self.data = self.root / "data"
        self.database = self.data / "spend.db"
        self.token_file = self.root / "machine.token"
        self.machine_id: str | None = None
        self.data.mkdir(parents=True, exist_ok=True)

    def env(self, **extra: str) -> dict[str, str]:
        env = {key: os.environ[key] for key in _KEEP if key in os.environ}
        temp = self.root / "tmp"
        temp.mkdir(parents=True, exist_ok=True)
        env.update(
            HOME=str(self.home), USERPROFILE=str(self.home), APPDATA=str(self.root / "appdata"),
            LOCALAPPDATA=str(self.root / "local"), TEMP=str(temp), TMP=str(temp),
            SPEND_DATABASE_PATH=str(self.database), BURNRATE_DATA_ROOT=str(self.data),
            SPEND_TIMEZONE=fixtures.TIMEZONE, SPEND_PRICING_PATH=str(self.harness.repo / "pricing"),
            PARITY_NOW=fixtures.NOW.isoformat(), PARITY_ADMIN_DIR=str(self.harness.work / "admin"),
            PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1",
        )
        if self.central:
            env.update(BURNRATE_CENTRAL_SERVER="1", BURNRATE_ACCESS_TOKEN=HUB_OWNER_TOKEN, BURNRATE_ALLOW_ADMIN_BEARER="1")
        env.update(extra)
        return env

    def command(self, *args: str) -> list[str]:
        return [self.harness.python, str(LAUNCHER), str(self.harness.repo), *args]

    def cli(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        """Run one burnrate command and return its result (any exit code)."""
        return subprocess.run(self.command(*args), env=self.env(**env), capture_output=True, text=True,
                              encoding="utf-8", timeout=600, cwd=self.harness.repo)

    @contextlib.contextmanager
    def serve(self, **env: str):
        """A `burnrate serve` process on loopback; yields an API client."""
        port = free_port()
        log = (self.root / "serve.log").open("w", encoding="utf-8")
        process = subprocess.Popen(self.command("serve", "--host", "127.0.0.1", "--port", str(port)), env=self.env(**env),
                                   stdout=log, stderr=subprocess.STDOUT, cwd=self.harness.repo)
        client = Api(f"http://127.0.0.1:{port}", lambda: self.bearer)
        try:
            deadline = time.monotonic() + 90
            while True:
                if process.poll() is not None:
                    raise RuntimeError(f"{self.name} serve exited early; see {self.root / 'serve.log'}")
                try:
                    if client.get("/healthz", auth=False).get("status") == "ok":
                        break
                except (urllib.error.URLError, OSError, ValueError):
                    pass
                if time.monotonic() > deadline:
                    raise RuntimeError(f"{self.name} serve did not become healthy")
                time.sleep(0.25)
            yield client
        finally:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
            log.close()

    @property
    def bearer(self) -> str:
        if self.central:
            return HUB_OWNER_TOKEN
        key = self.data / ".burnrate-auth" / "access.key"
        return key.read_text(encoding="ascii").strip() if key.is_file() else ""


class Api:
    def __init__(self, base: str, bearer):
        self.base, self._bearer = base, bearer

    def request(self, method: str, path: str, body: dict | None = None, *, auth: bool = True) -> dict:
        headers = {"X-BURNRATE-Request": "1", "Content-Type": "application/json", "Origin": self.base}
        token = self._bearer() if callable(self._bearer) else self._bearer
        if auth and token:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=60) as reply:
                return json.loads(reply.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return {"httpStatus": error.code, "body": error.read().decode("utf-8", "replace")[:500]}

    def get(self, path: str, *, auth: bool = True) -> dict:
        return self.request("GET", path, auth=auth)

    def post(self, path: str, body: dict) -> dict:
        return self.request("POST", path, body)


class Harness:
    def __init__(self, repo: Path, work: Path, python: str | None = None):
        self.repo = Path(repo).resolve()
        self.work = Path(work).resolve()
        self.python = python or checkout_python(self.repo)
        self.work.mkdir(parents=True, exist_ok=True)

    def prepare_fixtures(self) -> None:
        for name in fixtures.COMPUTERS:
            fixtures.write_computer(self.work / "computers", name)
        fixtures.write_admin_reports(self.work / "admin")

    def computer(self, name: str, **options) -> Computer:
        return Computer(self, name, **options)
