"""Provider-connection audit gates (see docs/PROVIDER_CONNECTIONS.md).

Every provider reader must persist what the source reports (no invented
allowances), refresh as soon as its cadence allows, and never call an external
endpoint more often than its cache window; the Traycer CLI path must not be
spawned on every poll while Traycer is unavailable.
"""

from __future__ import annotations
import os

from pathlib import Path
from types import SimpleNamespace


import spend_app.limits as limits
from spend_app.config import ACTIVITY_POLL_SECONDS, QUOTA_POLL_SECONDS
from spend_app.db import initialize
from spend_app.quotas import default_quota_collectors


def test_traycer_profile_breaker_skips_the_cli_after_a_failure(tmp_path: Path, monkeypatch) -> None:
    limits.reset_traycer_profile_breaker()
    executable = tmp_path / ".traycer" / "cli" / "bin" / ("traycer.exe" if os.name == "nt" else "traycer")
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    monkeypatch.setattr("spend_app.limits.Path.home", lambda: tmp_path)
    monkeypatch.setattr("spend_app.limits._traycer_sender", lambda: ("epic-1", "sender-1"))
    calls = []

    def failing_run(command, **_kwargs):
        calls.append(command[-3])
        return SimpleNamespace(stdout='{"type":"result","status":"error"}\n')

    monkeypatch.setattr("spend_app.limits.subprocess.run", failing_run)
    clock = {"now": 1000.0}
    monkeypatch.setattr("spend_app.limits.time.monotonic", lambda: clock["now"])

    for _ in range(2):
        try:
            limits._traycer_profile_rate_limits("grok")
        except RuntimeError:
            pass
    try:
        limits._traycer_profile_rate_limits("claude")
    except RuntimeError as exc:
        assert "paused" in str(exc)
    assert calls == ["grok"], "after one failure the CLI is not spawned again"
    clock["now"] += limits.TRAYCER_PROFILE_RETRY_SECONDS + 1
    try:
        limits._traycer_profile_rate_limits("grok")
    except RuntimeError:
        pass
    assert calls == ["grok", "grok"], "the path is retried once the pause expires"
    limits.reset_traycer_profile_breaker()


def test_grok_and_claude_collectors_fall_through_immediately_while_paused(monkeypatch) -> None:
    limits.reset_traycer_profile_breaker()
    clock = {"now": 5000.0}
    monkeypatch.setattr("spend_app.limits.time.monotonic", lambda: clock["now"])
    with limits._TRAYCER_PROFILE_LOCK:
        limits._TRAYCER_PROFILE_BREAKER["until"] = clock["now"] + 600

    def must_not_run(*_args, **_kwargs):
        raise AssertionError("CLI spawned while the breaker is open")

    monkeypatch.setattr("spend_app.limits.subprocess.run", must_not_run)
    monkeypatch.setattr(
        "spend_app.limits._claude_desktop_limits_uncached",
        lambda: (_ for _ in ()).throw(RuntimeError("desktop unavailable")),
    )
    grok = limits._grok_limits_uncached(Path("Z:/no-such-grok-log.jsonl"))
    assert grok["status"] == "error"
    assert "retried every 15 minutes" in grok["detail"]
    import spend_app.quotas as quotas
    limits._CACHE.pop("claude_quota_poll", None)
    monkeypatch.setattr(
        "spend_app.quotas._claude_desktop_limits_uncached",
        lambda: (_ for _ in ()).throw(RuntimeError("desktop unavailable")),
    )
    monkeypatch.setattr(
        "spend_app.quotas._claude_limits_uncached",
        lambda: {
            "key": "claude-code",
            "status": "exact",
            "windows": [{"key": "5h", "usedPct": 12.0}, {"key": "weekly", "usedPct": 24.0}],
        },
    )
    samples = quotas._claude_quota_collector()
    assert [(s.limit_key, s.unit, s.pct, s.source) for s in samples] == [
        ("5h", "pct", 12.0, "claude_code_cache"),
        ("weekly", "pct", 24.0, "claude_code_cache"),
    ]
    limits._CACHE.pop("claude_quota_poll", None)
    limits.reset_traycer_profile_breaker()


def test_external_quota_endpoints_are_called_at_most_once_per_cache_window(tmp_path: Path, monkeypatch) -> None:
    limits._CACHE.clear()
    clock = {"now": 5000.0}
    monkeypatch.setattr("spend_app.limits.time.monotonic", lambda: clock["now"])
    counts = {"claude": 0, "zai": 0, "codex": 0}

    def counting(name, payload):
        def loader():
            counts[name] += 1
            return payload
        return loader

    exact = {"status": "exact", "windows": []}
    monkeypatch.setattr(
        "spend_app.quotas._claude_desktop_limits_uncached",
        lambda: (_ for _ in ()).throw(RuntimeError("desktop unavailable")),
    )
    # quotas.py binds the readers by name at import time, so the seams live there.
    monkeypatch.setattr("spend_app.quotas._claude_limits_uncached", counting("claude", exact))
    monkeypatch.setattr("spend_app.quotas._traycer_profile_rate_limits", lambda _h: (_ for _ in ()).throw(RuntimeError("paused")))
    monkeypatch.setattr("spend_app.quotas._zai_limits_uncached", counting("zai", exact))
    monkeypatch.setattr("spend_app.quotas._muse_limits_uncached", lambda: exact)
    monkeypatch.setattr("spend_app.quotas._codex_limits", counting("codex", {"status": "unavailable", "detail": "none", "windows": []}))
    database = tmp_path / "spend.db"
    initialize(database)
    collectors = default_quota_collectors(database)
    for _ in range(3):
        for collector in collectors.values():
            list(collector())
    assert counts == {"claude": 1, "zai": 1, "codex": 1}, "three polls inside the cache windows hit each source once"
    limits._CACHE.clear()


def test_poll_cadences_match_the_documented_rate_table() -> None:
    from spend_app.quotas import LANE_CADENCE, QUOTA_ACTIVITY_WINDOW_SECONDS

    assert QUOTA_POLL_SECONDS == 15
    assert ACTIVITY_POLL_SECONDS == 4
    assert QUOTA_ACTIVITY_WINDOW_SECONDS == 300
    # (active, idle) seconds; external lanes never exceed 120 calls per hour.
    assert LANE_CADENCE == {
        "codex": (15, 15),
        "openrouter": (60, 300),
        "deepseek": (60, 300),
        "claude-code": (90, 300),
        "opencode": (30, 300),
        "muse": (30, 300),
        "opencode-go": (30, 300),
        "grok": (30, 300),
        "antigravity": (300, 300),
    }
    for provider, (active, idle) in LANE_CADENCE.items():
        if provider == "codex":
            continue
        assert 3600 / active <= 120, provider
        assert 3600 / idle <= 12, provider


def test_undocumented_interfaces_are_labeled_experimental() -> None:
    from spend_app.adapters import antigravity_local, traycer_local

    assert "experimental" in (antigravity_local.__doc__ or "").lower()
    assert "grpc-web" in (antigravity_local.__doc__ or "").lower()
    assert "experimental" in (traycer_local.__doc__ or "").lower()
    assert "profile-rate-limits" in (traycer_local.__doc__ or "")
    assert "agent list" in (traycer_local.__doc__ or "")
    assert "experimental" in (limits.__doc__ or "").lower()
    assert "never fetched with Claude's sign-in" in " ".join((limits.__doc__ or "").split())


