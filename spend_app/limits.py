"""Provider quota, activity, and credential-bearing HTTP helpers.

Experimental / undocumented interfaces (may change without notice):

- Antigravity official CLI ``agy usage --json`` quota read
- Antigravity localhost gRPC-Web language-server RPC (fallback only)
- Traycer CLI ``agent profile-rate-limits`` and ``agent list``

Claude plan usage is never fetched with Claude's sign-in: it comes from what
Claude Desktop and Claude Code cache on disk, or from Traycer.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from spend_app.child_environment import child_environment
from typing import Callable
from urllib.parse import urlparse

import httpx

from spend_app.adapters.local_common import sqlite_read_only, folder_name
from spend_app.adapters.traycer_local import projection_index, settings_candidates
from spend_app.connection_paths import source_files as _DEFAULT_CP_SOURCE_FILES
from spend_app.db import connect
from spend_app.integration_policy import authorize, identity_headers
from spend_app.platform_paths import app_support_dir, process_command_lines
from spend_app.platform_paths import executable as platform_executable


_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()
TRAYCER_ACTIVITY_TTL_SECONDS = 15
TRAYCER_ACTIVITY_FALLBACK_SECONDS = 90
GROK_ACTIVITY_MAX_AGE_SECONDS = 5 * 60
# A reset date cannot make an old billing snapshot current. Fifteen minutes
# matches the normal quota-poll cadence while allowing a just-finished Grok
# Build session to settle before BURNRATE marks its reading unavailable.
GROK_QUOTA_MAX_AGE_SECONDS = 15 * 60
CODEX_ACTIVITY_MAX_AGE_SECONDS = 6 * 60 * 60
CODEX_STATE_DB = Path.home() / ".codex" / "state_5.sqlite"
CODEX_HISTORY_DB = Path.home() / ".codex" / "thread_history_1.sqlite"
ZCODE_ACTIVITY_DB = Path.home() / ".zcode" / "cli" / "db" / "db.sqlite"
CLAUDE_PROJECTS_DIR = Path.home() / ".claude" / "projects"
CLAUDE_ACTIVITY_MAX_AGE_SECONDS = 10 * 60
LOCAL_ACTIVITY_MAX_AGE_SECONDS = 6 * 60 * 60
_TRAYCER_ACTIVITY_SNAPSHOTS: dict[str, tuple[float, set[str] | None]] = {}
_TRAYCER_ACTIVITY_REFRESHING: set[str] = set()
_TRAYCER_ACTIVITY_LOCK = threading.Lock()
# (resolved chat.db path, chat_id) -> (version, updated_at, lifecycle summary).
# The activity poll runs every four seconds; parsing every recent projection
# each time cost ~0.4 s of CPU per poll against a 1 GB Traycer store and
# produced max_instances skips. A projection only changes when its op-log
# position (through_seq) advances; that column precedes the JSON so listing it
# is cheap, whereas reading updated_at walks every overflow page.
_LIFECYCLE_CACHE_MAX = 512
_LIFECYCLE_CACHE: OrderedDict[tuple[str, str], tuple[object, int, dict | None]] = OrderedDict()
_ACTIVITY_CACHE_LOCK = threading.Lock()
_CODEX_ACTIVITY_CACHE: OrderedDict[tuple[str, str], tuple[tuple, list[tuple]]] = OrderedDict()
_ZCODE_ACTIVITY_CACHE: OrderedDict[str, tuple[tuple, list[tuple]]] = OrderedDict()
_CLAUDE_ACTIVITY_CACHE: OrderedDict[str, tuple[int, int, tuple | None]] = OrderedDict()
_TRAYCER_CHAT_DB_CACHE: OrderedDict[str, tuple[tuple, str | None, list[tuple[str, dict, int]]]] = OrderedDict()
_CODEX_TAIL_CACHE: OrderedDict[str, tuple[int, int, tuple | None]] = OrderedDict()
_OPENCODE_CRED_CACHE: OrderedDict[tuple[str, str], tuple[tuple, str | None]] = OrderedDict()
_CLAUDE_ACTIVITY_SKIP_DIRS = frozenset({"tool-results", "memory", "workflows"})
_ACTIVITY_DEEP_SWEEP_SECONDS = 30.0
_CLAUDE_SCAN_STATE: dict = {}
_TRAYCER_SCAN_STATE: dict = {}
OPENROUTER_CREDITS_URL = "https://openrouter.ai/api/v1/credits"
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"
CLAUDE_DESKTOP_HISTORY_MAX_AGE_SECONDS = 45 * 60
# Claude Code refreshes its cached plan usage while that profile is in use. An
# older cache is still the latest reading: its fetch time is stored with it
# (``quotas.observed_at``), so the card shows its age, and flags it once it is
# over a day old while the tool is in use. A window whose reset has passed
# reads as reset. A week-old cache is dropped.
CLAUDE_CACHED_USAGE_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
CLAUDE_NO_READING_DETAIL = ("Claude plan usage appears after Claude Code or Claude Desktop fetches it. "
                            "Use Claude Code once and the meter fills in.")
OPENROUTER_ALLOWED_HOSTS = frozenset({"openrouter.ai"})
DEEPSEEK_ALLOWED_HOSTS = frozenset({"api.deepseek.com"})
ZAI_QUOTA_ALLOWED_HOSTS = frozenset({"api.z.ai"})
OPENCODE_GO_ALLOWED_HOSTS = frozenset({"opencode.ai"})
MUSE_QUOTA_ALLOWED_HOSTS = frozenset({"api.meta.ai"})
ANTIGRAVITY_RPC_ALLOWED_HOSTS = frozenset({"127.0.0.1"})
ZAI_QUOTA_URL = "https://api.z.ai/api/monitor/usage/quota/limit"
MUSE_QUOTA_URL = "https://api.meta.ai/muse-code/key"
# Undocumented; the same route OpenCode clients use for Go limits.
OPENCODE_GO_USAGE_URL = "https://opencode.ai/zen/go/v1/usage"
OPENCODE_CONSOLE_SERVER = "https://opencode.ai/console"


def reset_activity_cache() -> None:
    with _ACTIVITY_CACHE_LOCK:
        _LIFECYCLE_CACHE.clear()
        _CODEX_ACTIVITY_CACHE.clear()
        _ZCODE_ACTIVITY_CACHE.clear()
        _CLAUDE_ACTIVITY_CACHE.clear()
        _TRAYCER_CHAT_DB_CACHE.clear()
        _CODEX_TAIL_CACHE.clear()
        _OPENCODE_CRED_CACHE.clear()
        _CLAUDE_SCAN_STATE.clear()
        _TRAYCER_SCAN_STATE.clear()


def _sqlite_file_sig(path: Path) -> tuple | None:
    """Cheap stat signature of a SQLite file and its WAL sidecar."""
    try:
        st = path.stat()
    except OSError:
        return None
    main_sig = (st.st_size, st.st_mtime_ns, getattr(st, "st_ino", 0), getattr(st, "st_ctime_ns", 0))
    wal = Path(f"{path}-wal")
    try:
        wst = wal.stat()
        wal_sig = (wst.st_size, wst.st_mtime_ns, getattr(wst, "st_ino", 0))
    except OSError:
        wal_sig = None
    return (main_sig, wal_sig)


def _lru_put(cache: OrderedDict, key, value, max_entries: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > max_entries:
        cache.popitem(last=False)


def _assert_allowed_https_host(url: str, allowed_hosts: frozenset[str]) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in allowed_hosts:
        raise RuntimeError("refusing request to a non-allowlisted host")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _pct_window(
    key: str,
    label: str,
    used: float,
    reset_at: str | None = None,
    *,
    cap_100: bool = True,
    with_remaining: bool = True,
) -> dict:
    pct = max(0.0, min(100.0, float(used)) if cap_100 else float(used))
    window: dict = {"key": key, "label": label, "usedPct": pct}
    if with_remaining:
        window["remainingPct"] = max(0.0, 100.0 - pct)
    window["resetAt"] = reset_at
    return window


def _limit_result(
    key: str,
    name: str,
    status: str,
    detail: str,
    *,
    plan: str | None = None,
    windows: list[dict] | None = None,
    observed_at: str | None = None,
    exc: BaseException | None = None,
    **extra,
) -> dict:
    result: dict = {"key": key, "name": name}
    if plan is not None:
        result["plan"] = plan
    result.update({"status": status, "windows": windows if windows is not None else [], "detail": detail})
    if observed_at is not None:
        result["observedAt"] = observed_at
    result.update(extra)
    if exc is not None:
        result.update(_throttle_fields(exc))
    return result


def _request_provider(
    url: str,
    allowed_hosts: frozenset[str],
    *,
    headers: dict[str, str],
    method: str = "GET",
    json_body: dict | None = None,
    timeout: float = 10,
) -> httpx.Response:
    _assert_allowed_https_host(url, allowed_hosts)
    if method == "POST":
        return httpx.post(
            url, headers=headers, json=json_body, timeout=timeout, trust_env=False, follow_redirects=False
        )
    return httpx.get(url, headers=headers, timeout=timeout, trust_env=False, follow_redirects=False)


def _fetch_provider_json(
    url: str,
    allowed_hosts: frozenset[str],
    *,
    headers: dict[str, str],
    method: str = "GET",
    json_body: dict | None = None,
    timeout: float = 10,
):
    response = _request_provider(
        url, allowed_hosts, headers=headers, method=method, json_body=json_body, timeout=timeout
    )
    response.raise_for_status()
    return response.json()


def _iso_from_seconds(value: int | float | None) -> str | None:
    if not value:
        return None
    return datetime.fromtimestamp(float(value), tz=UTC).isoformat().replace("+00:00", "Z")


def _iso_from_millis(value: int | float | str | None) -> str | None:
    if not value:
        return None
    return _iso_from_seconds(float(value) / 1000)


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _amount(value: object) -> float | None:
    """A finite amount sent as a number or a decimal string ("110.00")."""
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    return _finite_number(value)


def _antigravity_log_path() -> Path:
    return app_support_dir() / "Antigravity" / "logs" / "main.log"


def _antigravity_process_csrf_tokens() -> list[str]:
    """CSRF tokens from running language_server processes.

    Current Antigravity builds no longer write ``--csrf_token`` into main.log.
    The token still exists only on the language-server command line. It is
    kept in memory for the localhost RPC and is never logged.
    """
    return re.findall(r"--csrf_token\s+(\S+)", "\n".join(process_command_lines("language_server")))


def _antigravity_local_connection(log_path: Path | None = None) -> tuple[str, str]:
    """Return Antigravity's current localhost quota endpoint and CSRF token.

    The token authenticates only the app's ephemeral localhost language-server
    RPC. It is read in memory, never returned by the API, persisted, or logged.
    A token is used only when it comes from the same startup as the port.
    Older startups in the log are not paired with the current port.
    """
    path = log_path or _antigravity_log_path()
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - 1_000_000))
            text = handle.read().decode("utf-8", errors="replace")
    except OSError as exc:
        raise RuntimeError("Antigravity local runtime log is unavailable") from exc
    starts = [match.start() for match in re.finditer(r"Starting app", text)] or [0]
    start = starts[-1]
    block = text[start:]
    ports = re.findall(r"Local:\s+https://127\.0\.0\.1:(\d+)/", block)
    tokens = re.findall(r"--csrf_token\s+([^\s]+)", block)
    if ports and tokens:
        return f"https://127.0.0.1:{ports[-1]}", tokens[-1]
    if ports:
        process_tokens = list(dict.fromkeys(_antigravity_process_csrf_tokens()))
        if len(process_tokens) == 1:
            return f"https://127.0.0.1:{ports[-1]}", process_tokens[0]
    raise RuntimeError("Antigravity local quota endpoint is unavailable")


def _grpc_web_json_payload(content: bytes) -> dict:
    offset = 0
    while offset + 5 <= len(content):
        flags = content[offset]
        length = struct.unpack(">I", content[offset + 1 : offset + 5])[0]
        start = offset + 5
        end = start + length
        if end > len(content):
            break
        if flags & 0x80 == 0:
            try:
                payload = json.loads(content[start:end].decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("Antigravity quota response was malformed") from exc
            if isinstance(payload, dict):
                return payload
        offset = end
    raise RuntimeError("Antigravity quota response contained no data frame")


def _antigravity_from_quota_result(payload: dict) -> dict:
    response = payload.get("response") if isinstance(payload.get("response"), dict) else {}
    windows = []
    for group in response.get("groups") or []:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("displayName") or "Antigravity models")
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict) or not bucket.get("bucketId"):
                continue
            remaining = _finite_number(bucket.get("remainingFraction"))
            if remaining is None or not 0 <= remaining <= 1:
                continue
            windows.append(
                {
                    "key": str(bucket["bucketId"]),
                    "label": f"{group_name} · {bucket.get('displayName') or bucket['bucketId']}",
                    "usedPct": (1 - remaining) * 100,
                    "remainingPct": remaining * 100,
                    "resetAt": bucket.get("resetTime"),
                }
            )
    if not windows:
        raise RuntimeError("Antigravity returned no quota windows")
    return {
        "key": "antigravity",
        "name": "Antigravity",
        "plan": "Google AI",
        "status": "exact",
        "observedAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "windows": windows,
        "detail": "Experimental undocumented Antigravity localhost gRPC-Web quota summary; model groups share 5-hour and weekly limits.",
    }


# Antigravity quota comes from the official CLI first (``agy usage --json``,
# only agy >= 1.5.28 has it); the localhost RPC below is a cheap fallback.
# The quota is per account, so the CLI reads the same windows whether or
# not the IDE is open — there is no "isn't running" state any more. Plain
# notes only: no exception class names, ever.
ANTIGRAVITY_UPDATE_DETAIL = "Update the Antigravity CLI (agy) to see quota here."
ANTIGRAVITY_SIGNIN_DETAIL = "Sign in to the Antigravity CLI (agy) to see quota here."
ANTIGRAVITY_TRANSIENT_DETAIL = "Antigravity quota is temporarily unavailable."
ANTIGRAVITY_CLI_TIMEOUT_SECONDS = 45.0
ANTIGRAVITY_CLI_PROBE_TIMEOUT_SECONDS = 10.0
# Each usage probe starts a language server, so probes are rare: the poller
# caches for 5 minutes and even a manual Refresh may probe at most once a
# minute (enforced in _antigravity_limits_uncached).
ANTIGRAVITY_MIN_PROBE_INTERVAL_SECONDS = 60.0
_ANTIGRAVITY_STDOUT_CAP_BYTES = 256 * 1024
_AGY_PROBE_CACHE: dict[tuple, tuple[tuple[int, int, int], bool]] = {}
_ANTIGRAVITY_LAST_RESULT: dict | None = None
_ANTIGRAVITY_LAST_PROBE_MONO = 0.0
_ANTIGRAVITY_PROBE_LOCK = threading.Lock()


def _reset_antigravity_quota_state() -> None:
    """Clear probe/discovery caches (tests; never called in production)."""
    global _ANTIGRAVITY_LAST_RESULT, _ANTIGRAVITY_LAST_PROBE_MONO
    with _ANTIGRAVITY_PROBE_LOCK:
        _AGY_PROBE_CACHE.clear()
        _ANTIGRAVITY_LAST_RESULT = None
        _ANTIGRAVITY_LAST_PROBE_MONO = 0.0


def _agy_usable(path: Path) -> bool:
    """A candidate binary we may run: a real file, not a symlink/reparse
    point, and never anything from the current directory tree."""
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        return False
    if os.name == "nt" and getattr(info, "st_file_attributes", 0) & 0x400:
        return False
    try:
        cwd = Path.cwd().resolve()
        resolved = path.resolve()
    except OSError:
        return False
    return resolved != cwd and cwd not in resolved.parents


def _agy_candidates() -> list[tuple[str, ...]]:
    """agy command prefixes to consider, best-known locations first.

    Each candidate is a command prefix (usually the resolved absolute
    binary path alone) so tests can substitute a stub command.
    """
    home = Path.home()
    exe = "agy.exe" if os.name == "nt" else "agy"
    found: list[tuple[str, ...]] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        if not _agy_usable(path):
            return
        try:
            resolved = path.resolve()
        except OSError:
            return
        key = str(resolved).casefold()
        if key in seen:
            return
        seen.add(key)
        found.append((str(resolved),))

    add(home / ".gemini" / "bin" / exe)
    on_path = shutil.which("agy")
    if on_path:
        add(Path(on_path))
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        add(Path(local_app_data) / "agy" / "bin" / exe)
    t3_root = home / ".t3" / "tools" / "antigravity-acp"
    t3_copies: list[tuple[float, Path]] = []
    if t3_root.is_dir():
        for copy_path in t3_root.glob(f"*/versions/*/{exe}"):
            try:
                t3_copies.append((copy_path.stat().st_mtime, copy_path))
            except OSError:
                continue
    for _mtime, copy_path in sorted(t3_copies, reverse=True):
        add(copy_path)
    return found


def _agy_env() -> dict[str, str]:
    """Environment for agy spawns: the allowlisted system variables only
    (HOME/USERPROFILE/PATH and friends, so the CLI's own sign-in is found),
    plus auto-update off. ``SSH_CONNECTION`` and
    ``AGY_ACP_FORCE_FILE_STORAGE`` are deliberately absent — the allowlist
    drops them, and measured runs on this PC showed the SSH marker makes a
    signed-in agy wrongly report "Please sign in" (0.5 s, exit 1) while
    the identical run without it succeeds (~2 s); force-file-storage made
    no difference to success and would change which credential store the
    CLI reads. Interactive sign-in stays impossible regardless: stdin is
    DEVNULL and stdout/stderr are pipes, never a terminal.
    """
    env = child_environment(AGY_CLI_DISABLE_AUTO_UPDATE="true")
    env.pop("SSH_CONNECTION", None)
    env.pop("AGY_ACP_FORCE_FILE_STORAGE", None)
    return env


def _agy_cwd() -> Path:
    folder = app_support_dir() / "antigravity-cli"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _kill_agy_tree(pid: int) -> None:
    """Kill the process tree rooted at a pid WE spawned (agy starts a
    language_server child). Never called for any other pid."""
    if not pid:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return
        except (OSError, subprocess.TimeoutExpired):
            pass
        return
    # POSIX: _run_agy starts agy in its own session, so the child's
    # process-group id is its pid. Kill exactly that group -- never
    # pgid 0 (our own group) and never any other group.
    if pid <= 0 or pid == os.getpgrp():
        return
    try:
        os.killpg(pid, getattr(signal, "SIGKILL", 9))
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _run_agy(
    command: tuple[str, ...], args: list[str], *, timeout: float
) -> tuple[int | None, bytes, bytes, bool]:
    """Run one agy command safely. Returns (exit code, stdout, stderr,
    timed out). Raw output is never logged or stored by the caller."""
    try:
        process = subprocess.Popen(
            [*command, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(_agy_cwd()),
            env=_agy_env(),
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            start_new_session=os.name != "nt",
        )
    except OSError:
        return (None, b"", b"", False)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_agy_tree(process.pid)
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.communicate(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return (None, b"", b"", True)
    return (process.returncode, stdout or b"", stderr or b"", False)


def _antigravity_loopback_client(base_url: str, *, timeout: float = 8) -> httpx.Client:
    """Return an httpx.Client for Antigravity's loopback gRPC-Web RPC.

    The Antigravity language server embeds an ephemeral self-signed certificate
    (``OU=bundled on purpose``) in memory and writes no certificate or
    fingerprint to disk (verified in ``main.log``, ``language_server.log``, and
    ``daemon/hub_*.json``). Pinning from disk is therefore not possible, so
    ``verify=False`` is centralised here and restricted strictly to
    ``https://127.0.0.1``.
    """
    _assert_allowed_https_host(base_url, ANTIGRAVITY_RPC_ALLOWED_HOSTS)
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "127.0.0.1":
        raise RuntimeError("refusing unverified TLS outside https://127.0.0.1")
    return httpx.Client(
        verify=False,
        timeout=timeout,
        trust_env=False,
        follow_redirects=False,
    )


_AGY_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def _agy_probe(command: tuple[str, ...]) -> tuple[tuple[int, int, int], bool]:
    """(version, supports `usage`) for one candidate, cached on the
    binary's identity (path, size, mtime) so each file is probed once."""
    try:
        info = Path(command[-1]).stat()
        sig: tuple = (command, info.st_size, info.st_mtime_ns)
    except (OSError, IndexError):
        sig = (command, None, None)
    cached = _AGY_PROBE_CACHE.get(sig)
    if cached is not None:
        return cached
    version = (0, 0, 0)
    _code, stdout, stderr, _timed_out = _run_agy(
        command, ["--version"], timeout=ANTIGRAVITY_CLI_PROBE_TIMEOUT_SECONDS
    )
    match = _AGY_VERSION_RE.search((stdout + stderr).decode("utf-8", "replace"))
    if match:
        version = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    _code, stdout, stderr, _timed_out = _run_agy(
        command, ["usage", "--help"], timeout=ANTIGRAVITY_CLI_PROBE_TIMEOUT_SECONDS
    )
    # The help text reaches stderr under Go's flag package; check both.
    capable = b"Show account quota usage" in stdout + stderr
    result = (version, capable)
    _AGY_PROBE_CACHE[sig] = result
    return result


def _resolve_agy_cli() -> tuple[str, ...] | None:
    """The capable candidate with the highest version, or None."""
    best: tuple[str, ...] | None = None
    best_key: tuple[tuple[int, int, int], int] | None = None
    for index, command in enumerate(_agy_candidates()):
        version, capable = _agy_probe(command)
        if not capable:
            continue
        key = (version, -index)
        if best_key is None or key > best_key:
            best, best_key = command, key
    return best


# CLI bucket id -> (card label, window minutes). Unknown groups/buckets are
# skipped: only these four account windows are ever shown or stored.
_AGY_WINDOWS = {
    "gemini-weekly": ("Gemini · Weekly", 10080),
    "gemini-5h": ("Gemini · Five-hour", 300),
    "3p-weekly": ("Claude / GPT · Weekly", 10080),
    "3p-5h": ("Claude / GPT · Five-hour", 300),
}


def _antigravity_windows_from_cli(payload: object) -> list[dict]:
    """Map `command.data.groups[].buckets[]` to the RPC window shape.

    Only these fields are read; anything else in the output (response
    text, token counts, conversation/account data) is never touched.
    """
    data = {}
    if isinstance(payload, dict):
        command = payload.get("command")
        if isinstance(command, dict) and isinstance(command.get("data"), dict):
            data = command["data"]
    windows: list[dict] = []
    seen: set[str] = set()
    for group in data.get("groups") or []:
        if not isinstance(group, dict):
            continue
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            bucket_id = str(bucket.get("id") or "")
            spec = _AGY_WINDOWS.get(bucket_id)
            if spec is None or bucket_id in seen:
                continue
            remaining = _finite_number(bucket.get("remaining_fraction"))
            if remaining is None or not 0 <= remaining <= 1:
                continue
            seen.add(bucket_id)
            label, minutes = spec
            reset = bucket.get("reset_time")
            windows.append({
                "key": bucket_id,
                "label": label,
                "usedPct": (1 - remaining) * 100,
                "remainingPct": remaining * 100,
                "resetAt": reset if isinstance(reset, str) and reset else None,
                "windowMinutes": minutes,
            })
    return windows


def _agy_signin_text(text: str) -> bool:
    low = text.lower()
    return any(phrase in low for phrase in ("sign in", "not signed in", "unauthenticated"))


def _antigravity_cli_windows(
    command: tuple[str, ...], *, timeout: float
) -> tuple[str, list[dict]]:
    """("exact", windows) | ("signin", []) | ("transient", [])."""
    code, stdout, stderr, timed_out = _run_agy(command, ["usage", "--json"], timeout=timeout)
    if timed_out:
        return ("transient", [])
    text = (stdout + stderr).decode("utf-8", "replace")
    if code != 0:
        return ("signin", []) if _agy_signin_text(text) else ("transient", [])
    if len(stdout) > _ANTIGRAVITY_STDOUT_CAP_BYTES:
        return ("transient", [])
    try:
        payload = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ("signin", []) if _agy_signin_text(text) else ("transient", [])
    windows = _antigravity_windows_from_cli(payload)
    return ("exact", windows) if windows else ("transient", [])


def _antigravity_failure(status: str, detail: str) -> dict:
    return {
        "key": "antigravity",
        "name": "Antigravity",
        "plan": "Google AI",
        "status": status,
        "windows": [],
        "detail": detail,
    }


def _antigravity_limits_probe() -> dict:
    state = "unsupported"
    command = _resolve_agy_cli()
    if command is not None:
        state, windows = _antigravity_cli_windows(
            command, timeout=ANTIGRAVITY_CLI_TIMEOUT_SECONDS
        )
        if state == "exact":
            return {
                "key": "antigravity",
                "name": "Antigravity",
                "plan": "Google AI",
                "status": "exact",
                "observedAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "windows": windows,
                "detail": "Antigravity account quota from the official CLI (agy usage).",
            }
    # Cheap fallback: the localhost RPC reads no process and spawns none.
    # Its failure never decides the note — the CLI state above does.
    try:
        return _antigravity_from_quota_result(
            _antigravity_rpc_json("RetrieveUserQuotaSummary", {}, timeout=8)
        )
    except Exception:
        pass
    if state == "signin":
        return _antigravity_failure("unavailable", ANTIGRAVITY_SIGNIN_DETAIL)
    if state == "transient":
        return _antigravity_failure("error", ANTIGRAVITY_TRANSIENT_DETAIL)
    return _antigravity_failure("unavailable", ANTIGRAVITY_UPDATE_DETAIL)


def _antigravity_limits_uncached() -> dict:
    """CLI-first Antigravity quota, probed at most once a minute however
    often callers ask (the poller additionally caches for 5 minutes; this
    floor is what a manual Refresh hits)."""
    global _ANTIGRAVITY_LAST_RESULT, _ANTIGRAVITY_LAST_PROBE_MONO
    with _ANTIGRAVITY_PROBE_LOCK:
        if (
            _ANTIGRAVITY_LAST_RESULT is not None
            and time.monotonic() - _ANTIGRAVITY_LAST_PROBE_MONO
            < ANTIGRAVITY_MIN_PROBE_INTERVAL_SECONDS
        ):
            return copy.deepcopy(_ANTIGRAVITY_LAST_RESULT)
        result = _antigravity_limits_probe()
        _ANTIGRAVITY_LAST_RESULT = copy.deepcopy(result)
        _ANTIGRAVITY_LAST_PROBE_MONO = time.monotonic()
        return result


def _antigravity_rpc_json(method: str, payload: dict, *, timeout: float = 8) -> dict:
    base_url, csrf_token = _antigravity_local_connection()
    request_payload = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    frame = b"\x00" + struct.pack(">I", len(request_payload)) + request_payload
    with _antigravity_loopback_client(base_url, timeout=timeout) as client:
        response = client.post(
            base_url + "/exa.language_server_pb.LanguageServerService/" + method,
            content=frame,
            headers={
                "x-codeium-csrf-token": csrf_token,
                "content-type": "application/grpc-web+json",
                "x-grpc-web": "1",
            },
        )
    response.raise_for_status()
    return _grpc_web_json_payload(response.content)


def _openrouter_credits_uncached(api_key: str | None = None) -> dict:
    """Read account credits with a dedicated OpenRouter management key.

    Never reads an inference key (``OPENROUTER_API_KEY``). The request is sent
    only to allowlisted OpenRouter hosts with ``trust_env=False``.
    """
    key = api_key or os.getenv("OPENROUTER_MANAGEMENT_KEY")
    if not key:
        return _limit_result("openrouter", "OpenRouter", "unavailable", "OPENROUTER_MANAGEMENT_KEY is not configured.", plan="PAYG")
    try:
        payload = _fetch_provider_json(
            OPENROUTER_CREDITS_URL, OPENROUTER_ALLOWED_HOSTS, headers={"Authorization": f"Bearer {key}"}
        )
        data = payload.get("data") or {}
        total = float(data["total_credits"])
        usage = float(data["total_usage"])
        return _limit_result(
            "openrouter", "OpenRouter", "exact",
            "OpenRouter account credits from the read-only management endpoint.",
            plan="PAYG", observed_at=_now_iso(),
            windows=[{"key": "balance", "remainingUsd": max(0.0, total - usage),
                      "totalCreditsUsd": total, "totalUsageUsd": usage}],
        )
    except (httpx.HTTPError, KeyError, TypeError, ValueError, json.JSONDecodeError, RuntimeError) as exc:
        detail = (
            "OpenRouter rejected the key. The credits endpoint takes a management key "
            "(openrouter.ai/settings/management-keys), not an inference key."
            if _rejected(exc)
            else f"OpenRouter credits lookup failed ({type(exc).__name__})."
        )
        return _limit_result("openrouter", "OpenRouter", "error", detail, plan="PAYG", exc=exc)


def _rejected(exc: BaseException) -> bool:
    """True when the provider refused the key itself (HTTP 401/403)."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {401, 403}


def _deepseek_balance_uncached(api_key: str | None = None) -> dict:
    """Read the account balance with the DeepSeek key the user connected.

    The official balance endpoint takes an ordinary API key, so BURNRATE uses
    only the key connected for this purpose (or ``DEEPSEEK_BALANCE_KEY``),
    never one another tool stores. One GET to an allowlisted host, no inference.
    """
    key = api_key or os.getenv("DEEPSEEK_BALANCE_KEY")
    if not key:
        return _limit_result("deepseek", "DeepSeek", "absent", "No DeepSeek key is connected.", plan="PAYG")
    try:
        payload = _fetch_provider_json(
            DEEPSEEK_BALANCE_URL, DEEPSEEK_ALLOWED_HOSTS,
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json", **identity_headers()},
        )
        infos = (payload or {}).get("balance_infos") or []
        by_currency = {str(info.get("currency") or "").upper(): info for info in infos if isinstance(info, dict)}
        info = by_currency.get("USD")
        if info is None:
            detail = ("DeepSeek reported a CNY balance only; BURNRATE shows USD balances."
                      if "CNY" in by_currency else "DeepSeek returned no balance.")
            return _limit_result("deepseek", "DeepSeek", "unavailable", detail, plan="PAYG")
        total = _amount(info.get("total_balance"))
        if total is None:
            return _limit_result("deepseek", "DeepSeek", "unavailable", "DeepSeek returned no USD balance amount.", plan="PAYG")
        return _limit_result(
            "deepseek", "DeepSeek", "exact", "DeepSeek account balance from the official balance endpoint.",
            plan="PAYG", observed_at=_now_iso(),
            windows=[{"key": "balance", "remainingUsd": max(0.0, total),
                      "grantedUsd": _amount(info.get("granted_balance")),
                      "toppedUpUsd": _amount(info.get("topped_up_balance"))}],
        )
    except (httpx.HTTPError, KeyError, TypeError, ValueError, json.JSONDecodeError, RuntimeError) as exc:
        detail = ("DeepSeek rejected the key. Replace it in Connections." if _rejected(exc)
                  else f"DeepSeek balance lookup failed ({type(exc).__name__}).")
        return _limit_result("deepseek", "DeepSeek", "error", detail, plan="PAYG", exc=exc)


def _throttle_fields(exc: BaseException) -> dict:
    """HTTP status and Retry-After (seconds) for a failed provider call.

    The quota lane scheduler backs off on 429 and honours Retry-After, so a
    throttled endpoint is never hit again until the provider says so.
    """
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if not isinstance(status, int):
        return {}
    fields: dict = {"httpStatus": status}
    header = response.headers.get("retry-after") if hasattr(response, "headers") else None
    if header:
        try:
            fields["retryAfterSeconds"] = max(0.0, float(header))
        except ValueError:
            pass
    return fields


def _cached(name: str, ttl_seconds: int, loader: Callable[[], dict]) -> dict:
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get(name)
        if cached and now - cached[0] < ttl_seconds:
            return cached[1]
    value = loader()
    with _CACHE_LOCK:
        _CACHE[name] = (now, value)
    return value


def _tail_rate_limit(path: Path, *, now: datetime | None = None) -> tuple[float, dict] | None:
    """Read only bounded metadata; filter the pool BEFORE selecting a record."""
    from spend_app.adapters.local_common import open_binary_read_only
    from spend_app.codex_quota import observation, newest
    from spend_app.connection_paths import stat_path
    now = now or datetime.now(UTC)
    try:
        size = stat_path(path).st_size
        opener = (
            path.open("rb")
            if not isinstance(path, (str, os.PathLike)) and hasattr(path, "open")
            else open_binary_read_only(path)
        )
        with opener as handle:
            handle.seek(max(0, size - 2_000_000))
            data = handle.read(2_000_000).decode("utf-8", errors="replace")
    except OSError:
        return None
    latest = None
    for line in data.splitlines():
        if '"rate_limits"' not in line:
            continue
        try:
            row = observation(json.loads(line), now)
        except (ValueError, TypeError):
            continue
        latest = newest(latest, row)
    return latest


def _codex_profile_name(key: str) -> str:
    if not key or key == "codex":
        return "Codex"
    slug = key[len("codex-"):] if key.startswith("codex-") else key
    if slug.isdigit():
        label = f"Profile {slug}"
    else:
        label = " ".join(part.capitalize() for part in slug.split("-") if part) or "Profile"
    return f"Codex · {label}"


def _codex_limits(root: Path | None = None, key: str = "codex") -> dict:
    from spend_app.codex_quota import freshness_reason, newest, scope, unresolved_scope
    from spend_app.connection_paths import LocationError, _has_surrogate_ancestor, _lstat_existing, _same_physical, confined, identity, source_files, stat_path
    from spend_app.providers import default_codex_glob
    custom_root = root is not None
    if root is None:
        raw_root = Path(default_codex_glob().replace("\\", "/").removesuffix("/**/*.jsonl"))
    else:
        raw_root = Path(str(root).replace("\\", "/").removesuffix("/**/*.jsonl")).expanduser()
    name = _codex_profile_name(key)
    missing = {"key": key, "name": name, "status": "unavailable", "windows": [],
               "detail": "No verified main Codex weekly snapshot in the bounded local sample. Alternate and unidentified pools are excluded."}
    unavailable = {**missing, "detail": "Codex quota source is unavailable, outside its approved scope, or contains conflicting observations. Check the configured location."}
    unreadable: list[str] = []
    try:
        resolved_root = raw_root.resolve(strict=True)
        if custom_root:
            raw_stat = _lstat_existing(raw_root)
            resolved_stat = _lstat_existing(resolved_root)
            if (
                identity(resolved_root) != identity(raw_root)
                or _has_surrogate_ancestor(raw_root)
                or raw_stat is None
                or resolved_stat is None
                or (raw_stat.st_dev, raw_stat.st_ino) != (resolved_stat.st_dev, resolved_stat.st_ino)
                or not _same_physical(raw_root, resolved_root)
            ):
                return {**missing, "detail": "Codex quota source location changed; re-verify the connection before reading."}
        from spend_app import connection_paths as _cp

        latest = None
        now = datetime.now(UTC)
        now_ts = now.timestamp()
        if _cp.source_files is _DEFAULT_CP_SOURCE_FILES:
            entries = []
            try:
                # Newest dated folders first, passing over a folder that cannot be listed.
                # A tree with more entries than the budget is read up to it and no further,
                # so what a poll leaves out is the oldest folders, never the newest.
                for path, info in _cp.source_file_entries(
                    resolved_root, "**/*.jsonl", budget=5000, unreadable=unreadable, newest_first=True
                ):
                    st = info if info is not None else stat_path(path)
                    entries.append((path, st.st_size, st.st_mtime_ns))
            except _cp.SampleLimit:
                pass
            entries.sort(key=lambda item: item[2], reverse=True)
            for path, size, mtime_ns in entries[:40]:
                cache_key = os.path.normcase(os.fspath(path))
                with _ACTIVITY_CACHE_LOCK:
                    cached = _CODEX_TAIL_CACHE.get(cache_key)
                    if cached is not None and cached[0] == size and cached[1] == mtime_ns:
                        _CODEX_TAIL_CACHE.move_to_end(cache_key)
                        row = cached[2]
                        if row is not None and row[0] > now_ts:
                            row = False
                    else:
                        row = False
                if row is False:
                    row = _tail_rate_limit(confined(path, resolved_root), now=now)
                    with _ACTIVITY_CACHE_LOCK:
                        _lru_put(_CODEX_TAIL_CACHE, cache_key, (size, mtime_ns, row), 128)
                latest = newest(latest, row)
        else:
            candidates = sorted(
                source_files(resolved_root, "**/*.jsonl", budget=5000),
                key=lambda path: stat_path(path).st_mtime,
                reverse=True,
            )[:40]
            for path in candidates:
                row = _tail_rate_limit(confined(path, resolved_root), now=now)
                latest = newest(latest, row)
    except (OSError, LocationError, ValueError):
        return unavailable
    if latest is None:
        # No reading, and part of the tree could not be listed: say the source is unavailable.
        return unavailable if unreadable else missing
    observed, limits = latest
    if limits.get("ambiguous"):
        return {**missing, "detail": "Conflicting main-pool observations at the newest timestamp; wait for a fresh snapshot."}
    window = next(w for w in (limits.get("primary"), limits.get("secondary"))
                  if isinstance(w, dict) and w.get("window_minutes") == 10080)
    observed_at = _iso_from_seconds(observed)
    reset_at = _iso_from_seconds(window["resets_at"])
    reason = freshness_reason(observed_at, reset_at, now)
    if reason:
        return {**missing, "detail": reason, "observedAt": observed_at}
    return {"key": key, "name": name, "status": "exact", "poolId": "codex",
            "plan": f"ChatGPT {str(limits.get('plan_type') or 'unknown').title()}",
            "scope": unresolved_scope(raw_root) if custom_root else scope(resolved_root), "observedAt": observed_at,
            "windows": [{"key": "weekly", "windowMinutes": 10080,
                         "usedPct": window["used_percent"], "remainingPct": 100 - window["used_percent"],
                         "label": "Weekly", "resetAt": reset_at}],
            "detail": "Main Codex pool from local telemetry; other pools excluded."}


def _claude_desktop_usage_path() -> Path | None:
    candidates: list[Path] = [app_support_dir() / "Claude" / "plan-usage-history.json"]
    if os.name == "nt":
        # The Microsoft Store build keeps its copy inside its package folder.
        local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        candidates.extend(
            package / "LocalCache" / "Roaming" / "Claude" / "plan-usage-history.json"
            for package in (local / "Packages").glob("Claude_*")
        )
    existing = [path for path in candidates if path.is_file()]
    return max(existing, key=lambda path: path.stat().st_mtime) if existing else None


def _claude_desktop_limits_uncached(
    path: Path | None = None, *, now: datetime | None = None
) -> dict:
    """Newest exact subscription percentages cached by Claude Desktop.

    Claude Desktop writes this compact provider snapshot every 15 minutes.
    It contains only timestamp, organization id, and five-hour/weekly integer
    utilization—no prompts or responses. Reset timestamps are not present and
    therefore remain unavailable rather than inferred.
    """
    history_path = path or _claude_desktop_usage_path()
    if history_path is None:
        raise RuntimeError("Claude Desktop usage history is unavailable")
    try:
        payload = json.loads(history_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("Claude Desktop usage history is unreadable") from exc
    samples = payload.get("samples") if isinstance(payload, dict) else None
    if not isinstance(samples, list):
        raise RuntimeError("Claude Desktop usage history contained no samples")
    sample = next(
        (
            item
            for item in reversed(samples)
            if isinstance(item, dict)
            and isinstance(item.get("u"), dict)
            and _finite_number(item.get("t")) is not None
        ),
        None,
    )
    if sample is None:
        raise RuntimeError("Claude Desktop usage history contained no samples")
    observed_at = _iso_from_millis(sample.get("t"))
    observed = datetime.fromisoformat(observed_at.replace("Z", "+00:00")) if observed_at else None
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    if observed is None or moment - observed > timedelta(seconds=CLAUDE_DESKTOP_HISTORY_MAX_AGE_SECONDS):
        raise RuntimeError("Claude Desktop usage history is stale")
    usage = sample["u"]
    windows = [
        _pct_window(key, label, used)
        for key, label, field in (("5h", "5-hour window", "fh"), ("weekly", "Weekly · all models", "sd"))
        if (used := _finite_number(usage.get(field))) is not None
    ]
    if not windows:
        raise RuntimeError("Claude Desktop usage history omitted utilization")
    return _limit_result(
        "claude-code", "Claude Code", "exact",
        "Claude Desktop local provider usage history; exact account percentages "
        "sampled every 15 minutes. Reset timestamps are not present in this source.",
        plan="Claude Max", observed_at=observed_at, windows=windows,
    )


def _claude_scoped_key(display_name: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(display_name or "").strip().lower()).strip("-")
    return f"weekly-{slug}" if slug else fallback


def _claude_usage_windows(usage: dict) -> list[dict]:
    """5-hour, weekly, and model-scoped weekly windows (e.g. Fable) from Claude Code's cached plan usage."""
    windows: list[dict] = []
    seen_keys: set[str] = set()
    for src_key, win_key, label in (("five_hour", "5h", "5-hour window"), ("seven_day", "weekly", "Weekly window")):
        window = usage.get(src_key)
        used = _finite_number(window.get("utilization")) if isinstance(window, dict) else None
        if used is not None:
            seen_keys.add(win_key)
            windows.append(_pct_window(win_key, label, used, window.get("resets_at")))

    raw_limits = usage.get("limits")
    if isinstance(raw_limits, list):
        kind_specs = {"session": ("5h", "5-hour window"), "weekly_all": ("weekly", "Weekly window")}
        for index, item in enumerate(raw_limits):
            used = _finite_number(item.get("percent")) if isinstance(item, dict) else None
            if used is None:
                continue
            kind = str(item.get("kind") or "").strip().lower()
            group = str(item.get("group") or "").strip().lower()
            spec = kind_specs.get(kind)
            if spec is not None and spec[0] not in seen_keys:
                win_key, label = spec
            elif kind == "weekly_scoped" or (group == "weekly" and isinstance(item.get("scope"), dict)):
                scope = item.get("scope") if isinstance(item.get("scope"), dict) else {}
                model_scope = scope.get("model") if isinstance(scope.get("model"), dict) else {}
                display_name = str(model_scope.get("display_name") or model_scope.get("displayName") or "").strip()
                if not display_name:
                    continue
                win_key = _claude_scoped_key(display_name, f"weekly-model-{index}")
                if win_key in seen_keys:
                    continue
                label = f"Weekly · {display_name}"
            else:
                continue
            seen_keys.add(win_key)
            windows.append(_pct_window(win_key, label, used, item.get("resets_at")))
    return windows


def _past_reset(window: dict, moment: datetime) -> dict:
    """A cached window whose reset has passed: nothing used since.

    Weekly windows (including model-scoped weekly pools like Fable) reset on a
    fixed 7-day cadence, so their next reset is known. A 5-hour window starts
    with the next message, so it has no reset yet.
    """
    raw = window.get("resetAt")
    try:
        reset = datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else None
    except ValueError:
        return window
    if reset is None or reset.tzinfo is None or reset > moment:
        return window
    next_reset = None
    win_key = str(window.get("key") or "")
    if win_key == "weekly" or win_key.startswith("weekly-"):
        next_reset = reset
        while next_reset <= moment:
            next_reset += timedelta(days=7)
    return {**window, "usedPct": 0.0, "remainingPct": 100.0,
            "resetAt": next_reset.isoformat().replace("+00:00", "Z") if next_reset else None}


def claude_cached_usage(state_path: Path, *, key: str, plan: str | None = None, now: datetime | None = None) -> dict:
    """Plan usage Claude Code cached for its signed-in account (no network).

    Claude Code stores the plan usage it last fetched in the profile's
    ``.claude.json`` as ``cachedUsageUtilization``, stamped with the fetch
    time and the account it belongs to. It is used while it still belongs to
    the profile's signed-in account and is less than a week old.
    """
    from spend_app.claude_accounts import account_uuid, read_state

    state = read_state(state_path)
    cached = state.get("cachedUsageUtilization")
    if not isinstance(cached, dict) or not isinstance(cached.get("utilization"), dict):
        raise RuntimeError("Claude Code has not cached plan usage for this profile")
    owner = account_uuid(state)
    if not owner or cached.get("accountUuid") != owner:
        raise RuntimeError("Claude Code's cached usage belongs to a different account")
    observed_at = _iso_from_millis(cached.get("fetchedAtMs"))
    if not observed_at:
        raise RuntimeError("Claude Code's cached usage has no fetch time")
    observed = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    if moment - observed > timedelta(seconds=CLAUDE_CACHED_USAGE_MAX_AGE_SECONDS):
        raise RuntimeError("Claude Code's cached usage is stale")
    windows = [_past_reset(window, moment) for window in _claude_usage_windows(cached["utilization"])]
    if not windows:
        raise RuntimeError("Claude Code's cached usage omitted utilization")
    return {
        "key": key,
        "name": "Claude Code",
        "plan": plan or "Claude",
        "status": "exact",
        "observedAt": observed_at,
        "windows": windows,
        "detail": "Plan usage Claude Code fetched for this account and cached in its profile.",
    }


def _claude_no_reading(key: str, plan: str | None = None) -> dict:
    return {"key": key, "name": "Claude Code", "plan": plan or "Claude", "status": "unavailable",
            "windows": [], "detail": CLAUDE_NO_READING_DETAIL}


def _newest_claude_cached_usage(state_path: Path, *, key: str, plan: str | None, owner: str | None = None,
                                now: datetime | None = None) -> dict:
    """The newest valid cached reading for a lane's account across every folder signed into it.

    The lane's own state file is read first and wins ties. Other folders (Traycer-managed profiles, other
    config dirs) only supply a reading when it is newer, so a lane whose own folder has gone idle still
    follows the account's usage. A lane without an account UUID reads only its own state file.
    """
    from spend_app import claude_accounts

    try:
        best, error = claude_cached_usage(state_path, key=key, plan=plan, now=now), None
    except Exception as exc:
        best, error = None, exc
    owner = owner or claude_accounts.account_uuid(claude_accounts.read_state(state_path))
    if not owner:
        if best is None:
            raise error
        return best
    own = claude_accounts._safe_identity(state_path)
    for folder in claude_accounts.account_folders(owner):
        if own is not None and claude_accounts._safe_identity(folder.state_path) == own:
            continue
        try:
            reading = claude_cached_usage(folder.state_path, key=key, plan=plan, now=now)
        except Exception:
            continue
        if best is None or reading["observedAt"] > best["observedAt"]:
            best = reading
    if best is None:
        raise error
    return best


def _claude_limits_uncached(*, key: str = "claude-code", now: datetime | None = None) -> dict:
    """The default Claude Code profile's cached plan usage, else no reading."""
    from spend_app.claude_accounts import plan_name, primary_state_path, read_state

    state_path = primary_state_path(Path.home(), os.environ)
    try:
        return _newest_claude_cached_usage(state_path, key=key, plan=plan_name(read_state(state_path)), now=now)
    except Exception:
        return _claude_no_reading(key)


def claude_account_limits(account, *, now: datetime | None = None) -> tuple[dict, str]:
    """An extra Claude account's quota from the newest cached usage of its account."""
    try:
        reading = _newest_claude_cached_usage(account.state_path, key=account.key, plan=account.plan,
                                              owner=account.account_uuid or None, now=now)
        return reading, "claude_code_cache"
    except Exception:
        return _claude_no_reading(account.key, account.plan), "claude_code_cache"


MUSE_IDLE_DETAIL = ("Muse Code reports usage only for a few hours after you use it, and it has not been used "
                    "recently. The meter fills in the next time you use Muse Code.")


def _muse_limits_uncached() -> dict:
    allowed, reason = authorize("muse_quota_endpoint")
    if not allowed:
        return _limit_result("muse", "Muse Code", "unavailable", reason)
    auth_override = os.environ.get("MUSE_AUTH_PATH", "").strip()
    auth_path = Path(auth_override) if auth_override else (Path.home() / ".config" / "muse" / "auth.json")
    token = None
    try:
        raw = json.loads(auth_path.read_text(encoding="utf-8"))
        meta = ((raw.get("providers") or {}).get("meta") if isinstance(raw, dict) else None) or {}
        if isinstance(meta, dict):
            token = str(meta.get("access_token") or "").strip() or None
    except (OSError, json.JSONDecodeError, AttributeError):
        token = None
    if not token:
        return _limit_result("muse", "Muse Code", "unavailable", "No Muse Code Meta access token was found.")
    try:
        payload = _fetch_provider_json(
            MUSE_QUOTA_URL,
            MUSE_QUOTA_ALLOWED_HOSTS,
            method="POST",
            json_body={},
            timeout=15,
            headers={
                "Authorization": f"Bearer {token}",
                "x-api-version": "1.0.0",
                "Content-Type": "application/json",
                "Accept": "application/json",
                **identity_headers(),
            },
        )
    except Exception as exc:
        return _limit_result("muse", "Muse Code", "error", f"Muse Code quota lookup failed ({type(exc).__name__}).", exc=exc)
    # The key mint answers account/subscription fields on every call but
    # carries subs_usage only while a 5-hour window is open, i.e. within a few
    # hours of using Muse Code (observed 2026-10-23: the last reading came 3
    # minutes before its 5-hour reset; nothing after, though the weekly window
    # ran 3 more days). The CLI also learns usage from stream frames that are
    # not stored. Absence is "no observation", never an inferred 0%.
    subs_usage = (payload.get("subs_usage") if isinstance(payload, dict) else None) or {}
    if not isinstance(subs_usage, dict):
        subs_usage = {}
    tier_raw = str((payload.get("subs_tier_name") if isinstance(payload, dict) else "") or "Muse Code Power Usage").strip()
    plan = tier_raw[len("Muse Code "):].strip() if tier_raw.lower().startswith("muse code ") else (tier_raw or "Power Usage")
    windows = [
        _pct_window(out_key, label, used, _iso_from_seconds(_finite_number(win.get("resets_at"))))
        for out_key, label, src_key in (("5h", "5-hour window", "window"), ("weekly", "Weekly window", "weekly"))
        if isinstance((win := subs_usage.get(src_key)), dict)
        and (used := _finite_number(win.get("used_percent"))) is not None
    ]
    return _limit_result(
        "muse", "Muse Code",
        "exact" if windows else "unavailable",
        "Meta Muse Code quota endpoint; 5-hour and weekly subscription windows." if windows else MUSE_IDLE_DETAIL,
        plan=plan, observed_at=_now_iso(), windows=windows,
    )


def _zai_coding_plan_keys() -> list[str]:
    """Every stored Z.AI Coding Plan key, the one that last answered first.

    OpenCode 1 and 2, ZCode and the GLM ACP agent each keep their own copy;
    a key replaced in one tool leaves a rejected copy in the others.
    """
    home = Path.home()

    def read(path: Path, *names: str):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            for name in names:
                value = value.get(name) or {}
            return value
        except (OSError, json.JSONDecodeError, AttributeError):
            return None

    keys = [
        read(home / ".local" / "share" / "opencode" / "auth.json", "zai-coding-plan", "key"),
        _opencode_credential("zai-coding-plan"),
        read(home / ".zcode" / "v2" / "config.json", "provider", "builtin:zai-coding-plan", "options", "apiKey"),
        os.environ.get("Z_AI_API_KEY"),
        read(home / ".config" / "glm-acp-agent" / "credentials.json", "z_ai_api_key"),
    ]
    keys = list(dict.fromkeys(key.strip() for key in keys if isinstance(key, str) and key.strip()))
    with _ZAI_ACCEPTED_KEY_LOCK:
        accepted_key = _ZAI_ACCEPTED_KEY["key"]
    keys.sort(key=lambda key: key != accepted_key)
    return keys


_ZAI_ACCEPTED_KEY: dict = {"key": None}
_ZAI_ACCEPTED_KEY_LOCK = threading.Lock()


def _zai_rejected(response: httpx.Response, payload) -> bool:
    if response.status_code in (401, 403):
        return True
    return isinstance(payload, dict) and payload.get("success") is False and payload.get("code") in (401, 1000, 1001, 1002)


def _zai_limits_uncached() -> dict:
    allowed, reason = authorize("zai_quota_endpoint")
    if not allowed:
        return _limit_result("opencode", "Z.AI Coding Plan", "unavailable", reason)
    keys = _zai_coding_plan_keys()
    if not keys:
        return _limit_result("opencode", "Z.AI Coding Plan", "unavailable", "No OpenCode or ZCode Coding Plan key was found.")
    payload = None
    try:
        for token in keys:
            response = _request_provider(
                ZAI_QUOTA_URL, ZAI_QUOTA_ALLOWED_HOSTS, timeout=15,
                headers={"Authorization": token, "Accept-Language": "en-US,en", "Content-Type": "application/json", **identity_headers()},
            )
            try:
                body = response.json()
            except ValueError:
                body = None
            if _zai_rejected(response, body):
                continue
            response.raise_for_status()
            payload = body if isinstance(body, dict) else {}
            with _ZAI_ACCEPTED_KEY_LOCK:
                _ZAI_ACCEPTED_KEY["key"] = token
            break
    except Exception as exc:
        return _limit_result("opencode", "Z.AI Coding Plan", "error", f"Z.AI quota lookup failed ({type(exc).__name__}).", exc=exc)
    if payload is None:
        return _limit_result(
            "opencode", "Z.AI Coding Plan", "error",
            "Z.AI rejected every stored Coding Plan key (Authentication Failed). Update the key in OpenCode, ZCode or glm-acp-agent.",
        )
    limits = (payload.get("data") or {}).get("limits") or []
    windows = []
    for index, limit in enumerate(limits):
        number = int(limit.get("number") or 0)
        win_key = "5h" if number == 5 else "weekly" if number == 1 else str(index)
        label = "5-hour credits" if number == 5 else "Weekly credits" if number == 1 else f"Quota {index + 1}"
        maximum = int(limit.get("usage") or 0)
        has_current = limit.get("currentValue") is not None
        used_pct = _finite_number(limit.get("percentage"))
        if not has_current and used_pct is None:
            used, limit_val, remaining = None, maximum or None, None
        else:
            used = int(limit.get("currentValue") or 0)
            if used_pct is None and maximum:
                used_pct = used / maximum * 100
            limit_val = maximum
            remaining = int(limit.get("remaining") or max(0, maximum - used))
        windows.append({
            "key": win_key, "label": label, "usedPct": used_pct, "used": used,
            "limit": limit_val, "remaining": remaining, "resetAt": _iso_from_millis(limit.get("nextResetTime")),
        })
    weekly_limit = next((window.get("limit") for window in windows if window["key"] == "weekly"), None)
    plan = {140000: "Max", 60000: "Pro", 10000: "Lite"}.get(weekly_limit, "Coding Plan")
    measured = any(window.get("usedPct") is not None or window.get("used") is not None for window in windows)
    return _limit_result(
        "opencode", "Z.AI Coding Plan", "exact" if measured else "unavailable",
        "Official Z.AI Coding Plan quota endpoint shared by OpenCode and ZCode.",
        plan=plan, observed_at=_now_iso(), windows=windows,
    )


def _opencode_credential(integration_id: str, database: Path | None = None) -> str | None:
    """An API key OpenCode 2 stores for ``integration_id`` in its own database.

    Read-only, following OpenCode's own choice: the active (or not
    deactivated) credential, newest first. Console keys must belong to the
    hosted OpenCode console. ``database`` names an extra profile's store.
    """
    from spend_app.providers import default_opencode_database

    path = Path(database) if database is not None else Path(os.environ.get("OPENCODE_DB") or default_opencode_database())
    sig = _sqlite_file_sig(path)
    if sig is None:
        return None
    cache_key = (integration_id, os.path.normcase(os.path.abspath(os.fspath(path))))
    with _ACTIVITY_CACHE_LOCK:
        cached = _OPENCODE_CRED_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            _OPENCODE_CRED_CACHE.move_to_end(cache_key)
            return cached[1]
    result: str | None = None
    try:
        connection = sqlite_read_only(path)
        try:
            row = connection.execute(
                "SELECT value FROM credential WHERE integration_id=? AND active IS NOT 0 "
                "ORDER BY active DESC, time_created DESC, id DESC LIMIT 1",
                (integration_id,),
            ).fetchone()
        finally:
            connection.close()
        value = json.loads(row[0]) if row and row[0] else {}
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None
    if isinstance(value, dict) and value.get("type") in {"key", "api"}:
        server = str(((value.get("metadata") or {}) if isinstance(value.get("metadata"), dict) else {}).get("server") or "")
        if not (integration_id == "opencode" and server and server.rstrip("/") != OPENCODE_CONSOLE_SERVER):
            key = value.get("key")
            result = key.strip() if isinstance(key, str) and key.strip() else None
    with _ACTIVITY_CACHE_LOCK:
        _lru_put(_OPENCODE_CRED_CACHE, cache_key, (sig, result), 16)
    return result


def _opencode_go_keys(database: Path | None = None) -> list[str]:
    """Keys that may read Go usage: the Console key first, then a Go-only key.

    ``database`` names an extra profile's store; only the default profile
    also takes ``OPENCODE_API_KEY``.
    """
    keys = [_opencode_credential("opencode", database)]
    from spend_app.providers import default_opencode_database

    auth_path = (Path(database) if database is not None else default_opencode_database()).parent / "auth.json"
    try:
        entry = (json.loads(auth_path.read_text(encoding="utf-8")) or {}).get("opencode-go") or {}
        if isinstance(entry, dict) and entry.get("type") == "api":
            keys.append(str(entry.get("key") or "").strip() or None)
    except (OSError, ValueError, AttributeError):
        pass
    if database is None:
        keys.append(os.environ.get("OPENCODE_API_KEY", "").strip() or None)
    return list(dict.fromkeys(key for key in keys if key))


def _opencode_go_limits_uncached(database: Path | None = None, *, provider_key: str = "opencode-go") -> dict:
    allowed, reason = authorize("opencode_go_quota")
    if not allowed:
        return _limit_result(provider_key, "OpenCode Go", "unavailable", reason, plan="Go")
    keys = _opencode_go_keys(database) if database is not None else _opencode_go_keys()
    if not keys:
        return _limit_result(provider_key, "OpenCode Go", "absent", "No OpenCode Console or Go key was found.", plan="Go")
    try:
        response = None
        for key in keys:
            response = _request_provider(
                OPENCODE_GO_USAGE_URL, OPENCODE_GO_ALLOWED_HOSTS,
                headers={"Authorization": f"Bearer {key}", "Accept": "application/json", **identity_headers()},
            )
            # A Console key without Go answers 401/403; a separate Go key may still work.
            if response.status_code not in {401, 403}:
                break
        if response is None or response.status_code in {401, 403}:
            return _limit_result(provider_key, "OpenCode Go", "absent", "This OpenCode account has no Go subscription.", plan="Go")
        response.raise_for_status()
        usage = (response.json() or {}).get("usage") or {}
    except Exception as exc:
        return _limit_result(provider_key, "OpenCode Go", "error", f"OpenCode Go usage lookup failed ({type(exc).__name__}).", plan="Go", exc=exc)
    windows = [
        _pct_window(out_key, label, used, window.get("resetsAt") if isinstance(window.get("resetsAt"), str) else None, with_remaining=False)
        for out_key, label, source_key in (("5h", "5-hour window", "rolling"), ("weekly", "Weekly window", "weekly"), ("monthly", "Monthly window", "monthly"))
        if isinstance((window := usage.get(source_key) if isinstance(usage, dict) else None), dict)
        and (used := _finite_number(window.get("percent"))) is not None
    ]
    return _limit_result(
        provider_key, "OpenCode Go",
        "exact" if windows else "unavailable",
        "OpenCode Go usage endpoint (undocumented); dollar limits per 5 hours, week and month."
        if windows else "The OpenCode Go usage endpoint returned no usage windows.",
        plan="Go", observed_at=_now_iso(), windows=windows,
    )


def _grok_from_traycer_result(data: dict, *, now: datetime | None = None) -> dict:
    rate_limits = data.get("rateLimits") if isinstance(data, dict) else None
    if not isinstance(rate_limits, dict) or not rate_limits.get("available"):
        return _grok_unavailable("Experimental Traycer CLI profile-rate-limits did not expose a Grok Build provider quota.")
    plan = rate_limits.get("subscriptionTier") or "SuperGrok"
    period = rate_limits.get("period") or {}
    used = _finite_number(period.get("usedPercent"))
    if used is None:
        return _grok_unavailable("Experimental Traycer CLI profile-rate-limits omitted the Grok Build weekly percentage.", plan)
    observed_at = _iso_from_millis(data.get("usageUpdatedAt"))
    if observed_at is None:
        return _grok_unavailable("Experimental Traycer CLI profile-rate-limits omitted when its Grok Build percentage was observed.", plan)
    try:
        observed = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    except ValueError:
        observed = None
    if observed is None or observed.tzinfo is None:
        return _grok_unavailable("Experimental Traycer CLI profile-rate-limits did not contain a usable Grok Build observation time.", plan)
    if now is not None and now.astimezone(UTC) - observed.astimezone(UTC) > timedelta(seconds=GROK_QUOTA_MAX_AGE_SECONDS):
        return _grok_unavailable("Experimental Traycer CLI Grok Build percentage is older than 15 minutes and is not reused.", plan)
    on_demand_cap = _finite_number(rate_limits.get("onDemandCap")) or 0.0
    return _limit_result(
        "grok", "Grok Build", "exact",
        "Experimental Traycer CLI profile-rate-limits; read-only Grok Build provider quota.",
        plan=plan, observed_at=observed_at,
        windows=[_pct_window("weekly", "Weekly Grok Build", used,
                             _iso_from_millis(period.get("resetsAt") or rate_limits.get("periodEnd")), cap_100=False)],
        onDemand={"enabled": on_demand_cap > 0,
                  "usedUsd": _finite_number(rate_limits.get("onDemandUsed")) or 0.0,
                  "limitUsd": on_demand_cap if on_demand_cap > 0 else None},
        prepaidBalanceUsd=_finite_number(rate_limits.get("prepaidBalance")) or 0.0,
    )


def _claude_from_traycer_result(data: dict, *, now: datetime | None = None) -> dict:
    """Claude plan usage as the Traycer CLI reports it.

    Traycer answers from its own cache and says when it captured the usage
    (``usageUpdatedAt``). How old that answer can be is not documented, so it
    gets the rule the Claude Code cache has, not Grok's 15-minute cut-off: the
    reading is kept with its capture time, so the card shows its age and
    flags it once it is over a day old while the tool is in use, and one more
    than a week old is dropped. An answer that does not say when it was
    captured is kept with an unknown age, which is shown as unknown and never
    as a time.
    """
    rate_limits = data.get("rateLimits") if isinstance(data, dict) else None
    if not isinstance(rate_limits, dict) or not rate_limits.get("available"):
        raise RuntimeError("Experimental Traycer CLI profile-rate-limits did not expose a Claude provider quota")
    observed_at = _iso_from_millis(data.get("usageUpdatedAt"))
    if observed_at:
        observed = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        if moment - observed > timedelta(seconds=CLAUDE_CACHED_USAGE_MAX_AGE_SECONDS):
            raise RuntimeError("Experimental Traycer CLI profile-rate-limits returned a Claude reading over a week old")
    windows = [
        _pct_window(key, label, used_num, _iso_from_millis(source.get("resetsAt")), cap_100=False)
        for key, label, source_key in (("5h", "5-hour window", "fiveHour"), ("weekly", "Weekly · all models", "sevenDay"))
        if isinstance((source := rate_limits.get(source_key)), dict)
        and (used_num := _finite_number(source.get("usedPercent"))) is not None
    ]
    for index, source in enumerate(rate_limits.get("modelScoped") or []):
        used_num = _finite_number(source.get("usedPercent")) if isinstance(source, dict) else None
        if used_num is not None:
            display_name = str(source.get("displayName") or "").strip()
            windows.append(_pct_window(
                _claude_scoped_key(display_name, f"model_{index}"),
                f"Weekly · {display_name or 'model'}",
                used_num, _iso_from_millis(source.get("resetsAt")), cap_100=False,
            ))
    extra = rate_limits.get("extraUsage") or {}
    return _limit_result(
        "claude-code", "Claude Code", "exact",
        "Experimental Traycer CLI profile-rate-limits; read-only Claude provider quota.",
        plan=f"Claude {str(rate_limits.get('subscriptionType') or 'Max').title()}",
        observedAt=observed_at, windows=windows,
        extraUsage={"enabled": bool(extra.get("isEnabled")),
                    "monthlyLimit": extra.get("monthlyLimit"),
                    "usedCredits": extra.get("usedCredits")},
    )


def _traycer_sender() -> tuple[str, str] | None:
    root = Path.home() / ".traycer" / "host" / "epic-state"
    best: tuple[int, str, str] | None = None
    for database in root.glob("*/chat/chat.db"):
        try:
            connection = sqlite_read_only(database)
            try:
                try:
                    row = connection.execute(
                        "SELECT chat_id,updated_at FROM chat_projection ORDER BY updated_at DESC LIMIT 1"
                    ).fetchone()
                except sqlite3.OperationalError:
                    row = connection.execute(
                        "SELECT chat_id,updated_at FROM chat_projection_head "
                        "WHERE COALESCE(lifecycle_state, 'active') != 'deleted' "
                        "ORDER BY updated_at DESC LIMIT 1"
                    ).fetchone()
            finally:
                connection.close()
        except Exception:
            continue
        if row and row[0] and (best is None or int(row[1] or 0) > best[0]):
            best = int(row[1] or 0), database.parents[1].name, str(row[0])
    return (best[1], best[2]) if best else None


TRAYCER_PROFILE_RETRY_SECONDS = 15 * 60
TRAYCER_PROFILE_WAIT_OTHER_TIMEOUT_SECONDS = 10.0
_TRAYCER_PROFILE_BREAKER: dict[str, float] = {"until": 0.0}
_TRAYCER_PROFILE_LOCK = threading.Lock()


class _TraycerInFlight:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: dict | None = None
        self.error: BaseException | None = None


_TRAYCER_PROFILE_IN_FLIGHT: dict[str, _TraycerInFlight] = {}


def reset_traycer_profile_breaker() -> None:
    with _TRAYCER_PROFILE_LOCK:
        _TRAYCER_PROFILE_BREAKER["until"] = 0.0


def _traycer_profile_rate_limits(harness: str) -> dict:
    # Circuit breaker + single-flight coalescing: while Traycer is unavailable
    # (it is intentionally disabled on this machine) every 90-second poll would
    # otherwise spawn the CLI twice and, when it hangs, block the poll for up
    # to 40 s. After a failure the CLI path is skipped for 15 minutes; the
    # collectors fall through to their other sources immediately, and the path
    # is retried automatically so it recovers as soon as Traycer returns.
    # Concurrent callers for the same harness share one in-flight invocation,
    # and callers for another harness wait (bounded) for the active probe to
    # complete so claude-code and grok never spawn duplicate 20 s subprocesses
    # at once and any failure opens the breaker before a second subprocess can
    # launch.
    while True:
        wait_same: _TraycerInFlight | None = None
        wait_other: _TraycerInFlight | None = None
        flight: _TraycerInFlight | None = None
        with _TRAYCER_PROFILE_LOCK:
            if time.monotonic() < _TRAYCER_PROFILE_BREAKER["until"]:
                raise RuntimeError("Experimental Traycer CLI profile-rate-limits is paused after a failure")
            existing = _TRAYCER_PROFILE_IN_FLIGHT.get(harness)
            if existing is not None:
                wait_same = existing
            elif _TRAYCER_PROFILE_IN_FLIGHT:
                wait_other = next(iter(_TRAYCER_PROFILE_IN_FLIGHT.values()))
            else:
                flight = _TraycerInFlight()
                _TRAYCER_PROFILE_IN_FLIGHT[harness] = flight

        if wait_same is not None:
            if not wait_same.event.wait(timeout=TRAYCER_PROFILE_WAIT_OTHER_TIMEOUT_SECONDS):
                raise TimeoutError("Traycer profile rate-limit probe timed out.")
            if wait_same.error is not None:
                raise wait_same.error
            return copy.deepcopy(wait_same.result) if wait_same.result is not None else {}

        if wait_other is not None:
            if not wait_other.event.wait(timeout=TRAYCER_PROFILE_WAIT_OTHER_TIMEOUT_SECONDS):
                raise TimeoutError("Traycer profile rate-limit probe timed out.")
            continue

        assert flight is not None
        try:
            result = _traycer_profile_rate_limits_uncached(harness)
            flight.result = result
            return copy.deepcopy(result)
        except BaseException as exc:
            flight.error = exc
            if isinstance(exc, Exception):
                with _TRAYCER_PROFILE_LOCK:
                    _TRAYCER_PROFILE_BREAKER["until"] = time.monotonic() + TRAYCER_PROFILE_RETRY_SECONDS
            raise
        finally:
            with _TRAYCER_PROFILE_LOCK:
                if _TRAYCER_PROFILE_IN_FLIGHT.get(harness) is flight:
                    _TRAYCER_PROFILE_IN_FLIGHT.pop(harness, None)
            flight.event.set()


def traycer_cli_enabled(environ=None) -> bool:
    """Whether experimental Traycer CLI process spawns are permitted (default: on)."""
    env = os.environ if environ is None else environ
    raw = str(env.get("BURNRATE_ENABLE_TRAYCER_CLI", "1")).strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _run_traycer_cli(
    args: list[str],
    *,
    epic_id: str,
    agent_id: str,
    timeout: int,
    unavailable_msg: str,
    empty_msg: str,
) -> dict:
    if not traycer_cli_enabled():
        raise RuntimeError("Traycer CLI probing is disabled by BURNRATE_ENABLE_TRAYCER_CLI")
    executable = Path.home() / ".traycer" / "cli" / "bin" / platform_executable("traycer")
    if not executable.is_file():
        raise RuntimeError(unavailable_msg)
    environment = child_environment()
    environment["TRAYCER_EPIC_ID"] = epic_id
    environment["TRAYCER_AGENT_ID"] = agent_id
    result = subprocess.run(
        [str(executable), "--json", "--quiet", "--no-progress", "--no-bootstrap", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=environment,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    payloads = []
    for line in result.stdout.splitlines():
        try:
            payloads.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    payload = next(
        (
            item.get("data")
            for item in reversed(payloads)
            if item.get("type") == "result" and item.get("status") == "ok"
        ),
        None,
    )
    if payload is None:
        raise RuntimeError(empty_msg)
    return payload


def _traycer_profile_rate_limits_uncached(harness: str) -> dict:
    if not traycer_cli_enabled():
        raise RuntimeError("Traycer CLI probing is disabled by BURNRATE_ENABLE_TRAYCER_CLI")
    sender = _traycer_sender()
    if sender is None:
        raise RuntimeError("Experimental Traycer CLI profile-rate-limits is unavailable")
    epic_id, agent_id = sender
    return _run_traycer_cli(
        ["agent", "profile-rate-limits", harness, "--profile", "ambient"],
        epic_id=epic_id,
        agent_id=agent_id,
        timeout=20,
        unavailable_msg="Experimental Traycer CLI profile-rate-limits is unavailable",
        empty_msg="Experimental Traycer CLI profile-rate-limits returned no successful quota result",
    )


GROK_HOME = Path.home() / ".grok"
GROK_LOG_PATH = GROK_HOME / "logs" / "unified.jsonl"
GROK_ACTIVE_SESSIONS_PATH = GROK_HOME / "active_sessions.json"
GROK_SESSIONS_DIR = GROK_HOME / "sessions"
GROK_BILLING_MESSAGE = "billing: fetched credits config"
GROK_LOCAL_BILLING_SOURCE = "grok_local_billing"
GROK_BILLING_TAIL_BYTES = 1_048_576
_GROK_SESSION_DIRS: dict[str, Path | None] = {}


def _grok_billing_snapshot(path: Path = GROK_LOG_PATH) -> dict | None:
    """Newest ``billing: fetched credits config`` record in the CLI log.

    The grok CLI fetches its credits config every few minutes while it runs
    and logs the result, so the local log is a zero-network quota source.
    Only the tail of the file is read.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return None
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, size - GROK_BILLING_TAIL_BYTES))
            chunk = handle.read()
    except OSError:
        return None
    needle = GROK_BILLING_MESSAGE.encode("utf-8")
    for raw in reversed(chunk.split(b"\n")):
        if needle not in raw:
            continue
        try:
            record = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("msg") == GROK_BILLING_MESSAGE and isinstance(record.get("ctx"), dict):
            return record
    return None


def _grok_unavailable(detail: str, plan: str | None = None) -> dict:
    payload = {"key": "grok", "name": "Grok Build", "status": "unavailable", "windows": [], "detail": detail}
    if plan:
        payload["plan"] = plan
    return payload


def _grok_limits_from_log(path: Path = GROK_LOG_PATH, *, now: datetime | None = None) -> dict:
    record = _grok_billing_snapshot(path)
    if record is None:
        return _grok_unavailable("No Grok Build billing snapshot in the local CLI log yet; it appears once Grok Build runs.")
    ctx = record["ctx"]
    config = ctx.get("config") if isinstance(ctx.get("config"), dict) else {}
    plan = str(ctx.get("subscriptionTier") or "SuperGrok")
    observed = str(record.get("ts") or "")
    current = (now or datetime.now(UTC)).astimezone(UTC)
    try:
        observed_at = datetime.fromisoformat(observed.replace("Z", "+00:00"))
    except ValueError:
        observed_at = None
    if observed_at is None or observed_at.tzinfo is None:
        return _grok_unavailable("The local Grok Build billing snapshot has no usable observation time.", plan)
    if current - observed_at.astimezone(UTC) > timedelta(seconds=GROK_QUOTA_MAX_AGE_SECONDS):
        return _grok_unavailable(
            f"The last local Grok Build billing snapshot ({observed}) is older than 15 minutes and is not reused.",
            plan,
        )
    raw_used = config.get("creditUsagePercent")
    used = _finite_number(raw_used)
    period = config.get("currentPeriod") if isinstance(config.get("currentPeriod"), dict) else {}
    if used is None:
        # A newly reset, untouched weekly period is encoded without
        # creditUsagePercent and with an empty provider history. Grok's own
        # /usage surface renders this state as 0%, so it is an exact zero—not
        # missing telemetry.
        empty_new_period = (
            raw_used is None
            and config.get("historyLen") == 0
            and period.get("type") == "USAGE_PERIOD_TYPE_WEEKLY"
            and bool(period.get("start"))
            and bool(period.get("end"))
        )
        if empty_new_period:
            used = 0.0
        else:
            return _grok_unavailable("The local Grok Build billing snapshot omitted the weekly percentage.", plan)
    reset_raw = period.get("end") or config.get("billingPeriodEnd")
    reset_at: datetime | None = None
    if isinstance(reset_raw, str) and reset_raw:
        try:
            reset_at = datetime.fromisoformat(reset_raw.replace("Z", "+00:00"))
        except ValueError:
            reset_at = None
    if reset_at is not None and reset_at.tzinfo is not None and reset_at <= current:
        return _grok_unavailable(
            f"The last local Grok Build billing snapshot ({observed}) predates the current weekly period; "
            "it refreshes the next time Grok Build runs.",
            plan,
        )
    on_demand_cap = _finite_number((config.get("onDemandCap") or {}).get("val")) or 0.0
    return _limit_result(
        "grok", "Grok Build", "exact",
        f"Grok Build CLI billing snapshot read from the local log (as of {observed}); no network call.",
        plan=plan, source=GROK_LOCAL_BILLING_SOURCE, observed_at=observed or None,
        windows=[_pct_window("weekly", "Weekly Grok Build", float(used),
                             reset_at.isoformat().replace("+00:00", "Z") if reset_at else None, cap_100=False)],
        onDemand={"enabled": on_demand_cap > 0,
                  "usedUsd": _finite_number((config.get("onDemandUsed") or {}).get("val")) or 0.0,
                  "limitUsd": on_demand_cap if on_demand_cap > 0 else None},
        prepaidBalanceUsd=_finite_number((config.get("prepaidBalance") or {}).get("val")) or 0.0,
    )


def _grok_limits_uncached(log_path: Path | None = None, *, now: datetime | None = None) -> dict:
    current = (now or datetime.now(UTC)).astimezone(UTC)
    local = _grok_limits_from_log(log_path or GROK_LOG_PATH, now=current)
    if local.get("status") == "exact":
        return local
    try:
        payload = _grok_from_traycer_result(_traycer_profile_rate_limits("grok"), now=current)
        payload["source"] = "traycer_profile"
        if payload.get("status") != "exact":
            payload["detail"] = f"{local.get('detail')} {payload.get('detail')}"
        return payload
    except TimeoutError as exc:
        return _limit_result(
            "grok", "Grok Build", "error",
            f"{local.get('detail')} Experimental Traycer CLI profile-rate-limits Grok Build quota lookup timed out ({type(exc).__name__}); it will retry after backoff.",
            timedOut=True,
        )
    except Exception as exc:
        return _limit_result(
            "grok", "Grok Build", "error",
            f"{local.get('detail')} Experimental Traycer CLI profile-rate-limits Grok Build quota lookup failed ({type(exc).__name__}); retried every 15 minutes while Traycer is unavailable.",
        )


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    return True


def _grok_session_dir(session_id: str, sessions_dir: Path = GROK_SESSIONS_DIR) -> Path | None:
    key = f"{sessions_dir}|{session_id}"
    if key in _GROK_SESSION_DIRS:
        return _GROK_SESSION_DIRS[key]
    found: Path | None = None
    root = sessions_dir.resolve()
    if not session_id or session_id in {".", ".."} or "/" in session_id or "\\" in session_id or ":" in session_id:
        _GROK_SESSION_DIRS[key] = None
        return None
    try:
        for project_dir in sessions_dir.iterdir():
            if not project_dir.is_dir():
                continue
            candidates = [project_dir / session_id]
            try:
                candidates.extend(parent / "subagents" / session_id for parent in project_dir.iterdir())
            except OSError:
                pass
            for candidate in candidates:
                try:
                    resolved = candidate.resolve()
                    resolved.relative_to(root)
                except (OSError, ValueError):
                    continue
                if resolved.is_dir():
                    found = resolved
                    break
            if found:
                break
    except OSError:
        found = None
    _GROK_SESSION_DIRS[key] = found
    return found


def _grok_active_sessions(
    path: Path = GROK_ACTIVE_SESSIONS_PATH,
    sessions_dir: Path = GROK_SESSIONS_DIR,
    *,
    alive: Callable[[int], bool] | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """Recently active Grok Build sessions whose owning process is running.

    Grok keeps its interactive shell registered in ``active_sessions.json``
    while it is idle. A live card therefore also requires a recently modified
    file in that session's directory.
    """
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(entries, list):
        return []
    is_alive = alive or _pid_alive
    cutoff = (now or datetime.now(UTC)).timestamp() - GROK_ACTIVITY_MAX_AGE_SECONDS
    sessions: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        session_id = str(entry.get("session_id") or "").strip()
        pid = entry.get("pid")
        opened_at = entry.get("opened_at")
        if not session_id or not isinstance(pid, int) or not opened_at or not is_alive(pid):
            continue
        cwd = str(entry.get("cwd") or "")
        title = None
        model = None
        session_dir = _grok_session_dir(session_id, sessions_dir)
        if session_dir is not None:
            try:
                latest_activity = max(
                    (item.stat().st_mtime for item in session_dir.rglob("*") if item.is_file()),
                    default=session_dir.stat().st_mtime,
                )
                if latest_activity < cutoff:
                    continue
                summary = json.loads((session_dir / "summary.json").read_text(encoding="utf-8"))
                title = summary.get("session_summary") or None
                model = summary.get("current_model_id") or None
                if not isinstance(model, str) or not model.strip():
                    model = None
            except (OSError, ValueError):
                pass
        sessions.append(
            _session_record(
                session_id,
                str(title or f"Grok Build · {folder_name(cwd) or 'session'}"),
                f"supergrok:{model.strip().lower()}" if model else None,
                str(opened_at),
            )
        )
    return sessions


def _session_record(
    session_id: str,
    title: str,
    model: str | None,
    started_at: str,
    last_seen_at: str | None = None,
) -> dict:
    row: dict = {"sessionId": session_id, "title": title, "model": model, "startedAt": started_at}
    if last_seen_at is not None:
        row["lastSeenAt"] = last_seen_at
    return row


def _sort_sessions(sessions: list[dict]) -> list[dict]:
    return sorted(sessions, key=lambda row: row["lastSeenAt"], reverse=True)


def _cached_sqlite_rows(cache: OrderedDict, cache_key, sig, loader: Callable[[], list[tuple]]) -> list[tuple] | None:
    with _ACTIVITY_CACHE_LOCK:
        cached = cache.get(cache_key)
        if cached is not None and cached[0] == sig:
            cache.move_to_end(cache_key)
            return cached[1]
    try:
        rows = loader()
    except (OSError, ValueError, sqlite3.Error):
        return None
    with _ACTIVITY_CACHE_LOCK:
        _lru_put(cache, cache_key, (sig, rows), 8)
    return rows


def _codex_active_sessions(
    state_path: Path = CODEX_STATE_DB,
    history_path: Path = CODEX_HISTORY_DB,
    *,
    now: datetime | None = None,
) -> list[dict]:
    """Active Codex turns from the desktop app's read-only projection stores."""
    state_sig = _sqlite_file_sig(state_path)
    history_sig = _sqlite_file_sig(history_path)
    if state_sig is None or history_sig is None:
        return []
    cutoff = int((now or datetime.now(UTC)).astimezone(UTC).timestamp()) - CODEX_ACTIVITY_MAX_AGE_SECONDS

    def load() -> list[tuple]:
        with ExitStack() as stack:
            history = stack.enter_context(closing(sqlite_read_only(history_path)))
            state = stack.enter_context(closing(sqlite_read_only(state_path)))
            turns = history.execute(
                """
                SELECT thread_id, MAX(started_at) AS started_at
                FROM thread_turns
                WHERE lower(status) IN ('inprogress','in_progress','running')
                  AND completed_at IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM thread_turns AS newer
                      WHERE newer.thread_id = thread_turns.thread_id
                        AND newer.completed_at IS NOT NULL
                        AND newer.started_at >= thread_turns.started_at
                  )
                GROUP BY thread_id
                """
            ).fetchall()
            rows = []
            for turn in turns:
                thread = state.execute(
                    "SELECT id,name,title,model,updated_at,archived FROM threads WHERE id=?",
                    (turn[0],),
                ).fetchone()
                if thread is not None and not thread[5]:
                    rows.append((int(turn[1] or 0), int(thread[4] or 0), str(thread[0]),
                                 str(thread[1] or thread[2] or "Codex task"), str(thread[3] or "codex")))
            return rows

    raw_rows = _cached_sqlite_rows(_CODEX_ACTIVITY_CACHE, (str(state_path), str(history_path)), (state_sig, history_sig), load)
    if raw_rows is None:
        return []
    sessions = []
    for turn_started, updated_at, thread_id, title, model in raw_rows:
        if turn_started < cutoff or updated_at < cutoff:
            continue
        started_at, last_seen_at = _iso_from_seconds(turn_started), _iso_from_seconds(updated_at)
        if started_at and last_seen_at:
            sessions.append(_session_record(thread_id, title, model, started_at, last_seen_at))
    return _sort_sessions(sessions)


def _zcode_active_sessions(
    path: Path = ZCODE_ACTIVITY_DB,
    *,
    now: datetime | None = None,
) -> list[dict]:
    """Active ZCode turns from its structured, read-only local metrics DB."""
    sig = _sqlite_file_sig(path)
    if sig is None:
        return []
    cutoff_ms = int((now or datetime.now(UTC)).astimezone(UTC).timestamp() * 1000) - LOCAL_ACTIVITY_MAX_AGE_SECONDS * 1000

    def load() -> list[tuple]:
        connection = sqlite_read_only(path)
        try:
            rows = connection.execute(
                """
                SELECT t.session_id,t.turn_id,t.started_at,s.time_updated,s.title,
                       (SELECT model_id FROM model_usage m
                        WHERE m.session_id=t.session_id AND m.turn_id=t.turn_id
                        ORDER BY CASE WHEN m.status='running' THEN 0 ELSE 1 END,
                                 m.started_at DESC LIMIT 1)
                FROM turn_usage t
                JOIN session s ON s.id=t.session_id
                WHERE t.status='running' AND t.completed_at IS NULL
                  AND s.time_archived IS NULL
                """
            ).fetchall()
            return [
                (str(session_id), str(turn_id), started_at, int(updated_at or 0),
                 str(title or "ZCode session"), "zcode:" + (str(model or "unknown").strip().lower() or "unknown"))
                for session_id, turn_id, started_at, updated_at, title, model in rows
            ]
        finally:
            connection.close()

    raw_rows = _cached_sqlite_rows(_ZCODE_ACTIVITY_CACHE, str(path), sig, load)
    if raw_rows is None:
        return []
    sessions = []
    for session_id, turn_id, started_at, updated_at, title, model_key in raw_rows:
        if updated_at < cutoff_ms:
            continue
        started, last_seen = _iso_from_millis(started_at), _iso_from_millis(updated_at)
        if started and last_seen:
            sessions.append(_session_record(f"{session_id}:{turn_id}", title, model_key, started, last_seen))
    return _sort_sessions(sessions)


def _antigravity_active_sessions(*, now: datetime | None = None) -> list[dict]:
    """Busy Antigravity trajectories from its read-only localhost RPC."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = current.timestamp() - LOCAL_ACTIVITY_MAX_AGE_SECONDS
    try:
        payload = _antigravity_rpc_json("GetAllCascadeTrajectories", {}, timeout=5)
        raw = payload.get("trajectorySummaries") or {}
        summaries = raw.items() if isinstance(raw, dict) else (
            (str(item.get("trajectoryId") or index), item)
            for index, item in enumerate(raw)
            if isinstance(item, dict)
        )
        sessions = []
        for trajectory_id, summary in summaries:
            if not isinstance(summary, dict):
                continue
            status = str(summary.get("status") or "").upper()
            if status not in {"CASCADE_RUN_STATUS_BUSY", "CASCADE_RUN_STATUS_RUNNING"}:
                continue
            last_seen = str(summary.get("lastModifiedTime") or "")
            try:
                last_seen_epoch = datetime.fromisoformat(last_seen.replace("Z", "+00:00")).timestamp()
            except (TypeError, ValueError):
                continue
            if last_seen_epoch < cutoff:
                continue
            started = str(summary.get("createdTime") or last_seen)
            title = summary.get("summary")
            model_key = "antigravity"
            try:
                detail = _antigravity_rpc_json(
                    "GetCascadeTrajectory",
                    {"cascadeId": str(trajectory_id), "trajectoryVerbosity": 2},
                    timeout=5,
                )
                trajectory = detail.get("trajectory") if isinstance(detail.get("trajectory"), dict) else detail
                generators = trajectory.get("generatorMetadata") or []
                for generator in reversed(generators):
                    chat = generator.get("chatModel") if isinstance(generator, dict) else None
                    model = chat.get("responseModel") if isinstance(chat, dict) else None
                    if model:
                        model_key = "antigravity:" + str(model).strip().lower()
                        break
            except (OSError, ValueError, httpx.HTTPError, RuntimeError):
                pass
            sessions.append(
                _session_record(
                    str(trajectory_id),
                    str(title if isinstance(title, str) and title.strip() else "Antigravity session"),
                    model_key,
                    started,
                    last_seen,
                )
            )
        return _sort_sessions(sessions)
    except (OSError, ValueError, httpx.HTTPError, RuntimeError):
        return []


def _claude_active_sessions(
    projects_dir: Path = CLAUDE_PROJECTS_DIR,
    *,
    now: datetime | None = None,
) -> list[dict]:
    """Active Claude Code turns inferred from terminal versus nonterminal events.

    Only event envelopes in the tail are inspected. Message text, tool input,
    tool output, and attachments are neither read into the result nor stored.
    """
    if not projects_dir.is_dir():
        return []
    current = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = current.timestamp() - CLAUDE_ACTIVITY_MAX_AGE_SECONDS
    terminal_reasons = {"end_turn", "stop_sequence", "max_tokens", "refusal"}
    sessions = []
    from spend_app.adapters.local_common import open_binary_read_only
    from spend_app.connection_paths import LocationError, SampleLimit, source_file_entries, stat_path

    try:
        candidates = []
        root_key = os.path.normcase(os.fspath(projects_dir))
        now_mono = time.monotonic()
        use_fast_hot = now is None
        with _ACTIVITY_CACHE_LOCK:
            scan_state = _CLAUDE_SCAN_STATE.get(root_key) if use_fast_hot else None
            do_full = (
                not use_fast_hot
                or scan_state is None
                or (now_mono - scan_state["at"]) >= _ACTIVITY_DEEP_SWEEP_SECONDS
            )
            hot_paths = list(scan_state["hot"]) if scan_state and not do_full else []
            prev_proj_mtimes = dict(scan_state["proj_mtimes"]) if scan_state and not do_full else {}
        if do_full:
            hot_cutoff = current.timestamp() - max(CLAUDE_ACTIVITY_MAX_AGE_SECONDS * 2, 1200)
            new_hot: list[Path] = []
            proj_mtimes: dict[str, int] = {}
            try:
                with os.scandir(projects_dir) as top_entries:
                    for top in top_entries:
                        if top.is_dir(follow_symlinks=False):
                            try:
                                proj_mtimes[top.name] = top.stat(follow_symlinks=False).st_mtime_ns
                            except OSError:
                                pass
            except OSError:
                pass
            for path, info in source_file_entries(
                projects_dir, "**/*.jsonl", skip_dirs=_CLAUDE_ACTIVITY_SKIP_DIRS
            ):
                try:
                    st = info if info is not None else stat_path(path)
                    if st.st_mtime >= hot_cutoff:
                        new_hot.append(path)
                    if st.st_mtime >= cutoff:
                        candidates.append((path, st.st_size, st.st_mtime_ns))
                except OSError:
                    continue
            if use_fast_hot:
                with _ACTIVITY_CACHE_LOCK:
                    _CLAUDE_SCAN_STATE[root_key] = {
                        "at": now_mono,
                        "hot": new_hot[:128],
                        "proj_mtimes": proj_mtimes,
                    }
        else:
            seen_candidates: set[str] = set()
            for path in hot_paths:
                try:
                    st = stat_path(path)
                except OSError:
                    continue
                if st.st_mtime >= cutoff:
                    norm = os.path.normcase(os.fspath(path))
                    if norm not in seen_candidates:
                        seen_candidates.add(norm)
                        candidates.append((path, st.st_size, st.st_mtime_ns))
            # Check top-level project dirs for any newly created transcripts (1 scandir call).
            updated_proj_mtimes = dict(prev_proj_mtimes)
            newly_hot: list[Path] = []
            try:
                with os.scandir(projects_dir) as top_entries:
                    for top in top_entries:
                        if not top.is_dir(follow_symlinks=False) or top.name in _CLAUDE_ACTIVITY_SKIP_DIRS:
                            continue
                        try:
                            mt = top.stat(follow_symlinks=False).st_mtime_ns
                        except OSError:
                            continue
                        if updated_proj_mtimes.get(top.name) != mt:
                            updated_proj_mtimes[top.name] = mt
                            for path, info in source_file_entries(
                                Path(top.path), "**/*.jsonl", skip_dirs=_CLAUDE_ACTIVITY_SKIP_DIRS
                            ):
                                try:
                                    st = info if info is not None else stat_path(path)
                                except OSError:
                                    continue
                                if st.st_mtime >= cutoff:
                                    norm = os.path.normcase(os.fspath(path))
                                    if norm not in seen_candidates:
                                        seen_candidates.add(norm)
                                        candidates.append((path, st.st_size, st.st_mtime_ns))
                                        newly_hot.append(path)
            except OSError:
                pass
            if newly_hot or updated_proj_mtimes != prev_proj_mtimes:
                with _ACTIVITY_CACHE_LOCK:
                    cur_state = _CLAUDE_SCAN_STATE.get(root_key)
                    if cur_state is not None:
                        merged_hot = list(dict.fromkeys([*cur_state["hot"], *newly_hot]))[:128]
                        cur_state["hot"] = merged_hot
                        cur_state["proj_mtimes"] = updated_proj_mtimes
    except (OSError, LocationError, SampleLimit):
        return []
    for path, size, mtime_ns in candidates:
        cache_key = str(path)
        with _ACTIVITY_CACHE_LOCK:
            cached = _CLAUDE_ACTIVITY_CACHE.get(cache_key)
            if cached is not None and cached[0] == size and cached[1] == mtime_ns:
                _CLAUDE_ACTIVITY_CACHE.move_to_end(cache_key)
                parsed = cached[2]
            else:
                parsed = False
        if parsed is False:
            try:
                with open_binary_read_only(path) as handle:
                    handle.seek(max(0, size - 1_000_000))
                    lines = handle.read().decode("utf-8", errors="replace").splitlines()
            except OSError:
                continue
            active = False
            active_started = None
            last_seen = None
            model = None
            slug = None
            title = None
            session_id = path.stem
            for line in lines:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                event_type = event.get("type")
                if event_type == "custom-title" and event.get("customTitle"):
                    title = str(event["customTitle"])
                    continue
                timestamp = event.get("timestamp")
                if timestamp:
                    last_seen = str(timestamp)
                slug = event.get("slug") or slug
                session_id = str(event.get("sessionId") or session_id)
                if event_type == "user" and timestamp:
                    if not active:
                        active_started = str(timestamp)
                    active = True
                    continue
                if event_type != "assistant":
                    continue
                message = event.get("message") if isinstance(event.get("message"), dict) else {}
                model = message.get("model") or model
                stop_reason = message.get("stop_reason")
                if stop_reason in terminal_reasons:
                    active = False
                    active_started = None
                else:
                    active = True
                    active_started = active_started or str(timestamp or last_seen or "")
            parsed = None
            if active and active_started and last_seen:
                try:
                    last_seen_epoch = datetime.fromisoformat(last_seen.replace("Z", "+00:00")).timestamp()
                except (TypeError, ValueError):
                    last_seen_epoch = None
                if last_seen_epoch is not None:
                    parsed = (
                        last_seen_epoch,
                        session_id,
                        title or (str(slug).replace("-", " ").title() if slug else "Claude Code task"),
                        str(model or "claude-code"),
                        active_started,
                        last_seen,
                    )
            with _ACTIVITY_CACHE_LOCK:
                _lru_put(_CLAUDE_ACTIVITY_CACHE, cache_key, (size, mtime_ns, parsed), 128)
        if parsed is None:
            continue
        last_seen_epoch, session_id, title, model, active_started, last_seen = parsed
        if last_seen_epoch < cutoff:
            continue
        sessions.append(_session_record(session_id, title, model, active_started, last_seen))
    return _sort_sessions(sessions)


def _traycer_active_agents_uncached(epic_id: str, sender_agent_id: str) -> dict:
    payload = _run_traycer_cli(
        ["agent", "list"],
        epic_id=epic_id,
        agent_id=sender_agent_id,
        timeout=12,
        unavailable_msg="Experimental Traycer CLI agent list is unavailable",
        empty_msg="Experimental Traycer CLI agent list returned no successful result",
    )
    agents = payload.get("agents") if isinstance(payload, dict) else None
    if not isinstance(agents, list):
        raise RuntimeError("Experimental Traycer CLI agent list returned no successful result")
    return {
        "activeIds": sorted(
            str(agent.get("id"))
            for agent in agents
            if isinstance(agent, dict) and agent.get("active") is True and agent.get("id")
        ),
        "observedAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


def _traycer_active_agent_ids(
    epic_id: str,
    sender_agent_id: str,
    *,
    potential_activity: bool,
) -> set[str] | None:
    now = time.monotonic()
    with _TRAYCER_ACTIVITY_LOCK:
        cached = _TRAYCER_ACTIVITY_SNAPSHOTS.get(epic_id)
        cached_ids = cached[1] if cached else None
        expired = cached is None or now - cached[0] >= TRAYCER_ACTIVITY_TTL_SECONDS
        should_refresh = (potential_activity or bool(cached_ids)) and expired
        if should_refresh and epic_id not in _TRAYCER_ACTIVITY_REFRESHING:
            _TRAYCER_ACTIVITY_REFRESHING.add(epic_id)
            refresh_started = now

            def refresh() -> None:
                try:
                    snapshot = _traycer_active_agents_uncached(epic_id, sender_agent_id)
                    value: set[str] | None = set(snapshot.get("activeIds") or [])
                except Exception:
                    value = None
                with _TRAYCER_ACTIVITY_LOCK:
                    _TRAYCER_ACTIVITY_SNAPSHOTS[epic_id] = (refresh_started, value)
                    _TRAYCER_ACTIVITY_REFRESHING.discard(epic_id)

            threading.Thread(
                target=refresh,
                name=f"traycer-activity-{epic_id[:8]}",
                daemon=True,
            ).start()
        if cached:
            return None if cached_ids is None else set(cached_ids)
    return None if potential_activity else set()


def _projection_lifecycle(projection: dict) -> dict | None:
    """Reduce a chat projection to the few fields activity needs.

    This is the expensive part (walking every event of a large JSON
    projection). It depends only on the projection itself, so callers cache it
    by the projection's ``updated_at`` and re-run the cheap liveness decision
    every poll.
    """
    settings = projection.get("settings") if isinstance(projection.get("settings"), dict) else {}
    harness = settings.get("harnessId")
    model = settings.get("model")
    last_lifecycle = None
    last_started_ms = 0
    last_usage_ms = 0
    for event in projection.get("events") or []:
        if not isinstance(event, dict):
            continue
        body = event.get("body")
        if not isinstance(body, dict):
            continue
        metadata = body.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        for item in settings_candidates(metadata):
            event_settings = item.get("settings")
            if isinstance(event_settings, dict):
                harness = event_settings.get("harnessId") or harness
                model = event_settings.get("model") or model
        timestamp = int(body.get("timestamp") or 0)
        if body.get("type") in {"turn.started", "turn.completed", "turn.stopped"}:
            last_lifecycle = {
                "type": body.get("type"),
                "timestamp": timestamp,
                "harness": harness,
                "model": model,
            }
            if body.get("type") == "turn.started":
                last_started_ms = max(last_started_ms, timestamp)
        if isinstance(metadata.get("usage"), dict):
            last_usage_ms = max(last_usage_ms, timestamp)
    if not last_lifecycle:
        return None
    lifecycle = projection.get("lifecycle")
    return {
        "title": projection.get("title") or "Untitled agent",
        "parentChatId": projection.get("parentChatId"),
        "lifecycleState": lifecycle.get("state") if isinstance(lifecycle, dict) else None,
        "lastLifecycle": last_lifecycle,
        "lastStartedMs": last_started_ms,
        "lastUsageMs": last_usage_ms,
    }


def _activity_from_lifecycle(
    *,
    chat_id: str,
    summary: dict,
    updated_at_ms: int,
    active_ids: set[str] | None,
    now_ms: int,
) -> tuple[dict | None, dict | None]:
    last_lifecycle = summary["lastLifecycle"]
    last_started_ms = int(summary.get("lastStartedMs") or 0)
    last_usage_ms = int(summary.get("lastUsageMs") or 0)
    record = {
        "chatId": str(chat_id),
        "title": summary.get("title") or "Untitled agent",
        "parentChatId": summary.get("parentChatId"),
        "harness": last_lifecycle.get("harness") or "unknown",
        "model": last_lifecycle.get("model") or "unknown",
    }
    active = None
    unmetered = None
    if last_lifecycle["type"] == "turn.started":
        authoritative_live = active_ids is not None and str(chat_id) in active_ids
        lifecycle_state = summary.get("lifecycleState")
        fallback_cutoff_ms = now_ms - TRAYCER_ACTIVITY_FALLBACK_SECONDS * 1000
        fallback_live = (
            active_ids is None
            and lifecycle_state == "active"
            and max(updated_at_ms, int(last_lifecycle.get("timestamp") or 0)) >= fallback_cutoff_ms
        )
        if authoritative_live or fallback_live:
            active = {
                **record,
                "startedAt": _iso_from_millis(last_lifecycle.get("timestamp")),
                "usageStatus": "pending_turn_completion",
            }
    elif (
        last_lifecycle["type"] == "turn.stopped"
        and last_started_ms
        and last_started_ms > last_usage_ms
        and int(last_lifecycle.get("timestamp") or 0) >= now_ms - 30 * 60 * 1000
    ):
        unmetered = {
            **record,
            "startedAt": _iso_from_millis(last_started_ms),
            "stoppedAt": _iso_from_millis(last_lifecycle.get("timestamp")),
            "usageStatus": "stopped_without_usage",
        }
    return active, unmetered


def _traycer_chat_databases() -> list[tuple[Path, tuple]]:
    """Locate ``~/.traycer/host/epic-state/<epic>/chat/chat.db`` without a recursive walk.

    Full epic enumeration runs every 30s (or when ``epic-state``'s directory mtime
    changes); 4-second ticks in between only re-stat recently active chat DBs.
    """
    epic_root = Path.home() / ".traycer" / "host" / "epic-state"
    try:
        root_st = epic_root.stat()
    except OSError:
        return []
    root_key = os.path.normcase(os.fspath(epic_root))
    now_mono = time.monotonic()
    with _ACTIVITY_CACHE_LOCK:
        state = _TRAYCER_SCAN_STATE.get(root_key)
        do_full = (
            state is None
            or state["root_mtime_ns"] != root_st.st_mtime_ns
            or (now_mono - state["at"]) >= _ACTIVITY_DEEP_SWEEP_SECONDS
        )
        hot_dbs = list(state["hot"]) if state and not do_full else []
    if not do_full:
        found: list[tuple[Path, tuple]] = []
        for candidate in hot_dbs:
            sig = _sqlite_file_sig(candidate)
            if sig is not None:
                found.append((candidate, sig))
        return found
    found = []
    hot_cutoff_ns = int((time.time() - 7 * 60 * 60) * 1_000_000_000)
    next_hot: list[Path] = []
    try:
        with os.scandir(epic_root) as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                candidate = Path(entry.path) / "chat" / "chat.db"
                sig = _sqlite_file_sig(candidate)
                if sig is not None:
                    found.append((candidate, sig))
                    main_mtime_ns = sig[0][1]
                    wal_mtime_ns = sig[1][1] if sig[1] is not None else 0
                    if max(main_mtime_ns, wal_mtime_ns) >= hot_cutoff_ns:
                        next_hot.append(candidate)
    except OSError:
        return []
    found.sort(key=lambda item: item[0])
    next_hot.sort()
    with _ACTIVITY_CACHE_LOCK:
        _TRAYCER_SCAN_STATE[root_key] = {
            "at": now_mono,
            "root_mtime_ns": root_st.st_mtime_ns,
            "hot": next_hot[:64],
        }
    return found


def _traycer_activity() -> dict:
    active: list[dict] = []
    unmetered: list[dict] = []
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    recent_cutoff_ms = now_ms - 6 * 60 * 60 * 1000
    for db_path, sig in _traycer_chat_databases():
        cache_prefix = os.path.normcase(os.path.abspath(os.fspath(db_path)))
        epic_id = db_path.parents[1].name
        with _ACTIVITY_CACHE_LOCK:
            db_cached = _TRAYCER_CHAT_DB_CACHE.get(cache_prefix)
            if db_cached is not None and db_cached[0] == sig:
                _TRAYCER_CHAT_DB_CACHE.move_to_end(cache_prefix)
                sender_id, all_summaries = db_cached[1], db_cached[2]
            else:
                sender_id, all_summaries = None, None
        if all_summaries is None:
            connection = sqlite_read_only(db_path)
            try:
                index = projection_index(connection)
                if index is None:
                    continue
                all_summaries = []
                sender_id = None
                sender_stamp = -1
                for chat_id, version in index:
                    key = (cache_prefix, chat_id)
                    with _ACTIVITY_CACHE_LOCK:
                        cached = _LIFECYCLE_CACHE.get(key) if version is not None else None
                        if cached is not None and cached[0] == version:
                            _LIFECYCLE_CACHE.move_to_end(key)
                    if cached is not None and cached[0] == version:
                        _version, stamp, summary = cached
                    else:
                        fetched = connection.execute(
                            "SELECT updated_at,projection_json FROM chat_projection WHERE chat_id=?",
                            (chat_id,),
                        ).fetchone()
                        stamp = int((fetched[0] if fetched else 0) or 0)
                        try:
                            projection = json.loads(fetched[1]) if fetched and fetched[1] else None
                        except (TypeError, json.JSONDecodeError):
                            projection = None
                        summary = _projection_lifecycle(projection) if isinstance(projection, dict) else None
                        if version is not None:
                            with _ACTIVITY_CACHE_LOCK:
                                _lru_put(_LIFECYCLE_CACHE, key, (version, stamp, summary), _LIFECYCLE_CACHE_MAX)
                    if stamp > sender_stamp:
                        sender_stamp, sender_id = stamp, chat_id
                    if summary is not None:
                        all_summaries.append((chat_id, summary, stamp))
                present = {(cache_prefix, chat_id) for chat_id, _version in index}
                with _ACTIVITY_CACHE_LOCK:
                    for key in [k for k in _LIFECYCLE_CACHE if k[0] == cache_prefix and k not in present]:
                        _LIFECYCLE_CACHE.pop(key, None)
                    _lru_put(_TRAYCER_CHAT_DB_CACHE, cache_prefix, (sig, sender_id, all_summaries), 64)
            finally:
                connection.close()
        projections: list[tuple[str, dict, int]] = []
        potential_activity = False
        for chat_id, summary, stamp in all_summaries:
            if stamp < recent_cutoff_ms:
                continue
            projections.append((chat_id, summary, stamp))
            recent_candidate, _ = _activity_from_lifecycle(
                chat_id=chat_id,
                summary=summary,
                updated_at_ms=stamp,
                active_ids=None,
                now_ms=now_ms,
            )
            potential_activity = potential_activity or recent_candidate is not None
        active_ids = (
            _traycer_active_agent_ids(
                epic_id,
                sender_id,
                potential_activity=potential_activity,
            )
            if sender_id and projections
            else set()
        )
        for chat_id, summary, updated_at in projections:
            candidate, missing_usage = _activity_from_lifecycle(
                chat_id=chat_id,
                summary=summary,
                updated_at_ms=updated_at,
                active_ids=active_ids,
                now_ms=now_ms,
            )
            if candidate:
                active.append(candidate)
            if missing_usage:
                unmetered.append(missing_usage)
    return {
        "activeAgents": sorted(active, key=lambda row: row.get("startedAt") or "", reverse=True),
        "unmeteredTurns": sorted(unmetered, key=lambda row: row.get("stoppedAt") or "", reverse=True),
    }


def snapshot_limits(database_path: Path | None = None, *, now: datetime | None = None) -> dict:
    providers = {}
    if database_path is None:
        return {"providers": [], "snapshot": True, "activeAgents": [], "unmeteredTurns": []}
    with connect(database_path) as connection:
        from spend_app.codex_quota import read_rows
        rows = sorted(read_rows(connection, now=now), key=lambda row: (row["polled_at"], row["id"]))
    latest = {}
    by_computer: dict[tuple[str, str], dict[str, dict]] = {}
    for row in rows:
        # Cursor is no longer tracked; older databases may still hold its rows.
        if row["provider_key"] == "cursor":
            continue
        lane = (row["provider_key"], row["limit_key"])
        latest[lane] = row
        source = str(row.get("source") or "")
        by_computer.setdefault(lane, {})[source if source.startswith("sync:") else ""] = row
    # On a hub a limit has a row per computer. Choose between their latest rows the
    # way the capacity card does (reading_age.newest), so both answers agree.
    from spend_app import reading_age

    for lane, computers in by_computer.items():
        if len(computers) > 1:
            candidates = sorted(computers.values(), key=lambda row: (row["polled_at"], row["id"]))
            latest[lane] = reading_age.newest(candidates, now or datetime.now(UTC))
    for (key, limit), row in latest.items():
        item = providers.setdefault(key, {"key": key, "name": key, "status": "unavailable", "windows": [], "detail": row["label"]})
        if row["pct"] is not None or row["used"] is not None:
            item["status"] = "exact"
            item["windows"].append({"key": limit, "label": row["label"], **({"observedAt": row.get("observed_at")} if key == "codex" else {}), "usedPct": row["pct"], "used": row["used"], "limit": row["allowance"], "resetAt": row["resets_at"]})
    return {"providers": list(providers.values()), "snapshot": True, "activeAgents": [], "unmeteredTurns": []}
