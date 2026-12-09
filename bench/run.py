"""External reproducible benchmark runner for myBurnRate (seed 20261208).

Drives the application solely from outside via:
  - ``<python> -m spend_app serve --host 127.0.0.1 --port <port>``
  - HTTP API requests to 127.0.0.1 with the per-install local bearer token
  - Fixture source files/DBs and cached history DB copies
  - Read-only SQL verification of stored row counts and ingest_runs

Never imports ``spend_app`` during timed runs so the exact same harness runs
unchanged against baseline 7c90b0d and any later commit.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wintypes
import getpass
import json
import math
import os
import platform
import random
import re
import shutil
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bench.fixtures import (  # noqa: E402
    AG_STAGE_DIR,
    HISTORY_100K_PATH,
    HISTORY_1M_PATH,
    SEED,
    build_isolated_env,
    clear_dir,
    default_cache_dir,
    ensure_cached_histories,
    prepare_data_dir_markers,
    write_empty_sources,
    write_new_batch,
)

DEFAULT_REPS = 7
DEFAULT_DASHBOARD_REPS = 1
DEFAULT_DASHBOARD_CAP_SECONDS = 360.0
DEFAULT_10H_CAP_SECONDS = 600.0
DEFAULT_TIME_BUDGET_MINUTES = 15.0
DEFAULT_AUTH_KEY_WAIT_SECONDS = 180.0
DEFAULT_LOAD_THRESHOLD_PCT = 15.0
DEFAULT_LOAD_SAMPLE_SECONDS = 3.0
DEFAULT_LOAD_RETRY_SECONDS = 10.0
DEFAULT_LOAD_MAX_WAIT_SECONDS = 300.0
WATCHED_PROCESS_NAMES: tuple[str, ...] = ("python.exe", "node.exe", "chrome.exe")
INSPECTED_PROCESS_NAMES: tuple[str, ...] = ("python.exe", "pythonw.exe", "node.exe", "chrome.exe")
STANDING_BACKGROUND_PROCESS_NAMES: tuple[str, ...] = (
    "traycer-host.exe",
    "Traycer.exe",
    "Antigravity.exe",
    "msedgewebview2.exe",
    "claude.exe",
)
STANDING_BACKGROUND_LOOKUP: dict[str, str] = {name.lower(): name for name in STANDING_BACKGROUND_PROCESS_NAMES}
WARMUP_COUNT = 10
MIX_COUNT = 200

# Frozen weighted mix of 200 dashboard & HUD requests across every endpoint and summary window.
DASHBOARD_ENDPOINTS: dict[str, dict] = {
    "hud": {
        "path": "/api/spend/hud",
        "params": {},
        "headers": {},
        "weight": 50,
        "memoScope": "none",
    },
    "hud_usage": {
        "path": "/api/spend/hud/usage",
        "params": {},
        "headers": {},
        "weight": 64,
        "memoScope": "settled",
    },
    "usage_today": {
        "path": "/api/spend/usage",
        "params": {"period": "today"},
        "headers": {},
        "weight": 26,
        "memoScope": "clock",
    },
    "nav": {
        "path": "/api/spend/nav",
        "params": {},
        "headers": {"X-BURNRATE-View": "dashboard"},
        "weight": 24,
        "memoScope": "settled",
    },
    "summary_1d": {
        "path": "/api/spend/summary",
        "params": {"window": "1d"},
        "headers": {"X-BURNRATE-View": "dashboard"},
        "weight": 18,
        "memoScope": "clock",
    },
    "summary_7d": {
        "path": "/api/spend/summary",
        "params": {"window": "7d"},
        "headers": {"X-BURNRATE-View": "dashboard"},
        "weight": 2,
        "memoScope": "clock",
    },
    "summary_30d": {
        "path": "/api/spend/summary",
        "params": {"window": "30d"},
        "headers": {"X-BURNRATE-View": "dashboard"},
        "weight": 1,
        "memoScope": "clock",
    },
    "summary_all": {
        "path": "/api/spend/summary",
        "params": {"window": "all"},
        "headers": {"X-BURNRATE-View": "dashboard"},
        "weight": 1,
        "memoScope": "clock",
    },
    "entity_model_1d": {
        "path": "/api/spend/entity",
        "params": {"kind": "model", "key": "claude-sonnet-4-6", "window": "1d"},
        "headers": {"X-BURNRATE-View": "dashboard"},
        "weight": 7,
        "memoScope": "settled",
    },
    "entity_tool_1d": {
        "path": "/api/spend/entity",
        "params": {"kind": "tool", "key": "claude-code", "window": "1d"},
        "headers": {"X-BURNRATE-View": "dashboard"},
        "weight": 6,
        "memoScope": "settled",
    },
    "entity_model_30d": {
        "path": "/api/spend/entity",
        "params": {"kind": "model", "key": "claude-sonnet-4-6", "window": "30d"},
        "headers": {"X-BURNRATE-View": "dashboard"},
        "weight": 1,
        "memoScope": "settled",
    },
}

WARMUP_SEQUENCE: tuple[str, ...] = (
    "hud",
    "hud_usage",
    "usage_today",
    "nav",
    "summary_1d",
    "summary_7d",
    "summary_30d",
    "summary_all",
    "entity_model_1d",
    "entity_model_30d",
)


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _ft_to_int(ft: _FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def _is_live_burnrate_cmdline(cmdline: str) -> bool:
    """Return True if cmdline belongs to the background live BURNRATE desktop/service app."""
    if not cmdline:
        return False
    low = cmdline.lower().replace("/", "\\")
    if "bench\\run.py" in low or "mbr_bench_" in low or "pytest" in low:
        return False
    return (
        "spend_app desktop" in low
        or "spend_app.service" in low
        or "--port 17331" in low
        or "\\burnrate\\native-python" in low
        or "\\appdata\\local\\burnrate\\" in low
    )


def _is_own_wrapper_cmdline(cmdline: str) -> bool:
    if not cmdline:
        return False
    low = cmdline.lower().replace("/", "\\")
    return "bench\\run.py" in low or "bench.run" in low


def _win32_now_filetime() -> int:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ft = _FILETIME()
    k32.GetSystemTimeAsFileTime(ctypes.byref(ft))
    return _ft_to_int(ft)


def _win32_system_times() -> tuple[int, int, int]:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
    if not k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise ctypes.WinError(ctypes.get_last_error())
    return _ft_to_int(idle), _ft_to_int(kernel), _ft_to_int(user)


def _win32_process_snapshot() -> dict[int, tuple[int, str]]:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snap == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    out: dict[int, tuple[int, str]] = {}
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if k32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                out[int(pe.th32ProcessID)] = (int(pe.th32ParentProcessID), str(pe.szExeFile))
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        k32.CloseHandle(snap)
    return out


def _win32_process_times(pid: int) -> tuple[int, int] | None:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        c, e, k, u = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        if not k32.GetProcessTimes(handle, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
            return None
        return _ft_to_int(c), _ft_to_int(k) + _ft_to_int(u)
    finally:
        k32.CloseHandle(handle)


def _query_windows_cmdlines() -> dict[int, str]:
    """Batch-fetch command lines for python/pythonw/node/chrome outside timed windows."""
    ps_script = (
        "Get-CimInstance Win32_Process -Filter "
        "\"Name='python.exe' OR Name='pythonw.exe' OR Name='node.exe' OR Name='chrome.exe'\" "
        "| Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return {}
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return {}
    if isinstance(data, dict):
        data = [data]
    out: dict[int, str] = {}
    for row in data:
        pid = row.get("ProcessId")
        if pid is not None:
            out[int(pid)] = str(row.get("CommandLine") or "")
    return out


def _descendants_of(roots: set[int], tree: dict[int, tuple[int, str]]) -> set[int]:
    children: dict[int, list[int]] = {}
    for pid, (ppid, _) in tree.items():
        children.setdefault(ppid, []).append(pid)
    seen = set(roots)
    stack = list(roots)
    while stack:
        cur = stack.pop()
        for nxt in children.get(cur, ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


_LOCAL_PATH_RE = re.compile(
    r'(?:file:///)?(?:[A-Za-z]:[/\\][^\s"\']+|(?:/Users/|/home/)[^\s"\']+)'
)


def _sanitize_cmdline(cmd: str) -> str:
    """Strip local filesystem prefixes and usernames from sampled command lines."""
    def _repl(match: re.Match[str]) -> str:
        raw = match.group(0)
        tail = re.split(r"[/\\]+", raw.rstrip("/\\"))[-1]
        return tail or "<path>"

    cleaned = _LOCAL_PATH_RE.sub(_repl, cmd)
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    if user and len(user) >= 3:
        cleaned = re.sub(rf"\b{re.escape(user)}\b", "<user>", cleaned, flags=re.IGNORECASE)
    return cleaned


def _truncate_cmd(cmd: str, limit: int = 200) -> str:
    compact = " ".join(_sanitize_cmdline(cmd).split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 3] + "..."


class LoadContendedError(RuntimeError):
    """Raised when external CPU load stays above threshold beyond max wait."""

    def __init__(self, stage: str, report: dict):
        self.stage = stage
        self.report = report
        super().__init__(
            f"Machine remained contended at stage '{stage}' "
            f"(otherCpuPct={report.get('lastOtherCpuPct')}% > {report.get('thresholdPct')}%)"
        )


class BudgetExceededError(RuntimeError):
    """Raised when the overall run time budget expires mid-run."""

    def __init__(self, stage: str, *, partial_rep: dict | None = None):
        self.stage = stage
        self.partial_rep = partial_rep
        super().__init__(f"Run time budget expired during stage '{stage}'")


def sample_windows_cpu_load(
    *,
    sample_seconds: float = DEFAULT_LOAD_SAMPLE_SECONDS,
    cmdline_cache: dict[tuple[int, int], str] | None = None,
    stop_event: threading.Event | None = None,
) -> dict | None:
    """Sample system-wide CPU% and busy python/node/chrome processes over sample_seconds."""
    cache = cmdline_cache if cmdline_cache is not None else {}

    now_ft0 = _win32_now_filetime()
    tree0 = _win32_process_snapshot()
    sys0 = _win32_system_times()
    times0: dict[int, tuple[int, int]] = {}
    for pid, (_ppid, exe) in tree0.items():
        exe_low = exe.lower()
        if pid == os.getpid() or exe_low in INSPECTED_PROCESS_NAMES or exe_low in STANDING_BACKGROUND_LOOKUP:
            pt = _win32_process_times(pid)
            if pt is not None:
                times0[pid] = pt

    wait_s = max(0.2, float(sample_seconds))
    if stop_event is not None:
        if stop_event.wait(wait_s):
            return None
    else:
        time.sleep(wait_s)

    sys1 = _win32_system_times()
    tree1 = _win32_process_snapshot()
    times1: dict[int, tuple[int, int]] = {}
    for pid, (_ppid, exe) in tree1.items():
        exe_low = exe.lower()
        if pid in times0 or pid == os.getpid() or exe_low in INSPECTED_PROCESS_NAMES or exe_low in STANDING_BACKGROUND_LOOKUP:
            pt = _win32_process_times(pid)
            if pt is not None:
                times1[pid] = pt

    d_idle = max(0, sys1[0] - sys0[0])
    d_kernel = max(0, sys1[1] - sys0[1])
    d_user = max(0, sys1[2] - sys0[2])
    d_total = max(1, d_kernel + d_user)
    d_busy = max(0, (d_kernel - d_idle) + d_user)
    system_cpu_pct = round(min(100.0, 100.0 * d_busy / d_total), 2)

    # Identify missing command lines only outside the measured sleep window.
    candidate_pids: list[int] = []
    for pid, (create1, _) in times1.items():
        exe = (tree1.get(pid) or tree0.get(pid) or (0, ""))[1].lower()
        if exe in INSPECTED_PROCESS_NAMES and (pid, create1) not in cache:
            candidate_pids.append(pid)
    if candidate_pids:
        fetched = _query_windows_cmdlines()
        for pid in candidate_pids:
            create1 = times1[pid][0]
            cache[(pid, create1)] = fetched.get(pid, "")

    merged_tree = {**tree0, **tree1}
    my_pid = os.getpid()
    own_roots = {my_pid}
    my_ppid = (merged_tree.get(my_pid) or (0, ""))[0]
    if my_ppid and my_ppid in times1:
        parent_cmd = cache.get((my_ppid, times1[my_ppid][0]), "")
        if _is_own_wrapper_cmdline(parent_cmd):
            own_roots.add(my_ppid)
    own_pids0 = _descendants_of(own_roots, tree0)
    own_pids = _descendants_of(own_roots, merged_tree)
    own_child_exited = any(pid != my_pid and pid in times0 and pid not in times1 for pid in own_pids0)

    burnrate_roots: set[int] = set()
    for pid, (create1, _) in times1.items():
        if pid in own_pids:
            continue
        if _is_live_burnrate_cmdline(cache.get((pid, create1), "")):
            burnrate_roots.add(pid)
    burnrate_pids = _descendants_of(burnrate_roots, merged_tree) - own_pids

    own_cpu_sum = 0.0
    burnrate_cpu_sum = 0.0
    burnrate_count = 0
    standing_cpu_sum = 0.0
    standing_by_process: dict[str, float] = {name: 0.0 for name in STANDING_BACKGROUND_PROCESS_NAMES}
    busy_processes: list[dict] = []

    for pid, (create1, cpu1) in times1.items():
        t0_pair = times0.get(pid)
        if t0_pair is not None and t0_pair[0] == create1:
            d_proc = max(0, cpu1 - t0_pair[1])
        elif t0_pair is None and create1 >= now_ft0:
            d_proc = max(0, cpu1)
        else:
            continue
        cpu_pct = 100.0 * d_proc / d_total
        exe = (tree1.get(pid) or tree0.get(pid) or (0, ""))[1]
        exe_low = exe.lower()

        if pid in own_pids:
            own_cpu_sum += cpu_pct
            continue
        if pid in burnrate_pids:
            burnrate_cpu_sum += cpu_pct
            burnrate_count += 1
            continue
        if exe_low in STANDING_BACKGROUND_LOOKUP:
            canon = STANDING_BACKGROUND_LOOKUP[exe_low]
            standing_cpu_sum += cpu_pct
            standing_by_process[canon] = standing_by_process.get(canon, 0.0) + cpu_pct
            continue
        if exe_low in WATCHED_PROCESS_NAMES and cpu_pct >= 0.3:
            busy_processes.append(
                {
                    "pid": pid,
                    "name": exe,
                    "cpuPct": round(cpu_pct, 2),
                    "commandLine": _truncate_cmd(cache.get((pid, create1), "")),
                }
            )

    busy_processes.sort(key=lambda row: row["cpuPct"], reverse=True)
    own_cpu_pct = round(own_cpu_sum, 2)
    burnrate_cpu_pct = round(burnrate_cpu_sum, 2)
    standing_cpu_pct = round(standing_cpu_sum, 2)
    standing_breakdown = {k: round(v, 2) for k, v in standing_by_process.items()}
    other_cpu_pct = round(max(0.0, system_cpu_pct - own_cpu_pct - burnrate_cpu_pct - standing_cpu_pct), 2)

    return {
        "timestampUtc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "systemCpuPct": system_cpu_pct,
        "ownTreeCpuPct": own_cpu_pct,
        "liveBurnrateCpuPct": burnrate_cpu_pct,
        "liveBurnrateProcessCount": burnrate_count,
        "standingBackgroundCpuPct": standing_cpu_pct,
        "standingBackgroundByProcess": standing_breakdown,
        "otherCpuPct": other_cpu_pct,
        "ownChildExited": own_child_exited,
        "busyProcesses": busy_processes,
    }


class LoadGuard:
    """Gate startup, rep boundaries, and active reps against non-BURNRATE CPU contention."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        threshold_pct: float = DEFAULT_LOAD_THRESHOLD_PCT,
        sample_seconds: float = DEFAULT_LOAD_SAMPLE_SECONDS,
        retry_seconds: float = DEFAULT_LOAD_RETRY_SECONDS,
        max_wait_seconds: float = DEFAULT_LOAD_MAX_WAIT_SECONDS,
        budget_deadline: float | None = None,
        sampler=None,
        rep_sampler=None,
        sleep_fn=time.sleep,
        monotonic_fn=time.monotonic,
    ) -> None:
        self.enabled = enabled
        self.threshold_pct = float(threshold_pct)
        self.sample_seconds = float(sample_seconds)
        self.retry_seconds = float(retry_seconds)
        self.max_wait_seconds = float(max_wait_seconds)
        self._budget_deadline = budget_deadline
        self._custom_sampler = sampler
        self._rep_sampler = rep_sampler
        self._sampler = sampler or self._default_sampler
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._cmdline_cache: dict[tuple[int, int], str] = {}
        self.samples: list[dict] = []
        self._standing_history: list[dict] = []
        self.in_rep_sample_count: int = 0
        self.in_rep_max_other_cpu_pct: float | None = None
        self.contended_reps: list[dict] = []
        self.retries: int = 0
        self.contended: bool = False
        self.contended_stage: str | None = None
        self.budget_exhausted: bool = False

    def set_budget_deadline(self, budget_deadline: float | None) -> None:
        self._budget_deadline = budget_deadline

    def _default_sampler(self, stop_event: threading.Event | None = None) -> dict | None:
        if os.name == "nt":
            return sample_windows_cpu_load(
                sample_seconds=self.sample_seconds,
                cmdline_cache=self._cmdline_cache,
                stop_event=stop_event,
            )
        if stop_event is not None and stop_event.is_set():
            return None
        load1 = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0
        cores = max(1, os.cpu_count() or 1)
        pct = round(min(100.0, 100.0 * load1 / cores), 2)
        return {
            "timestampUtc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "systemCpuPct": pct,
            "ownTreeCpuPct": 0.0,
            "liveBurnrateCpuPct": 0.0,
            "liveBurnrateProcessCount": 0,
            "otherCpuPct": pct,
            "busyProcesses": [],
        }

    def check(self, stage: str) -> None:
        """Sample CPU load for `stage`, wait/retry if busy, raise LoadContendedError on timeout or budget."""
        if not self.enabled:
            if self._budget_deadline is not None and self._monotonic() >= self._budget_deadline:
                raise BudgetExceededError(stage)
            return
        deadline = self._monotonic() + self.max_wait_seconds
        if self._budget_deadline is not None:
            deadline = min(deadline, self._budget_deadline)
        attempt = 0
        while True:
            if self._budget_deadline is not None and self._monotonic() >= self._budget_deadline:
                if attempt > 0 or "_rerun_" in stage:
                    self.contended = True
                    self.contended_stage = stage
                    self.budget_exhausted = True
                    raise LoadContendedError(stage, self.report())
                raise BudgetExceededError(stage)
            attempt += 1
            sample = self._sampler()
            assert sample is not None
            other_pct = float(sample.get("otherCpuPct", 0.0))
            passed = other_pct <= self.threshold_pct
            record = {
                "stage": stage,
                "phase": "pre",
                "attempt": attempt,
                "passed": passed,
                **sample,
            }
            self.samples.append(record)
            if "standingBackgroundCpuPct" in sample:
                self._standing_history.append(
                    {
                        "standingBackgroundCpuPct": float(sample.get("standingBackgroundCpuPct") or 0.0),
                        "standingBackgroundByProcess": dict(sample.get("standingBackgroundByProcess") or {}),
                    }
                )
            if passed:
                return

            now = self._monotonic()
            remaining = deadline - now
            top = ", ".join(
                f"{p['name']}({p['pid']})={p['cpuPct']}%" for p in (sample.get("busyProcesses") or [])[:4]
            ) or "none"
            wait_s = min(self.retry_seconds, max(0.0, remaining))
            would_exceed_budget = self._budget_deadline is not None and (
                now + max(wait_s, self.retry_seconds if remaining <= 0 else 0.0) > self._budget_deadline
                or now + wait_s >= self._budget_deadline
                or (self._budget_deadline - now) <= 0
            )
            if remaining <= 0 or would_exceed_budget:
                self.contended = True
                self.contended_stage = stage
                if self._budget_deadline is not None and (now + self.retry_seconds > self._budget_deadline or remaining <= 0):
                    self.budget_exhausted = True
                reason = "wait would exceed run time budget" if self.budget_exhausted else "max wait exceeded"
                print(
                    f"  [load-guard] CONTENDED at {stage} (attempt {attempt}, {reason}): "
                    f"otherCpu={other_pct}% > {self.threshold_pct}% (sys={sample.get('systemCpuPct')}%, "
                    f"burnrate={sample.get('liveBurnrateCpuPct')}%, standing={sample.get('standingBackgroundCpuPct', 0.0)}%); busy=[{top}]"
                )
                raise LoadContendedError(stage, self.report())

            self.retries += 1
            print(
                f"  [load-guard] waiting {wait_s:.1f}s at {stage} (attempt {attempt}): "
                f"otherCpu={other_pct}% > {self.threshold_pct}% (sys={sample.get('systemCpuPct')}%, "
                f"burnrate={sample.get('liveBurnrateCpuPct')}%, standing={sample.get('standingBackgroundCpuPct', 0.0)}%); busy=[{top}]"
            )
            if wait_s > 0:
                self._sleep(wait_s)

    def _run_with_in_rep_monitor(self, stage: str, rep_fn) -> tuple[dict, list[dict]]:
        if self._rep_sampler is not None:
            res = rep_fn()
            samples = list(self._rep_sampler(stage) or [])
            return res, samples
        if self._custom_sampler is not None:
            return rep_fn(), []

        rep_samples: list[dict] = []
        stop_event = threading.Event()
        mon_cache = dict(self._cmdline_cache)

        def _monitor() -> None:
            while not stop_event.is_set():
                if os.name == "nt":
                    s = sample_windows_cpu_load(
                        sample_seconds=self.sample_seconds,
                        cmdline_cache=mon_cache,
                        stop_event=stop_event,
                    )
                else:
                    if stop_event.wait(self.sample_seconds):
                        return
                    s = self._default_sampler(stop_event=stop_event)
                if s is not None:
                    rep_samples.append(s)

        thread = threading.Thread(target=_monitor, name=f"load-mon-{stage}", daemon=True)
        thread.start()
        try:
            res = rep_fn()
        finally:
            stop_event.set()
            thread.join(timeout=max(2.0, self.sample_seconds + 2.0))
        self._cmdline_cache.update(mon_cache)
        return res, rep_samples

    def run_rep(self, stage: str, rep_fn) -> dict:
        """Run a single rep under pre-rep and in-rep load checks, rerunning if contended."""
        if not self.enabled:
            return rep_fn()

        max_reruns = max(3, int(self.max_wait_seconds // 60.0))
        rerun_start: float | None = None
        attempt = 0
        while True:
            attempt += 1
            check_label = stage if attempt == 1 else f"{stage}_rerun_{attempt}"
            self.check(check_label)
            res, raw_samples = self._run_with_in_rep_monitor(stage, rep_fn)

            def _is_contended_in_rep(sample: dict) -> bool:
                if sample.get("ownChildExited"):
                    busy_sum = sum(float(b.get("cpuPct", 0.0)) for b in (sample.get("busyProcesses") or []))
                    return busy_sum > self.threshold_pct
                return float(sample.get("otherCpuPct", 0.0)) > self.threshold_pct

            for s in raw_samples:
                if "standingBackgroundCpuPct" in s:
                    self._standing_history.append(
                        {
                            "standingBackgroundCpuPct": float(s.get("standingBackgroundCpuPct") or 0.0),
                            "standingBackgroundByProcess": dict(s.get("standingBackgroundByProcess") or {}),
                        }
                    )
            measurable = [s for s in raw_samples if not s.get("ownChildExited") or _is_contended_in_rep(s)]
            bad_flags = [_is_contended_in_rep(s) for s in measurable]
            bad_samples = [
                {
                    "stage": stage,
                    "phase": "in_rep",
                    "attempt": attempt,
                    "passed": False,
                    **s,
                }
                for s, is_bad in zip(measurable, bad_flags)
                if is_bad
            ]
            other_vals = [float(s.get("otherCpuPct", 0.0)) for s in measurable]
            sys_vals = [float(s.get("systemCpuPct", 0.0)) for s in measurable]
            standing_vals = [
                float(s["standingBackgroundCpuPct"])
                for s in raw_samples
                if "standingBackgroundCpuPct" in s
            ]
            self.in_rep_sample_count += len(raw_samples)
            if other_vals:
                peak = max(other_vals)
                if self.in_rep_max_other_cpu_pct is None or peak > self.in_rep_max_other_cpu_pct:
                    self.in_rep_max_other_cpu_pct = peak

            max_streak = 0
            cur_streak = 0
            for flag in bad_flags:
                if flag:
                    cur_streak += 1
                    if cur_streak > max_streak:
                        max_streak = cur_streak
                else:
                    cur_streak = 0

            busy_hit = any(
                sum(float(b.get("cpuPct", 0.0)) for b in (s.get("busyProcesses") or [])) > self.threshold_pct
                for s in measurable
            )
            m_count = len(measurable)
            median_other = float(statistics.median(other_vals)) if other_vals else 0.0
            bad_fraction = (len(bad_samples) / m_count) if m_count > 0 else 0.0
            streak_limit = 1 if m_count <= 1 else (2 if m_count <= 5 else 5)
            rep_contended = bool(
                bad_samples
                and (
                    busy_hit
                    or median_other > self.threshold_pct
                    or max_streak >= streak_limit
                    or (m_count >= 4 and bad_fraction > 0.25)
                )
            )

            if not rep_contended:
                res["loadContended"] = False
                res["loadSummary"] = {
                    "inRepSamples": len(raw_samples),
                    "contendedSampleCount": len(bad_samples),
                    "maxContendedStreak": max_streak,
                    "maxOtherCpuPct": max(other_vals) if other_vals else None,
                    "medianOtherCpuPct": round(median_other, 2) if other_vals else None,
                    "medianStandingBackgroundCpuPct": (
                        round(float(statistics.median(standing_vals)), 2) if standing_vals else None
                    ),
                    "maxSystemCpuPct": max(sys_vals) if sys_vals else None,
                }
                return res

            # External load spiked during the rep: mark, discard from median, wait, and rerun.
            if rerun_start is None:
                rerun_start = self._monotonic()
            self.samples.extend(bad_samples)
            worst = max(bad_samples, key=lambda row: float(row.get("otherCpuPct", 0.0)))
            top = ", ".join(
                f"{p['name']}({p['pid']})={p['cpuPct']}%" for p in (worst.get("busyProcesses") or [])[:4]
            ) or "none"
            self.contended_reps.append(
                {
                    "stage": stage,
                    "attempt": attempt,
                    "loadContended": True,
                    "wallSeconds": res.get("wallSeconds"),
                    "mixP95Ms": (res.get("mix") or {}).get("p95"),
                    "inRepSamples": len(raw_samples),
                    "contendedSampleCount": len(bad_samples),
                    "maxOtherCpuPct": worst.get("otherCpuPct"),
                    "badSamples": bad_samples,
                }
            )
            now = self._monotonic()
            elapsed_contended = now - rerun_start
            budget_hit = self._budget_deadline is not None and (now + self.sample_seconds) >= self._budget_deadline
            if self.max_wait_seconds <= 0 or attempt > max_reruns or elapsed_contended >= self.max_wait_seconds or budget_hit:
                self.contended = True
                self.contended_stage = f"{stage}_in_rep"
                if budget_hit:
                    self.budget_exhausted = True
                print(
                    f"  [load-guard] CONTENDED DURING REP {stage} (attempt {attempt}): "
                    f"peakOtherCpu={worst.get('otherCpuPct')}% > {self.threshold_pct}%; busy=[{top}]; aborting."
                )
                raise LoadContendedError(self.contended_stage, self.report())

            self.retries += 1
            print(
                f"  [load-guard] rep {stage} ran contended (attempt {attempt}, "
                f"{len(bad_samples)}/{len(raw_samples)} samples > {self.threshold_pct}%, "
                f"peakOtherCpu={worst.get('otherCpuPct')}%, busy=[{top}]) -> discarding and rerunning."
            )

    def report(self) -> dict:
        other_vals = [float(s["otherCpuPct"]) for s in self.samples if "otherCpuPct" in s]
        sys_vals = [float(s["systemCpuPct"]) for s in self.samples if "systemCpuPct" in s]
        standing_vals = [float(s["standingBackgroundCpuPct"]) for s in self._standing_history]
        per_standing: dict[str, list[float]] = {name: [] for name in STANDING_BACKGROUND_PROCESS_NAMES}
        for row in self._standing_history:
            by_proc = row.get("standingBackgroundByProcess") or {}
            for name in STANDING_BACKGROUND_PROCESS_NAMES:
                if name in by_proc:
                    per_standing[name].append(float(by_proc[name]))
        standing_by_proc_summary = {
            name: round(float(statistics.median(vals)), 2)
            for name, vals in per_standing.items()
            if vals
        }
        return {
            "enabled": self.enabled,
            "thresholdPct": self.threshold_pct,
            "sampleSeconds": self.sample_seconds,
            "retrySeconds": self.retry_seconds,
            "maxWaitSeconds": self.max_wait_seconds,
            "watchedProcessNames": list(WATCHED_PROCESS_NAMES),
            "exclusions": ["own_process_tree", "live_burnrate_app", "standing_background"],
            "standingBackgroundExes": list(STANDING_BACKGROUND_PROCESS_NAMES),
            "standingBackgroundCpuPct": round(float(statistics.median(standing_vals)), 2) if standing_vals else None,
            "standingBackgroundMaxCpuPct": round(max(standing_vals), 2) if standing_vals else None,
            "standingBackgroundByProcess": standing_by_proc_summary,
            "totalChecks": len(self.samples),
            "inRepSamples": self.in_rep_sample_count,
            "inRepMaxOtherCpuPct": self.in_rep_max_other_cpu_pct,
            "contendedRepCount": len(self.contended_reps),
            "contendedReps": self.contended_reps,
            "retries": self.retries,
            "contended": self.contended,
            "contendedStage": self.contended_stage,
            "budgetExhausted": self.budget_exhausted,
            "lastOtherCpuPct": other_vals[-1] if other_vals else None,
            "maxOtherCpuPct": max(other_vals) if other_vals else None,
            "medianOtherCpuPct": round(float(statistics.median(other_vals)), 2) if other_vals else None,
            "maxSystemCpuPct": max(sys_vals) if sys_vals else None,
            "samples": self.samples,
        }


def build_mix_sequence() -> list[str]:
    """Build deterministic 200-request sequence from frozen weights (seed 20261208)."""
    seq: list[str] = []
    for name, spec in DASHBOARD_ENDPOINTS.items():
        seq.extend([name] * int(spec["weight"]))
    assert len(seq) == MIX_COUNT, f"Expected {MIX_COUNT} requests in mix, got {len(seq)}"
    rng = random.Random(SEED + 2)
    rng.shuffle(seq)
    return seq


DASHBOARD_MIX_SEQUENCE: tuple[str, ...] = tuple(build_mix_sequence())


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    pos = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return round(ordered[lo], 3)
    frac = pos - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 3)


def summarize_samples(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "median": None, "min": None, "max": None, "iqr": None, "spreadPct": None}
    ordered = sorted(values)
    med = float(statistics.median(ordered))
    q1 = percentile(ordered, 25.0) or med
    q3 = percentile(ordered, 75.0) or med
    lo = ordered[0]
    hi = ordered[-1]
    spread_pct = round(100.0 * max(abs(hi - med), abs(med - lo)) / med, 2) if med > 0 else 0.0
    return {
        "count": len(ordered),
        "median": round(med, 3),
        "min": round(lo, 3),
        "max": round(hi, 3),
        "iqr": round(q3 - q1, 3),
        "spreadPct": spread_pct,
        "samples": [round(v, 3) for v in values],
    }


def summarize_latencies(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "p50": None, "p95": None, "min": None, "max": None}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "p50": percentile(ordered, 50.0),
        "p95": percentile(ordered, 95.0),
        "min": round(ordered[0], 3),
        "max": round(ordered[-1], 3),
    }


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _repo_python(repo: Path) -> Path:
    if os.name == "nt":
        cand = repo / ".venv" / "Scripts" / "python.exe"
    else:
        cand = repo / ".venv" / "bin" / "python"
    if not cand.is_file():
        raise FileNotFoundError(f"Expected ready venv python at {cand}")
    return cand


def _git_info(repo: Path) -> dict:
    def _git(*args: str) -> str:
        res = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.stdout.strip()

    sha = _git("rev-parse", "HEAD")
    short = _git("rev-parse", "--short", "HEAD")
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    dirty = bool(_git("status", "--porcelain"))
    return {"sha": sha, "shortSha": short, "branch": branch, "dirty": dirty, "repo": repo.name}


def _windows_cpu_name() -> str | None:
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            return str(val).strip()
    except OSError:
        return None


def _physical_ram_bytes() -> int | None:
    if os.name == "nt":
        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = _MemoryStatusEx()
        stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return int(stat.ullTotalPhys)
    if hasattr(os, "sysconf") and "SC_PHYS_PAGES" in os.sysconf_names:
        return int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
    return None


def _windows_power_plan() -> str | None:
    if os.name != "nt":
        return None
    res = subprocess.run(["powercfg", "/getactivescheme"], capture_output=True, text=True, check=False)
    return res.stdout.strip() or None


def collect_machine_metadata(py_exe: Path) -> dict:
    py_ver = subprocess.run(
        [str(py_exe), "-c", "import platform, sys; print(platform.python_version())"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    ram_bytes = _physical_ram_bytes()
    info: dict = {
        "cpu": _windows_cpu_name() or platform.processor() or platform.machine(),
        "logicalCores": os.cpu_count(),
        "ramBytes": ram_bytes,
        "ramGiB": round(ram_bytes / (1024**3), 2) if ram_bytes else None,
        "os": platform.platform(),
        "python": py_ver,
        "powerPlan": _windows_power_plan(),
    }
    if hasattr(sys, "getwindowsversion"):
        wv = sys.getwindowsversion()
        info["osBuild"] = f"{wv.major}.{wv.minor}.{wv.build}"
    return info


def _kill_process_tree_nt(
    pid: int,
    *,
    min_create_ft: int | None = None,
    known_descendants: dict[int, int | None] | None = None,
) -> None:
    if pid != os.getpid():
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    try:
        snap = _win32_process_snapshot()
    except OSError:
        return

    candidates = (_descendants_of({pid}, snap) - {pid, os.getpid()})
    targets: set[int] = set()
    for cpid in candidates:
        if min_create_ft is not None:
            pt = _win32_process_times(cpid)
            if pt is not None and pt[0] + 10_000_000 < min_create_ft:
                continue
        targets.add(cpid)

    for cpid, orig_ft in (known_descendants or {}).items():
        if cpid in snap and cpid != os.getpid():
            if orig_ft is not None:
                pt = _win32_process_times(cpid)
                if pt is None or pt[0] != orig_ft:
                    continue
            targets.add(cpid)

    for tpid in sorted(targets):
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(tpid)],
                capture_output=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def _stop_serve(proc: subprocess.Popen, *, force: bool = False) -> None:
    pid = getattr(proc, "pid", None)
    min_create_ft = getattr(proc, "_bench_start_ft", None)
    known_descendants: dict[int, int | None] = {}
    if os.name == "nt" and isinstance(pid, int):
        try:
            snap0 = _win32_process_snapshot()
            for cpid in _descendants_of({pid}, snap0) - {pid, os.getpid()}:
                pt = _win32_process_times(cpid)
                known_descendants[cpid] = pt[0] if pt is not None else None
        except OSError:
            pass

    if proc.poll() is not None:
        if os.name == "nt" and isinstance(pid, int):
            _kill_process_tree_nt(pid, min_create_ft=min_create_ft, known_descendants=known_descendants)
        return

    if force:
        if os.name == "nt" and isinstance(pid, int):
            _kill_process_tree_nt(pid, min_create_ft=min_create_ft, known_descendants=known_descendants)
        elif hasattr(os, "killpg") and isinstance(pid, int):
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        if os.name == "nt" and isinstance(pid, int):
            _kill_process_tree_nt(pid, min_create_ft=min_create_ft, known_descendants=known_descendants)
        return

    if os.name == "nt":
        try:
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        except OSError:
            proc.terminate()
    else:
        proc.terminate()

    timed_out = False
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        timed_out = True
    if timed_out and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
            timed_out = False
        except subprocess.TimeoutExpired:
            timed_out = True
    if timed_out or proc.poll() is None:
        if os.name == "nt" and isinstance(pid, int):
            _kill_process_tree_nt(pid, min_create_ft=min_create_ft, known_descendants=known_descendants)
        elif hasattr(os, "killpg") and isinstance(pid, int):
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    if os.name == "nt" and isinstance(pid, int):
        _kill_process_tree_nt(pid, min_create_ft=min_create_ft, known_descendants=known_descendants)


def _make_rep_temp_dir(prefix: str, tmp_dir: Path | None) -> Path:
    if tmp_dir is not None:
        base = Path(tmp_dir).expanduser()
        base.mkdir(parents=True, exist_ok=True)
        base = base.resolve()
        return Path(tempfile.mkdtemp(prefix=prefix, dir=str(base))).resolve()
    return Path(tempfile.mkdtemp(prefix=prefix)).resolve()


def _remove_temp_dir(tmp: Path | None) -> None:
    if tmp is None:
        return
    for attempt in range(5):
        if not tmp.exists():
            return
        shutil.rmtree(tmp, ignore_errors=True)
        if not tmp.exists():
            return
        time.sleep(0.05 * (attempt + 1))


def _read_sqlite_with_retry(db_path: Path, query_fn, *, immutable: bool = False):
    last_err: Exception | None = None
    suffix = "mode=ro&immutable=1" if immutable else "mode=ro"
    uri = f"file:{db_path.resolve().as_posix()}?{suffix}"
    for _ in range(10):
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=10.0)
            try:
                return query_fn(conn)
            finally:
                conn.close()
        except sqlite3.OperationalError as exc:
            last_err = exc
            time.sleep(0.2)
    raise RuntimeError(f"Could not read {db_path} after serve exit: {last_err}") from last_err


def _read_collection_verification(db_path: Path, *, min_ingest_id: int = 0) -> dict:
    def _query(conn: sqlite3.Connection) -> dict:
        priced = int(conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0])
        unpriced = int(conn.execute("SELECT COUNT(*) FROM unpriced_usage_events").fetchone()[0])
        rows = conn.execute(
            "SELECT source, status, started_at, finished_at, events_written "
            "FROM ingest_runs WHERE id > ? ORDER BY id",
            (int(min_ingest_id),),
        ).fetchall()
        per_collector: dict[str, dict] = {}
        for source, status, started_at, finished_at, events_written in rows:
            if not source or str(source).startswith("sync:"):
                continue
            dt_s: float | None = None
            if started_at and finished_at:
                try:
                    t_start = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
                    t_end = datetime.fromisoformat(str(finished_at).replace("Z", "+00:00"))
                    dt_s = max(0.0, (t_end - t_start).total_seconds())
                except ValueError:
                    dt_s = None
            entry = per_collector.setdefault(
                str(source),
                {"seconds": 0.0, "eventsWritten": 0, "status": str(status), "chunks": 0},
            )
            entry["chunks"] += 1
            entry["eventsWritten"] += int(events_written or 0)
            entry["status"] = str(status)
            if dt_s is not None:
                entry["seconds"] = round(float(entry["seconds"]) + dt_s, 3)
        return {
            "priced": priced,
            "unpriced": unpriced,
            "total": priced + unpriced,
            "perCollector": per_collector,
        }

    return _read_sqlite_with_retry(db_path, _query)


def _start_serve(repo: Path, py_exe: Path, home_dir: Path, data_dir: Path, log_path: Path) -> tuple[subprocess.Popen, int, list[str]]:
    port = _find_free_port()
    cmd = [str(py_exe), "-m", "spend_app", "serve", "--host", "127.0.0.1", "--port", str(port)]
    env = build_isolated_env(home_dir, data_dir)
    kwargs: dict = {
        "cwd": str(repo),
        "env": env,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    start_ft = _win32_now_filetime() if os.name == "nt" else None
    log_handle = log_path.open("wb")
    kwargs["stdout"] = log_handle
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except Exception:
        log_handle.close()
        raise
    proc._bench_log_handle = log_handle  # type: ignore[attr-defined]
    proc._bench_start_ft = start_ft  # type: ignore[attr-defined]
    return proc, port, cmd


def _close_serve_logs(proc: subprocess.Popen) -> None:
    handle = getattr(proc, "_bench_log_handle", None)
    if handle is not None:
        try:
            handle.close()
        except OSError:
            pass


def _wait_for_token(
    key_file: Path,
    proc: subprocess.Popen,
    timeout_s: float = DEFAULT_AUTH_KEY_WAIT_SECONDS,
    *,
    stage: str = "startup",
    budget_deadline: float | None = None,
    monotonic_fn=time.monotonic,
) -> str:
    deadline = monotonic_fn() + timeout_s
    while monotonic_fn() < deadline:
        if budget_deadline is not None and monotonic_fn() >= budget_deadline:
            raise BudgetExceededError(stage)
        if proc.poll() is not None:
            raise RuntimeError(f"serve exited early with code {proc.returncode}")
        if key_file.is_file():
            try:
                val = key_file.read_text(encoding="utf-8").strip()
                if len(val) == 64:
                    return val
            except OSError:
                pass
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for local auth key at {key_file}")


def _warm_up_clean_restart(
    repo: Path,
    py_exe: Path,
    home_dir: Path,
    data_dir: Path,
    tmp: Path,
    *,
    stage: str,
    budget_deadline: float | None,
    monotonic_fn,
    timeout_s: float = 900.0,
) -> None:
    """Run the build once on the copied database, wait for its first pass, and stop it cleanly (untimed)."""
    key_file = data_dir / ".burnrate-auth" / "access.key"
    proc, port, _cmd = _start_serve(repo, py_exe, home_dir, data_dir, tmp / "warmup.log")
    clean = False
    try:
        token = _wait_for_token(key_file, proc, stage=stage, budget_deadline=budget_deadline, monotonic_fn=monotonic_fn)
        deadline = monotonic_fn() + timeout_s
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60.0) as client:
            while monotonic_fn() < deadline:
                if budget_deadline is not None and monotonic_fn() >= budget_deadline:
                    raise BudgetExceededError(stage)
                if proc.poll() is not None:
                    raise RuntimeError(f"warm-up serve exited early ({proc.returncode})")
                try:
                    resp = client.get(
                        "/healthz?supervisor=true", headers={"Authorization": f"Bearer {token}"}, timeout=60.0
                    )
                    if resp.status_code == 200 and int((resp.json().get("ingest") or {}).get("passes") or 0) >= 1:
                        clean = True
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.25)
            else:
                raise TimeoutError("warm-up serve never finished a pass")
    finally:
        _stop_serve(proc, force=not clean)
        _close_serve_logs(proc)


def run_collection_once(
    repo: Path,
    py_exe: Path,
    cached_db: Path,
    *,
    expected_total_after: int,
    cap_seconds: float | None = None,
    stage: str = "collection",
    budget_deadline: float | None = None,
    monotonic_fn=time.monotonic,
    tmp_dir: Path | None = None,
    ag_stage_dir: Path | None = None,
    clean_restart: bool = False,
) -> dict:
    """Measure one isolated serve collection pass over the 5,000-event batch.

    With ``clean_restart`` the build under test is first run once, untimed, on the
    copied database and stopped cleanly, so the timed start finds whatever shutdown
    record that build leaves. Nothing is written for it: a build without such
    records simply gets none. The default is the frozen protocol, where the timed
    start finds a copied database that no run has just closed.
    """
    if budget_deadline is not None and monotonic_fn() >= budget_deadline:
        raise BudgetExceededError(stage)

    stage_dir = Path(ag_stage_dir).expanduser() if ag_stage_dir is not None else (default_cache_dir() / "ag_stage")
    stage_dir.mkdir(parents=True, exist_ok=True)
    stage_dir = stage_dir.resolve()
    tmp = _make_rep_temp_dir("mbr_bench_col_", tmp_dir)
    try:
        home_dir = tmp / "home"
        data_dir = tmp / "data"
        home_dir.mkdir(parents=True, exist_ok=True)
        home_dir = home_dir.resolve()
        data_dir.mkdir(parents=True, exist_ok=True)
        data_dir = data_dir.resolve()
        prepare_data_dir_markers(data_dir)
        db_path = data_dir / "spend.db"
        shutil.copy2(cached_db, db_path)
        clear_dir(stage_dir)
        if clean_restart:
            _warm_up_clean_restart(
                repo, py_exe, home_dir, data_dir, tmp,
                stage=stage, budget_deadline=budget_deadline, monotonic_fn=monotonic_fn,
            )
        prev_max_ingest_id = _read_sqlite_with_retry(
            db_path,
            lambda c: int(c.execute("SELECT COALESCE(MAX(id), 0) FROM ingest_runs").fetchone()[0]),
        )
        clean_record_before = (data_dir / "spend.db.lifecycle" / "clean.json").is_file()
        clear_dir(stage_dir)
        write_new_batch(home_dir, stage_dir)

        log_path = tmp / "serve.log"
        key_file = data_dir / ".burnrate-auth" / "access.key"

        proc: subprocess.Popen | None = None
        t0 = time.perf_counter()
        budget_cut = False
        capped = False
        failed = False
        ingest_info: dict = {}
        elapsed = 0.0
        try:
            proc, port, _cmd = _start_serve(repo, py_exe, home_dir, data_dir, log_path)
            token = _wait_for_token(
                key_file,
                proc,
                stage=stage,
                budget_deadline=budget_deadline,
                monotonic_fn=monotonic_fn,
            )
            headers = {"Authorization": f"Bearer {token}"}
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60.0) as client:
                while True:
                    if budget_deadline is not None and monotonic_fn() >= budget_deadline:
                        budget_cut = True
                        raise BudgetExceededError(stage)
                    elapsed = time.perf_counter() - t0
                    if cap_seconds is not None and elapsed >= cap_seconds:
                        capped = True
                        break
                    if proc.poll() is not None:
                        log_tail = log_path.read_text(encoding="utf-8", errors="ignore")[-2000:]
                        raise RuntimeError(f"serve exited during collection ({proc.returncode}):\n{log_tail}")
                    try:
                        req_timeout = 60.0
                        if budget_deadline is not None:
                            rem_b = max(0.5, budget_deadline - monotonic_fn())
                            req_timeout = min(req_timeout, rem_b)
                        resp = client.get("/healthz?supervisor=true", headers=headers, timeout=req_timeout)
                        if resp.status_code == 200:
                            payload = resp.json()
                            ing = payload.get("ingest") or {}
                            if int(ing.get("passes") or 0) >= 1:
                                t1 = time.perf_counter()
                                ingest_info = ing
                                elapsed = t1 - t0
                                break
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.1 if elapsed < 20.0 else 0.5)
        except BudgetExceededError:
            budget_cut = True
            raise
        except BaseException:
            failed = True
            raise
        finally:
            if proc is not None:
                _stop_serve(proc, force=budget_cut or capped or failed)
                _close_serve_logs(proc)

        if capped:
            return {
                "capped": True,
                "capSeconds": cap_seconds,
                "wallSeconds": None,
                "display": f"> {int(cap_seconds)}s (cap)",
            }

        verified = _read_collection_verification(db_path, min_ingest_id=prev_max_ingest_id)
        if verified["total"] != expected_total_after:
            raise RuntimeError(
                f"Collection count mismatch on {cached_db.name}: expected {expected_total_after}, got {verified['total']}"
            )
        return {
            "capped": False,
            "wallSeconds": round(elapsed, 3),
            "ingestPassSeconds": ingest_info.get("lastPassSeconds"),
            "slowest": ingest_info.get("slowest") or [],
            "failed": ingest_info.get("failed") or [],
            "perCollector": verified["perCollector"],
            "storedTotal": verified["total"],
            "storedPriced": verified["priced"],
            "storedUnpriced": verified["unpriced"],
            **(
                {"cleanRestart": True, "cleanShutdownRecordedBeforeTimedStart": clean_record_before}
                if clean_restart
                else {}
            ),
        }
    finally:
        clear_dir(stage_dir)
        _remove_temp_dir(tmp)


def run_dashboard_once(
    repo: Path,
    py_exe: Path,
    cached_db: Path,
    *,
    cap_seconds: float | None = DEFAULT_DASHBOARD_CAP_SECONDS,
    stage: str = "dashboard_10H",
    budget_deadline: float | None = None,
    monotonic_fn=time.monotonic,
    tmp_dir: Path | None = None,
    ag_stage_dir: Path | None = None,
) -> dict:
    """Start serve on a fresh copy of 10H, send up to 10 warmup + 200 mixed requests within cap."""
    if budget_deadline is not None and monotonic_fn() >= budget_deadline:
        raise BudgetExceededError(stage)

    stage_dir = Path(ag_stage_dir).expanduser() if ag_stage_dir is not None else (default_cache_dir() / "ag_stage")
    stage_dir.mkdir(parents=True, exist_ok=True)
    stage_dir = stage_dir.resolve()
    tmp = _make_rep_temp_dir("mbr_bench_dash_", tmp_dir)
    try:
        home_dir = tmp / "home"
        data_dir = tmp / "data"
        home_dir.mkdir(parents=True, exist_ok=True)
        home_dir = home_dir.resolve()
        data_dir.mkdir(parents=True, exist_ok=True)
        data_dir = data_dir.resolve()
        prepare_data_dir_markers(data_dir)
        db_path = data_dir / "spend.db"
        shutil.copy2(cached_db, db_path)
        write_empty_sources(home_dir, stage_dir)

        log_path = tmp / "serve.log"
        key_file = data_dir / ".burnrate-auth" / "access.key"

        proc: subprocess.Popen | None = None
        per_endpoint_all: dict[str, list[float]] = {k: [] for k in DASHBOARD_ENDPOINTS}
        per_endpoint_hit: dict[str, list[float]] = {k: [] for k in DASHBOARD_ENDPOINTS}
        per_endpoint_miss: dict[str, list[float]] = {k: [] for k in DASHBOARD_ENDPOINTS}
        mix_all_ms: list[float] = []
        mix_hit_ms: list[float] = []
        mix_miss_ms: list[float] = []
        mix_unmemoized_ms: list[float] = []
        seen_clock_keys: set[tuple[str, str]] = set()
        seen_settled_endpoints: set[str] = set()

        dash_t0 = monotonic_fn()
        cap_deadline = (dash_t0 + float(cap_seconds)) if (cap_seconds is not None and cap_seconds > 0) else None
        capped = False
        cap_reason: str | None = None
        truncated_at: str | None = None
        budget_cut = False
        failed = False

        def _effective_remaining() -> float | None:
            rems = []
            now_m = monotonic_fn()
            if cap_deadline is not None:
                rems.append(cap_deadline - now_m)
            if budget_deadline is not None:
                rems.append(budget_deadline - now_m)
            return min(rems) if rems else None

        def _check_deadlines(phase_name: str) -> bool:
            nonlocal capped, cap_reason, truncated_at, budget_cut
            now_m = monotonic_fn()
            if budget_deadline is not None and now_m >= budget_deadline:
                capped = True
                cap_reason = "time_budget"
                truncated_at = phase_name
                budget_cut = True
                return True
            if cap_deadline is not None and now_m >= cap_deadline:
                capped = True
                cap_reason = "dashboard_cap"
                truncated_at = phase_name
                return True
            return False

        try:
            proc, port, _cmd = _start_serve(repo, py_exe, home_dir, data_dir, log_path)
            token = _wait_for_token(
                key_file,
                proc,
                stage=stage,
                budget_deadline=budget_deadline,
                monotonic_fn=monotonic_fn,
            )
            auth_headers = {"Authorization": f"Bearer {token}"}
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=180.0) as client:
                ready_deadline = monotonic_fn() + DEFAULT_AUTH_KEY_WAIT_SECONDS
                while monotonic_fn() < ready_deadline:
                    if _check_deadlines("startup"):
                        break
                    if proc.poll() is not None:
                        log_tail = log_path.read_text(encoding="utf-8", errors="ignore")[-2000:]
                        raise RuntimeError(f"serve exited before ready ({proc.returncode}):\n{log_tail}")
                    try:
                        hz = client.get("/healthz?supervisor=true", headers=auth_headers)
                        if hz.status_code == 200 and int((hz.json().get("ingest") or {}).get("passes") or 0) >= 1:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.1)
                else:
                    raise TimeoutError("Timed out waiting for serve initial pass during dashboard setup")

                def _send(ep_name: str, *, record: bool, phase_name: str) -> bool:
                    nonlocal capped, cap_reason, truncated_at, budget_cut
                    if _check_deadlines(phase_name):
                        return False
                    rem = _effective_remaining()
                    req_timeout = 180.0 if rem is None else min(180.0, max(0.5, rem))
                    spec = DASHBOARD_ENDPOINTS[ep_name]
                    req_headers = {**auth_headers, **spec["headers"]}
                    t_req0 = time.perf_counter()
                    try:
                        resp = client.get(spec["path"], params=spec["params"], headers=req_headers, timeout=req_timeout)
                    except httpx.TimeoutException:
                        if _check_deadlines(phase_name):
                            return False
                        raise
                    dt_ms = (time.perf_counter() - t_req0) * 1000.0
                    if resp.status_code != 200:
                        raise RuntimeError(f"{ep_name} returned HTTP {resp.status_code}: {resp.text[:300]}")
                    body = resp.json()

                    scope = spec["memoScope"]
                    memo_status = "unmemoized"
                    if scope == "clock":
                        gen_at = str(body.get("generatedAt") or "")
                        ck = (ep_name, gen_at)
                        if ck in seen_clock_keys:
                            memo_status = "hit"
                        else:
                            memo_status = "miss"
                            seen_clock_keys.add(ck)
                    elif scope == "settled":
                        if ep_name in seen_settled_endpoints:
                            memo_status = "hit"
                        else:
                            memo_status = "miss"
                            seen_settled_endpoints.add(ep_name)

                    if not record:
                        return True
                    per_endpoint_all[ep_name].append(dt_ms)
                    mix_all_ms.append(dt_ms)
                    if memo_status == "hit":
                        per_endpoint_hit[ep_name].append(dt_ms)
                        mix_hit_ms.append(dt_ms)
                    elif memo_status == "miss":
                        per_endpoint_miss[ep_name].append(dt_ms)
                        mix_miss_ms.append(dt_ms)
                    else:
                        mix_unmemoized_ms.append(dt_ms)
                    return True

                if not capped:
                    for ep in WARMUP_SEQUENCE:
                        if not _send(ep, record=False, phase_name="warmup"):
                            break
                if not capped:
                    for ep in DASHBOARD_MIX_SEQUENCE:
                        if not _send(ep, record=True, phase_name="mix"):
                            break
        except BudgetExceededError:
            budget_cut = True
            capped = True
            cap_reason = "time_budget"
            truncated_at = truncated_at or "startup"
        except BaseException:
            failed = True
            raise
        finally:
            if proc is not None:
                _stop_serve(proc, force=budget_cut or capped or failed)
                _close_serve_logs(proc)

        endpoints_out = {}
        for ep_name in DASHBOARD_ENDPOINTS:
            endpoints_out[ep_name] = {
                **summarize_latencies(per_endpoint_all[ep_name]),
                "memoHit": summarize_latencies(per_endpoint_hit[ep_name]),
                "memoMiss": summarize_latencies(per_endpoint_miss[ep_name]),
            }
        rep_out = {
            "capped": capped,
            "capSeconds": cap_seconds,
            "capReason": cap_reason,
            "truncatedAt": truncated_at,
            "plannedRequests": MIX_COUNT,
            "completedRequests": len(mix_all_ms),
            "elapsedSeconds": round(monotonic_fn() - dash_t0, 3),
            "mix": summarize_latencies(mix_all_ms),
            "mixMemoHit": summarize_latencies(mix_hit_ms),
            "mixMemoMiss": summarize_latencies(mix_miss_ms),
            "mixUnmemoized": summarize_latencies(mix_unmemoized_ms),
            "endpoints": endpoints_out,
            "allSamplesMs": [round(x, 3) for x in mix_all_ms],
            "hitSamplesMs": [round(x, 3) for x in mix_hit_ms],
            "missSamplesMs": [round(x, 3) for x in mix_miss_ms],
            "unmemoizedSamplesMs": [round(x, 3) for x in mix_unmemoized_ms],
            "endpointRawMs": {k: [round(x, 3) for x in v] for k, v in per_endpoint_all.items()},
            "endpointHitRawMs": {k: [round(x, 3) for x in v] for k, v in per_endpoint_hit.items()},
            "endpointMissRawMs": {k: [round(x, 3) for x in v] for k, v in per_endpoint_miss.items()},
        }
        if budget_cut:
            raise BudgetExceededError(stage, partial_rep=rep_out)
        return rep_out
    finally:
        clear_dir(stage_dir)
        _remove_temp_dir(tmp)


def _aggregate_dashboard_reps(rep_results: list[dict]) -> dict:
    mix_p50s = [r["mix"]["p50"] for r in rep_results if r["mix"]["p50"] is not None]
    mix_p95s = [r["mix"]["p95"] for r in rep_results if r["mix"]["p95"] is not None]
    hit_p50s = [r["mixMemoHit"]["p50"] for r in rep_results if r["mixMemoHit"]["p50"] is not None]
    hit_p95s = [r["mixMemoHit"]["p95"] for r in rep_results if r["mixMemoHit"]["p95"] is not None]
    miss_p50s = [r["mixMemoMiss"]["p50"] for r in rep_results if r["mixMemoMiss"]["p50"] is not None]
    miss_p95s = [r["mixMemoMiss"]["p95"] for r in rep_results if r["mixMemoMiss"]["p95"] is not None]
    unmem_p50s = [r["mixUnmemoized"]["p50"] for r in rep_results if r["mixUnmemoized"]["p50"] is not None]
    unmem_p95s = [r["mixUnmemoized"]["p95"] for r in rep_results if r["mixUnmemoized"]["p95"] is not None]

    pooled_all = [x for r in rep_results for x in r["allSamplesMs"]]
    pooled_hit = [x for r in rep_results for x in r["hitSamplesMs"]]
    pooled_miss = [x for r in rep_results for x in r["missSamplesMs"]]
    pooled_unmem = [x for r in rep_results for x in r["unmemoizedSamplesMs"]]

    endpoints_summary = {}
    for ep_name in DASHBOARD_ENDPOINTS:
        ep_p50s = [r["endpoints"][ep_name]["p50"] for r in rep_results if r["endpoints"][ep_name]["p50"] is not None]
        ep_p95s = [r["endpoints"][ep_name]["p95"] for r in rep_results if r["endpoints"][ep_name]["p95"] is not None]
        ep_all = [x for r in rep_results for x in r["endpointRawMs"][ep_name]]
        ep_hit = [x for r in rep_results for x in r["endpointHitRawMs"][ep_name]]
        ep_miss = [x for r in rep_results for x in r["endpointMissRawMs"][ep_name]]
        endpoints_summary[ep_name] = {
            "pooled": summarize_latencies(ep_all),
            "memoHit": summarize_latencies(ep_hit),
            "memoMiss": summarize_latencies(ep_miss),
            "acrossRepsP50": summarize_samples(ep_p50s),
            "acrossRepsP95": summarize_samples(ep_p95s),
        }

    return {
        "reps": len(rep_results),
        "cappedCount": sum(1 for r in rep_results if r.get("capped")),
        "completedRequests": sum(int(r.get("completedRequests", len(r.get("allSamplesMs") or []))) for r in rep_results),
        "plannedRequests": len(rep_results) * MIX_COUNT,
        "repCaps": [
            {
                "capped": bool(r.get("capped")),
                "capReason": r.get("capReason"),
                "truncatedAt": r.get("truncatedAt"),
                "completedRequests": int(r.get("completedRequests", len(r.get("allSamplesMs") or []))),
                "plannedRequests": int(r.get("plannedRequests", MIX_COUNT)),
                "elapsedSeconds": r.get("elapsedSeconds"),
            }
            for r in rep_results
        ],
        "mix": {
            "pooled": summarize_latencies(pooled_all),
            "memoHit": summarize_latencies(pooled_hit),
            "memoMiss": summarize_latencies(pooled_miss),
            "unmemoized": summarize_latencies(pooled_unmem),
            "acrossRepsP50": summarize_samples(mix_p50s),
            "acrossRepsP95": summarize_samples(mix_p95s),
            "acrossRepsMemoHitP50": summarize_samples(hit_p50s),
            "acrossRepsMemoHitP95": summarize_samples(hit_p95s),
            "acrossRepsMemoMissP50": summarize_samples(miss_p50s),
            "acrossRepsMemoMissP95": summarize_samples(miss_p95s),
            "acrossRepsUnmemoizedP50": summarize_samples(unmem_p50s),
            "acrossRepsUnmemoizedP95": summarize_samples(unmem_p95s),
        },
        "endpoints": endpoints_summary,
    }


def _aggregate_collection_reps(rep_results: list[dict], expected_total: int) -> dict:
    walls = [r["wallSeconds"] for r in rep_results if not r.get("capped") and r.get("wallSeconds") is not None]
    passes = [r["ingestPassSeconds"] for r in rep_results if not r.get("capped") and r.get("ingestPassSeconds") is not None]
    capped_runs = [r for r in rep_results if r.get("capped")]
    collector_names = sorted({k for r in rep_results if not r.get("capped") for k in r.get("perCollector", {})})
    per_collector = {
        name: summarize_samples(
            [r["perCollector"][name]["seconds"] for r in rep_results if name in r.get("perCollector", {}) and r["perCollector"][name]["seconds"] is not None]
        )
        for name in collector_names
    }
    slowest_names = sorted({row[0] for r in rep_results if not r.get("capped") for row in (r.get("slowest") or []) if row})
    slowest_seconds = {
        name: summarize_samples(
            [float(row[1]) for r in rep_results if not r.get("capped") for row in (r.get("slowest") or []) if row and row[0] == name]
        )
        for name in slowest_names
    }
    return {
        "reps": len(rep_results),
        "expectedStoredTotalAfter": expected_total,
        "cappedCount": len(capped_runs),
        "wallSeconds": summarize_samples(walls),
        "ingestPassSeconds": summarize_samples(passes),
        "perCollectorSeconds": per_collector,
        "slowestCollectorSeconds": slowest_seconds,
        "runs": rep_results,
    }


def _traycer_explain_notes(cached_db: Path) -> dict:
    """Capture EXPLAIN QUERY PLAN for traycer_local's quadratic scan on unpriced_usage_events."""
    def _q(conn: sqlite3.Connection) -> dict:
        plan_unpriced = [
            list(r)
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT 1 FROM unpriced_usage_events n "
                "WHERE n.session_id = 's1' AND n.source != 'traycer_local' AND n.source != 'traycer'"
            )
        ]
        plan_priced = [
            list(r)
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT 1 FROM usage_events n "
                "WHERE n.session_id = 's1' AND n.source != 'traycer_local' AND n.source != 'traycer'"
            )
        ]
        return {"unpriced_usage_events": plan_unpriced, "usage_events": plan_priced}

    plans = _read_sqlite_with_retry(cached_db, _q, immutable=True)
    return {
        "finding": (
            "spend_app/adapters/traycer_local.py (_traycer_native_overlap_token and drop_native_duplicates) "
            "queries unpriced_usage_events by session_id with source != 'traycer_local', which lacks a "
            "non-partial session_id index and performs a full table scan (SCAN n) per candidate session."
        ),
        "explainQueryPlan": plans,
    }


def _common_receipt_envelope(
    manifest: dict,
    py_exe: Path,
    *,
    dashboard_reps: int = DEFAULT_DASHBOARD_REPS,
    dashboard_cap_seconds: float | None = DEFAULT_DASHBOARD_CAP_SECONDS,
    time_budget_minutes: float | None = DEFAULT_TIME_BUDGET_MINUTES,
    cache_dir: Path | None = None,
) -> dict:
    resolved_cache = Path(cache_dir).expanduser() if cache_dir is not None else default_cache_dir()
    h100_path = Path((manifest.get("history_100k") or {}).get("path") or (resolved_cache / "history_100k.db"))
    return {
        "schemaVersion": 1,
        "seed": SEED,
        "timeBudgetMinutes": time_budget_minutes,
        "generatedAtUtc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "machine": collect_machine_metadata(py_exe),
        "entryPoint": {
            "commandTemplate": "<repo_venv_python> -m spend_app serve --host 127.0.0.1 --port <free_port>",
            "collectionCompletion": "Poll GET /healthz?supervisor=true with Bearer token from .burnrate-auth/access.key until ingest.passes >= 1",
            "isolation": (
                "USERPROFILE, HOME, APPDATA, LOCALAPPDATA, XDG_DATA_HOME, CODEX_HOME, CLAUDE_CONFIG_DIR, "
                "BURNRATE_DATA_ROOT, and SPEND_DATABASE_PATH point to fresh per-run temp directories; "
                "GROK_HOME, BURNRATE_HUB_URL, BURNRATE_CENTRAL_SERVER, BURNRATE_CLOUD_SERVER, BURNRATE_DEV removed."
            ),
            "periodicLocalIngest": {
                "disabledSwitch": None,
                "mode": "running_against_empty_isolated_sources",
                "intervalSeconds": 15,
                "note": (
                    "serve has no CLI/env flag to disable periodic local ingest; dashboard runs keep default 15s ingest "
                    "running against empty isolated temp source stubs created by write_empty_sources."
                ),
            },
        },
        "dataset": {
            "anchorUtc": manifest.get("anchorUtc"),
            "daysSpan": manifest.get("daysSpan"),
            "timeBands": manifest.get("timeBands"),
            "history_100k": {
                k: manifest["history_100k"][k]
                for k in (
                    "storedTotal",
                    "storedPriced",
                    "storedUnpriced",
                    "unpricedPct",
                    "distinctModels",
                    "distinctPricedModels",
                    "computers",
                    "spanMinUtc",
                    "spanMaxUtc",
                    "timeBands",
                    "sha256",
                )
                if k in manifest["history_100k"]
            },
            "history_1m": {
                k: manifest["history_1m"][k]
                for k in (
                    "storedTotal",
                    "storedPriced",
                    "storedUnpriced",
                    "unpricedPct",
                    "distinctModels",
                    "distinctPricedModels",
                    "computers",
                    "spanMinUtc",
                    "spanMaxUtc",
                    "timeBands",
                    "sha256",
                )
                if k in manifest["history_1m"]
            },
            "batch": manifest["batch"],
        },
        "dashboardMixSpec": {
            "reps": dashboard_reps,
            "capSeconds": dashboard_cap_seconds,
            "warmupRequests": WARMUP_COUNT,
            "warmupSequence": list(WARMUP_SEQUENCE),
            "measuredRequests": MIX_COUNT,
            "weights": {
                name: {
                    "path": spec["path"],
                    "params": spec["params"],
                    "headers": spec["headers"],
                    "weight": spec["weight"],
                    "memoScope": spec["memoScope"],
                }
                for name, spec in DASHBOARD_ENDPOINTS.items()
            },
            "memoClassificationRule": (
                "clock endpoints (summary_*, usage_today) classify as 'hit' when (endpoint, response.generatedAt) "
                "matches a previously seen response in the same serve session and 'miss' on a newly seen data_clock; "
                "settled endpoints (nav, hud_usage, entity_*) miss on first call during warmup and hit on settled-bucket memo thereafter; "
                "hud is unmemoized."
            ),
        },
        "notes": {
            "traycer_local_scan": _traycer_explain_notes(h100_path),
        },
    }


def _project_10h_from_h(h_col: dict) -> dict | None:
    per_col = h_col.get("perCollectorSeconds") or {}
    slowest_col = h_col.get("slowestCollectorSeconds") or {}
    traycer_h = (slowest_col.get("traycer_local") or {}).get("median") or (per_col.get("traycer_local") or {}).get("median")
    if traycer_h is None:
        return None
    pass_med = (h_col.get("ingestPassSeconds") or {}).get("median")
    other_h = max(0.0, float(pass_med) - float(traycer_h)) if pass_med is not None else sum(
        float(v["median"])
        for k, v in per_col.items()
        if k != "traycer_local" and (v or {}).get("median") is not None
    )
    projected_traycer = round(float(traycer_h) * 10.0, 1)
    projected_other = round(other_h * 1.5, 1)
    return {
        "projectedSeconds": round(projected_traycer + projected_other, 1),
        "method": (
            "traycer_local scales with unpriced_usage_events & historical traycer sessions (minimum 10x H median); "
            "other 7 collectors ~1.5x H median."
        ),
        "components": {"traycer_local_s": projected_traycer, "other_s": projected_other},
    }


def _build_collection_summary(
    h_runs: list[dict],
    h10_runs: list[dict],
    *,
    return_none_if_empty: bool = False,
) -> dict | None:
    if return_none_if_empty and not h_runs and not h10_runs:
        return None
    col_h = _aggregate_collection_reps(h_runs, 105_000) if h_runs else None
    col_10h = _aggregate_collection_reps(h10_runs, 1_005_000) if h10_runs else None
    if col_10h is not None and col_10h["cappedCount"] > 0 and col_h is not None:
        col_10h["projection"] = _project_10h_from_h(col_h)
    if not return_none_if_empty and col_h is None:
        col_h = _aggregate_collection_reps([], 105_000)
    return {"H_100k": col_h, "10H_1m": col_10h}


def run_single(
    repo: Path,
    *,
    label: str | None,
    reps: int,
    dashboard_reps: int = DEFAULT_DASHBOARD_REPS,
    dashboard_cap_seconds: float | None = DEFAULT_DASHBOARD_CAP_SECONDS,
    collection_10h_reps: int = 1,
    cap_10h_seconds: float = DEFAULT_10H_CAP_SECONDS,
    skip_collection_10h: bool = True,
    skip_dashboard: bool = False,
    clean_restart: bool = False,
    time_budget_minutes: float | None = DEFAULT_TIME_BUDGET_MINUTES,
    tmp_dir: Path | None = None,
    cache_dir: Path | None = None,
    load_guard: LoadGuard | None = None,
) -> dict:
    repo = repo.resolve()
    py_exe = _repo_python(repo)
    git_meta = _git_info(repo)
    resolved_label = label or f"{git_meta['branch']}-{git_meta['shortSha']}"
    resolved_cache = Path(cache_dir).expanduser() if cache_dir is not None else default_cache_dir()
    manifest = ensure_cached_histories(cache_dir=resolved_cache) if cache_dir is not None else ensure_cached_histories()
    h100_path = Path((manifest.get("history_100k") or {}).get("path") or (resolved_cache / "history_100k.db"))
    h1m_path = Path((manifest.get("history_1m") or {}).get("path") or (resolved_cache / "history_1m.db"))
    stage_kwargs = {"ag_stage_dir": resolved_cache / "ag_stage"} if cache_dir is not None else {}
    collection_kwargs = {**stage_kwargs, **({"clean_restart": True} if clean_restart else {})}
    guard = load_guard or LoadGuard()

    run_start = guard._monotonic()
    req_deadline = (
        run_start + float(time_budget_minutes) * 60.0
        if time_budget_minutes is not None and float(time_budget_minutes) > 0
        else None
    )
    prev_deadline = guard._budget_deadline
    if req_deadline is not None and prev_deadline is not None:
        budget_deadline = min(req_deadline, prev_deadline)
    else:
        budget_deadline = req_deadline if req_deadline is not None else prev_deadline
    guard.set_budget_deadline(budget_deadline)

    print(f"Benchmarking repo: {repo} ({git_meta['shortSha']}) label={resolved_label}")
    print(f"Entry point: {py_exe} -m spend_app serve --host 127.0.0.1 --port <free_port>")

    h_runs: list[dict] = []
    h10_runs: list[dict] = []
    dash_runs: list[dict] = []
    try:
        try:
            for idx in range(reps):
                stage = f"H_collection_{idx + 1}"
                res = guard.run_rep(
                    stage,
                    lambda s=stage, bd=budget_deadline, mf=guard._monotonic, td=tmp_dir, sk=collection_kwargs: run_collection_once(
                        repo,
                        py_exe,
                        h100_path,
                        expected_total_after=105_000,
                        stage=s,
                        budget_deadline=bd,
                        monotonic_fn=mf,
                        tmp_dir=td,
                        **sk,
                    ),
                )
                h_runs.append(res)
                print(f"  [H collection {idx + 1}/{reps}] wall={res['wallSeconds']}s pass={res['ingestPassSeconds']}s")

            if not skip_collection_10h and collection_10h_reps > 0:
                for idx in range(collection_10h_reps):
                    stage = f"10H_collection_{idx + 1}"
                    res = guard.run_rep(
                        stage,
                        lambda s=stage, bd=budget_deadline, mf=guard._monotonic, td=tmp_dir, sk=collection_kwargs: run_collection_once(
                            repo,
                            py_exe,
                            h1m_path,
                            expected_total_after=1_005_000,
                            cap_seconds=cap_10h_seconds,
                            stage=s,
                            budget_deadline=bd,
                            monotonic_fn=mf,
                            tmp_dir=td,
                            **sk,
                        ),
                    )
                    h10_runs.append(res)
                    if res.get("capped"):
                        print(f"  [10H collection {idx + 1}/{collection_10h_reps}] {res['display']}")
                    else:
                        print(f"  [10H collection {idx + 1}/{collection_10h_reps}] wall={res['wallSeconds']}s pass={res['ingestPassSeconds']}s")

            if not skip_dashboard and dashboard_reps > 0:
                for idx in range(dashboard_reps):
                    stage = f"dashboard_10H_{idx + 1}"
                    res = guard.run_rep(
                        stage,
                        lambda s=stage, bd=budget_deadline, mf=guard._monotonic, td=tmp_dir, sk=stage_kwargs: run_dashboard_once(
                            repo,
                            py_exe,
                            h1m_path,
                            cap_seconds=dashboard_cap_seconds,
                            stage=s,
                            budget_deadline=bd,
                            monotonic_fn=mf,
                            tmp_dir=td,
                            **sk,
                        ),
                    )
                    dash_runs.append(res)
                    cap_note = f" [{res['completedRequests']}/{res['plannedRequests']} reqs, capped]" if res.get("capped") else ""
                    print(
                        f"  [Dashboard 10H {idx + 1}/{dashboard_reps}] mix p50={res['mix']['p50']}ms p95={res['mix']['p95']}ms "
                        f"(hit p95={res['mixMemoHit']['p95']}ms, miss p95={res['mixMemoMiss']['p95']}ms){cap_note}"
                    )
        except LoadContendedError as exc:
            duration_s = round(guard._monotonic() - run_start, 3)
            return {
                **_common_receipt_envelope(
                    manifest,
                    py_exe,
                    dashboard_reps=dashboard_reps,
                    dashboard_cap_seconds=dashboard_cap_seconds,
                    time_budget_minutes=time_budget_minutes,
                    cache_dir=cache_dir,
                ),
                "mode": "single",
                "collectionStartMode": "clean-restart" if clean_restart else "frozen-default",
                "label": resolved_label,
                "git": git_meta,
                "status": "contended",
                "truncated": False,
                "truncatedPhase": None,
                "contended": True,
                "contendedReason": str(exc),
                "durationSeconds": duration_s,
                "loadGuard": guard.report(),
                "collection": _build_collection_summary(h_runs, h10_runs, return_none_if_empty=True),
                "dashboard_10H": _aggregate_dashboard_reps(dash_runs) if dash_runs else None,
            }
        except BudgetExceededError as exc:
            if exc.partial_rep is not None:
                dash_runs.append(exc.partial_rep)
            duration_s = round(guard._monotonic() - run_start, 3)
            print(f"  [time-budget] TRUNCATED at phase '{exc.stage}' after {duration_s}s; writing partial receipt.")
            return {
                **_common_receipt_envelope(
                    manifest,
                    py_exe,
                    dashboard_reps=dashboard_reps,
                    dashboard_cap_seconds=dashboard_cap_seconds,
                    time_budget_minutes=time_budget_minutes,
                    cache_dir=cache_dir,
                ),
                "mode": "single",
                "collectionStartMode": "clean-restart" if clean_restart else "frozen-default",
                "label": resolved_label,
                "git": git_meta,
                "status": "truncated",
                "truncated": True,
                "truncatedPhase": exc.stage,
                "truncatedReason": str(exc),
                "contended": False,
                "durationSeconds": duration_s,
                "loadGuard": guard.report(),
                "collection": _build_collection_summary(h_runs, h10_runs, return_none_if_empty=True),
                "dashboard_10H": _aggregate_dashboard_reps(dash_runs) if dash_runs else None,
            }
    finally:
        guard.set_budget_deadline(prev_deadline)

    duration_s = round(guard._monotonic() - run_start, 3)
    return {
        **_common_receipt_envelope(
            manifest,
            py_exe,
            dashboard_reps=dashboard_reps,
            dashboard_cap_seconds=dashboard_cap_seconds,
            time_budget_minutes=time_budget_minutes,
            cache_dir=cache_dir,
        ),
        "mode": "single",
        "collectionStartMode": "clean-restart" if clean_restart else "frozen-default",
        "label": resolved_label,
        "git": git_meta,
        "status": "ok",
        "truncated": False,
        "truncatedPhase": None,
        "contended": False,
        "durationSeconds": duration_s,
        "loadGuard": guard.report(),
        "collection": _build_collection_summary(h_runs, h10_runs, return_none_if_empty=False),
        "dashboard_10H": _aggregate_dashboard_reps(dash_runs) if dash_runs else None,
    }


def run_ab(
    base_repo: Path,
    cand_repo: Path,
    *,
    label: str | None,
    reps: int,
    dashboard_reps: int = DEFAULT_DASHBOARD_REPS,
    dashboard_cap_seconds: float | None = DEFAULT_DASHBOARD_CAP_SECONDS,
    collection_10h_reps: int = 1,
    cap_10h_seconds: float = DEFAULT_10H_CAP_SECONDS,
    skip_collection_10h: bool = True,
    skip_dashboard: bool = False,
    clean_restart: bool = False,
    time_budget_minutes: float | None = DEFAULT_TIME_BUDGET_MINUTES,
    tmp_dir: Path | None = None,
    cache_dir: Path | None = None,
    load_guard: LoadGuard | None = None,
) -> dict:
    base_repo = base_repo.resolve()
    cand_repo = cand_repo.resolve()
    base_py = _repo_python(base_repo)
    cand_py = _repo_python(cand_repo)
    base_git = _git_info(base_repo)
    cand_git = _git_info(cand_repo)
    resolved_cache = Path(cache_dir).expanduser() if cache_dir is not None else default_cache_dir()
    manifest = ensure_cached_histories(cache_dir=resolved_cache) if cache_dir is not None else ensure_cached_histories()
    h100_path = Path((manifest.get("history_100k") or {}).get("path") or (resolved_cache / "history_100k.db"))
    h1m_path = Path((manifest.get("history_1m") or {}).get("path") or (resolved_cache / "history_1m.db"))
    stage_kwargs = {"ag_stage_dir": resolved_cache / "ag_stage"} if cache_dir is not None else {}
    collection_kwargs = {**stage_kwargs, **({"clean_restart": True} if clean_restart else {})}
    guard = load_guard or LoadGuard()
    resolved_label = label or f"ab-{base_git['shortSha']}-vs-{cand_git['shortSha']}"

    run_start = guard._monotonic()
    req_deadline = (
        run_start + float(time_budget_minutes) * 60.0
        if time_budget_minutes is not None and float(time_budget_minutes) > 0
        else None
    )
    prev_deadline = guard._budget_deadline
    if req_deadline is not None and prev_deadline is not None:
        budget_deadline = min(req_deadline, prev_deadline)
    else:
        budget_deadline = req_deadline if req_deadline is not None else prev_deadline
    guard.set_budget_deadline(budget_deadline)

    print(f"A/B interleaved benchmark: A={base_repo} ({base_git['shortSha']}) vs B={cand_repo} ({cand_git['shortSha']})")
    print(f"Entry point A: {base_py} -m spend_app serve --host 127.0.0.1 --port <free_port>")
    print(f"Entry point B: {cand_py} -m spend_app serve --host 127.0.0.1 --port <free_port>")

    a_h: list[dict] = []
    b_h: list[dict] = []
    a_10h: list[dict] = []
    b_10h: list[dict] = []
    a_dash: list[dict] = []
    b_dash: list[dict] = []
    try:
        try:
            for idx in range(reps):
                st_a = f"AB_H_A_{idx + 1}"
                ra = guard.run_rep(
                    st_a,
                    lambda s=st_a, bd=budget_deadline, mf=guard._monotonic, td=tmp_dir, sk=collection_kwargs: run_collection_once(
                        base_repo, base_py, h100_path, expected_total_after=105_000, stage=s, budget_deadline=bd, monotonic_fn=mf, tmp_dir=td, **sk
                    ),
                )
                a_h.append(ra)
                st_b = f"AB_H_B_{idx + 1}"
                rb = guard.run_rep(
                    st_b,
                    lambda s=st_b, bd=budget_deadline, mf=guard._monotonic, td=tmp_dir, sk=collection_kwargs: run_collection_once(
                        cand_repo, cand_py, h100_path, expected_total_after=105_000, stage=s, budget_deadline=bd, monotonic_fn=mf, tmp_dir=td, **sk
                    ),
                )
                b_h.append(rb)
                print(f"  [AB H {idx + 1}/{reps}] A={ra['wallSeconds']}s | B={rb['wallSeconds']}s")

            if not skip_collection_10h and collection_10h_reps > 0:
                for idx in range(collection_10h_reps):
                    st_a = f"AB_10H_A_{idx + 1}"
                    ra = guard.run_rep(
                        st_a,
                        lambda s=st_a, bd=budget_deadline, mf=guard._monotonic, td=tmp_dir, sk=collection_kwargs: run_collection_once(
                            base_repo, base_py, h1m_path, expected_total_after=1_005_000, cap_seconds=cap_10h_seconds, stage=s, budget_deadline=bd, monotonic_fn=mf, tmp_dir=td, **sk
                        ),
                    )
                    a_10h.append(ra)
                    st_b = f"AB_10H_B_{idx + 1}"
                    rb = guard.run_rep(
                        st_b,
                        lambda s=st_b, bd=budget_deadline, mf=guard._monotonic, td=tmp_dir, sk=collection_kwargs: run_collection_once(
                            cand_repo, cand_py, h1m_path, expected_total_after=1_005_000, cap_seconds=cap_10h_seconds, stage=s, budget_deadline=bd, monotonic_fn=mf, tmp_dir=td, **sk
                        ),
                    )
                    b_10h.append(rb)
                    a_disp = ra["display"] if ra.get("capped") else f"{ra['wallSeconds']}s"
                    b_disp = rb["display"] if rb.get("capped") else f"{rb['wallSeconds']}s"
                    print(f"  [AB 10H {idx + 1}/{collection_10h_reps}] A={a_disp} | B={b_disp}")

            if not skip_dashboard and dashboard_reps > 0:
                for idx in range(dashboard_reps):
                    st_a = f"AB_dash_A_{idx + 1}"
                    ra = guard.run_rep(
                        st_a,
                        lambda s=st_a, bd=budget_deadline, mf=guard._monotonic, td=tmp_dir, sk=stage_kwargs: run_dashboard_once(
                            base_repo, base_py, h1m_path, cap_seconds=dashboard_cap_seconds, stage=s, budget_deadline=bd, monotonic_fn=mf, tmp_dir=td, **sk
                        ),
                    )
                    a_dash.append(ra)
                    st_b = f"AB_dash_B_{idx + 1}"
                    rb = guard.run_rep(
                        st_b,
                        lambda s=st_b, bd=budget_deadline, mf=guard._monotonic, td=tmp_dir, sk=stage_kwargs: run_dashboard_once(
                            cand_repo, cand_py, h1m_path, cap_seconds=dashboard_cap_seconds, stage=s, budget_deadline=bd, monotonic_fn=mf, tmp_dir=td, **sk
                        ),
                    )
                    b_dash.append(rb)
                    print(
                        f"  [AB Dash {idx + 1}/{dashboard_reps}] A p95={ra['mix']['p95']}ms | B p95={rb['mix']['p95']}ms"
                    )
        except LoadContendedError as exc:
            duration_s = round(guard._monotonic() - run_start, 3)
            return {
                **_common_receipt_envelope(
                    manifest,
                    base_py,
                    dashboard_reps=dashboard_reps,
                    dashboard_cap_seconds=dashboard_cap_seconds,
                    time_budget_minutes=time_budget_minutes,
                    cache_dir=cache_dir,
                ),
                "mode": "ab",
                "collectionStartMode": "clean-restart" if clean_restart else "frozen-default",
                "label": resolved_label,
                "status": "contended",
                "truncated": False,
                "truncatedPhase": None,
                "contended": True,
                "contendedReason": str(exc),
                "durationSeconds": duration_s,
                "loadGuard": guard.report(),
                "A": {
                    "git": base_git,
                    "collection": _build_collection_summary(a_h, a_10h, return_none_if_empty=True),
                    "dashboard_10H": _aggregate_dashboard_reps(a_dash) if a_dash else None,
                },
                "B": {
                    "git": cand_git,
                    "collection": _build_collection_summary(b_h, b_10h, return_none_if_empty=True),
                    "dashboard_10H": _aggregate_dashboard_reps(b_dash) if b_dash else None,
                },
                "comparison": None,
            }
        except BudgetExceededError as exc:
            if exc.partial_rep is not None:
                if exc.stage.startswith("AB_dash_B_"):
                    b_dash.append(exc.partial_rep)
                else:
                    a_dash.append(exc.partial_rep)
            duration_s = round(guard._monotonic() - run_start, 3)
            print(f"  [time-budget] TRUNCATED AB run at phase '{exc.stage}' after {duration_s}s; writing partial receipt.")
            return {
                **_common_receipt_envelope(
                    manifest,
                    base_py,
                    dashboard_reps=dashboard_reps,
                    dashboard_cap_seconds=dashboard_cap_seconds,
                    time_budget_minutes=time_budget_minutes,
                    cache_dir=cache_dir,
                ),
                "mode": "ab",
                "collectionStartMode": "clean-restart" if clean_restart else "frozen-default",
                "label": resolved_label,
                "status": "truncated",
                "truncated": True,
                "truncatedPhase": exc.stage,
                "truncatedReason": str(exc),
                "contended": False,
                "durationSeconds": duration_s,
                "loadGuard": guard.report(),
                "A": {
                    "git": base_git,
                    "collection": _build_collection_summary(a_h, a_10h, return_none_if_empty=True),
                    "dashboard_10H": _aggregate_dashboard_reps(a_dash) if a_dash else None,
                },
                "B": {
                    "git": cand_git,
                    "collection": _build_collection_summary(b_h, b_10h, return_none_if_empty=True),
                    "dashboard_10H": _aggregate_dashboard_reps(b_dash) if b_dash else None,
                },
                "comparison": None,
            }
    finally:
        guard.set_budget_deadline(prev_deadline)

    duration_s = round(guard._monotonic() - run_start, 3)
    a_col = _build_collection_summary(a_h, a_10h, return_none_if_empty=False)
    b_col = _build_collection_summary(b_h, b_10h, return_none_if_empty=False)
    a_col_h = a_col["H_100k"]
    b_col_h = b_col["H_100k"]
    b_col_10h = b_col["10H_1m"]
    a_dash_agg = _aggregate_dashboard_reps(a_dash) if a_dash else None
    b_dash_agg = _aggregate_dashboard_reps(b_dash) if b_dash else None

    def _pct_delta(base_val: float | None, cand_val: float | None) -> float | None:
        if base_val is None or cand_val is None or base_val <= 0:
            return None
        return round(100.0 * (cand_val - base_val) / base_val, 2)

    b_h_med = b_col_h["wallSeconds"]["median"]
    b_10h_med = b_col_10h["wallSeconds"]["median"] if b_col_10h else None

    comparison = {
        "interleaveOrder": "ABABAB...",
        "collection_H_medianDeltaPct": _pct_delta(a_col_h["wallSeconds"]["median"], b_h_med),
        "candidate_10H_vs_H_scalingPct": _pct_delta(b_h_med, b_10h_med),
        "dashboard_mix_p50DeltaPct": _pct_delta(
            a_dash_agg["mix"]["acrossRepsP50"]["median"] if a_dash_agg else None,
            b_dash_agg["mix"]["acrossRepsP50"]["median"] if b_dash_agg else None,
        ),
        "dashboard_mix_p95DeltaPct": _pct_delta(
            a_dash_agg["mix"]["acrossRepsP95"]["median"] if a_dash_agg else None,
            b_dash_agg["mix"]["acrossRepsP95"]["median"] if b_dash_agg else None,
        ),
    }

    return {
        **_common_receipt_envelope(
            manifest,
            base_py,
            dashboard_reps=dashboard_reps,
            dashboard_cap_seconds=dashboard_cap_seconds,
            time_budget_minutes=time_budget_minutes,
            cache_dir=cache_dir,
        ),
        "mode": "ab",
        "collectionStartMode": "clean-restart" if clean_restart else "frozen-default",
        "label": resolved_label,
        "status": "ok",
        "truncated": False,
        "truncatedPhase": None,
        "contended": False,
        "durationSeconds": duration_s,
        "loadGuard": guard.report(),
        "A": {
            "git": base_git,
            "collection": a_col,
            "dashboard_10H": a_dash_agg,
        },
        "B": {
            "git": cand_git,
            "collection": b_col,
            "dashboard_10H": b_dash_agg,
        },
        "comparison": comparison,
    }


def _default_output_path(receipt: dict) -> Path:
    receipts_dir = REPO_ROOT / "bench" / "receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    safe_label = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in receipt["label"])
    return receipts_dir / f"{safe_label}.json"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="bench.run", description="myBurnRate external collection & dashboard benchmark")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--repo", type=Path, help="Path to target myBurnRate checkout with ready .venv")
    group.add_argument("--ab", nargs=2, type=Path, metavar=("BASE", "CANDIDATE"), help="Run interleaved ABABAB... comparison")
    parser.add_argument("--label", help="Receipt label")
    parser.add_argument("--reps", type=int, default=DEFAULT_REPS, help="Collection H repetitions (default: 7)")
    parser.add_argument(
        "--dashboard-reps",
        type=int,
        default=DEFAULT_DASHBOARD_REPS,
        help="Dashboard 10H mix repetitions (default: 1, up to 200 requests per rep)",
    )
    parser.add_argument(
        "--dashboard-cap-seconds",
        type=float,
        default=DEFAULT_DASHBOARD_CAP_SECONDS,
        help="Cap seconds per dashboard rep (default: 360.0 = 6 minutes)",
    )
    parser.add_argument(
        "--collection-10h",
        action="store_true",
        help="Opt in to 10H (1,000,000-event) collection benchmark (off by default)",
    )
    parser.add_argument(
        "--collection-10h-reps",
        type=int,
        default=None,
        help="Repetitions for 10H collection when enabled (default: 1)",
    )
    parser.add_argument(
        "--collection-10h-cap-seconds",
        type=float,
        default=DEFAULT_10H_CAP_SECONDS,
        help="Cap seconds per 10H collection pass (default: 600.0 = 10 minutes)",
    )
    parser.add_argument("--skip-collection-10h", action="store_true", help="Force-skip 10H collection benchmark")
    parser.add_argument(
        "--clean-restart",
        action="store_true",
        help=(
            "Before each timed collection rep, run the build once on the copied database and stop it "
            "cleanly, so the timed start follows a real clean shutdown (default: frozen protocol, off)"
        ),
    )
    parser.add_argument("--skip-dashboard", action="store_true", help="Skip 10H dashboard benchmark")
    parser.add_argument(
        "--time-budget-minutes",
        type=float,
        default=DEFAULT_TIME_BUDGET_MINUTES,
        help="Hard overall time budget in minutes for the entire run (default: 15.0)",
    )
    parser.add_argument("--load-threshold-pct", type=float, default=DEFAULT_LOAD_THRESHOLD_PCT, help="Max non-BURNRATE CPU%% allowed before reps (default: 15.0)")
    parser.add_argument("--load-sample-seconds", type=float, default=DEFAULT_LOAD_SAMPLE_SECONDS, help="Seconds per CPU load guard sample (default: 3.0)")
    parser.add_argument("--load-retry-seconds", type=float, default=DEFAULT_LOAD_RETRY_SECONDS, help="Seconds between retries when contended (default: 10.0)")
    parser.add_argument("--load-max-wait-seconds", type=float, default=DEFAULT_LOAD_MAX_WAIT_SECONDS, help="Max wait seconds before aborting as contended (default: 300.0)")
    parser.add_argument("--no-load-guard", action="store_true", help="Disable CPU load guard")
    parser.add_argument("--tmp-dir", type=Path, default=None, help="Parent directory for temporary per-rep folders (default: system temp dir)")
    parser.add_argument("--cache-dir", type=Path, default=None, help="Directory for cached synthetic history DBs (default: BURNRATE_BENCH_CACHE or <tempdir>/burnrate-bench)")
    parser.add_argument("--output", type=Path, help="Output JSON receipt path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.skip_collection_10h:
        skip_10h = True
        col_10h_reps = 0
    elif args.collection_10h or (args.collection_10h_reps is not None and args.collection_10h_reps > 0):
        skip_10h = False
        col_10h_reps = 1 if args.collection_10h_reps is None else int(args.collection_10h_reps)
    else:
        skip_10h = True
        col_10h_reps = 0

    guard = LoadGuard(
        enabled=not args.no_load_guard,
        threshold_pct=args.load_threshold_pct,
        sample_seconds=args.load_sample_seconds,
        retry_seconds=args.load_retry_seconds,
        max_wait_seconds=args.load_max_wait_seconds,
    )
    if args.ab:
        receipt = run_ab(
            args.ab[0],
            args.ab[1],
            label=args.label,
            reps=args.reps,
            dashboard_reps=args.dashboard_reps,
            dashboard_cap_seconds=args.dashboard_cap_seconds,
            collection_10h_reps=col_10h_reps,
            cap_10h_seconds=args.collection_10h_cap_seconds,
            skip_collection_10h=skip_10h,
            skip_dashboard=args.skip_dashboard,
            clean_restart=args.clean_restart,
            time_budget_minutes=args.time_budget_minutes,
            tmp_dir=args.tmp_dir,
            cache_dir=args.cache_dir,
            load_guard=guard,
        )
    else:
        receipt = run_single(
            args.repo,
            label=args.label,
            reps=args.reps,
            dashboard_reps=args.dashboard_reps,
            dashboard_cap_seconds=args.dashboard_cap_seconds,
            collection_10h_reps=col_10h_reps,
            cap_10h_seconds=args.collection_10h_cap_seconds,
            skip_collection_10h=skip_10h,
            skip_dashboard=args.skip_dashboard,
            clean_restart=args.clean_restart,
            time_budget_minutes=args.time_budget_minutes,
            tmp_dir=args.tmp_dir,
            cache_dir=args.cache_dir,
            load_guard=guard,
        )
    out_path = args.output or _default_output_path(receipt)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    print(f"Receipt written: {out_path}")
    if receipt.get("status") == "contended":
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
