"""Restart an interrupted SQLite quarantine without publishing an unverified file.

The startup lock and the database's leaf lock must both be held. The marker
is durable before the first rename. The live file is either the original or
the published replacement. If the swap stopped partway, put only the original
files back and let the normal probe, backup check and staging run again.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from spend_app.connection_paths import is_name_surrogate

SUFFIX = ".restoring"
_SIDECARS = ("-wal", "-shm", "-journal")
_INVALID = (
    "Cannot verify the interrupted database restore. Existing files were preserved."
)


def marker(path: Path) -> Path:
    return Path(f"{path}{SUFFIX}")


def pending(path: Path) -> bool:
    return os.path.lexists(f"{path}{SUFFIX}")


def _identity(path: Path, *, directory: bool = False) -> list[int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not valid or is_name_surrogate(path) or not info.st_ino:
        raise RuntimeError(_INVALID)
    return [info.st_dev, info.st_ino]


def move(source: Path, target: Path) -> None:
    """On Windows a short-lived SQLite reader may still hold a sharing lock."""
    for attempt in range(41):
        try:
            source.replace(target)
            return
        except PermissionError as exc:
            if (
                os.name != "nt"
                or getattr(exc, "winerror", None) not in (32, 33)
                or attempt == 40
            ):
                raise
            time.sleep(0.05)


def _sync_parent(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def begin(path: Path, folder: Path, stage: Path, candidate: Path | None) -> None:
    """Write only basenames and physical identities, never a caller-provided path."""
    note = marker(path)
    if _identity(note) is not None:
        raise RuntimeError(_INVALID)
    payload = {
        "version": 1,
        "original": _identity(path),
        "folder": folder.name,
        "directory": _identity(folder, directory=True),
        "stage": stage.name,
        "replacement": _identity(stage),
        "backup": candidate.name if candidate else None,
    }
    if not all(payload[k] for k in ("original", "directory", "replacement")):
        raise RuntimeError(_INVALID)
    fd, tmp = tempfile.mkstemp(prefix=".burnrate-intent-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, note)
        _sync_parent(note)
    finally:
        Path(tmp).unlink(missing_ok=True)


def finish(path: Path) -> None:
    note = marker(path)
    note.unlink(missing_ok=True)
    _sync_parent(note)


@dataclass(frozen=True)
class Interrupted:
    folder: Path
    backup: str | None
    published: bool


def resume(
    path: Path, find_backup: Callable[[Path], Path | None]
) -> Interrupted | None:
    """Finish housekeeping or roll back a partial swap. Never trust stale staging bytes."""
    note = marker(path)
    if _identity(note) is None:
        return None
    try:
        with note.open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise ValueError
        data = json.loads(raw)
        if data["version"] != 1:
            raise ValueError
        for key in ("original", "replacement", "directory"):
            value = data[key]
            if (
                not isinstance(value, list)
                or len(value) != 2
                or any(type(i) is not int for i in value)
            ):
                raise ValueError
        if not re.fullmatch(
            r"corrupt-[0-9]{8}T[0-9]{6}Z(?:-[a-f0-9]{8})?", data["folder"]
        ):
            raise ValueError
        if not re.fullmatch(r"\.burnrate-restore-[a-z0-9_]{8}", data["stage"]):
            raise ValueError
        backup = data["backup"]
        if backup is not None and not re.fullmatch(r"[^\\/:]+\.db", backup):
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise RuntimeError(_INVALID) from None

    parent = path.parent / "backups"
    folder = parent / data["folder"]
    stage = path.parent / data["stage"]
    if (
        not _identity(parent, directory=True)
        or _identity(folder, directory=True) != data["directory"]
    ):
        raise RuntimeError(_INVALID)
    current = _identity(path)
    old = _identity(folder / path.name)
    staged = _identity(stage)
    if staged and staged != data["replacement"]:
        raise RuntimeError(_INVALID)
    if old and current:
        # The last atomic rename succeeded. Do not roll back later commits.
        if current != data["replacement"] or old != data["original"] or staged:
            raise RuntimeError(_INVALID)
        finish(path)
        return Interrupted(folder, backup, True)
    if (old or current) != data["original"]:
        raise RuntimeError(_INVALID)
    if backup is not None and find_backup(parent) is None:
        # Keep the marker through repeated starts. An interrupted restore
        # from a verified copy must never turn into a fresh initialization.
        raise RuntimeError(
            "Interrupted restore requires a verified backup. Existing files were preserved."
        )

    moves = []
    for suffix in ("", *_SIDECARS):
        target = Path(f"{path}{suffix}")
        source = folder / target.name
        if _identity(source):
            if _identity(target):
                raise RuntimeError(_INVALID)
            moves.append((source, target))
    for source, target in moves:
        move(source, target)
    if staged:
        stage.unlink()
    finish(path)
    try:
        folder.rmdir()
    except OSError:
        pass  # An unexpected file is never removed.
    return Interrupted(folder, backup, False)
