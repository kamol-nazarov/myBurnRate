"""The in-place update worker, executed for real.

``spend_app/wheel_update.ps1`` is the Windows PowerShell 5.1 script behind "Install & restart"
on a managed Python install. It waits for the desktop to exit, stops the collector, backs up
the database and the runtime, installs the verified wheel with pip, checks that the new
version starts, and puts the previous runtime back if any of that fails. These tests run the
script itself, once for an update that works and once for a release that installs but cannot
start.

Each test builds a throwaway install in one temporary folder and hands that folder to the
worker as LOCALAPPDATA, which is where the script derives every path from. The wheels are
synthetic and declare no dependencies, pip runs with ``--no-index``, and the worker's
hash-pinned dependency fallback (its one step that would contact an index) needs a
``requirements-runtime.txt`` inside the wheel, which these wheels do not carry.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from spend_app import native_update as nu
from spend_app import service

pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="wheel_update.ps1 is the Windows PowerShell update worker",
)

WORKER = Path(nu.__file__).with_name("wheel_update.ps1")
OLD_VERSION = "1.0.0"
NEW_VERSION = "1.0.1"
# The worker always inspects this port, whatever the request says.
DEFAULT_COLLECTOR_PORT = 17331
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
INHERITED = (
    "SYSTEMROOT",
    "WINDIR",
    "SYSTEMDRIVE",
    "COMSPEC",
    "PATHEXT",
    "PROGRAMFILES",
    "PROGRAMDATA",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
)

# `pythonw -I -m spend_app desktop`: what the worker starts in the data folder when it is done.
PACKAGE_MAIN = """\
import json
import os
import sys

import spend_app

with open("desktop-launch.tmp", "w", encoding="utf-8") as stream:
    json.dump({"argv": sys.argv[1:], "version": spend_app.__version__}, stream)
os.replace("desktop-launch.tmp", "desktop-launch.json")
"""

# `python -I -m spend_app.service`: a loopback listener that records its port, like the collector.
PACKAGE_SERVICE = """\
import os
import socket
import sys

if __name__ == "__main__":
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    with open(os.path.join("run", "burnrate.tmp"), "w", encoding="ascii") as stream:
        stream.write(str(listener.getsockname()[1]))
    os.replace(os.path.join("run", "burnrate.tmp"), os.path.join("run", "burnrate.port"))
    sys.stdin.read()
"""

# The desktop the worker waits for. It reports what Updater._install_wheel reads about itself.
DESKTOP = (
    "import json, os, sys; "
    "print(json.dumps({'pid': os.getpid(), 'base': sys._base_executable, "
    "'prefix': sys.base_prefix}), flush=True); "
    "sys.stdin.read()"
)

PROBE = (
    "import importlib.util, json, spend_app; "
    "print(json.dumps([spend_app.__version__, importlib.util.find_spec('pip') is not None]))"
)

# Where the worker keeps the runtime it replaced, and the one it gave up on, in the job folder.
RUNTIME_COPIES = ("previous-runtime", "failed-runtime")

# Stops the programs named in STRAY_PROGRAMS (full paths joined by "|") and nothing else.
# A missing or empty list names no program.
STOP_STRAYS = (
    "$named = @($env:STRAY_PROGRAMS -split '\\|' | Where-Object { $_ }); "
    "Get-CimInstance Win32_Process | "
    "Where-Object { $_.ExecutablePath -and $named -contains $_.ExecutablePath } | "
    "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
)


def _build_wheel(folder: Path, version: str, *, ui_html: str) -> Path:
    """Write a ``burnrate`` wheel holding the few modules the worker starts or imports."""
    dist_info = f"burnrate-{version}.dist-info"
    files = {
        "spend_app/__init__.py": f'__version__ = "{version}"\n',
        "spend_app/__main__.py": PACKAGE_MAIN,
        "spend_app/service.py": PACKAGE_SERVICE,
        "spend_app/wealthfront_window.py": (
            f"def load_ui_html():\n    return {ui_html!r}\n"
        ),
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: burnrate\nVersion: {version}\n"
        ),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: tests\nRoot-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        ),
    }
    folder.mkdir(exist_ok=True)
    wheel = folder / nu.wheel_name(version)
    record = []
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, text in files.items():
            data = text.encode("utf-8")
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
            record.append(f"{name},sha256={digest.rstrip(b'=').decode()},{len(data)}")
            archive.writestr(name, data)
        record.append(f"{dist_info}/RECORD,,")
        archive.writestr(f"{dist_info}/RECORD", "\n".join(record) + "\n")
    return wheel


def _system_root() -> Path:
    return Path(os.environ.get("SystemRoot", r"C:\Windows"))


def _powershell() -> Path:
    """Windows PowerShell 5.1, found the way Updater._install_wheel finds it."""
    return _system_root() / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"


def _read(path: Path) -> str:
    """Text the worker wrote: UTF-8 from Set-Content, UTF-16 from a PowerShell 5.1 redirect."""
    data = path.read_bytes()
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return data.decode(encoding, errors="replace")


def _wait_until(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _lock_is_held(lock: Path) -> bool:
    """The worker opens the lock without sharing, so every other open fails while it runs."""
    try:
        with lock.open("r+b"):
            return False
    except PermissionError:
        return True


def _default_collector_port_is_taken() -> bool:
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.25)
                if probe.connect_ex((host, DEFAULT_COLLECTOR_PORT)) == 0:
                    return True
        except OSError:
            continue
    return False


class ManagedInstall:
    """A throwaway managed install: its runtime, its data folder and one staged update."""

    def __init__(self, local: Path) -> None:
        self.local = local
        self.data = local / "BURNRATE"
        self.runtime = self.data / "native-python"
        self.run_dir = self.data / "run"
        self.updates = self.data / "updates"
        self.job = self.updates / "wheel-job1"
        self.database = self.data / "spend.db"
        self.lock = self.updates / "wheel-update.lock"
        self.error_file = self.updates / "wheel-update-error.txt"
        self.diagnostics = self.updates / "last-wheel-update.log"
        self.output = local / "worker-output.txt"
        self.started: list[subprocess.Popen] = []

    # -- arrange -------------------------------------------------------------------

    def environment(self) -> dict[str, str]:
        """What the worker and everything it starts may see: system folders and this install."""
        system = _system_root()
        powershell = _powershell().parent
        env = {name: os.environ[name] for name in INHERITED if name in os.environ}
        env.update(
            LOCALAPPDATA=str(self.local),
            APPDATA=str(self.local / "Roaming"),
            USERPROFILE=str(self.local / "home"),
            TEMP=str(self.local / "Temp"),
            TMP=str(self.local / "Temp"),
            PATH=os.pathsep.join(
                str(folder) for folder in (system / "System32", system, powershell)
            ),
            PSModulePath=str(powershell / "Modules"),
            # Nothing here should reach for the network. If something did, it would stop at
            # a closed loopback port instead of leaving the machine.
            HTTP_PROXY="http://127.0.0.1:9",
            HTTPS_PROXY="http://127.0.0.1:9",
        )
        return env

    def wheel(self, version: str, *, ui_html: str = "<html></html>") -> Path:
        return _build_wheel(self.local / "wheels", version, ui_html=ui_html)

    def _start(self, command: list[str], **options) -> subprocess.Popen:
        process = subprocess.Popen(command, env=self.environment(), **options)
        self.started.append(process)
        return process

    def _from_runtime(self, *arguments: str) -> subprocess.Popen:
        return self._start(
            [str(self.runtime / "Scripts" / "python.exe"), "-I", *arguments],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            cwd=str(self.data),
            creationflags=NO_WINDOW,
        )

    def start(self, *, pip: bool) -> None:
        """Build the runtime with the old version in it, then run its desktop and collector.

        ``pip`` says whether the runtime has pip, as one made by ``python -m venv`` does and
        one made by ``uv venv`` does not.
        """
        for folder in ("Temp", "Roaming", "home", "BURNRATE/run", "BURNRATE/updates"):
            (self.local / folder).mkdir(parents=True)
        self.job.mkdir()
        subprocess.run(
            [sys.executable, "-I", "-m", "venv", str(self.runtime)]
            + ([] if pip else ["--without-pip"]),
            check=True,
            capture_output=True,
            timeout=300,
            env=self.environment(),
            creationflags=NO_WINDOW,
        )
        # Unpacking is all an installer does with a wheel that is only Python files.
        with zipfile.ZipFile(self.wheel(OLD_VERSION)) as archive:
            archive.extractall(self.runtime / "Lib" / "site-packages")
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            db.execute("CREATE TABLE usage (id INTEGER PRIMARY KEY)")
            db.executemany("INSERT INTO usage VALUES (?)", [(1,), (2,), (3,)])
            db.commit()
        self.collector = self._from_runtime("-m", "spend_app.service")
        port_file = self.run_dir / service.PORT_NAME
        assert _wait_until(port_file.is_file, 60), (
            "the stand-in collector did not start"
        )
        self.desktop = self._from_runtime("-c", DESKTOP)
        self.desktop_facts = json.loads(self.desktop.stdout.readline())

    def stage(self, wheel: Path) -> None:
        """Fill the job folder the way Updater._install_wheel does before it starts the worker."""
        shutil.copyfile(wheel, self.job / wheel.name)
        shutil.copyfile(WORKER, self.job / WORKER.name)
        base = Path(self.desktop_facts["base"])
        prefix = Path(self.desktop_facts["prefix"])
        config = (self.runtime / "pyvenv.cfg").read_text(encoding="utf-8")
        home = next(
            Path(line.partition("=")[2].strip())
            for line in config.splitlines()
            if line.partition("=")[0].strip().lower() == "home"
        )
        # The interpreter's folder under each name Windows may report it by.
        folders = [base.resolve().parent, base.parent, prefix, prefix.resolve()]
        folders += [home, home.resolve()]
        request = {
            "runtime": str(self.runtime),
            "wheel": wheel.name,
            "version": NEW_VERSION,
            "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
            "database": str(self.database),
            "basePython": str(base.resolve()),
            "basePythonDirs": list(dict.fromkeys(str(folder) for folder in folders)),
            "desktopPid": self.desktop_facts["pid"],
            "collectorPort": service.read_port(self.run_dir / service.PORT_NAME),
        }
        (self.job / "request.json").write_text(json.dumps(request), encoding="utf-8")

    # -- act -----------------------------------------------------------------------

    def update(self, wheel: Path) -> int:
        """Stage the wheel, run the worker to the end and return its exit code."""
        self.stage(wheel)
        powershell = _powershell()
        # The worker resolves every path from this variable, so it must name this install.
        assert Path(self.environment()["LOCALAPPDATA"]) == self.job.parents[2]
        with self.output.open("wb") as output:
            worker = self._start(
                [
                    str(powershell),
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(self.job / WORKER.name),
                ],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                cwd=str(powershell.parent),
                creationflags=NO_WINDOW | NEW_PROCESS_GROUP,
            )
            ready, failed = self.job / "ready", self.job / "failed"
            _wait_until(
                lambda: (
                    ready.is_file() or failed.is_file() or worker.poll() is not None
                ),
                180,
            )
            assert ready.is_file(), self.report("The worker never became ready.")
            assert _lock_is_held(self.lock), "the worker must hold the update lock"
            assert self.collector.poll() is None, (
                "the collector must not be stopped while the desktop is still running"
            )
            # The desktop sees `ready` and exits; only then may the worker touch the runtime.
            self.desktop.stdin.close()
            try:
                return worker.wait(timeout=300)
            except subprocess.TimeoutExpired:
                pytest.fail(self.report("The worker did not finish."))

    # -- assert --------------------------------------------------------------------

    def installed(self, runtime: Path) -> list:
        """``[version, pip is installed]`` as that runtime's own interpreter sees it."""
        done = subprocess.run(
            [str(runtime / "Scripts" / "python.exe"), "-I", "-c", PROBE],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
            env=self.environment(),
            creationflags=NO_WINDOW,
        )
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    def relaunched(self) -> dict:
        """What the desktop the worker started at the end said about itself."""
        launch = self.data / "desktop-launch.json"
        assert _wait_until(launch.is_file, 60), self.report("No desktop was started.")
        return json.loads(launch.read_text(encoding="utf-8"))

    def database_backups(self) -> list[int]:
        """The row count of each database backup the worker took."""
        counts = []
        for backup in (self.data / "backups").glob("pre-wheel-update-*.db"):
            with contextlib.closing(sqlite3.connect(backup)) as db:
                counts.append(db.execute("SELECT count(*) FROM usage").fetchone()[0])
        return counts

    def report(self, headline: str) -> str:
        lines = [headline]
        logs = ("backup.log", "ensurepip.log", "pip.log", "startup-check.log")
        for path in (
            self.output,
            self.job / "worker-error.txt",
            self.job / "failed",
            *(self.job / name for name in logs),
        ):
            if path.is_file():
                lines += [f"--- {path.name} ---", _read(path)[-3000:]]
        return "\n".join(lines)

    # -- clean up ------------------------------------------------------------------

    def close(self) -> None:
        for process in reversed(self.started):
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
            # The stand-ins leave when their input closes. Anything still here is stopped.
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=30)
        if not _wait_until(self._removed, 5):
            # A desktop the worker started is still running from this install, as the real
            # one would be. Only this install's own interpreters are stopped, by full path.
            runtimes = (self.runtime, *(self.job / name for name in RUNTIME_COPIES))
            programs = [
                str(runtime / "Scripts" / name)
                for runtime in runtimes
                for name in ("python.exe", "pythonw.exe")
            ]
            subprocess.run(
                [
                    str(_powershell()),
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    STOP_STRAYS,
                ],
                check=False,
                capture_output=True,
                timeout=120,
                env={**self.environment(), "STRAY_PROGRAMS": "|".join(programs)},
                creationflags=NO_WINDOW,
            )
            _wait_until(self._removed, 10)

    def _removed(self) -> bool:
        # A runtime holds pip, whose paths can pass MAX_PATH once nested in a job folder.
        shutil.rmtree("\\\\?\\" + str(self.local), ignore_errors=True)
        return not self.local.exists()


@pytest.fixture
def install(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ManagedInstall]:
    if _default_collector_port_is_taken() and not os.environ.get("CI"):
        # The worker refuses to update beside a collector it does not own, and it always
        # looks at the default port. On a developer's computer that is BURNRATE running, not
        # a fault. CI has no such excuse, so there the tests run and report what they find.
        pytest.skip("another program is listening on the default collector port")
    # A short folder name: the worker nests a copy of the runtime inside the job folder.
    managed = ManagedInstall(tmp_path_factory.mktemp("wu").resolve())
    try:
        yield managed
    finally:
        managed.close()


def test_worker_installs_the_new_wheel_and_releases_the_update_lock(install):
    install.start(pip=True)
    install.error_file.write_text("An earlier update stopped.", encoding="utf-8")
    install.diagnostics.write_text("phase: earlier", encoding="utf-8")

    code = install.update(install.wheel(NEW_VERSION))

    assert code == 0, install.report("The worker reported a failed update.")
    assert install.installed(install.runtime) == [NEW_VERSION, True]
    assert not _lock_is_held(install.lock)
    # Stopped by the worker: the desktop leaves the collector running when it exits.
    assert install.collector.wait(timeout=30) != 0
    assert install.relaunched() == {"argv": ["desktop"], "version": NEW_VERSION}
    # pip was already there, so the worker had nothing to bootstrap or to report.
    assert _read(install.job / "ensurepip.log").strip() == ""
    # The copies taken first are still there, and the earlier failure is cleared.
    assert install.installed(install.job / "previous-runtime") == [OLD_VERSION, True]
    assert install.database_backups() == [3]
    assert _read(install.error_file).strip() == ""
    assert not install.diagnostics.exists()
    assert not (install.run_dir / "stopped").exists()
    assert not (install.job / "failed").exists()


def test_worker_restores_the_previous_runtime_when_the_new_version_cannot_start(
    install,
):
    install.start(pip=False)

    # This release installs cleanly, then fails the worker's startup check (no UI bundle).
    code = install.update(install.wheel(NEW_VERSION, ui_html=""))

    assert code == 1, install.report("The worker reported a successful update.")
    # The runtime is the copy taken before the worker bootstrapped pip, not a repaired one.
    assert install.installed(install.runtime) == [OLD_VERSION, False]
    assert install.installed(install.job / "failed-runtime") == [NEW_VERSION, True]
    assert not (install.job / "previous-runtime").exists()
    message = (
        "Update stopped while rebuilding the desktop runtime (The updated desktop did not "
        "pass its startup checks.). The previous version is available."
    )
    assert _read(install.error_file).strip() == message
    assert _read(install.job / "failed").strip() == message
    assert "phase: rebuilding the desktop runtime" in _read(install.diagnostics)
    assert not _lock_is_held(install.lock)
    assert install.relaunched() == {"argv": ["desktop"], "version": OLD_VERSION}
    assert install.database_backups() == [3]
    assert not (install.run_dir / "stopped").exists()
