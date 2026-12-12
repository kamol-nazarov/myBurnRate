"""Bounded source inspection. Never returns source content or discovers credentials."""
import fnmatch
import json
import hashlib
import os
import re
import sqlite3
import stat
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

_REAL_LSTAT = os.lstat

APPROVED_ROOT = ContextVar("connection_root", default=None)
APPROVED_REVISION = ContextVar("connection_revision", default=0)
APPROVED_PATTERNS = ContextVar("connection_patterns", default=None)


class LocationError(ValueError):
    pass


class MissingLocation(LocationError):
    """A genuinely absent location, distinct from permission/schema/I/O errors."""


class SampleLimit(LocationError):
    pass


def _lstat_reparse(path):
    """Return ``(fail_closed, stat_result_or_none)`` for Windows reparse checks."""
    if os.name != "nt":
        return False, None
    try:
        target = os.fspath(path)
    except (TypeError, ValueError):
        return True, None
    try:
        return False, os.lstat(target)
    except OSError as exc:
        if _long_path_error(exc, target) and not str(target).startswith("\\\\?\\"):
            try:
                return False, os.lstat(_extended_path(target))
            except FileNotFoundError:
                return False, None
            except (OSError, ValueError):
                return True, None
        return (False, None) if isinstance(exc, FileNotFoundError) else (True, None)
    except ValueError:
        return True, None


def is_junction(path) -> bool:
    """True when ``path`` is a Windows reparse point, or cannot be inspected.

    Uses ``os.lstat(path).st_file_attributes`` directly rather than
    ``Path.is_junction()``, which returns ``False`` on ``OSError``. Missing
    paths (``FileNotFoundError``) return ``False``; any other ``OSError`` or
    ``ValueError`` fails closed (returns ``True``) so callers skip the entry.
    """
    fail, info = _lstat_reparse(path)
    if info is None:
        return fail
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    try:
        return bool(info.st_file_attributes & reparse)
    except AttributeError:
        return True


def is_name_surrogate(path) -> bool:
    """True when ``path`` is a Windows name-surrogate reparse point, or cannot be inspected.

    Non-surrogate reparse points such as cloud placeholders
    (``IO_REPARSE_TAG_CLOUD``, ``0x9000001A``) return ``False``. Missing paths
    (``FileNotFoundError``) return ``False``; any other ``OSError``,
    ``ValueError``, or unreadable reparse metadata fails closed (``True``).
    """
    fail, info = _lstat_reparse(path)
    if info is None:
        return fail
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    try:
        if not (info.st_file_attributes & reparse):
            return False
        return bool(info.st_reparse_tag & 0x20000000)
    except (AttributeError, TypeError):
        return True


def is_plain_dir(path: Path) -> bool:
    """True when ``path`` is a real local directory (not a symlink or junction)."""
    try:
        return not path.is_symlink() and not is_junction(path) and path.is_dir()
    except OSError:
        return False


def is_plain_file(path: Path) -> bool:
    """True when ``path`` is a real local regular file (not a symlink or junction)."""
    try:
        return not path.is_symlink() and not is_junction(path) and path.is_file()
    except OSError:
        return False


def slug_from_name(
    raw: str, *, prefixes: tuple[str, ...] = (), fallback: str = "profile"
) -> str:
    name = raw.lower()
    for prefix in prefixes:
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    else:
        name = name.lstrip(".")
    slug = re.sub(r"[^a-z0-9]+", "-", name).strip("-")[:24].strip("-")
    return slug or fallback


def label_from_slug(
    slug: str, *, fallback: str = "Profile", numeric_prefix: bool = False
) -> str:
    if numeric_prefix and slug.isdigit():
        return f"Profile {slug}"
    return " ".join(part.capitalize() for part in slug.split("-") if part) or fallback


def scan_profile_candidates(
    home: Path, environ, glob_pattern: str, extra_env: str
) -> list[Path]:
    found: list[Path] = []
    try:
        for entry in sorted(home.glob(glob_pattern)):
            if is_plain_dir(entry):
                found.append(entry)
    except OSError:
        pass
    for raw in str(environ.get(extra_env) or "").split(os.pathsep):
        if raw.strip():
            path = Path(raw.strip()).expanduser()
            if is_plain_dir(path):
                found.append(path)
    return found


def _lstat_existing(path):
    try:
        target = os.fspath(path)
    except (TypeError, ValueError):
        return None
    try:
        return os.lstat(target)
    except OSError as exc:
        if _long_path_error(exc, target) and not str(target).startswith("\\\\?\\"):
            try:
                return os.lstat(_extended_path(target))
            except FileNotFoundError:
                return None
        if isinstance(exc, FileNotFoundError):
            return None
        raise


def _same_physical(a, b) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError as exc:
        if not _long_path_error(exc, a) and not _long_path_error(exc, b):
            return False
        try:
            return os.path.samefile(_extended_path(a), _extended_path(b))
        except OSError:
            return False


def _has_surrogate_ancestor(path: Path) -> bool:
    candidate = path
    while candidate.parent != candidate:
        try:
            if candidate.is_symlink() or is_name_surrogate(candidate):
                return True
        except OSError:
            return True
        candidate = candidate.parent
    return False


def _check_local_link_targets(path: Path) -> None:
    """Inspect link targets lexically before resolving or opening them."""
    visited = set()
    for _ in range(40):
        spelling = str(path).replace("/", "\\")
        if spelling.casefold().startswith(("\\??\\unc\\", "\\\\?\\unc\\")) or _plain_path(spelling).startswith("\\\\"):
            raise LocationError("Network locations are not supported.")
        for node in (*reversed(path.parents), path):
            if not node.is_symlink() and not is_name_surrogate(node):
                continue
            if node in visited:
                raise LocationError("The source contains a symbolic link cycle.")
            visited.add(node)
            try:
                target = os.readlink(node)
            except OSError as exc:
                if not _long_path_error(exc,node):
                    raise LocationError("The source link could not be inspected.") from None
                target = os.readlink(_extended_path(node))
            normalized = target.replace("/", "\\").casefold()
            if normalized.startswith(("\\??\\unc\\", "\\\\?\\unc\\")) or _plain_path(normalized).startswith("\\\\"):
                raise LocationError("Network locations are not supported.")
            path = node.parent / Path(_plain_path(target)) / path.relative_to(node)
            break
        else:
            return
    raise LocationError("The source contains too many symbolic links.")


def normalize(raw, meta):
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 2048:
        raise LocationError("Enter a local folder or file on the computer running BURNRATE.")
    raw = raw.strip()
    if (raw.startswith(("\\\\", "//")) or "://" in raw or
            re.search(r'[\x00-\x1f*?\[\]<>|]', raw) or "fakepath" in raw.lower() or
            "$" in raw or (":" in raw[2:]) or "%" in raw):
        raise LocationError("Use a local path, not a URL, network/device path, command or wildcard.")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise LocationError("Use an absolute path or ~/ home path.")
    if path.name.lower() == meta.home_name.lower() and meta.child:
        path = path / meta.child
    try:
        _check_local_link_targets(path)
        path = path.resolve(strict=True)
    except PermissionError:
        raise LocationError("Permission denied. Grant this user read access.") from None
    except FileNotFoundError:
        raise MissingLocation("Location is missing or moved. Choose its current location.") from None
    except OSError:
        raise LocationError("Location could not be inspected. Check source access and filesystem health.") from None
    if str(path).startswith(("\\\\", "//")):
        raise LocationError("Network locations are not supported.")
    if identity(path) in {identity(Path(path.anchor)), identity(Path.home())}:
        raise LocationError("Select the harness folder, not a whole drive or user home.")
    if path.is_file():
        allowed = {"sqlite": {".db", ".sqlite"}, "grok": {".jsonl", ".json"}, "zcode": {".db", ".sqlite", ".jsonl"}, "opencode": {".db", ".sqlite", ".json"}, "jsonl": {".jsonl"}}[meta.shape]
        packed = meta.home_name == ".codex" and path.name.lower().endswith(".jsonl.zst")
        if not packed and path.suffix.lower() not in allowed:
            raise LocationError("Choose the expected database, usage log or CSV file for this source.")
    if not meta.suffix and meta.shape not in {"opencode", "zcode", "grok"} and not path.is_file():
        raise LocationError("This source requires its database or log file, not a home folder.")
    if meta.suffix and not (path.is_file() or path.is_dir()):
        raise LocationError("Expected a readable folder or source file.")
    return str(path)


def identity(path):
    return os.path.normcase(os.path.normpath(str(path)))


def _resolve(path, *, strict):
    """Resolve a path. Windows MAX_PATH failures retry with the extended prefix."""
    _check_local_link_targets(Path(path))
    try:
        resolved = Path(path).resolve(strict=strict)
    except OSError as exc:
        if not _long_path_error(exc, path):
            raise
        resolved = Path(_extended_path(path)).resolve(strict=strict)
    return Path(_plain_path(resolved))


def stat_path(path):
    if not isinstance(path, (str, os.PathLike)) and hasattr(path, "stat"):
        return path.stat()
    try:
        return Path(path).stat()
    except OSError as exc:
        if not _long_path_error(exc, path):
            raise
        return Path(_extended_path(path)).stat()


def readonly_fd(path):
    """Read-only file descriptor. Long Windows paths use the extended prefix."""
    target = os.fspath(path)
    try:
        return os.open(target, os.O_RDONLY)
    except OSError as exc:
        if not _long_path_error(exc, target):
            raise
        return os.open(_extended_path(target), os.O_RDONLY)


def confined(path, root=None):
    root = root or APPROVED_ROOT.get()
    if not root:
        return path if not isinstance(path, (str, os.PathLike)) else Path(path)
    base = Path(root)
    resolved = _resolve(path, strict=True)
    resolved_base = _resolve(base, strict=True)
    if identity(resolved_base) != identity(base) or _has_surrogate_ancestor(base):
        raise LocationError("The saved location changed. Recheck it before collecting.")
    try:
        base_stat = _lstat_existing(base)
        resolved_base_stat = _lstat_existing(resolved_base)
    except OSError:
        raise LocationError("The saved location changed. Recheck it before collecting.") from None
    if base_stat is not None or resolved_base_stat is not None:
        if (
            base_stat is None
            or resolved_base_stat is None
            or (base_stat.st_dev, base_stat.st_ino) != (resolved_base_stat.st_dev, resolved_base_stat.st_ino)
            or not _same_physical(base, resolved_base)
        ):
            raise LocationError("The saved location changed. Recheck it before collecting.")
        if len(resolved.parts) < len(resolved_base.parts) or not resolved.is_relative_to(resolved_base):
            raise LocationError("A source link points outside the approved location.")
        if len(resolved.parts) > len(resolved_base.parts) and base.is_file():
            raise LocationError("A source link points outside the approved location.")
        prefix = Path(*resolved.parts[: len(resolved_base.parts)])
        if not _same_physical(prefix, resolved_base):
            raise LocationError("A source link points outside the approved location.")
        return resolved
    if resolved != base and (base.is_file() or not resolved.is_relative_to(base)):
        raise LocationError("A source link points outside the approved location.")
    return resolved


@contextmanager
def approved(root, revision=0, patterns=None):
    token = APPROVED_ROOT.set(root)
    revision_token = APPROVED_REVISION.set(revision)
    patterns_token = APPROVED_PATTERNS.set(patterns)
    try:
        yield
    finally:
        APPROVED_ROOT.reset(token)
        APPROVED_REVISION.reset(revision_token)
        APPROVED_PATTERNS.reset(patterns_token)


_DATABASE_IDENTITIES: dict[str, str] = {}


def _database_identity(database):
    # One store per process, asked once per source file on every pass.
    key = os.fspath(database)
    found = _DATABASE_IDENTITIES.get(key)
    if found is None:
        found = identity(_resolve(database, strict=False))
        if len(_DATABASE_IDENTITIES) < 64:
            _DATABASE_IDENTITIES[key] = found
    return found


def cache_identity(database, path, parser_version="0.3.0", *, resolved: bool = False):
    path_id = identity(path) if resolved else identity(_resolve(path, strict=False))
    return (_database_identity(database), path_id, APPROVED_REVISION.get(), parser_version)


def file_signature(path, stat=None):
    path = confined(path)
    info = stat or stat_path(path)
    with os.fdopen(readonly_fd(path), "rb") as stream:
        first = stream.read(4096)
        stream.seek(max(0, info.st_size - 4096))
        last = stream.read(4096)
    return (info.st_size, info.st_mtime_ns, getattr(info, "st_ino", 0), getattr(info, "st_ctime_ns", 0), hashlib.blake2b(first + last, digest_size=16).hexdigest())


def matches_parts(parts, pattern, *, prefix=False):
    """Fixed provider patterns; unlike fnmatch('*'), a segment cannot cross '/'."""
    if not parts:
        return prefix or not pattern or all(p == "**" for p in pattern)
    if not pattern:
        return False
    if pattern[0] == "**":
        return matches_parts(parts, pattern[1:], prefix=prefix) or matches_parts(parts[1:], pattern, prefix=prefix)
    return fnmatch.fnmatchcase(parts[0], pattern[0]) and matches_parts(parts[1:], pattern[1:], prefix=prefix)


def _extended_path(path):
    """Windows extended path. FindFirstFile fails at 259 characters with WinError 3."""
    text = os.path.abspath(os.fspath(path))
    if text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def _plain_path(path):
    text = os.fspath(path)
    if text.startswith("\\\\?\\UNC\\"):
        return "\\\\" + text[8:]
    if text.startswith("\\\\?\\"):
        return text[4:]
    return text


def _long_path_error(exc, path=""):
    """True when Windows rejected a path for length, not because it is absent.

    FindFirstFile reports 3 or 206 past MAX_PATH. Opening the same path can
    report 2 (file not found) instead, so a long target is retried once.
    """
    if os.name != "nt":
        return False
    winerror = getattr(exc, "winerror", None)
    if winerror in {3, 206}:
        return True
    text = os.fspath(path or getattr(exc, "filename", "") or "")
    if len(text) < 260:
        return False
    # The C runtime reports a past-MAX_PATH open as errno 2 with no Win32 code.
    return winerror == 2 or getattr(exc, "errno", None) == 2


def _open_scandir(directory):
    try:
        return os.scandir(directory)
    except OSError as exc:
        if not _long_path_error(exc, directory) or str(directory).startswith("\\\\?\\"):
            raise
        return os.scandir(_extended_path(directory))


def _entry_kind(entry):
    """Classify a directory entry. A child past MAX_PATH raises WinError 3 on the plain path."""

    def classify(link, directory, file):
        if link:
            return "link"
        if directory:
            return "dir"
        if file:
            return "file"
        return "other"

    try:
        if entry.is_symlink():
            return "link"
        if os.name == "nt":
            if os.lstat is _REAL_LSTAT:
                reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                try:
                    info = entry.stat(follow_symlinks=False)
                    attrs = getattr(info, "st_file_attributes", None)
                    if attrs is None:
                        if is_junction(entry.path):
                            return "link"
                    elif attrs & reparse:
                        return "link"
                except OSError as exc:
                    if _long_path_error(exc, getattr(entry, "path", "")):
                        raise
                    return "link"
            elif is_junction(entry.path):
                return "link"
        if entry.is_dir(follow_symlinks=False):
            return "dir"
        if entry.is_file(follow_symlinks=False):
            return "file"
        return "other"
    except OSError as exc:
        if not _long_path_error(exc, getattr(entry, "path", "")):
            raise
    extended = _extended_path(_plain_path(entry.path))
    try:
        return classify(
            os.path.islink(extended) or is_junction(extended),
            os.path.isdir(extended),
            os.path.isfile(extended),
        )
    except OSError as exc:
        if _long_path_error(exc, extended):
            return "other"
        raise


def source_file_entries(root, suffix, budget=100000, *, skip_dirs=frozenset(), unreadable=None, newest_first=False):
    """Yield ``(path, stat_result_or_none)`` inside ``root`` without re-resolving every file.

    ``confined(base, root)`` verifies the approved root and its ancestors once;
    ``_entry_kind`` rejects every symlink and Windows reparse point/junction at
    every directory and file step (fail-closed); opening any file still runs
    full ``confined`` verification.

    A sub-folder deleted after its parent was listed is skipped. A sub-folder that
    cannot be listed for any other reason is skipped only for a caller that passes
    a list as ``unreadable``: the kind of problem (``permission_denied`` or
    ``unavailable``, never the path) is appended to it, so the caller can report a
    partial pass. Without the list that error is raised, as it always is for the
    root itself.

    ``newest_first`` visits the sub-folders of each folder in descending name
    order, which is newest first for dated folders, so a reader that only wants
    recent files can keep what it has when ``budget`` runs out.
    """
    base = confined(Path(root), root)
    if base.is_file():
        try:
            yield base, stat_path(base)
        except OSError:
            yield base, None
        return
    visited = 0
    patterns = [p.split("/") for p in ((suffix,) if isinstance(suffix, str) else suffix)]
    stack = [base]
    while stack:
        directory = stack.pop()
        try:
            scan = _open_scandir(directory)
        except OSError as exc:
            if _long_path_error(exc, directory):
                continue
            if directory is base:
                raise
            if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
                # Deleted since its parent was listed: nothing is left there to read.
                # Windows reports this as a path error and already skipped it above.
                continue
            if unreadable is None:
                raise
            unreadable.append("permission_denied" if isinstance(exc, PermissionError) else "unavailable")
            continue
        first_child = len(stack)
        with scan as entries:
            for entry in entries:
                visited += 1
                if visited > budget:
                    raise SampleLimit("Inspection limit reached; the sample does not establish whether usage history is present.")
                # Never traverse links/junctions. Canonical files are checked again at open.
                kind = _entry_kind(entry)
                if kind == "link":
                    continue
                if kind == "dir":
                    if skip_dirs and entry.name in skip_dirs:
                        continue
                    entry_path = Path(_plain_path(entry.path))
                    relative = entry_path.relative_to(base).parts
                    if any(matches_parts(relative, pattern, prefix=True) for pattern in patterns):
                        stack.append(entry_path)
                elif kind == "file":
                    entry_path = Path(_plain_path(entry.path))
                    relative = entry_path.relative_to(base).as_posix()
                    if any(matches_parts(relative.split("/"), pattern) for pattern in patterns):
                        if not entry_path.is_relative_to(base):
                            raise LocationError("A source link points outside the approved location.")
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            info = None
                        yield entry_path, info
        if newest_first:
            # The stack is popped from its end, so the highest name goes last.
            stack[first_child:] = sorted(stack[first_child:], key=lambda path: path.name)


def source_files(root, suffix, budget=100000, *, unreadable=None):
    for path, _info in source_file_entries(root, suffix, budget=budget, unreadable=unreadable):
        yield path


def opencode_files(root, budget=100000):
    root = Path(root)
    patterns = ("**/*.json",) if root.name == "message" else ("message/**/*.json",) if root.name == "storage" else ("opencode*.db", "storage/message/**/*.json")
    return source_files(root, patterns, budget)


def _split_posix_parts(text: str) -> tuple[bool, tuple[str, ...]]:
    norm = str(text or "").replace("\\", "/")
    if not norm:
        return False, ()
    is_drive = len(norm) >= 2 and norm[0].isalpha() and norm[1] == ":"
    if is_drive:
        drive = norm[:2].lower()
        rest = [p for p in norm[2:].split("/") if p and p != "."]
        return True, (drive, *rest)
    if norm.startswith("/"):
        rest = [p for p in norm.split("/") if p and p != "."]
        return True, ("/", *rest)
    rest = [p for p in norm.split("/") if p and p != "."]
    return False, tuple(rest)


def _relative_pattern(pattern, root) -> str | None:
    raw = str(pattern or "").replace("\\", "/")
    if not raw:
        return "*"
    pat_abs, pat_parts = _split_posix_parts(raw)
    _root_abs, root_parts = _split_posix_parts(str(root or ""))

    if root_parts and len(pat_parts) >= len(root_parts):
        lhs = tuple(p.lower() for p in pat_parts[: len(root_parts)]) if os.name == "nt" else pat_parts[: len(root_parts)]
        rhs = tuple(p.lower() for p in root_parts) if os.name == "nt" else root_parts
        if lhs == rhs:
            tail = pat_parts[len(root_parts) :]
            if ".." not in tail:
                return "/".join(tail) or "*"

    if not pat_abs:
        if ".." in pat_parts:
            return None
        return "/".join(pat_parts) or "*"

    root_path = Path(str(root or "").replace("\\", "/"))
    pattern_path = Path(raw)
    if not pattern_path.is_absolute():
        return None
    parts = pattern_path.parts
    wildcard_idx = next(
        (i for i, part in enumerate(parts) if any(ch in part for ch in "*?[")),
        len(parts),
    )
    prefix = Path(*parts[:wildcard_idx]) if wildcard_idx > 0 else None
    suffix_parts = tuple(p for p in parts[wildcard_idx:] if p and p != ".")
    if prefix is None or ".." in suffix_parts:
        return None
    try:
        rel_prefix = prefix.resolve(strict=False).relative_to(root_path.resolve(strict=False))
    except (OSError, ValueError):
        return None
    if ".." in rel_prefix.parts:
        return None
    combined = (*rel_prefix.parts, *suffix_parts)
    return "/".join(combined) or "*"


def _walk_pattern_files(pattern: str, *, skip_dirs=frozenset()) -> list[str] | None:
    """Fast scandir walk for an unconfined glob with a concrete root directory."""
    raw = str(pattern or "").replace("\\", "/")
    if not raw or not any(ch in raw for ch in "*?["):
        return None
    parts = Path(pattern).parts
    wildcard_idx = next(
        (i for i, part in enumerate(parts) if any(ch in part for ch in "*?[")),
        len(parts),
    )
    if wildcard_idx == 0:
        return None
    base = Path(*parts[:wildcard_idx])
    if not base.is_dir():
        return []
    rel_pattern = [p for p in parts[wildcard_idx:] if p and p != "."]
    if not rel_pattern or ".." in rel_pattern:
        return None
    found: list[str] = []
    stack = [base]
    while stack:
        directory = stack.pop()
        try:
            scan = _open_scandir(directory)
        except OSError:
            continue
        with scan as entries:
            for entry in entries:
                kind = _entry_kind(entry)
                if kind == "link":
                    continue
                if kind == "dir":
                    if skip_dirs and entry.name in skip_dirs:
                        continue
                    entry_path = Path(_plain_path(entry.path))
                    relative = entry_path.relative_to(base).parts
                    if matches_parts(relative, rel_pattern, prefix=True):
                        stack.append(entry_path)
                elif kind == "file":
                    entry_path = Path(_plain_path(entry.path))
                    relative = entry_path.relative_to(base).parts
                    if matches_parts(relative, rel_pattern):
                        found.append(str(entry_path))
    return found


def codex_log_patterns(patterns):
    """Include packed copies in the same approved folders. A single file stays a single file."""
    items = [patterns] if isinstance(patterns, str) else list(patterns)
    return list(dict.fromkeys([*items, *(p + ".zst" for p in items if "*" in p and p.endswith(".jsonl"))]))


def adapter_files(pattern, *, skip_dirs=frozenset(), unreadable=None, codex_archives=False):
    """Files matching ``pattern``. ``unreadable`` goes to the scan of an approved root (``source_file_entries``)."""
    root = APPROVED_ROOT.get()
    if not root:
        if skip_dirs:
            walked = _walk_pattern_files(pattern, skip_dirs=skip_dirs)
            if walked is not None:
                return walked
        import glob
        if codex_archives:
            return [name for pat in codex_log_patterns([str(pattern)]) for name in glob.glob(pat, recursive=True)]
        return glob.glob(pattern, recursive=True)
    patterns = APPROVED_PATTERNS.get()
    if not patterns:
        relative = _relative_pattern(pattern, root)
        if relative is None:
            return []
        patterns = relative
    if codex_archives:
        patterns = codex_log_patterns(patterns)
    return [str(p) for p, _info in source_file_entries(root, patterns, skip_dirs=skip_dirs, unreadable=unreadable)]


def transcript_patterns(source, root, fallback="**/*.jsonl"):
    root = Path(root)
    names = ("sessions", "archived_sessions") if source == "codex_local" else ("projects", "transcripts")
    home_name = ".codex" if source == "codex_local" else ".claude"
    broader = root.name == home_name
    if not broader:
        for name in names:
            child = root / name
            if not child.is_symlink() and not is_junction(child) and child.is_dir():
                broader = True
    patterns = [name + "/**/*.jsonl" for name in names] if broader else [fallback]
    return codex_log_patterns(patterns) if source == "codex_local" else patterns


class Inspector:
    def normalize(self, raw, meta):
        return normalize(raw, meta)

    def inspect(self, source, path, meta):
        if source == "traycer_local":
            from spend_app.adapters.traycer_local import inspect_source
            return inspect_source(Path(path))
        if source == "opencode_local":
            from spend_app.adapters.opencode_schema import inspect_source
            return inspect_source(path)
        if source == "antigravity_local":
            from spend_app.adapters.antigravity_cache import files, read_file
            try:
                found, usable, issues = 0, False, []
                for file in files(path, budget=256):
                    rows, errors = read_file(file, limit=16)
                    found += 1
                    usable |= bool(rows)
                    issues.extend(errors)
                    if found == 3:
                        break
                if not found:
                    raise LocationError("No populated Antigravity sync artifacts. Create the cache with its separate producer first.")
                return {"state": "readable", "usableSample": usable, "detail": "Populated cache only; completeness depends on its separate producer." + (" Some sampled records have unavailable identity or invalid metadata." if issues else "")}
            except OSError:
                raise LocationError("Antigravity cache is unavailable or unreadable.") from None
        try:
            if source == "muse_local":
                patterns = ["sessions/**/*.jsonl"] if (Path(path) / "sessions").is_dir() else ["**/*.jsonl"]
            else:
                patterns = transcript_patterns(source, path, meta.suffix or "*") if source in {"codex_local", "claude_local"} else [meta.suffix or "*"]
            if source == "zcode_local":
                patterns = ["cli/db/db.sqlite", "projects/**/*.jsonl"] if Path(path).name == ".zcode" else ["**/*.jsonl"]
            found = 0
            usable = False
            # These collectors report a folder they could not list as a partial pass,
            # so the check before each pass must not fail on one either.
            unreadable = [] if source in {"claude_local", "codex_local", "muse_local", "copilot_local", "qoder_local"} else None
            if source == "grok_local":
                from spend_app.adapters.grok_native import files
                candidates = files(path, budget=256)
            else:
                candidates = source_files(path, patterns, budget=256, unreadable=unreadable)
            for file in candidates:
                if found >= 3:
                    break
                found += 1
                if meta.shape == "sqlite" or source == "zcode_local" and file.suffix.lower() != ".jsonl":
                    with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                        db.execute("PRAGMA query_only=ON")
                        db.set_progress_handler(lambda: 1, 10000)
                        columns = {r[1] for r in db.execute(f'PRAGMA table_info("{meta.table}")')}
                        if source == "zcode_local":
                            from spend_app.adapters.zcode_schema import select_rows, parse_row
                            try:
                                records, modern = select_rows(db, limit=3)
                            except ValueError:
                                raise LocationError("The database has an incompatible ZCode schema.") from None
                            usable |= any(parse_row(record, modern)[0] is not None for record in records)
                            continue
                        if not set(meta.columns) <= columns:
                            raise LocationError("The database has an incompatible source schema.")
                        # Metadata-only columns; no prompts, projections or credential documents.
                        column = meta.columns[0]
                        usable |= db.execute(f'SELECT "{column}" FROM "{meta.table}" LIMIT 1').fetchone() is not None
                else:
                    if source == "codex_local" and file.name.lower().endswith(".jsonl.zst"):
                        from spend_app.adapters.codex_archives import ArchiveError, sample as archive_sample

                        try:
                            sample = archive_sample(file)
                        except ArchiveError:
                            # The collector isolates bad files and reports the exact archive issue.
                            # Do not let a damaged old archive block other sessions in this folder.
                            if Path(path).is_file():
                                raise LocationError("The Codex archive is incomplete or unreadable.") from None
                            continue
                    else:
                        with file.open("rb") as handle:
                            sample = handle.read(131072)
                    if source == "grok_local" and file.name == "signals.json":
                        from spend_app.adapters.grok_native import signal_row
                        from datetime import datetime, UTC
                        try:
                            signal = signal_row(json.loads(sample), file.parent.name, datetime.now(UTC))
                        except ValueError:
                            raise LocationError("Incompatible Grok signal metadata.") from None
                        usable |= bool(signal and signal.unclassified_tokens > 0)
                        continue
                    recognized = not sample.strip()
                    for line in sample.splitlines()[:64]:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(row, dict):
                            continue
                        kind = row.get("type")
                        if source == "codex_local":
                            recognized |= kind in {"session_meta", "event_msg", "response_item", "turn_context"}
                            usable |= kind == "event_msg" and isinstance(row.get("payload"), dict) and row["payload"].get("type") == "token_count"
                        elif source == "claude_local":
                            recognized |= kind in {"user", "assistant", "summary", "system", "progress", "file-history-snapshot"}
                            usable |= kind == "assistant" and isinstance(row.get("message"), dict) and bool(row["message"].get("usage"))
                        elif source == "muse_local":
                            from spend_app.adapters.muse_records import reduce_records
                            recognized |= any(key in row for key in ("kind", "type", "role", "record_type", "payload_type", "schema_version"))
                            usable |= bool(reduce_records([row])[0])
                        elif source == "zcode_local":
                            from spend_app.adapters.zcode_transcript import reduce_records
                            recognized |= row.get("role") in {"user", "assistant", "system"}
                            usable |= bool(reduce_records([row])[0])
                        elif source == "grok_local":
                            from spend_app.adapters.grok_native import reduce_updates
                            from spend_app.adapters.grok_records import reduce_records
                            recognized |= "msg" in row and "sid" in row or isinstance(row.get("params"), dict)
                            usable |= bool(reduce_updates([row])[0] or reduce_records([row])[0])
                        elif source == "copilot_local":
                            recognized |= isinstance(kind, str) and (kind.startswith("session.") or kind.startswith("assistant.") or kind.startswith("user."))
                            usable |= kind == "session.usage_record" and isinstance(row.get("data"), dict) and isinstance(row["data"].get("usage"), dict)
                        elif source == "qoder_local":
                            recognized |= kind in {"user", "assistant", "system", "summary", "progress"} or "sessionId" in row
                            usable |= kind == "assistant" and isinstance(row.get("message"), dict) and isinstance(row["message"].get("usage"), dict)
                    if not recognized:
                        raise LocationError("The sample is not a supported usage log.")
                if found >= 3:
                    break
            if not found and unreadable:
                # Nothing could be sampled and a folder was skipped: that is not "readable".
                raise PermissionError() if "permission_denied" in unreadable else OSError()
            return {"state": "readable", "usableSample": bool(usable), "patterns": patterns, "detail": ("Verified readable." if usable else "Verified readable; no usable history in the bounded sample. You can connect and wait for activity.") + (" Approved subroots: " + ", ".join(p.split("/")[0] for p in patterns) if len(patterns) > 1 else "")}
        except SampleLimit:
            return {"state": "readable", "usableSample": None, "sampleLimited": True, "detail": "The bounded sample was exhausted. History and full source shape remain unverified; collection will report its own result."}
        except PermissionError:
            raise LocationError("Permission denied. Grant this user read access.") from None
        except (OSError, sqlite3.Error):
            raise LocationError("Source unavailable or incompatible. Check its location and permissions.") from None
