"""What ``burnrate wipe --data`` removes, and what it says about the rest.

The data root (``default_app_dir()``) is BURNRATE's own folder, so everything the app keeps
there is removed. A database placed somewhere else with ``SPEND_DATABASE_PATH`` sits in a folder
BURNRATE does not own: from there only the database files go, plus a folder BURNRATE can prove
is its own. Anything else stays where it is and is named in the report, and so is every target
that could not be removed.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

OWNED_MARKER = ".burnrate-owned"
_MARKER_TEXT = "BURNRATE created this folder. `burnrate wipe --data` removes it.\n"
DATABASE_NAME = "spend.db"
DATA_FILES = (".env", "native-window.json")
DATA_FOLDERS = (".burnrate-auth", "logs", "run", "backups", "snapshots", "updates")
WEBVIEW_CACHE = "burnrate-wv2-sessions"
# Carries BURNRATE's name, so it is BURNRATE's wherever it sits.
_NAMED_FOR_BURNRATE = frozenset({".burnrate-auth"})
# ERROR_SHARING_VIOLATION and ERROR_LOCK_VIOLATION: another handle has the file open.
_SHARING_VIOLATIONS = frozenset({32, 33})

RUNNING_MESSAGE = "BURNRATE is running, so nothing was removed. Stop BURNRATE, then run this command again."
FAILED_MESSAGE = "Some files could not be removed. If BURNRATE is still running, stop it, then run this command again."
_UNPROVEN = "BURNRATE cannot prove it created this, so it was left. Delete it yourself if it is BURNRATE's."
_UNPROVEN_BACKUPS = (
    "BURNRATE cannot prove it created this, so it was left. It may hold copies of the database: "
    "delete it yourself if it is BURNRATE's."
)
_LINK = "A link, which BURNRATE does not follow."
_OTHER_DATABASE = (
    "Not the configured database: SPEND_DATABASE_PATH points somewhere else."
)


@dataclass
class WipeReport:
    removed: list[Path] = field(default_factory=list)
    not_removed: list[tuple[Path, str]] = field(default_factory=list)
    left: list[tuple[Path, str]] = field(default_factory=list)
    running: bool = False

    @property
    def ok(self) -> bool:
        return not self.running and not self.not_removed

    def as_json(self, display: Callable[[Path], str] = str) -> dict[str, object]:
        payload: dict[str, object] = {
            "removed": [display(path) for path in self.removed],
            "notRemoved": [
                {"path": display(path), "reason": reason}
                for path, reason in self.not_removed
            ],
            "left": [
                {"path": display(path), "reason": reason} for path, reason in self.left
            ],
            "running": self.running,
        }
        if self.running:
            payload["message"] = RUNNING_MESSAGE
        elif self.not_removed:
            payload["message"] = FAILED_MESSAGE
        return payload


def create_owned_dir(path: Path) -> None:
    """Create ``path`` like ``mkdir -p`` and, when this call made it, mark it as BURNRATE's.

    A folder that was already there stays unmarked: BURNRATE cannot tell it from someone else's.
    """
    folder = Path(path)
    folder.parent.mkdir(parents=True, exist_ok=True)
    try:
        folder.mkdir()
    except FileExistsError:
        if not folder.is_dir():
            raise
        return
    try:
        (folder / OWNED_MARKER).write_text(_MARKER_TEXT, encoding="utf-8")
    except OSError:
        pass


def _has_marker(folder: Path) -> bool:
    try:
        return stat.S_ISREG((folder / OWNED_MARKER).lstat().st_mode)
    except OSError:
        return False


def _is_link(path: Path) -> bool:
    from spend_app.connection_paths import is_name_surrogate

    try:
        return path.is_symlink() or is_name_surrogate(path)
    except OSError:
        return True


def _same_path(first: Path, second: Path) -> bool:
    try:
        return os.path.normcase(first.resolve()) == os.path.normcase(second.resolve())
    except (OSError, RuntimeError):
        return os.path.normcase(os.path.abspath(first)) == os.path.normcase(
            os.path.abspath(second)
        )


def _reason(error: OSError) -> str:
    if getattr(error, "winerror", None) in _SHARING_VIOLATIONS or error.errno in (
        errno.EBUSY,
        errno.ETXTBSY,
    ):
        return "in use by another process"
    if isinstance(error, PermissionError):
        return "access denied"
    return error.strerror or type(error).__name__


def _remove_file(path: Path, report: WipeReport) -> None:
    if not os.path.lexists(path):
        return
    if _is_link(path):
        report.left.append((path, _LINK))
        return
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except OSError as error:
        report.not_removed.append((path, _reason(error)))
    else:
        report.removed.append(path)


def _remove_folder(path: Path, report: WipeReport) -> None:
    if not os.path.lexists(path):
        return
    if _is_link(path):
        report.left.append((path, _LINK))
        return
    failures: dict[Path, OSError] = {}

    def record(_function, failed, error) -> None:
        if not isinstance(error, FileNotFoundError):
            failures.setdefault(Path(failed), error)

    shutil.rmtree(path, onexc=record)
    if not failures:
        report.removed.append(path)
        return
    # A folder that only failed because something inside it stayed is not a second finding.
    for failed, error in failures.items():
        if not any(failed in other.parents for other in failures):
            report.not_removed.append((failed, _reason(error)))


def _database_files(database: Path) -> tuple[Path, Path, Path]:
    return database, Path(f"{database}-wal"), Path(f"{database}-shm")


def _wipe_beside_database(folder: Path, report: WipeReport) -> None:
    """A folder BURNRATE does not own: remove only what is provably BURNRATE's, name the rest."""
    for name in DATA_FILES:
        if os.path.lexists(folder / name):
            report.left.append((folder / name, _UNPROVEN))
    for name in DATA_FOLDERS:
        path = folder / name
        if not os.path.lexists(path):
            continue
        if name in _NAMED_FOR_BURNRATE or _has_marker(path):
            _remove_folder(path, report)
        else:
            report.left.append(
                (path, _UNPROVEN_BACKUPS if name == "backups" else _UNPROVEN)
            )


def wipe_data(
    database_path: Path,
    *,
    data_root: Path,
    temp_dir: Path,
    is_running: Callable[[Path], bool],
) -> WipeReport:
    """Remove BURNRATE's local data and report what was removed, what could not be, and what was left.

    ``is_running`` answers whether a service holds the single-instance lock for a data root. A
    running service keeps the database open, so nothing is removed while one is found.
    """
    database = Path(database_path)
    root = Path(data_root)
    folder = database.parent
    elsewhere = not _same_path(folder, root)
    report = WipeReport()
    if any(is_running(place) for place in ((root, folder) if elsewhere else (root,))):
        report.running = True
        return report
    for target in _database_files(database):
        _remove_file(target, report)
    if elsewhere:
        _wipe_beside_database(folder, report)
    if not _same_path(root / DATABASE_NAME, database):
        for other in _database_files(root / DATABASE_NAME):
            if os.path.lexists(other):
                report.left.append((other, _OTHER_DATABASE))
    for name in DATA_FILES:
        _remove_file(root / name, report)
    for name in DATA_FOLDERS:
        _remove_folder(root / name, report)
    _remove_folder(Path(temp_dir) / WEBVIEW_CACHE, report)
    return report
