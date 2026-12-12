"""Verified append-only reductions for active, plain Codex rollouts.

A larger file need not be append-only. Check every byte of the previously
committed prefix before decoding just the suffix. No transcript text or
cursor is written to disk. The persisted file cache still handles restarts.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, replace

from spend_app.adapters.codex_records import (
    ReplayRequired,
    RolloutState,
    reduce_records,
)
from spend_app.adapters.local_common import open_binary_read_only
from spend_app.connection_paths import stat_path
from spend_app.source_health import SourceHealth, parse_jsonl_record

MIN_BYTES = 64 * 1024
_MAX_ACTIVE = 12
_MAX_KEYS = 16384
_BLOCK = 1024 * 1024


@dataclass(frozen=True)
class Boundary:
    signature: tuple
    digest: bytes
    state: RolloutState
    health: SourceHealth
    lines: int
    database: tuple


_lock = threading.Lock()
_active = OrderedDict()


def clear(database=None):
    from spend_app.connection_paths import _database_identity

    db = _database_identity(database) if database is not None else None
    with _lock:
        for key in list(_active):
            if db is None or key[0] == db:
                del _active[key]


def _identity(info):
    return info.st_dev, info.st_ino


def _verified(stream, previous, sha):
    # Size, inode and a tail sample alone miss edits in the middle. Use
    # bounded buffers so verification does not retain or decode old records.
    remaining = previous.signature[0]
    buffer = memoryview(bytearray(min(_BLOCK, remaining)))
    while remaining:
        n = stream.readinto(buffer[:remaining])
        if not n:
            return False
        sha.update(buffer[:n])
        remaining -= n
    return sha.digest() == previous.digest


def _bounded(state):
    # Retain fixed-size identity hashes, never the prior records. Avoid
    # pinning unusually large metadata or a pathological run of aliases.
    if (
        not state.resumable
        or len(state.seen) > _MAX_KEYS
        or len(state.at_timestamp) > 128
    ):
        return False
    if state.tail:
        if len(state.tail.aliases) > 64 or any(
            len(a) > 1024 for a in state.tail.aliases
        ):
            return False
        if len(state.tail.row.model_key) > 512:
            return False
    values = (
        *state.session.values(),
        state.turn,
        state.current_model,
        state.legacy_session,
        state.legacy_model,
        *[k[0] for k in state.at_timestamp],
    )
    return all(
        not isinstance(x, (dict, list)) and (not isinstance(x, str) or len(x) <= 512)
        for x in values
    )


class AppendReader:
    """Stage new boundaries locally until persist_rows has committed."""

    def __init__(self, database, fallback):
        self.database = _identity(stat_path(database))
        self.fallback = fallback
        self.pending = {}
        self.resumed = 0
        self.decoded = 0
        self.verified = 0

    def read(self, path, key, signature):
        if path.suffix.lower() != ".jsonl":
            return (*self.fallback(path), 0)
        with _lock:
            prior = _active.get(key)
        if prior:
            # If this file is no longer eligible, retire its cursor only
            # after the replacement transaction succeeds.
            self.pending[key] = None
        if signature[0] < MIN_BYTES:
            return (*self.fallback(path), 0)
        if prior and (
            prior.database != self.database
            or prior.signature[2] != signature[2]
            or prior.signature[0] > signature[0]
        ):
            prior = None
        if prior and prior.signature == signature:
            # Partial parses are intentionally absent from the durable
            # skip cache. Keep their diagnostics on every unchanged pass.
            self.pending[key] = prior
            return (
                prior.state.session.copy(),
                [],
                deepcopy(prior.health),
                len(prior.state.seen),
            )
        if prior and prior.signature[0] == signature[0]:
            prior = None
        try:
            return self._read(path, key, signature, prior)
        except ReplayRequired:
            # Use the regular parser for corrections and bare CR separators.
            return (*self.fallback(path), 0)

    def _read(self, path, key, signature, prior):
        sha = hashlib.sha256()
        with open_binary_read_only(path) as stream:
            before = os.fstat(stream.fileno())
            if prior and not _verified(stream, prior, sha):
                stream.seek(0)
                sha = hashlib.sha256()
                prior = None
            state = replace(prior.state) if prior else RolloutState()
            health = deepcopy(prior.health) if prior else SourceHealth()
            lines = prior.lines if prior else 0
            start = stream.tell()
            complete = False

            def records():
                nonlocal lines, complete
                # A writer can keep growing the file throughout a scan. Stop
                # at the stat snapshot, leaving later bytes for the next pass.
                remaining = signature[0] - start
                while remaining > 0:
                    raw = stream.readline(remaining)
                    if not raw:
                        raise OSError("Codex rollout truncated during read")
                    remaining -= len(raw)
                    if b"\r" in raw.removesuffix(b"\n").removesuffix(b"\r"):
                        raise ReplayRequired
                    sha.update(raw)
                    complete = raw.endswith(b"\n")
                    lines += 1
                    record, _ = parse_jsonl_record(
                        raw, line_number=lines, location="codex", health=health
                    )
                    if record is not None:
                        yield record

            session, events = reduce_records(
                records(), health, path.stem, checkpoint=state
            )
            end = stream.tell()
            after = stat_path(path)
            if (
                end != signature[0]
                or _identity(before) != _identity(after)
                or after.st_ino != signature[2]
                or after.st_size < end
                or (
                    after.st_size == end
                    and (
                        after.st_mtime_ns != signature[1]
                        or before.st_mtime_ns != after.st_mtime_ns
                    )
                )
            ):
                raise OSError("Codex rollout changed during read")
        if prior:
            self.resumed += 1
            self.verified += start
        self.decoded += end - start
        if complete and _bounded(state):
            self.pending[key] = Boundary(
                signature, sha.digest(), state, health, lines, self.database
            )
        return session, events, health, len(state.seen) - len(events)

    def committed(self, issues):
        with _lock:
            for key, point in self.pending.items():
                if point is None or any(
                    "fragment" in issue or "conflict" in issue for issue in issues
                ):
                    _active.pop(key, None)
                    continue
                _active[key] = point
                _active.move_to_end(key)
            while len(_active) > _MAX_ACTIVE:
                _active.popitem(last=False)
        self.pending.clear()
