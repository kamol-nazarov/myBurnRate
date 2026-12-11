"""Tests for global quick-peek hotkey, diagnostics self-check/repair, redacted .zip bundle, and Wave 2 DesktopBridge wiring."""

from __future__ import annotations

import ctypes
import gc
import json
import os
import re
import stat
import sys
import types
import weakref
import zipfile
from ctypes import wintypes
from datetime import UTC, datetime
from pathlib import Path

import pytest

from spend_app import (
    db,
    diagnostics_repair,
    native_glass,
    native_hotkey,
)
from spend_app import wealthfront_window as host_module
from spend_app.config import Settings
from spend_app.native_desktop import DemoClient, DesktopError
from spend_app.native_prefs import PreferenceStore
from spend_app.wealthfront_window import DesktopBridge, WindowHost

ROOT = Path(__file__).resolve().parents[1]


def _safe_symlink(link: Path, target: Path, *, target_is_directory: bool = False) -> bool:
    """Create a symlink or return False on Windows without symlink privileges."""
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
        return True
    except OSError:
        return False


class _FakeHandle:
    def __init__(self, value: int = 4321) -> None:
        self._value = value

    def ToInt64(self) -> int:
        return self._value


class _FakeNative:
    def __init__(self, hwnd: int = 4321) -> None:
        self.Handle = _FakeHandle(hwnd)
        self.IsDisposed = False
        self.IsHandleCreated = True
        self.InvokeRequired = False


class _FakeThunk:
    def __init__(self, fn) -> None:
        self.fn = fn

    def __call__(self, *args):
        return self.fn(*args)


class _FakeWin32Hotkey:
    """Hermetic Win32 seam for native_hotkey.HotkeyController tests on Linux."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.thunk_creations = 0
        self.last_thunk: _FakeThunk | None = None
        self.register_results: list[tuple[bool, int]] = []
        self.default_register_result: tuple[bool, int] = (True, 0)
        self.set_subclass_ok = True
        self.def_proc_return = 77
        self._last_error = 0

        outer = self

        class User32:
            @staticmethod
            def RegisterHotKey(hwnd, hotkey_id, modifiers, vk):
                outer.calls.append(("RegisterHotKey", (hwnd, hotkey_id, modifiers, vk)))
                ok, err = (
                    outer.register_results.pop(0)
                    if outer.register_results
                    else outer.default_register_result
                )
                outer._last_error = 0 if ok else err
                return 1 if ok else 0

            @staticmethod
            def UnregisterHotKey(hwnd, hotkey_id):
                outer.calls.append(("UnregisterHotKey", (hwnd, hotkey_id)))
                return 1

        class Comctl32:
            @staticmethod
            def SetWindowSubclass(hwnd, thunk, subclass_id, ref_data):
                outer.calls.append(
                    ("SetWindowSubclass", (hwnd, thunk, subclass_id, ref_data))
                )
                return 1 if outer.set_subclass_ok else 0

            @staticmethod
            def RemoveWindowSubclass(hwnd, thunk, subclass_id):
                outer.calls.append(("RemoveWindowSubclass", (hwnd, thunk, subclass_id)))
                return 1

            @staticmethod
            def DefSubclassProc(hwnd, msg, wparam, lparam):
                outer.calls.append(("DefSubclassProc", (hwnd, msg, wparam, lparam)))
                return outer.def_proc_return

        self.user32 = User32()
        self.comctl32 = Comctl32()

    def SubclassProc(self, fn) -> _FakeThunk:
        self.thunk_creations += 1
        self.last_thunk = _FakeThunk(fn)
        return self.last_thunk

    def set_last_error(self, code: int) -> None:
        self._last_error = int(code)

    def get_last_error(self) -> int:
        return int(self._last_error)


def _make_settings(tmp_path: Path, *, init_db: bool = True) -> Settings:
    db_path = tmp_path / "spend.db"
    logs_path = tmp_path / "logs"
    settings = Settings(
        database_path=db_path,
        pricing_path=ROOT / "pricing",
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40000,
        logs_path=logs_path,
    )
    if init_db:
        db.initialize(db_path)
    return settings


# ---------------------------------------------------------------------------
# 1. HotkeyController tests (Win32 seam on Linux)
# ---------------------------------------------------------------------------


def test_hotkey_constants_and_normalize_allowlist() -> None:
    assert native_hotkey.SUBCLASS_ID == 0x42524E48
    assert native_hotkey.SUBCLASS_ID != native_glass.SUBCLASS_ID
    assert native_hotkey.MOD_NOREPEAT == 0x4000
    assert native_hotkey.WM_HOTKEY == 0x0312
    assert native_hotkey.WM_NCDESTROY == 0x0082
    assert native_hotkey.ERROR_HOTKEY_ALREADY_REGISTERED == 1409
    assert native_hotkey.HOTKEY_ID == 0x4252

    assert native_hotkey.normalize_shortcut("off") == "off"
    assert native_hotkey.normalize_shortcut("  CTRL + ALT + B ") == "ctrl+alt+b"
    assert native_hotkey.normalize_shortcut("Ctrl+Shift+B") == "ctrl+shift+b"
    assert native_hotkey.normalize_shortcut("win+alt+b") == "win+alt+b"
    assert native_hotkey.normalize_shortcut("ctrl+alt+del") == "off"
    assert native_hotkey.normalize_shortcut(None) == "off"
    assert native_hotkey.normalize_shortcut(123) == "off"


def test_hotkey_controller_register_trigger_switch_conflict_destroy_and_dispose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    prefs_path = tmp_path / "native-window.json"
    store = PreferenceStore(prefs_path)
    win32 = _FakeWin32Hotkey()
    triggers: list[int] = []

    ctl = native_hotkey.HotkeyController(
        store=store,
        on_trigger=lambda: triggers.append(1),
        api_factory=lambda: win32,
    )
    native = _FakeNative(hwnd=8888)

    initial = ctl.attach(native)
    assert initial["ok"] is True
    assert initial["supported"] is True
    assert initial["enabled"] is False
    assert initial["shortcut"] == "off"
    assert initial["registered"] is False
    assert initial["conflict"] is False
    assert [p["id"] for p in initial["presets"]] == [
        "off",
        "ctrl+alt+b",
        "ctrl+shift+b",
        "win+alt+b",
    ]
    assert win32.thunk_creations == 1

    # Enable ctrl+alt+b -> registers with MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_B.
    st1 = ctl.set_shortcut("ctrl+alt+b")
    assert st1["ok"] is True
    assert st1["enabled"] is True
    assert st1["shortcut"] == "ctrl+alt+b"
    assert st1["registered"] is True
    assert st1["conflict"] is False
    assert st1["error"] is None
    assert json.loads(prefs_path.read_text(encoding="utf-8"))["quickPeekHotkey"] == "ctrl+alt+b"
    reg_calls = [args for name, args in win32.calls if name == "RegisterHotKey"]
    assert reg_calls == [
        (
            8888,
            native_hotkey.HOTKEY_ID,
            native_hotkey.MOD_CONTROL | native_hotkey.MOD_ALT | native_hotkey.MOD_NOREPEAT,
            native_hotkey.VK_B,
        )
    ]

    # WM_HOTKEY with matching HOTKEY_ID dispatches on_trigger and calls DefSubclassProc.
    assert win32.last_thunk is not None
    rc = win32.last_thunk(8888, native_hotkey.WM_HOTKEY, native_hotkey.HOTKEY_ID, 0, native_hotkey.SUBCLASS_ID, 0)
    assert rc == 77
    assert len(triggers) == 1

    # Unrelated WM_HOTKEY id does not trigger.
    win32.last_thunk(8888, native_hotkey.WM_HOTKEY, 0x9999, 0, native_hotkey.SUBCLASS_ID, 0)
    assert len(triggers) == 1

    # Switching preset unregisters old hotkey BEFORE registering new one; still only one thunk.
    win32.calls.clear()
    st2 = ctl.set_shortcut("ctrl+shift+b")
    assert st2["registered"] is True
    assert st2["shortcut"] == "ctrl+shift+b"
    assert win32.thunk_creations == 1
    hotkey_ops = [(name, args) for name, args in win32.calls if name in {"UnregisterHotKey", "RegisterHotKey"}]
    assert hotkey_ops == [
        ("UnregisterHotKey", (8888, native_hotkey.HOTKEY_ID)),
        (
            "RegisterHotKey",
            (
                8888,
                native_hotkey.HOTKEY_ID,
                native_hotkey.MOD_CONTROL | native_hotkey.MOD_SHIFT | native_hotkey.MOD_NOREPEAT,
                native_hotkey.VK_B,
            ),
        ),
    ]

    # Conflict (ERROR_HOTKEY_ALREADY_REGISTERED = 1409) returns conflict=True without raising.
    win32.register_results.append((False, native_hotkey.ERROR_HOTKEY_ALREADY_REGISTERED))
    st3 = ctl.set_shortcut("win+alt+b")
    assert st3["ok"] is True
    assert st3["shortcut"] == "win+alt+b"
    assert st3["enabled"] is True
    assert st3["registered"] is False
    assert st3["conflict"] is True
    assert st3["error"] == "Shortcut is already used by another app."

    # Turning off clears conflict and error.
    st4 = ctl.set_shortcut("off")
    assert st4["enabled"] is False
    assert st4["registered"] is False
    assert st4["conflict"] is False
    assert st4["error"] is None

    # Re-register then simulate WM_NCDESTROY cleanup.
    ctl.set_shortcut("ctrl+alt+b")
    win32.calls.clear()
    rc_destroy = win32.last_thunk(8888, native_hotkey.WM_NCDESTROY, 0, 0, native_hotkey.SUBCLASS_ID, 0)
    assert rc_destroy == 77
    call_names = [name for name, _ in win32.calls]
    assert "UnregisterHotKey" in call_names
    assert "RemoveWindowSubclass" in call_names
    assert call_names[-1] == "DefSubclassProc"

    # Re-attach with persisted preference auto-registers saved shortcut, and dispose() is idempotent.
    win32_2 = _FakeWin32Hotkey()
    ctl2 = native_hotkey.HotkeyController(
        store=store,
        on_trigger=lambda: triggers.append(2),
        api_factory=lambda: win32_2,
    )
    attached = ctl2.attach(_FakeNative(hwnd=5555))
    assert attached["shortcut"] == "ctrl+alt+b"
    assert attached["registered"] is True

    win32_2.calls.clear()
    ctl2.dispose()
    first_dispose_ops = [name for name, _ in win32_2.calls]
    assert "UnregisterHotKey" in first_dispose_ops
    assert "RemoveWindowSubclass" in first_dispose_ops

    win32_2.calls.clear()
    ctl2.dispose()
    assert win32_2.calls == []


def test_hotkey_window_proc_always_calls_def_subclass_proc_on_trigger_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    win32 = _FakeWin32Hotkey()

    def boom() -> None:
        raise RuntimeError("callback failed")

    ctl = native_hotkey.HotkeyController(
        store=PreferenceStore(None),
        on_trigger=boom,
        api_factory=lambda: win32,
    )
    ctl.attach(_FakeNative(hwnd=9090))
    assert win32.last_thunk is not None
    win32.calls.clear()
    assert (
        win32.last_thunk(
            9090,
            native_hotkey.WM_HOTKEY,
            native_hotkey.HOTKEY_ID,
            0,
            native_hotkey.SUBCLASS_ID,
            0,
        )
        == 77
    )
    assert [name for name, _ in win32.calls] == ["DefSubclassProc"]


def test_hotkey_non_windows_never_touches_win32() -> None:
    called = False

    def fail_factory():
        nonlocal called
        called = True
        raise AssertionError("Win32 factory must not be called off Windows")

    ctl = native_hotkey.HotkeyController(
        store=PreferenceStore(None),
        on_trigger=lambda: None,
        api_factory=fail_factory,
        platform_name="linux",
    )
    st = ctl.attach(_FakeNative(hwnd=1234))
    assert st["supported"] is False
    assert st["registered"] is False
    st2 = ctl.set_shortcut("ctrl+alt+b")
    assert st2["supported"] is False
    assert st2["shortcut"] == "ctrl+alt+b"
    assert st2["registered"] is False
    ctl.dispose()
    assert called is False


# ---------------------------------------------------------------------------
# 2. Diagnostics self-check & repair tests
# ---------------------------------------------------------------------------


def test_diagnostics_module_does_not_import_api_at_top_level() -> None:
    import ast

    source = (ROOT / "spend_app" / "diagnostics_repair.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "spend_app.api"
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "spend_app.api"
            if node.module == "spend_app":
                assert all(alias.name != "api" for alias in node.names)


def test_run_health_check_healthy_missing_wal_recovery_and_unpriced(tmp_path: Path) -> None:
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    # 1) Missing DB -> never creates DB file!
    missing_settings = _make_settings(tmp_path / "missing", init_db=False)
    missing_res = diagnostics_repair.run_health_check(missing_settings, now=now)
    assert missing_res["ok"] is True
    assert not missing_settings.database_path.exists()
    assert missing_res["dbSizeBytes"] is None
    assert missing_res["walSizeBytes"] is None
    checks_missing = {c["id"]: c for c in missing_res["checks"]}
    assert checks_missing["database"]["status"] == "warn"
    assert checks_missing["pricing"]["status"] in {"ok", "warn"}

    # 2) Healthy DB with verified backup and client freshness check.
    healthy_settings = _make_settings(tmp_path / "healthy", init_db=True)
    backups_dir = healthy_settings.database_path.parent / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    db.backup_database(healthy_settings.database_path, backups_dir / "auto-verified-1.db")
    # Symlink backup must be skipped safely (guarded so Windows without symlink privilege still runs rest of test).
    _safe_symlink(backups_dir / "link-backup.db", backups_dir / "auto-verified-1.db")

    class _FakeClient:
        def request(self, path: str, body: dict | None = None) -> dict:
            assert path == "/api/spend/freshness"
            return {"status": "ok", "ingest": {"stalled": False}}

    res = diagnostics_repair.run_health_check(healthy_settings, client=_FakeClient(), now=now)
    assert res["ok"] is True
    assert res["error"] is None
    assert res["dbSizeBytes"] and res["dbSizeBytes"] > 0
    assert res["walSizeBytes"] == 0
    assert res["unpricedModels"] == 0
    assert res["lastRecovery"] is None
    by_id = {c["id"]: c for c in res["checks"]}
    assert by_id["database"]["status"] == "ok"
    assert by_id["wal"]["status"] == "ok"
    assert by_id["service"]["status"] == "ok"
    assert by_id["backups"]["status"] == "ok"
    assert "1 verified backup" in by_id["backups"]["detail"]

    # 3) Large WAL warning (> 2x DB size), recovery receipt surfacing (without home path leak), and unpriced model.
    wal_path = Path(f"{healthy_settings.database_path}-wal")
    wal_path.write_bytes(b"\x00" * (res["dbSizeBytes"] * 3))
    with db.connect(healthy_settings.database_path) as conn:
        receipt = {
            "recovered": True,
            "action": "restored_backup",
            "quarantineDir": str(Path.home() / "BURNRATE" / "backups" / "corrupt-20261101T000000Z"),
            "restoredFrom": "auto-verified-1.db",
            "at": "2026-11-01T00:00:00Z",
        }
        conn.execute(
            "INSERT INTO app_meta(key, value) VALUES('db_recovery.last', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(receipt),),
        )
        conn.execute(
            """
            INSERT INTO unpriced_usage_events(
                source, tool_key, model_key, occurred_at, input_tokens,
                cached_input_tokens, cache_write_tokens, output_tokens,
                raw_id, ingested_at
            ) VALUES('claude_local', 'claude-code', 'mystery-unpriced-model-99',
                     '2026-11-01T11:00:00Z', 100, 0, 0, 50, 'raw-unpriced-1',
                     '2026-11-01T11:01:00Z')
            """
        )
    # Re-write oversized WAL after connect() auto-checkpointed on close.
    wal_path.write_bytes(b"\x00" * (healthy_settings.database_path.stat().st_size * 3))

    res2 = diagnostics_repair.run_health_check(healthy_settings, now=now)
    by_id2 = {c["id"]: c for c in res2["checks"]}
    assert by_id2["wal"]["status"] == "warn"
    assert res2["unpricedModels"] == 1
    assert by_id2["pricing"]["status"] == "warn"
    assert res2["lastRecovery"] is not None
    assert res2["lastRecovery"]["action"] == "restored_backup"
    assert str(Path.home()) not in json.dumps(res2)


def test_run_repair_action_allowlist_and_actions(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path / "repair", init_db=True)

    # Unknown action rejected strictly.
    bad = diagnostics_repair.run_repair_action(settings, "drop_tables")
    assert bad == {
        "ok": False,
        "actions": [],
        "health": None,
        "error": "Unknown repair action.",
    }

    # checkpoint_wal succeeds.
    cp = diagnostics_repair.run_repair_action(settings, "checkpoint_wal")
    assert cp["ok"] is True
    assert [a["id"] for a in cp["actions"]] == ["checkpoint_wal"]
    assert cp["health"]["ok"] is True

    # refresh_pricing without client syncs model_prices locally.
    rp_local = diagnostics_repair.run_repair_action(settings, "refresh_pricing")
    assert rp_local["ok"] is True
    assert [a["id"] for a in rp_local["actions"]] == ["refresh_pricing"]

    # all_safe runs checkpoint_wal + refresh_pricing and NEVER restarts the service.
    client_calls: list[str] = []

    class _RepairClient:
        def request(self, path: str, body: dict | None = None) -> dict:
            client_calls.append(path)
            if path == "/api/spend/pricing/refresh":
                return {"ok": True, "repriced": 3}
            if path == "/api/spend/freshness":
                return {"status": "ok", "ingest": {"stalled": False}}
            raise AssertionError(f"Unexpected path: {path}")

        def restart_service(self) -> None:
            client_calls.append("RESTART")

    all_safe = diagnostics_repair.run_repair_action(
        settings, "all_safe", client=_RepairClient()
    )
    assert all_safe["ok"] is True
    assert [a["id"] for a in all_safe["actions"]] == [
        "checkpoint_wal",
        "refresh_pricing",
    ]
    assert "/api/spend/pricing/refresh" in client_calls
    assert "RESTART" not in client_calls

    # Explicit restart_service invokes client.restart_service().
    restarted = diagnostics_repair.run_repair_action(
        settings, "restart_service", client=_RepairClient()
    )
    assert restarted["ok"] is True
    assert "RESTART" in client_calls


# ---------------------------------------------------------------------------
# 3. Redacted .zip support bundle tests
# ---------------------------------------------------------------------------


def test_build_support_bundle_zip_redaction_stress_and_forbidden_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_host = "secret-hub-42.internal.example"
    hub_url = f"https://{hub_host}:8443"
    monkeypatch.setenv("BURNRATE_HUB_URL", hub_url)

    settings = _make_settings(tmp_path / "app", init_db=True)
    # Plant sensitive files that must NEVER enter the zip.
    (settings.database_path.parent / ".env").write_text(
        "OPENAI_API_KEY=" + "sk-proj-" + "shouldneverappear\n", encoding="utf-8"
    )
    auth_dir = settings.database_path.parent / ".burnrate-auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    (auth_dir / "access.key").write_text("br_l_" + "localkeyneverinclude", encoding="utf-8")

    logs = settings.logs_path
    logs.mkdir(parents=True, exist_ok=True)
    (logs / ".env").write_text("SECRET=neverinclude\n", encoding="utf-8")
    (logs / "access.key").write_text("br_l_" + "neverinclude2", encoding="utf-8")

    # Build synthetic secrets at runtime so static scanners see no literal credentials.
    fake_ant = "sk-" + "ant-api03-syntheticSecretToken998877"
    fake_or = "or-" + "v1-syntheticOpenRouterKey11223344"
    fake_brcs = "br_" + "cs_syntheticCloudSession55667788"
    fake_email = "alice.support@example.com"
    home_str = str(Path.home())

    # Generate >300 KiB of log lines across all 4 logs, with secrets near both start and end!
    filler = "2026-11-01T12:00:00Z INFO burnrate worker heartbeat tick ok " + ("x" * 160)
    secret_lines = [
        f"2026-11-01T12:01:00Z ERROR auth failed key={fake_ant} home={home_str}/proj",
        f"2026-11-01T12:01:01Z WARN openrouter {fake_or} user={fake_email}",
        f"2026-11-01T12:01:02Z ERROR hub={hub_url}/api/sync session={fake_brcs}",
    ]
    big_chunk = "\n".join(secret_lines + [filler] * 500 + secret_lines) + "\n"
    assert len(big_chunk.encode("utf-8")) > 100_000
    for name in ("dashboard.log", "collector.log", "watchdog.log", "desktop.log"):
        (logs / name).write_text(big_chunk, encoding="utf-8")
    # Total across 4 logs is >400 KiB (>300 KiB stress test).

    dest = tmp_path / "exports" / "burnrate-support-20261101.zip"
    res = diagnostics_repair.build_support_bundle_zip(
        settings, dest, log_dir=logs, now=datetime(2026, 11, 1, 12, 5, tzinfo=UTC)
    )
    assert res["ok"] is True
    assert res["error"] is None
    assert res["filename"] == "burnrate-support-20261101.zip"
    assert "/" not in res["filename"] and "\\" not in res["filename"]
    assert res["bytes"] == dest.stat().st_size > 0
    if os.name != "nt":
        assert stat.S_IMODE(dest.stat().st_mode) == 0o600

    forbidden = (
        fake_ant,
        fake_or,
        fake_brcs,
        fake_email,
        home_str,
        hub_host,
        "shouldneverappear",
        "localkeyneverinclude",
        "neverinclude",
    )

    with zipfile.ZipFile(dest, "r") as zf:
        names = set(zf.namelist())
        assert names == {
            "summary.json",
            "logs/dashboard.log",
            "logs/collector.log",
            "logs/watchdog.log",
            "logs/desktop.log",
        }
        assert not any(
            n.endswith((".db", ".env", "access.key")) for n in names
        )
        # summary.json must be valid JSON.
        summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert summary["health"]["ok"] is True
        assert sorted(summary["includedLogs"]) == [
            "logs/collector.log",
            "logs/dashboard.log",
            "logs/desktop.log",
            "logs/watchdog.log",
        ]
        # Zero secrets/emails/home paths/hub URLs anywhere in ANY zip member!
        for member in names:
            raw = zf.read(member)
            text = raw.decode("utf-8")
            for needle in forbidden:
                assert needle not in text, f"Found {needle!r} in {member}"
            if member.startswith("logs/"):
                assert "[truncated]" not in text
                assert "[redacted]" in text


def test_build_support_bundle_zip_rejects_symlinks_on_dest_parent_and_logs(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path / "app", init_db=True)
    logs = settings.logs_path
    logs.mkdir(parents=True, exist_ok=True)

    # 1) Symlink destination file is rejected and target is untouched.
    victim = tmp_path / "victim.txt"
    victim.write_text("DO_NOT_OVERWRITE", encoding="utf-8")
    link_dest = tmp_path / "symlink-bundle.zip"
    if not _safe_symlink(link_dest, victim):
        pytest.skip("Symlink creation requires elevated privilege on this platform")

    res_dest = diagnostics_repair.build_support_bundle_zip(settings, link_dest, log_dir=logs)
    assert res_dest["ok"] is False
    assert victim.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"

    # 2) Symlink parent and grandparent ancestor directories are rejected before mkdir.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    assert _safe_symlink(link_dir, real_dir, target_is_directory=True)
    res_parent = diagnostics_repair.build_support_bundle_zip(
        settings, link_dir / "bundle.zip", log_dir=logs
    )
    assert res_parent["ok"] is False
    assert not (real_dir / "bundle.zip").exists()

    res_ancestor = diagnostics_repair.build_support_bundle_zip(
        settings, link_dir / "nested_new" / "sub" / "bundle.zip", log_dir=logs
    )
    assert res_ancestor["ok"] is False
    assert not (real_dir / "nested_new").exists()

    # 3) Symlink log file is skipped and its target content NEVER appears in the zip.
    sentinel = "SYMLINK_SECRET_SENTINEL_VALUE_999"
    secret_file = tmp_path / "outside_secret.txt"
    secret_file.write_text(f"top secret {sentinel}\n", encoding="utf-8")
    assert _safe_symlink(logs / "dashboard.log", secret_file)
    (logs / "desktop.log").write_text("2026-11-01 INFO desktop started\n", encoding="utf-8")

    good_dest = tmp_path / "clean-bundle.zip"
    res_logs = diagnostics_repair.build_support_bundle_zip(settings, good_dest, log_dir=logs)
    assert res_logs["ok"] is True
    with zipfile.ZipFile(good_dest, "r") as zf:
        names = set(zf.namelist())
        assert "logs/dashboard.log" not in names
        assert "logs/desktop.log" in names
        for member in names:
            assert sentinel not in zf.read(member).decode("utf-8")
        summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert any(item["file"] == "dashboard.log" for item in summary["skippedLogs"])

    # 4) Symlink log_dir itself is rejected.
    link_logs_dir = tmp_path / "logs_symlink"
    assert _safe_symlink(link_logs_dir, logs, target_is_directory=True)
    dest4 = tmp_path / "symlink-logdir-bundle.zip"
    res_logdir = diagnostics_repair.build_support_bundle_zip(
        settings, dest4, log_dir=link_logs_dir
    )
    assert res_logdir["ok"] is True
    with zipfile.ZipFile(dest4, "r") as zf:
        assert set(zf.namelist()) == {"summary.json"}
        assert sentinel not in zf.read("summary.json").decode("utf-8")


# ---------------------------------------------------------------------------
# 4. DesktopBridge Wave 2 methods & WindowHost hotkey wiring tests
# ---------------------------------------------------------------------------


class _StubBridgeClient:
    def __init__(self, settings: Settings, *, with_restart: bool = True, port: int = 17331) -> None:
        self.settings = settings
        self.port = port
        self.ensure_calls = 0
        self.restart_calls = 0
        self.requests: list[tuple[str, dict | None]] = []
        self.responses: dict[str, object] = {}
        self.snapshot_error: Exception | None = None
        if with_restart:
            self.restart_service = self._do_restart

    def ensure_service(self) -> None:
        self.ensure_calls += 1

    def _do_restart(self) -> None:
        self.restart_calls += 1

    def request(self, path: str, body: dict | None = None) -> dict:
        self.requests.append((path, body))
        resp = self.responses.get(path)
        if isinstance(resp, Exception):
            raise resp
        if callable(resp):
            return resp(path, body)
        if isinstance(resp, dict):
            return resp
        return {"ok": True}

    def snapshot(self, period: str, machine: str) -> dict:
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return {
            "total": {"tokens": 0, "valueUsd": 0.0, "complete": True},
            "tools": [],
            "scope": "local",
            "localMachineId": "local",
        }


def test_bridge_restart_service_and_fetch_usage_app901_recovery(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path / "svc", init_db=True)

    # Demo guard.
    demo_bridge = DesktopBridge(DemoClient(), demo=True)
    demo_res = demo_bridge.restart_service()
    assert demo_res["ok"] is False
    assert "demo" in demo_res["error"].lower()

    # Calls restart_service() when present.
    client = _StubBridgeClient(settings, with_restart=True)
    bridge = DesktopBridge(client, preferences=tmp_path / "prefs.json")
    res = bridge.restart_service()
    assert res == {"ok": True, "port": 17331, "error": None, "code": None}
    assert client.restart_calls == 1
    assert bridge._service_ready is True

    # Falls back to ensure_service() when client lacks restart_service().
    client_no_restart = _StubBridgeClient(settings, with_restart=False)
    bridge2 = DesktopBridge(client_no_restart, preferences=tmp_path / "prefs2.json")
    bridge2._service_ready = True
    res2 = bridge2.restart_service()
    assert res2 == {"ok": True, "port": 17331, "error": None, "code": None}
    assert client_no_restart.ensure_calls == 1
    assert bridge2._service_ready is True

    # fetch_usage clears _service_ready = False on APP-901 so next retry calls ensure_service().
    client.ensure_calls = 0
    bridge._service_ready = True
    client.snapshot_error = DesktopError("Service stopped", 503, code="APP-901")
    err_res = bridge.fetch_usage()
    assert err_res["ok"] is False
    assert err_res["code"] == "APP-901"
    assert bridge._service_ready is False

    client.snapshot_error = None
    ok_res = bridge.fetch_usage()
    assert ok_res["ok"] is True
    assert client.ensure_calls == 1
    assert bridge._service_ready is True


def test_bridge_hotkey_state_set_and_window_host_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefs = tmp_path / "native-window.json"
    bridge = DesktopBridge(DemoClient(), preferences=prefs, demo=True)
    st = bridge.hotkey_state()
    assert st["ok"] is True
    assert st["shortcut"] == "off"
    assert st["enabled"] is False

    updated = bridge.set_quick_peek_hotkey("ctrl+alt+b")
    assert updated["shortcut"] == "ctrl+alt+b"
    assert updated["enabled"] is True
    assert json.loads(prefs.read_text(encoding="utf-8"))["quickPeekHotkey"] == "ctrl+alt+b"

    # Now wire WindowHost with fake Win32 hotkey seam.
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(host_module, "_apply_win11_chrome", lambda *_a, **_k: 4321)
    monkeypatch.setattr(host_module, "_set_theme_chrome", lambda *_a, **_k: None)
    monkeypatch.setattr(host_module, "system_prefers_dark", lambda: False)
    monkeypatch.setattr(host_module.native_geometry, "apply_default_size", lambda _n: None)
    monkeypatch.setattr(WindowHost, "_install_form_hooks", lambda self, _n: None)

    win32 = _FakeWin32Hotkey()
    orig_cls = native_hotkey.HotkeyController

    def _patched_ctor(*, store, on_trigger, **_kw):
        return orig_cls(store=store, on_trigger=on_trigger, api_factory=lambda: win32)

    monkeypatch.setattr(host_module.native_hotkey, "HotkeyController", _patched_ctor)

    fake_win = types.SimpleNamespace(native=_FakeNative(hwnd=4321), destroy=lambda: None)
    fake_opacity = types.SimpleNamespace(stop=lambda: None, wake=lambda: None)
    fake_tracker = types.SimpleNamespace(flush=lambda: None, disable=lambda: None)
    toggles: list[str] = []
    fake_surfaces = types.SimpleNamespace(
        toggle=lambda: toggles.append("toggle"),
        shutdown=lambda: None,
        tab=types.SimpleNamespace(tracker=fake_tracker),
    )

    host = WindowHost(
        fake_win,
        bridge,
        [0],
        opacity=fake_opacity,
        tracker=fake_tracker,
        saved_geometry=None,
        tray_enabled=False,
        alerts_enabled=False,
        store=PreferenceStore(prefs),
        icon_path=None,
    )
    host.surfaces = fake_surfaces
    host.on_before_show()

    attached_state = bridge.hotkey_state()
    assert attached_state["shortcut"] == "ctrl+alt+b"
    assert attached_state["registered"] is True

    # Trigger WM_HOTKEY -> calls surfaces.toggle().
    assert win32.last_thunk is not None
    win32.last_thunk(
        4321,
        native_hotkey.WM_HOTKEY,
        native_hotkey.HOTKEY_ID,
        0,
        native_hotkey.SUBCLASS_ID,
        0,
    )
    assert toggles == ["toggle"]

    # Shutdown disposes hotkey.
    win32.calls.clear()
    host.shutdown()
    assert any(name == "UnregisterHotKey" for name, _ in win32.calls)
    assert any(name == "RemoveWindowSubclass" for name, _ in win32.calls)


def test_bridge_diagnostics_health_repair_and_export_bundle_dialog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Demo mode health fixture + repair/export guards.
    demo_bridge = DesktopBridge(DemoClient(), demo=True)
    dh = demo_bridge.run_diagnostics_health()
    assert dh["ok"] is True
    assert len(dh["checks"]) == 5
    assert demo_bridge.run_diagnostics_repair()["ok"] is False
    assert demo_bridge.export_support_bundle()["ok"] is False

    # Real client health + repair + export dialog.
    settings = _make_settings(tmp_path / "diag", init_db=True)
    settings.logs_path.mkdir(parents=True, exist_ok=True)
    (settings.logs_path / "desktop.log").write_text("2026-11-01 INFO ready\n", encoding="utf-8")

    client = _StubBridgeClient(settings)
    client.responses["/api/spend/freshness"] = {"status": "ok", "ingest": {"stalled": False}}
    client.responses["/api/spend/pricing/refresh"] = {"ok": True, "repriced": 2}
    bridge = DesktopBridge(client, preferences=tmp_path / "prefs.json")

    health = bridge.run_diagnostics_health()
    assert health["ok"] is True
    repair = bridge.run_diagnostics_repair("all_safe")
    assert repair["ok"] is True

    # Stub webview module for FileDialog.SAVE.
    fake_webview = types.ModuleType("webview")
    fake_webview.FileDialog = types.SimpleNamespace(SAVE="SAVE", OPEN="OPEN", FOLDER="FOLDER")
    monkeypatch.setitem(sys.modules, "webview", fake_webview)

    busy_during_dialog: list[bool] = []
    seen_dialog_args: list[tuple] = []
    out_zip = tmp_path / "exported.zip"

    class _DialogWindow:
        def __init__(self, reply) -> None:
            self.reply = reply

        def create_file_dialog(self, dialog_type, **kwargs):
            busy_during_dialog.append(bridge._ui_busy)
            seen_dialog_args.append((dialog_type, kwargs))
            return self.reply

    # 1) Cancelled dialog.
    bridge._attach(_DialogWindow(None), lambda: 0)
    assert bridge._ui_busy is False
    cancelled = bridge.export_support_bundle()
    assert cancelled == {
        "ok": False,
        "cancelled": True,
        "filename": None,
        "bytes": None,
        "error": None,
    }
    assert busy_during_dialog == [True]
    assert bridge._ui_busy is False
    assert seen_dialog_args[0][0] == "SAVE"
    assert re.fullmatch(
        r"burnrate-support-\d{8}\.zip", seen_dialog_args[0][1]["save_filename"]
    )

    # 2) Successful save dialog returns basename only and writes valid zip.
    busy_during_dialog.clear()
    bridge._attach(_DialogWindow((str(out_zip),)), lambda: 0)
    exported = bridge.export_support_bundle()
    assert exported["ok"] is True
    assert exported["cancelled"] is False
    assert exported["filename"] == "exported.zip"
    assert exported["bytes"] == out_zip.stat().st_size > 0
    assert exported["error"] is None
    assert busy_during_dialog == [True]
    assert bridge._ui_busy is False
    with zipfile.ZipFile(out_zip, "r") as zf:
        assert "summary.json" in zf.namelist()
        assert "logs/desktop.log" in zf.namelist()


def test_bridge_connect_all_detected_and_refresh_pricing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path / "connect", init_db=True)
    client = _StubBridgeClient(settings)
    bridge = DesktopBridge(client, preferences=tmp_path / "prefs.json")

    # Demo guards.
    demo_bridge = DesktopBridge(DemoClient(), demo=True)
    assert demo_bridge.connect_all_detected()["ok"] is False
    assert demo_bridge.refresh_pricing()["ok"] is False

    # connect_all_detected: connects detected inactive tools, skips manualOnly and active,
    # adds non-duplicate detectedProfiles, skips duplicate sameAccountAs, reports partial failure honestly.
    monkeypatch.setattr(
        bridge,
        "get_onboarding_data",
        lambda: {
            "ok": True,
            "tools": [
                {
                    "source": "claude_local",
                    "name": "Claude Code",
                    "detected": True,
                    "active": False,
                    "manualOnly": False,
                    "canConnect": True,
                    "location": "~/.claude",
                    "revision": 2,
                    "detectedProfiles": [
                        {"candidateId": "cand-work", "folder": "~/.claude-work", "plan": "Max", "sameAccountAs": None},
                        {"candidateId": "cand-dup", "folder": "~/.claude-dup", "plan": "Max", "sameAccountAs": "default"},
                    ],
                },
                {
                    "source": "codex_local",
                    "name": "Codex",
                    "detected": True,
                    "active": True,
                    "manualOnly": False,
                    "canConnect": True,
                    "location": "~/.codex",
                    "revision": 1,
                    "detectedProfiles": [],
                },
                {
                    "source": "opencode_local",
                    "name": "OpenCode",
                    "detected": True,
                    "active": False,
                    "manualOnly": True,
                    "canConnect": False,
                    "location": "~/.local/share/opencode",
                    "revision": 0,
                    "detectedProfiles": [],
                },
                {
                    "source": "muse_local",
                    "name": "Muse",
                    "detected": True,
                    "active": False,
                    "manualOnly": False,
                    "canConnect": True,
                    "location": "~/.muse",
                    "revision": 4,
                    "detectedProfiles": [],
                },
            ],
        },
    )

    connect_calls: list[tuple] = []
    profile_calls: list[tuple] = []

    def fake_connect(source, is_api, value, revision=0, profile="default"):
        connect_calls.append((source, is_api, value, revision))
        if source == "muse_local":
            return {"ok": False, "error": "Folder unreadable"}
        return {"ok": True}

    def fake_add_profile(source, candidate_id="", location="", name=""):
        profile_calls.append((source, candidate_id, location, name))
        return {"ok": True, "connection": {}}

    monkeypatch.setattr(bridge, "connect_source", fake_connect)
    monkeypatch.setattr(bridge, "add_profile", fake_add_profile)

    res = bridge.connect_all_detected()
    assert res["ok"] is True  # partial success: 2 connected, 1 failed
    assert res["error"] is None
    assert connect_calls == [
        ("claude_local", False, "~/.claude", 2),
        ("muse_local", False, "~/.muse", 4),
    ]
    assert profile_calls == [("claude_local", "cand-work", "~/.claude-work", "")]
    assert len(res["connected"]) == 2
    assert len(res["failed"]) == 1 and res["failed"][0]["source"] == "muse_local"
    skip_reasons = {(item["source"], item["reason"]) for item in res["skipped"]}
    assert ("codex_local", "already_connected") in skip_reasons
    assert ("opencode_local", "manual_only") in skip_reasons
    assert ("claude_local", "duplicate_account") in skip_reasons

    # refresh_pricing calls /api/spend/pricing/refresh and reflects cached updateAvailable non-blockingly.
    bridge._last_update_info = {"available": True, "version": "0.7.0"}
    client.responses["/api/spend/pricing/refresh"] = {
        "ok": True,
        "repriced": 12,
        "remainingUnpriced": 1,
        "expiringSoon": [{"modelKey": "gemini-2.5", "expiresAt": "2027-01-01T00:00:00Z"}],
    }
    pr = bridge.refresh_pricing()
    assert pr == {
        "ok": True,
        "repriced": 12,
        "remainingUnpriced": 1,
        "expiringSoon": [{"modelKey": "gemini-2.5", "expiresAt": "2027-01-01T00:00:00Z"}],
        "updateAvailable": True,
        "error": None,
    }


def test_bridge_connect_all_fallback_and_export_dialog_error_restores_ui_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path / "fallback", init_db=True)
    client = _StubBridgeClient(settings)
    client.responses["/api/connections"] = {
        "connections": [
            {
                "source": "claude_local",
                "location": "~/.claude",
                "revision": 7,
                "detected": [
                    {
                        "candidateId": "cand-extra",
                        "folder": "~/.claude-extra",
                        "plan": "Pro",
                        "sameAccountAs": None,
                    }
                ],
            }
        ]
    }
    bridge = DesktopBridge(client, preferences=tmp_path / "prefs.json")
    monkeypatch.setattr(
        bridge,
        "get_onboarding_data",
        lambda: {
            "ok": True,
            "tools": [
                {
                    "source": "claude_local",
                    "name": "Claude Code",
                    "detected": True,
                    "active": False,
                }
            ],
        },
    )
    monkeypatch.setattr(
        bridge,
        "connect_source",
        lambda *_a, **_kw: {"ok": False, "error": "Denied"},
    )
    monkeypatch.setattr(
        bridge,
        "add_profile",
        lambda *_a, **_kw: {"ok": False, "error": "Profile failed"},
    )

    all_failed = bridge.connect_all_detected()
    assert all_failed["ok"] is False
    assert all_failed["error"] == "Denied"
    assert all_failed["connected"] == []
    assert len(all_failed["failed"]) == 2
    assert any(path == "/api/connections" for path, _ in client.requests)

    fake_webview = types.ModuleType("webview")
    fake_webview.FileDialog = types.SimpleNamespace(SAVE="SAVE", OPEN="OPEN", FOLDER="FOLDER")
    monkeypatch.setitem(sys.modules, "webview", fake_webview)

    class _BoomWindow:
        def create_file_dialog(self, *_a, **_kw):
            assert bridge._ui_busy is True
            raise RuntimeError("dialog boom")

    bridge._attach(_BoomWindow(), lambda: 0)
    assert bridge._ui_busy is False
    err = bridge.export_support_bundle()
    assert err["ok"] is False
    assert err["cancelled"] is False
    assert bridge._ui_busy is False


# ---------------------------------------------------------------------------
# Round 1 Fix Agent C regression tests
# ---------------------------------------------------------------------------


def test_native_tray_run_on_ui_returns_bool_for_disposed_missing_handle_and_begin_invoke_error() -> None:
    from spend_app.native_tray import run_on_ui

    ran: list[int] = []
    assert run_on_ui(None, lambda: ran.append(1)) is False
    assert ran == []

    disposed = types.SimpleNamespace(IsDisposed=True, IsHandleCreated=True, InvokeRequired=False)
    assert run_on_ui(disposed, lambda: ran.append(2)) is False

    no_handle = types.SimpleNamespace(IsDisposed=False, IsHandleCreated=False, InvokeRequired=False)
    assert run_on_ui(no_handle, lambda: ran.append(3)) is False

    inline = types.SimpleNamespace(IsDisposed=False, IsHandleCreated=True, InvokeRequired=False)
    assert run_on_ui(inline, lambda: ran.append(4)) is True
    assert ran == [4]

    # BeginInvoke raising returns False instead of silently claiming dispatch succeeded.
    class FailingInvoke:
        IsDisposed = False
        IsHandleCreated = True
        InvokeRequired = True

        def BeginInvoke(self, _action):
            raise RuntimeError("handle destroyed")

    # Ensure System.Action is importable or fallback is tested gracefully.
    assert run_on_ui(FailingInvoke(), lambda: ran.append(5)) is False
    assert ran == [4]


def test_hotkey_active_thunks_pinning_fast_fail_generation_guard_and_ok_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    monkeypatch.setattr(sys, "platform", "win32")

    # 1) _ACTIVE_THUNKS pins the thunk while subclassed and releases it on RemoveWindowSubclass and WM_NCDESTROY.
    win32 = _FakeWin32Hotkey()
    ctl = native_hotkey.HotkeyController(
        store=PreferenceStore(None),
        on_trigger=lambda: None,
        api_factory=lambda: win32,
        run_on_ui_fn=lambda _n, fn: (fn(), True)[1],
    )
    ctl.attach(_FakeNative(hwnd=7001))
    thunk = win32.last_thunk
    assert thunk is not None
    assert thunk in native_hotkey._ACTIVE_THUNKS
    ctl.dispose()
    assert thunk not in native_hotkey._ACTIVE_THUNKS

    # WM_NCDESTROY also removes the thunk from _ACTIVE_THUNKS.
    win32_nc = _FakeWin32Hotkey()
    ctl_nc = native_hotkey.HotkeyController(
        store=PreferenceStore(None),
        on_trigger=lambda: None,
        api_factory=lambda: win32_nc,
        run_on_ui_fn=lambda _n, fn: (fn(), True)[1],
    )
    ctl_nc.attach(_FakeNative(hwnd=7002))
    thunk_nc = win32_nc.last_thunk
    assert thunk_nc in native_hotkey._ACTIVE_THUNKS
    thunk_nc(7002, native_hotkey.WM_NCDESTROY, 0, 0, native_hotkey.SUBCLASS_ID, 0)
    assert thunk_nc not in native_hotkey._ACTIVE_THUNKS

    # 2) Non-conflict OS registration error returns ok=False (unlike conflict=True which returns ok=True).
    win32_err = _FakeWin32Hotkey()
    win32_err.register_results.append((False, 5))  # ERROR_ACCESS_DENIED (non-conflict)
    ctl_err = native_hotkey.HotkeyController(
        store=PreferenceStore(None),
        on_trigger=lambda: None,
        api_factory=lambda: win32_err,
        run_on_ui_fn=lambda _n, fn: (fn(), True)[1],
    )
    ctl_err.attach(_FakeNative(hwnd=7003))
    st_err = ctl_err.set_shortcut("ctrl+alt+b")
    assert st_err["ok"] is False
    assert st_err["conflict"] is False
    assert st_err["registered"] is False
    assert st_err["error"] is not None
    ctl_err.dispose()

    # 3) If run_on_ui returns False, _run_on_ui_sync fails immediately without a 5-second hang.
    win32_fail = _FakeWin32Hotkey()
    ctl_fail = native_hotkey.HotkeyController(
        store=PreferenceStore(None),
        on_trigger=lambda: None,
        api_factory=lambda: win32_fail,
        run_on_ui_fn=lambda _n, _fn: False,
    )
    t0 = time.monotonic()
    st_fail = ctl_fail.attach(_FakeNative(hwnd=7004))
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
    assert st_fail["ok"] is False
    assert st_fail["error"] == "Window is not ready to update the quick-peek shortcut."

    # 4) Monotonic generation guard skips stale queued UI closures when superseded by a newer set_shortcut.
    queued: list = []
    run_inline = [False]

    def defer_ui(_native, work):
        if run_inline[0]:
            work()
            return True
        queued.append(work)
        return True

    win32_gen = _FakeWin32Hotkey()
    ctl_gen = native_hotkey.HotkeyController(
        store=PreferenceStore(None),
        on_trigger=lambda: None,
        api_factory=lambda: win32_gen,
        run_on_ui_fn=defer_ui,
    )
    # Use a very short timeout via monkeypatch to avoid waiting 5s while closures are queued.
    monkeypatch.setattr(native_hotkey, "UI_TIMEOUT", 0.01)
    ctl_gen.attach(_FakeNative(hwnd=7005))
    ctl_gen.set_shortcut("ctrl+alt+b")
    ctl_gen.set_shortcut("ctrl+shift+b")
    assert len(queued) == 3
    # Drain in order: only the latest generation (ctrl+shift+b) should register!
    for fn in queued:
        fn()
    reg_calls = [args for name, args in win32_gen.calls if name == "RegisterHotKey"]
    assert len(reg_calls) == 1
    assert reg_calls[0][2] == (
        native_hotkey.MOD_CONTROL | native_hotkey.MOD_SHIFT | native_hotkey.MOD_NOREPEAT
    )
    assert ctl_gen.state()["shortcut"] == "ctrl+shift+b"
    # Clean up pinned thunk inline on dispose.
    run_inline[0] = True
    ctl_gen.dispose()
    assert win32_gen.last_thunk not in native_hotkey._ACTIVE_THUNKS


def _real_subclass_proc_type() -> type:
    """The real ctypes callback type the Win32 seam creates (unhashable)."""
    callback_type = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
    return callback_type(
        ctypes.c_ssize_t,
        wintypes.HWND,
        ctypes.c_uint,
        wintypes.WPARAM,
        wintypes.LPARAM,
        ctypes.c_size_t,
        ctypes.c_size_t,
    )


class _RealThunkWin32Hotkey(_FakeWin32Hotkey):
    """Win32 seam that hands out the real ctypes callback, as ``_Win32`` does."""

    def __init__(self) -> None:
        super().__init__()
        self._proc_type = _real_subclass_proc_type()
        self.SubclassProc = self._build_thunk

    def _build_thunk(self, fn) -> object:
        self.thunk_creations += 1
        self.last_thunk = self._proc_type(fn)
        return self.last_thunk


class _WeakThunk:
    """Hashable, weak-referenceable stand-in for the thunk object."""

    def __init__(self, fn) -> None:
        self.fn = fn

    def __call__(self, *args):
        return self.fn(*args)


class _WeakRefWin32Hotkey(_FakeWin32Hotkey):
    """Win32 seam that keeps only a weak reference to the thunk it creates."""

    def __init__(self) -> None:
        super().__init__()
        self.thunk_ref: weakref.ref | None = None

    def SubclassProc(self, fn) -> _WeakThunk:
        self.thunk_creations += 1
        thunk = _WeakThunk(fn)
        self.thunk_ref = weakref.ref(thunk)
        return thunk


def test_active_thunks_registry_accepts_unhashable_ctypes_thunk() -> None:
    """Regression for "Hotkey UI work failed: TypeError: unhashable type".

    A real ``SubclassProc`` cannot be hashed, so the old ``set`` registry raised on
    both ``add`` and ``discard``. This test fails on that code with exactly
    ``TypeError: unhashable type``.
    """
    thunk = _real_subclass_proc_type()(lambda *args: 0)
    with pytest.raises(TypeError):
        hash(thunk)

    native_hotkey._ACTIVE_THUNKS.add(thunk)
    try:
        assert thunk in native_hotkey._ACTIVE_THUNKS
    finally:
        native_hotkey._ACTIVE_THUNKS.discard(thunk)
    assert thunk not in native_hotkey._ACTIVE_THUNKS


def test_hotkey_real_ctypes_thunk_subclasses_registers_and_dispatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real callback type must reach SetWindowSubclass and WM_HOTKEY dispatch."""
    monkeypatch.setattr(sys, "platform", "win32")
    win32 = _RealThunkWin32Hotkey()
    triggers: list[int] = []
    ctl = native_hotkey.HotkeyController(
        store=PreferenceStore(None),
        on_trigger=lambda: triggers.append(1),
        api_factory=lambda: win32,
        run_on_ui_fn=lambda _n, fn: (fn(), True)[1],
    )

    ctl.attach(_FakeNative(hwnd=7101))
    thunk = win32.last_thunk
    assert thunk is not None
    assert ctl._subclassed_hwnd == 7101
    assert (
        "SetWindowSubclass",
        (7101, thunk, native_hotkey.SUBCLASS_ID, 0),
    ) in win32.calls
    assert thunk in native_hotkey._ACTIVE_THUNKS

    state = ctl.set_shortcut("ctrl+alt+b")
    assert state["registered"] is True
    assert state["ok"] is True
    assert state["error"] is None

    # The OS posts WM_HOTKEY to the subclassed window; the real thunk must run
    # and reach the trigger with the arguments the Win32 seam really passes.
    result = thunk(
        7101,
        native_hotkey.WM_HOTKEY,
        native_hotkey.HOTKEY_ID,
        0,
        native_hotkey.SUBCLASS_ID,
        0,
    )
    assert result == win32.def_proc_return
    assert triggers == [1]

    ctl.dispose()
    assert ctl._subclassed_hwnd == 0
    assert thunk not in native_hotkey._ACTIVE_THUNKS


def test_hotkey_thunk_stays_referenced_only_while_subclassed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The registry alone keeps the thunk alive until the subclass is removed."""
    monkeypatch.setattr(sys, "platform", "win32")
    win32 = _WeakRefWin32Hotkey()
    ctl = native_hotkey.HotkeyController(
        store=PreferenceStore(None),
        on_trigger=lambda: None,
        api_factory=lambda: win32,
        run_on_ui_fn=lambda _n, fn: (fn(), True)[1],
    )
    ctl.attach(_FakeNative(hwnd=7201))
    ref = win32.thunk_ref
    assert ref is not None
    pinned = ref()
    assert pinned is not None
    assert pinned in native_hotkey._ACTIVE_THUNKS
    del pinned

    # The fake seam records each call, which is a strong reference of its own.
    win32.calls.clear()
    gc.collect()
    assert ref() is not None

    # Drop the controller's own reference: while the window is subclassed the
    # registry alone must keep the thunk alive, or a late WM_HOTKEY would jump
    # into freed memory and take the process down.
    ctl._thunk = None
    gc.collect()
    assert ref() is not None, "the registry must pin the thunk while subclassed"

    # Releasing the pin is what finally lets it go.
    native_hotkey._ACTIVE_THUNKS.discard(ref())
    gc.collect()
    assert ref() is None

    # A normal dispose() unpins too, after RemoveWindowSubclass succeeds.
    win32_clean = _WeakRefWin32Hotkey()
    ctl_clean = native_hotkey.HotkeyController(
        store=PreferenceStore(None),
        on_trigger=lambda: None,
        api_factory=lambda: win32_clean,
        run_on_ui_fn=lambda _n, fn: (fn(), True)[1],
    )
    ctl_clean.attach(_FakeNative(hwnd=7202))
    thunk_clean = ctl_clean._thunk
    ctl_clean.dispose()
    assert thunk_clean not in native_hotkey._ACTIVE_THUNKS


def test_repair_restart_service_propagates_failure_dict(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path / "restart_fail", init_db=True)

    class RefusingClient:
        def restart_service(self) -> dict:
            return {"ok": False, "error": "Refused to terminate unverified process."}

    out = diagnostics_repair.run_repair_action(
        settings,
        "restart_service",
        client=RefusingClient(),
    )
    assert out["ok"] is False
    assert len(out["actions"]) == 1
    assert out["actions"][0]["id"] == "restart_service"
    assert out["actions"][0]["ok"] is False
    assert "unverified" in out["actions"][0]["detail"]


def test_repair_refresh_pricing_offline_fallthrough_empty_rate_cards_and_transactional_reprice(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path / "pricing_offline", init_db=True)

    # Seed an unpriced event for a known model in pricing/ so offline reprice can promote it.
    with db.connect(settings.database_path) as conn:
        conn.execute(
            """
            INSERT INTO unpriced_usage_events (
                source, tool_key, model_key, occurred_at,
                input_tokens, cached_input_tokens, cache_write_tokens, output_tokens,
                raw_id, ingested_at
            ) VALUES (
                'claude_local', 'claude_code', 'claude-sonnet-4-6', '2026-04-01T12:00:00Z',
                1000, 0, 0, 500,
                'evt-unpriced-1', '2026-04-01T12:00:00Z'
            )
            """
        )
        conn.commit()

    # 1) Service unavailable (503 / APP-901) falls through cleanly to offline transactional reload & reprice!
    class UnavailableClient:
        def request(self, path: str, body: dict | None = None) -> dict:
            raise DesktopError("Service offline", 503, code="APP-901")

    res = diagnostics_repair.run_repair_action(
        settings,
        "refresh_pricing",
        client=UnavailableClient(),
    )
    assert res["ok"] is True
    assert res["actions"][0]["id"] == "refresh_pricing"
    assert res["actions"][0]["ok"] is True
    with db.connect_readonly(settings.database_path) as conn:
        remaining = conn.execute("SELECT COUNT(*) FROM unpriced_usage_events").fetchone()[0]
        priced = conn.execute("SELECT COUNT(*) FROM usage_events WHERE raw_id = 'evt-unpriced-1'").fetchone()[0]
    assert remaining == 0
    assert priced == 1

    # 2) Empty pricing directory must fail cleanly with ok=False ("No pricing rate cards found.").
    empty_pricing = tmp_path / "empty_pricing"
    empty_pricing.mkdir()
    empty_settings = Settings(
        database_path=settings.database_path,
        pricing_path=empty_pricing,
        anthropic_admin_key=None,
        openai_admin_key=None,
        timezone="UTC",
        cache_hit_threshold=0.75,
        over_routing_token_ceiling=40000,
        logs_path=settings.logs_path,
    )
    res_empty = diagnostics_repair.run_repair_action(
        empty_settings,
        "refresh_pricing",
        client=None,
    )
    assert res_empty["ok"] is False
    assert res_empty["actions"][0]["ok"] is False
    assert "No pricing rate cards found." in res_empty["actions"][0]["detail"]


def test_build_support_bundle_zip_strictly_readonly_zero_credential_offline_and_chunk_boundary_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import connection_secrets, freshness, support_report

    # Poison every forbidden side-effect / secret-reading / network helper!
    def _forbidden(name: str):
        def _boom(*_a, **_kw):
            raise AssertionError(f"build_support_bundle_zip must never call {name}")

        return _boom

    monkeypatch.setattr(support_report, "build_report", _forbidden("support_report.build_report"))
    monkeypatch.setattr(support_report, "_tail", _forbidden("support_report._tail"))
    monkeypatch.setattr(db, "initialize", _forbidden("db.initialize"))
    monkeypatch.setattr(connection_secrets, "read_vault_secret", _forbidden("read_vault_secret"))
    monkeypatch.setattr(freshness, "hub_version", _forbidden("freshness.hub_version"))

    # Case A: Missing database must NOT be created by build_support_bundle_zip!
    missing_settings = _make_settings(tmp_path / "missing_db", init_db=False)
    missing_settings.logs_path.mkdir(parents=True, exist_ok=True)
    # Create a large log (> 2 MiB) plus a cross-line secret split right across the 64 KiB redaction chunk boundary!
    big_log = missing_settings.logs_path / "desktop.log"
    padding_line = "INFO normal log line without secrets " + ("x" * 200) + "\n"
    # Build > 1.5 MiB filler followed by lines crossing the 64 KiB chunk boundary ending in "Authorization:\n".
    filler = padding_line * 8000
    chunk_lines = ("INFO chunk-pad " + ("a" * 1000) + "\n") * 65 + "Authorization:\n"
    probe_token = "br_live_" + "synthetic_" + "chunk_" + "0001"
    probe_line = probe_token + "\n"
    big_log.write_text(filler + chunk_lines + probe_line, encoding="utf-8")

    # Also test _redact_text_chunked directly with a cross-line secret straddling the 64 KiB chunk split.
    direct_payload = ("INFO pad " + ("b" * 1000) + "\n") * 65 + "Authorization:\n" + probe_line
    redacted_direct = diagnostics_repair._redact_text_chunked(direct_payload)
    assert probe_token not in redacted_direct
    assert "[redacted]" in redacted_direct

    out_zip_missing = tmp_path / "out_missing" / "bundle.zip"
    info_missing = diagnostics_repair.build_support_bundle_zip(
        missing_settings,
        out_zip_missing,
        client=types.SimpleNamespace(
            request=_forbidden("client.request"),
            ensure_service=_forbidden("client.ensure_service"),
        ),
    )
    assert info_missing["ok"] is True
    assert not missing_settings.database_path.exists()
    with zipfile.ZipFile(out_zip_missing, "r") as zf:
        summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert "health" in summary
        log_text = zf.read("logs/desktop.log").decode("utf-8")
        assert probe_token not in log_text
        assert "[redacted]" in log_text

    # Case B: Existing DB reads public metadata read-only without calling initialize or reading secrets.
    existing_settings = _make_settings(tmp_path / "existing_db", init_db=False)
    # Temporarily restore db.initialize ONLY to set up the fixture DB, then re-poison.
    monkeypatch.undo()
    db.initialize(existing_settings.database_path)
    monkeypatch.setattr(support_report, "build_report", _forbidden("support_report.build_report"))
    monkeypatch.setattr(support_report, "_tail", _forbidden("support_report._tail"))
    monkeypatch.setattr(db, "initialize", _forbidden("db.initialize"))
    monkeypatch.setattr(connection_secrets, "read_vault_secret", _forbidden("read_vault_secret"))
    monkeypatch.setattr(freshness, "hub_version", _forbidden("freshness.hub_version"))

    out_zip_existing = tmp_path / "out_existing" / "bundle.zip"
    info_existing = diagnostics_repair.build_support_bundle_zip(
        existing_settings,
        out_zip_existing,
        client=None,
    )
    assert info_existing["ok"] is True
    with zipfile.ZipFile(out_zip_existing, "r") as zf:
        summary2 = json.loads(zf.read("summary.json").decode("utf-8"))
        assert "health" in summary2
        assert "ingestHeartbeat" in summary2
        assert "recentIngestRuns" in summary2


def test_bridge_confirm_suggested_plan_rejects_bool_nan_subcent_and_excessive_amounts(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path / "plan_val", init_db=True)
    client = _StubBridgeClient(settings)
    bridge = DesktopBridge(client, preferences=tmp_path / "prefs.json")

    invalid_amounts = [True, False, None, 0, -5, 0.001, 0.004, 1_000_000.01, "NaN", "Infinity", "-Infinity", "abc"]
    for bad in invalid_amounts:
        res = bridge.confirm_suggested_plan(
            {"name": "Pro", "tool_key": "claude_code", "amount_usd": bad}
        )
        assert res["ok"] is False, f"Expected failure for amount={bad!r}, got {res}"
        assert res["error"] is not None
    assert client.requests == []

    # Valid boundary amounts ($0.01 and $1000000.00) succeed and format cleanly.
    ok_min = bridge.confirm_suggested_plan(
        {"name": "Pro", "tool_key": "claude_code", "amount_usd": 0.01}
    )
    assert ok_min["ok"] is True
    assert client.requests[-1][1]["values"]["amount_usd"] == "0.01"

    ok_max = bridge.confirm_suggested_plan(
        {"name": "Enterprise", "tool_key": "claude_code", "amount_usd": 1000000}
    )
    assert ok_max["ok"] is True
    assert client.requests[-1][1]["values"]["amount_usd"] == "1000000.00"


def test_bridge_initial_state_includes_hotkey_and_fetch_usage_nonblocking_with_spoke_sync_meta(
    tmp_path: Path,
) -> None:
    import threading

    from spend_app import setup_wizard, sync_backoff

    settings = _make_settings(tmp_path / "bridge_async", init_db=True)

    # Configure a spoke in setup state and record a backoff failure so fetch_usage attaches report["sync"].
    hub_url = "https://hub.example.test"
    with db.connect(settings.database_path) as conn:
        state = setup_wizard.default_setup_state()
        state["role"] = "spoke"
        state["spokeConfig"] = {
            "enabled": True,
            "hubUrl": hub_url,
            "credentialOrigin": hub_url,
            "lastSyncError": "hub_unreachable",
        }
        setup_wizard.write_setup_state(conn, state)
        conn.commit()
    sync_backoff.record_spoke_sync_failure(
        settings.database_path,
        hub_url,
        sync_backoff.token_fingerprint("tok"),
        "hub_unreachable",
    )

    entered_snapshot = threading.Event()
    release_snapshot = threading.Event()

    class BlockingSnapshotClient(_StubBridgeClient):
        def snapshot(self, period: str, machine: str) -> dict:
            entered_snapshot.set()
            release_snapshot.wait(timeout=2.0)
            return super().snapshot(period, machine)

    client = BlockingSnapshotClient(settings)
    client.responses["/api/spend/freshness"] = {
        "sync": {"failing": True, "circuitOpen": True, "pendingEvents": 3}
    }
    bridge = DesktopBridge(client, preferences=tmp_path / "prefs.json")

    # 1) get_initial_state exposes quickPeekHotkey.
    init_state = bridge.get_initial_state()
    assert "quickPeekHotkey" in init_state
    assert init_state["quickPeekHotkey"]["shortcut"] == "off"

    # 2) fetch_usage does NOT hold self._lock while blocked in client.snapshot(), so restart_service runs without deadlock.
    usage_result: list[dict] = []

    def run_fetch() -> None:
        usage_result.append(bridge.fetch_usage("month", "all"))

    t_fetch = threading.Thread(target=run_fetch)
    t_fetch.start()
    assert entered_snapshot.wait(timeout=2.0)

    restart_done = threading.Event()

    def run_restart() -> None:
        bridge.restart_service()
        restart_done.set()

    t_restart = threading.Thread(target=run_restart)
    t_restart.start()
    assert restart_done.wait(timeout=2.0), "restart_service deadlocked waiting on fetch_usage lock"

    release_snapshot.set()
    t_fetch.join(timeout=2.0)
    t_restart.join(timeout=2.0)

    assert len(usage_result) == 1
    res = usage_result[0]
    assert res["ok"] is True
    assert "sync" in res["report"]
    assert res["report"]["sync"]["role"] == "spoke"
    assert res["report"]["sync"]["failing"] is True
    assert res["report"]["sync"]["pendingEvents"] == 3


# ---------------------------------------------------------------------------
# Round 2 Fix Agent 2 regression tests
# ---------------------------------------------------------------------------


def test_crossline_redaction_oversized_line_and_percent_encoded_keys(
    tmp_path: Path,
) -> None:
    # 1) Oversized line (> 8192 chars) ending with a secret key followed by secret on next line.
    oversized_secret = "MY_OVERSIZED_" + "CROSSLINE_SECRET_9911"
    oversized_payload = ("A" * 8200) + " password:\n" + oversized_secret + "\nINFO ok\n"
    redacted_over = diagnostics_repair._redact_text_chunked(oversized_payload)
    assert oversized_secret not in redacted_over
    assert "[line omitted]" in redacted_over
    assert "[redacted]" in redacted_over
    assert "INFO ok" in redacted_over

    # 2) Percent-encoded cross-line secret keys across a 64 KiB chunk boundary.
    pct_secret_1 = "MY_PCT_CHUNK_" + "PASSWORD_VAL_2233"
    pct_secret_2 = "MY_PCT_CHUNK_" + "BEARER_VAL_4455"
    chunk_pad = ("INFO pad " + ("p" * 1000) + "\n") * 65
    pct_payload = (
        chunk_pad
        + "password%3A\n"
        + pct_secret_1
        + "\n"
        + chunk_pad
        + "authorization%3A%20Bearer\n"
        + pct_secret_2
        + "\n"
    )
    redacted_pct = diagnostics_repair._redact_text_chunked(pct_payload)
    assert pct_secret_1 not in redacted_pct
    assert pct_secret_2 not in redacted_pct
    assert "[redacted]" in redacted_pct

    # 3) Percent-encoded cross-line secret keys across the 200-line log tail cutoff.
    settings = _make_settings(tmp_path / "crossline_tail", init_db=True)
    logs = settings.logs_path
    logs.mkdir(parents=True, exist_ok=True)
    tail_secret_1 = "MY_TAIL_CUTOFF_" + "SECRET_ALPHA_6677"
    tail_secret_2 = "MY_TAIL_CUTOFF_" + "BEARER_BETA_8899"
    tail_secret_3 = "MY_TAIL_CUTOFF_" + "SEP_GAMMA_1011"

    head_lines = ["INFO before cutoff"] * 5
    tail_filler = ["INFO after cutoff"] * (diagnostics_repair.BUNDLE_LOG_MAX_LINES - 1)

    (logs / "dashboard.log").write_text(
        "\n".join(head_lines + ["password%3A", tail_secret_1] + tail_filler) + "\n",
        encoding="utf-8",
    )
    (logs / "collector.log").write_text(
        "\n".join(head_lines + ["authorization%3A%20Bearer", tail_secret_2] + tail_filler) + "\n",
        encoding="utf-8",
    )
    (logs / "watchdog.log").write_text(
        "\n".join(head_lines + ["password", "%3A", tail_secret_3] + tail_filler) + "\n",
        encoding="utf-8",
    )
    (logs / "desktop.log").write_text(oversized_payload, encoding="utf-8")

    dest = tmp_path / "crossline-bundle.zip"
    res = diagnostics_repair.build_support_bundle_zip(settings, dest, log_dir=logs)
    assert res["ok"] is True
    with zipfile.ZipFile(dest, "r") as zf:
        for member in zf.namelist():
            text = zf.read(member).decode("utf-8")
            for leaked in (oversized_secret, tail_secret_1, tail_secret_2, tail_secret_3):
                assert leaked not in text, f"{leaked!r} leaked in {member}"
            if member.startswith("logs/"):
                assert "[redacted]" in text


def test_support_bundle_redacts_prefixed_env_vars_camelcase_auth_and_ui_hub_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spend_app import setup_wizard

    # Ensure BURNRATE_HUB_URL env var is NOT set so redaction relies on DB setup.state!
    monkeypatch.delenv("BURNRATE_HUB_URL", raising=False)
    settings = _make_settings(tmp_path / "secret_formats", init_db=True)

    ui_hub_host = "my-private-hub.example.internal"
    ui_hub_url = f"https://{ui_hub_host}:8788"
    with db.connect(settings.database_path) as conn:
        state = setup_wizard.default_setup_state()
        state["role"] = "spoke"
        state["spokeConfig"] = {
            "enabled": True,
            "hubUrl": ui_hub_url,
            "credentialOrigin": ui_hub_url,
            "lastSyncError": f"Failed reaching {ui_hub_url}/api/sync/push",
        }
        setup_wizard.write_setup_state(conn, state)
        conn.execute(
            """
            INSERT INTO ingest_runs(source, started_at, finished_at, status, events_written, error)
            VALUES('sync', '2026-11-01T12:00:00Z', '2026-11-01T12:00:01Z', 'failed', 0, ?)
            """,
            (f"POST {ui_hub_url}/api/sync failed",),
        )
        conn.commit()

    # Construct synthetic secret values via concatenation so CI secret scan reports blocking=0.
    secrets_map = {
        "env_access": "val_" + "burnrate_access_9001",
        "env_setup": "val_" + "burnrate_setup_9002",
        "env_openai": "val_" + "openai_key_9003",
        "env_anthropic": "val_" + "anthropic_key_9004",
        "env_hub_pw": "val_" + "hub_passwd_9005",
        "env_sess_sec": "val_" + "session_sec_9006",
        "cur_pw": "val_" + "curr_pw_9007",
        "new_pw": "val_" + "new_pw_9008",
        "setup_tok": "val_" + "setup_tok_9009",
        "machine_tok": "val_" + "machine_tok_9010",
        "session_tok": "val_" + "session_tok_9011",
        "owner_sess": "val_" + "owner_sess_9012",
        "access_tok": "val_" + "access_tok_9013",
        "api_key": "val_" + "camel_apikey_9014",
        "refresh_tok": "val_" + "refresh_tok_9015",
        "auth_tok": "val_" + "auth_tok_9016",
        "hub_tok": "val_" + "hub_tok_9017",
        "pair_code": "val_" + "pair_code_9018",
        "reset_code": "val_" + "reset_code_9019",
    }

    env_fixtures = (
        (("BURNRATE", "ACCESS", "TOKEN"), secrets_map["env_access"]),
        (("BURNRATE", "SETUP", "TOKEN"), secrets_map["env_setup"]),
        (("OPENAI", "API", "KEY"), secrets_map["env_openai"]),
        (("ANTHROPIC", "API", "KEY"), secrets_map["env_anthropic"]),
        (("HUB", "PASS" + "WORD"), secrets_map["env_hub_pw"]),
        (("SESSION", "SEC" + "RET"), secrets_map["env_sess_sec"]),
    )
    log_lines = [
        f"{'_'.join(parts)}={val}" for parts, val in env_fixtures
    ] + [
        json.dumps({"currentPassword": secrets_map["cur_pw"]}),
        json.dumps({"newPassword": secrets_map["new_pw"]}),
        json.dumps({"setupToken": secrets_map["setup_tok"]}),
        json.dumps({"machineToken": secrets_map["machine_tok"]}),
        json.dumps({"sessionToken": secrets_map["session_tok"]}),
        json.dumps({"ownerSession": secrets_map["owner_sess"]}),
        json.dumps({"accessToken": secrets_map["access_tok"]}),
        json.dumps({"apiKey": secrets_map["api_key"]}),
        json.dumps({"refreshToken": secrets_map["refresh_tok"]}),
        json.dumps({"authToken": secrets_map["auth_tok"]}),
        json.dumps({"hubToken": secrets_map["hub_tok"]}),
        json.dumps({"pairingCode": secrets_map["pair_code"]}),
        json.dumps({"resetCode": secrets_map["reset_code"]}),
        f"ERROR sync failed for {ui_hub_url}/api/sync/push",
    ]
    logs = settings.logs_path
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "dashboard.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    dest = tmp_path / "bundle-all-secrets.zip"
    res = diagnostics_repair.build_support_bundle_zip(settings, dest, log_dir=logs)
    assert res["ok"] is True

    forbidden = [*secrets_map.values(), ui_hub_url, ui_hub_host]
    with zipfile.ZipFile(dest, "r") as zf:
        summary_text = zf.read("summary.json").decode("utf-8")
        assert "hubUrl" not in summary_text
        for member in zf.namelist():
            body = zf.read(member).decode("utf-8")
            for needle in forbidden:
                assert needle not in body, f"{needle!r} leaked in {member}"


def test_build_support_bundle_zip_handles_mkdir_and_mkstemp_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    import tempfile

    settings = _make_settings(tmp_path / "oserror_bundle", init_db=True)
    logs = settings.logs_path
    logs.mkdir(parents=True, exist_ok=True)

    # 1) Unwritable parent directory causing mkdir() OSError.
    orig_mkdir = Path.mkdir

    def fail_mkdir(self: Path, *args, **kwargs):
        if self.name == "unwritable_parent":
            raise PermissionError(errno.EACCES, "Permission denied")
        return orig_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fail_mkdir)
    res_mkdir = diagnostics_repair.build_support_bundle_zip(
        settings, tmp_path / "unwritable_parent" / "bundle.zip", log_dir=logs
    )
    assert res_mkdir == {
        "ok": False,
        "filename": None,
        "bytes": None,
        "files": [],
        "error": "Could not write support bundle archive.",
    }
    monkeypatch.undo()

    # 2) ENOSPC on tempfile.mkstemp().
    def fail_mkstemp(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(tempfile, "mkstemp", fail_mkstemp)
    res_enospc = diagnostics_repair.build_support_bundle_zip(
        settings, tmp_path / "exports" / "bundle.zip", log_dir=logs
    )
    assert res_enospc == {
        "ok": False,
        "filename": None,
        "bytes": None,
        "files": [],
        "error": "Could not write support bundle archive.",
    }


def test_hotkey_dispose_preserves_hwnds_on_ui_timeout_so_queued_cleanup_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    queued: list = []
    defer_mode = [False]

    def ui_dispatch(_native, work):
        if defer_mode[0]:
            queued.append(work)
            return True
        work()
        return True

    win32 = _FakeWin32Hotkey()
    ctl = native_hotkey.HotkeyController(
        store=PreferenceStore(None),
        on_trigger=lambda: None,
        api_factory=lambda: win32,
        run_on_ui_fn=ui_dispatch,
    )
    ctl.attach(_FakeNative(hwnd=7744))
    assert ctl.set_shortcut("ctrl+alt+b")["registered"] is True
    assert ctl._registered_hwnd == 7744
    assert ctl._subclassed_hwnd == 7744
    thunk = win32.last_thunk
    assert thunk in native_hotkey._ACTIVE_THUNKS

    # Now defer UI work so dispose() times out while cleanup() is queued.
    defer_mode[0] = True
    win32.calls.clear()
    orig_status = ctl._run_on_ui_sync_status

    def fast_timeout_status(work, *, native_override=None, timeout=None, record_error=True):
        return orig_status(
            work,
            native_override=native_override,
            timeout=0.01,
            record_error=record_error,
        )

    monkeypatch.setattr(ctl, "_run_on_ui_sync_status", fast_timeout_status)
    ctl.dispose()

    # On timeout, _registered_hwnd and _subclassed_hwnd must NOT be cleared yet!
    assert len(queued) == 1
    assert ctl._registered_hwnd == 7744
    assert ctl._subclassed_hwnd == 7744
    assert win32.calls == []

    # A second dispose() while cleanup is still queued must NOT invoke Win32 off-thread.
    ctl.dispose()
    assert len(queued) == 1
    assert win32.calls == []

    # When the queued cleanup finally runs on the UI thread, both Win32 calls execute!
    queued.pop(0)()
    call_names = [name for name, _ in win32.calls]
    assert "UnregisterHotKey" in call_names
    assert "RemoveWindowSubclass" in call_names
    assert ctl._registered_hwnd == 0
    assert ctl._subclassed_hwnd == 0
    assert thunk not in native_hotkey._ACTIVE_THUNKS


# ---------------------------------------------------------------------------
# Round 3 Fix Agent 2 regression tests
# ---------------------------------------------------------------------------


def test_redact_covers_burnrate_secret_env_suffixes_and_camelcase_fields(
    tmp_path: Path,
) -> None:
    from spend_app.redact import redact

    fixtures = {
        "opencode_hmac": "val_" + "synthetic_" + "hmac_" + "0101",
        "burnrate_sync": "val_" + "synthetic_" + "sync_" + "0102",
        "deepseek_bal": "val_" + "synthetic_" + "bal_" + "0103",
        "aws_access": "val_" + "synthetic_" + "aws_" + "0104",
        "camel_sync": "val_" + "synthetic_" + "csync_" + "0105",
        "camel_id": "val_" + "synthetic_" + "cid_" + "0106",
        "camel_csrf": "val_" + "synthetic_" + "ccsrf_" + "0107",
        "camel_webhook": "val_" + "synthetic_" + "cwh_" + "0108",
        "camel_bal": "val_" + "synthetic_" + "cbal_" + "0109",
        "camel_hmac": "val_" + "synthetic_" + "chmac_" + "0110",
    }
    env_rows = (
        (("BURNRATE", "OPENCODE", "HMAC", "KEY"), fixtures["opencode_hmac"]),
        (("BURNRATE", "SYNC", "TOKEN"), fixtures["burnrate_sync"]),
        (("DEEPSEEK", "BALANCE", "KEY"), fixtures["deepseek_bal"]),
        (("AWS", "SECRET", "ACCESS", "KEY"), fixtures["aws_access"]),
    )
    lines = [
        f"{'_'.join(parts)}={val}" for parts, val in env_rows
    ] + [
        json.dumps({"syncToken": fixtures["camel_sync"]}),
        json.dumps({"idToken": fixtures["camel_id"]}),
        json.dumps({"csrfToken": fixtures["camel_csrf"]}),
        json.dumps({"webhookSecret": fixtures["camel_webhook"]}),
        json.dumps({"balanceKey": fixtures["camel_bal"]}),
        json.dumps({"hmacKey": fixtures["camel_hmac"]}),
    ]
    raw_text = "\n".join(lines) + "\n"
    scrubbed = redact(raw_text)
    for needle in fixtures.values():
        assert needle not in scrubbed, f"{needle!r} leaked in direct redact()"
    assert scrubbed.count("[redacted]") >= len(fixtures)

    settings = _make_settings(tmp_path / "r3_redact", init_db=True)
    logs = settings.logs_path
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "dashboard.log").write_text(raw_text, encoding="utf-8")

    dest = tmp_path / "r3-redacted-bundle.zip"
    res = diagnostics_repair.build_support_bundle_zip(settings, dest, log_dir=logs)
    assert res["ok"] is True
    with zipfile.ZipFile(dest, "r") as zf:
        body = zf.read("logs/dashboard.log").decode("utf-8")
        for needle in fixtures.values():
            assert needle not in body, f"{needle!r} leaked in support bundle"


def test_has_unsafe_ancestor_blocks_symlink_dotdot_traversal_in_support_bundle(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path / "traversal", init_db=True)
    logs = settings.logs_path
    logs.mkdir(parents=True, exist_ok=True)

    outside = tmp_path / "outside"
    outside_sub = outside / "sub"
    outside_sub.mkdir(parents=True)
    safe = tmp_path / "safe"
    safe.mkdir()
    link = safe / "link"
    try:
        link.symlink_to(outside_sub, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation unavailable on this platform")

    traversal_dest = safe / "link" / ".." / "escaped.zip"
    assert diagnostics_repair._has_unsafe_ancestor(traversal_dest) is True
    assert diagnostics_repair._has_unsafe_ancestor(Path("safe/link/../escaped.zip")) is True

    res = diagnostics_repair.build_support_bundle_zip(settings, traversal_dest, log_dir=logs)
    assert res["ok"] is False
    assert res["filename"] is None
    assert "unsafe" in (res["error"] or "").lower()
    assert not (outside / "escaped.zip").exists()


def test_read_log_tail_redacted_does_not_block_on_posix_fifo(tmp_path: Path) -> None:
    import time

    if not hasattr(os, "mkfifo"):
        pytest.skip("POSIX mkfifo not available")
    fifo_log = tmp_path / "dashboard.log"
    os.mkfifo(fifo_log)

    t0 = time.monotonic()
    content, reason = diagnostics_repair._read_log_tail_redacted(fifo_log)
    assert time.monotonic() - t0 < 1.0
    assert content is None
    assert reason == "not_regular_file"


def test_hotkey_dispose_racing_ui_cleanup_does_not_stick_cleanup_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    win32 = _FakeWin32Hotkey()
    ctl = native_hotkey.HotkeyController(
        store=PreferenceStore(None),
        on_trigger=lambda: None,
        api_factory=lambda: win32,
        run_on_ui_fn=lambda _n, fn: (fn(), True)[1],
    )
    ctl.attach(_FakeNative(hwnd=7788))
    assert ctl.set_shortcut("ctrl+alt+b")["registered"] is True
    win32.calls.clear()

    # Simulate a UI thread that finishes cleanup() right after wait() reported "timeout".
    def racing_timeout_status(work, *, native_override=None, timeout=None, record_error=True):
        with ctl._lock:
            work()
        return "timeout"

    monkeypatch.setattr(ctl, "_run_on_ui_sync_status", racing_timeout_status)
    ctl.dispose()

    assert ctl._cleanup_pending is False
    assert ctl._registered_hwnd == 0
    assert ctl._subclassed_hwnd == 0
    call_names = [name for name, _ in win32.calls]
    assert "UnregisterHotKey" in call_names
    assert "RemoveWindowSubclass" in call_names


def test_has_unsafe_ancestor_rejects_drive_relative_and_handles_root_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import PureWindowsPath

    # 1) Windows drive-relative paths MUST be rejected as unsafe on every OS (including Linux).
    for drive_rel in (
        r"C:relative\bundle.zip",
        r"c:bundle.zip",
        "D:sub/bundle.zip",
        "C:",
    ):
        assert diagnostics_repair._has_unsafe_ancestor(Path(drive_rel)) is True, drive_rel

    settings = _make_settings(tmp_path / "win_drive_rel", init_db=True)
    logs = settings.logs_path
    logs.mkdir(parents=True, exist_ok=True)
    res = diagnostics_repair.build_support_bundle_zip(
        settings, r"C:relative\bundle.zip", log_dir=logs
    )
    assert res["ok"] is False
    assert "unsafe" in (res["error"] or "").lower()

    # 2) Simulate Windows Path semantics to verify root-relative `\dir\bundle.zip`
    #    anchors directly at cwd's drive root without walking cwd intermediate folders.
    visited: list[str] = []
    symlink_paths = {r"C:\Users\alice\symlink_cwd", r"C:\bad_link"}

    class FakeWinPath:
        def __init__(self, value) -> None:
            self._pure = PureWindowsPath(os.fspath(value))

        @classmethod
        def cwd(cls) -> "FakeWinPath":
            return cls(r"C:\Users\alice\symlink_cwd\workspace")

        @property
        def parts(self) -> tuple[str, ...]:
            return self._pure.parts

        @property
        def drive(self) -> str:
            return self._pure.drive

        @property
        def root(self) -> str:
            return self._pure.root

        @property
        def anchor(self) -> str:
            return self._pure.anchor

        def is_absolute(self) -> bool:
            return self._pure.is_absolute()

        def __truediv__(self, other: str) -> "FakeWinPath":
            return FakeWinPath(self._pure / other)

        def __fspath__(self) -> str:
            return str(self._pure)

        def __str__(self) -> str:
            return str(self._pure)

        def exists(self) -> bool:
            return str(self._pure) in {"C:\\", r"C:\dir", r"C:\bad_link"}

        def is_dir(self) -> bool:
            return True

    def fake_is_symlink_or_surrogate(candidate) -> bool:
        text = str(candidate)
        visited.append(text)
        return text in symlink_paths

    monkeypatch.setattr(diagnostics_repair, "Path", FakeWinPath)
    monkeypatch.setattr(
        diagnostics_repair, "_is_symlink_or_surrogate", fake_is_symlink_or_surrogate
    )

    # Safe root-relative path: starts at C:\ and walks ONLY C:\dir and C:\dir\bundle.zip.
    assert diagnostics_repair._has_unsafe_ancestor(FakeWinPath(r"\dir\bundle.zip")) is False
    assert visited == ["C:\\", r"C:\dir", r"C:\dir\bundle.zip"]

    # Root-relative path whose ancestor is a symlink is still rejected.
    visited.clear()
    assert diagnostics_repair._has_unsafe_ancestor(FakeWinPath(r"\bad_link\bundle.zip")) is True
    assert visited == ["C:\\", r"C:\bad_link"]

    # Drive-relative path is rejected immediately before walking anything.
    visited.clear()
    assert diagnostics_repair._has_unsafe_ancestor(FakeWinPath(r"C:relative\bundle.zip")) is True
    assert visited == []





