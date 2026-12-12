"""Read Codex Zstandard rollouts in place. No extracted transcript on disk."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

from spend_app.adapters.local_common import open_binary_read_only
from spend_app.source_health import parse_jsonl_record

# Bound the decoder window, each record and the total work on one archive.
# If a bound is crossed, reject the file atomically rather than committing a prefix.
MAX_LINE = 32 * 1024 * 1024
MAX_DECOMPRESSED = 1024 * 1024 * 1024
MAX_SAMPLE_INPUT = 2 * 1024 * 1024


class ArchiveError(OSError):
    """A fixed, path-free reason for a retriable archive failure."""


@contextmanager
def _reader(handle):
    from backports import zstd

    try:
        with zstd.ZstdFile(
            handle, "rb", options={zstd.DecompressionParameter.window_log_max: 26}
        ) as reader:
            yield reader
    except (zstd.ZstdError, EOFError):
        raise ArchiveError("codex_archive_invalid_or_truncated") from None


def sample(path: Path, size: int = 131072) -> bytes:
    """Bound compressed input as well as output for a connection check."""
    from spend_app.connection_paths import SampleLimit

    with open_binary_read_only(path) as raw:
        prefix = raw.read(MAX_SAMPLE_INPUT + 1)
    try:
        with _reader(BytesIO(prefix[:MAX_SAMPLE_INPUT])) as reader:
            return reader.read(size)
    except ArchiveError:
        if len(prefix) > MAX_SAMPLE_INPUT:
            raise SampleLimit() from None
        raise


def records(path: Path, health) -> Iterator[dict]:
    with open_binary_read_only(path) as raw, _reader(raw) as reader:
        total = 0
        line_number = 0
        while line := reader.readline(MAX_LINE + 1):
            total += len(line)
            if len(line) > MAX_LINE or total > MAX_DECOMPRESSED:
                raise ArchiveError("codex_archive_limit")
            line_number += 1
            record, _ = parse_jsonl_record(
                line, line_number=line_number, location="codex", health=health
            )
            if record is not None:
                yield record
