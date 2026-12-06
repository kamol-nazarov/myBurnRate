"""A second Claude Code account (``~/.claude-<name>``) gets its own quota lane."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spend_app import claude_accounts
from spend_app.claude_accounts import ClaudeAccount, discover, provider_meta

NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)


def _state(directory: Path, uuid: str | None, *, tier: str = "default_claude_max_20x", usage: dict | None = None,
           fetched: datetime = NOW, cached_uuid: str | None = None, name: str = ".claude.json") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    document: dict = {}
    if uuid:
        document["oauthAccount"] = {"accountUuid": uuid, "organizationRateLimitTier": tier,
                                    "emailAddress": "someone@example.com"}
    if usage is not None:
        document["cachedUsageUtilization"] = {"fetchedAtMs": int(fetched.timestamp() * 1000),
                                              "accountUuid": cached_uuid or uuid, "utilization": usage}
    path = directory / name
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


USAGE = {
    "five_hour": {"utilization": 12, "resets_at": "2026-10-19T15:00:00+00:00"},
    "seven_day": {"utilization": 40, "resets_at": "2026-10-23T08:00:00+00:00"},
}


@pytest.fixture(autouse=True)
def _fresh_discovery():
    claude_accounts.reset_cache()
    yield
    claude_accounts.reset_cache()


def test_discovers_signed_in_profiles_other_than_the_default_account(tmp_path: Path) -> None:
    home = tmp_path
    _state(home, "personal-uuid")  # ~/.claude.json describes the default profile
    (home / ".claude").mkdir()
    _state(home / ".claude-work", "work-uuid")
    _state(home / ".claude-copy", "personal-uuid")  # same account as the default lane
    _state(home / ".claude-empty", None)  # never signed in
    (home / ".claude-notes.txt").write_text("not a profile", encoding="utf-8")
    accounts = discover(home=home, environ={})
    assert [(a.key, a.label, a.plan) for a in accounts] == [("claude-code-work", "Work", "Claude Max")]
    assert accounts[0].state_path == home / ".claude-work" / ".claude.json"


def test_extra_directories_can_be_named_explicitly(tmp_path: Path) -> None:
    _state(tmp_path, "personal-uuid")
    _state(tmp_path / "profiles" / "Client A", "client-uuid", tier="default_claude_pro")
    accounts = discover(home=tmp_path, environ={claude_accounts.EXTRA_DIRS_ENV: str(tmp_path / "profiles" / "Client A")})
    assert [(a.key, a.label, a.plan) for a in accounts] == [("claude-code-client-a", "Client A", "Claude Pro")]


def test_card_metadata_never_exposes_the_account_email(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(claude_accounts, "extra_accounts", lambda: ())
    meta = provider_meta("claude-code-work")
    assert meta == {"providerKey": "claude-code-work", "providerName": "Claude Code · Work", "shortName": "Claude Work",
                    "accountLabel": "Work", "plan": "Claude", "isPayg": False, "toolKey": "claude-code"}
    assert provider_meta("claude-code") is None and provider_meta("codex") is None


def test_cached_usage_is_read_while_it_belongs_to_the_account(tmp_path: Path) -> None:
    from spend_app.limits import claude_cached_usage

    path = _state(tmp_path / ".claude-work", "work-uuid", usage=USAGE, fetched=NOW - timedelta(minutes=3))
    payload = claude_cached_usage(path, key="claude-code-work", plan="Claude Max", now=NOW)
    assert payload["status"] == "exact" and payload["key"] == "claude-code-work"
    assert [(w["key"], w["usedPct"], w["resetAt"]) for w in payload["windows"]] == [
        ("5h", 12.0, "2026-10-19T15:00:00+00:00"), ("weekly", 40.0, "2026-10-23T08:00:00+00:00")]
    # An idle profile's older reading is still its latest one.
    later = claude_cached_usage(path, key="claude-code-work", now=NOW + timedelta(hours=1))
    assert later["observedAt"] == payload["observedAt"] and later["windows"][0]["usedPct"] == 12.0
    with pytest.raises(RuntimeError, match="stale"):
        claude_cached_usage(path, key="claude-code-work", now=NOW + timedelta(days=8))
    other = _state(tmp_path / ".claude-other", "work-uuid", usage=USAGE, cached_uuid="someone-else")
    with pytest.raises(RuntimeError, match="different account"):
        claude_cached_usage(other, key="claude-code-other", now=NOW)


def test_a_window_whose_reset_has_passed_reads_as_reset(tmp_path: Path) -> None:
    from spend_app.limits import claude_cached_usage

    path = _state(tmp_path / ".claude-work", "work-uuid", usage=USAGE, fetched=NOW)
    windows = {w["key"]: w for w in claude_cached_usage(path, key="claude-code-work", now=NOW + timedelta(days=5))["windows"]}
    # The 5-hour window starts with the next message, so it has no reset yet.
    assert (windows["5h"]["usedPct"], windows["5h"]["remainingPct"], windows["5h"]["resetAt"]) == (0.0, 100.0, None)
    # The weekly window keeps its cadence.
    assert (windows["weekly"]["usedPct"], windows["weekly"]["resetAt"]) == (0.0, "2026-10-30T08:00:00Z")


def test_cached_usage_extracts_fable_weekly_limit_and_rolls_past_reset(tmp_path: Path) -> None:
    from spend_app.limits import claude_cached_usage
    from spend_app.quotas import claude_quota_samples

    usage_with_fable = {
        "five_hour": None,
        "seven_day": {"utilization": 31, "resets_at": "2026-10-23T08:00:00+00:00"},
        "limits": [
            {
                "kind": "weekly_all",
                "group": "weekly",
                "percent": 31,
                "resets_at": "2026-10-23T08:00:00+00:00",
                "scope": None,
            },
            {
                "kind": "weekly_scoped",
                "group": "weekly",
                "percent": 41,
                "resets_at": "2026-10-23T08:00:00+00:00",
                "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
            },
        ],
    }
    path = _state(tmp_path / ".claude-fable", "work-uuid", usage=usage_with_fable, fetched=NOW)
    payload = claude_cached_usage(path, key="claude-code", plan="Claude Max", now=NOW)
    windows = {w["key"]: w for w in payload["windows"]}
    assert set(windows) == {"weekly", "weekly-fable"}
    assert (windows["weekly-fable"]["usedPct"], windows["weekly-fable"]["remainingPct"]) == (41.0, 59.0)
    samples = {s.limit_key: s for s in claude_quota_samples(payload, source="claude_code_cache")}
    assert samples["weekly-fable"].pct == 41.0
    assert samples["weekly-fable"].label == "Claude Fable weekly"
    # After reset passes, weekly-fable rolls forward by 7 days to 0% used.
    after = {w["key"]: w for w in claude_cached_usage(path, key="claude-code", now=NOW + timedelta(days=5))["windows"]}
    assert (after["weekly-fable"]["usedPct"], after["weekly-fable"]["remainingPct"], after["weekly-fable"]["resetAt"]) == (
        0.0,
        100.0,
        "2026-10-30T08:00:00Z",
    )


def test_a_profile_without_a_cached_reading_has_no_meter_and_no_credential_read(tmp_path: Path, monkeypatch) -> None:
    from spend_app import limits

    path = _state(tmp_path / ".claude-work", "work-uuid")
    (path.parent / ".credentials.json").write_text('{"claudeAiOauth": {"accessToken": "secret"}}', encoding="utf-8")
    account = ClaudeAccount(key="claude-code-work", label="Work", config_dir=path.parent, state_path=path,
                            account_uuid="work-uuid", plan="Claude Max")
    real_read_text = Path.read_text
    opened = []
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: opened.append(self.name) or real_read_text(self, *a, **k))
    payload, source = limits.claude_account_limits(account, now=NOW)
    assert source == "claude_code_cache"
    assert payload["status"] == "unavailable" and payload["windows"] == []
    assert payload["detail"] == limits.CLAUDE_NO_READING_DETAIL
    assert ".credentials.json" not in opened


def test_account_lane_is_polled_stored_and_shown_as_its_own_card(tmp_path: Path, monkeypatch) -> None:
    from spend_app.aggregate import _capacity_from_rows
    from spend_app.db import connect, initialize
    from spend_app.quotas import QuotaLaneScheduler, _claude_account_collector, poll_quotas

    current = datetime.now(UTC)
    usage = {"five_hour": {"utilization": 12, "resets_at": _iso(current + timedelta(hours=3))},
             "seven_day": {"utilization": 40, "resets_at": _iso(current + timedelta(days=4))}}
    path = _state(tmp_path / ".claude-work", "work-uuid", usage=usage, fetched=current)
    account = ClaudeAccount(key="claude-code-work", label="Work", config_dir=path.parent, state_path=path,
                            account_uuid="work-uuid", plan="Claude Max")
    monkeypatch.setattr(claude_accounts, "extra_accounts", lambda: (account,))
    database = tmp_path / "spend.db"
    initialize(database)
    poll_quotas(database, collectors={account.key: _claude_account_collector(account)}, now=lambda: _iso(NOW))
    with connect(database) as connection:
        rows = [dict(row) for row in connection.execute("SELECT * FROM quotas WHERE provider_key='claude-code-work'")]
    assert {(r["limit_key"], r["label"], r["pct"], r["source"]) for r in rows} == {
        ("5h", "Claude 5-hour window", 12.0, "claude_code_cache"),
        ("weekly", "Claude weekly window", 40.0, "claude_code_cache"),
    }
    cards = _capacity_from_rows(rows, now=NOW, month_to_date={})
    card = next(card for card in cards if card["providerKey"] == "claude-code-work")
    assert card["providerName"] == "Claude Code · Work" and card["shortName"] == "Claude Work"
    assert card["toolKey"] == "claude-code" and card["plan"] == "Claude Max" and card["accountLabel"] == "Work"
    assert [row["limitKey"] for row in card["rows"]] == ["5h", "weekly"]
    # The account shares Claude's polling budget instead of the 15 s default.
    assert QuotaLaneScheduler().lane_cadence("claude-code-work") == QuotaLaneScheduler().lane_cadence("claude-code")


def test_spoke_shows_an_account_lane_the_hub_does_not_have_yet(tmp_path: Path, monkeypatch) -> None:
    from spend_app.db import connect, initialize, upsert_quota
    from spend_app.sync import _overlay_fresher_local_quotas

    monkeypatch.setattr(claude_accounts, "extra_accounts", lambda: ())
    database = tmp_path / "spend.db"
    initialize(database)
    polled = _iso(datetime.now(UTC))
    resets = _iso(datetime.now(UTC) + timedelta(days=2))
    with connect(database) as connection:
        for limit, pct in (("5h", 3.0), ("weekly", 21.0)):
            upsert_quota(connection, provider_key="claude-code-work", limit_key=limit, label=f"Claude Work {limit}",
                         used=None, allowance=None, unit="pct", pct=pct, resets_at=resets, source="claude_code_cache",
                         polled_at=polled, is_payg=False)
    hub = [{"providerKey": "codex", "providerName": "Codex", "plan": "ChatGPT Pro", "isPayg": False, "rows": []}]
    merged = _overlay_fresher_local_quotas(database, hub)
    assert [card["providerKey"] for card in merged] == ["codex", "claude-code-work"]
    work = merged[1]
    assert work["providerName"] == "Claude Code · Work" and work["primaryPct"] == 3.0
    assert {row["limitKey"]: row["pct"] for row in work["rows"]} == {"5h": 3.0, "weekly": 21.0}


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _link(link: Path, target: Path) -> None:
    """A symlink, or a junction on Windows when symlinks are not permitted; skips when neither can be made."""
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
        return
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt" and target.is_dir():
        from tests_spend.conftest import make_junction

        try:
            make_junction(target, link)
            return
        except OSError:
            pass
    pytest.skip("cannot create a symlink or junction here")


def _harness(home: Path) -> Path:
    return home / ".traycer" / "host" / "harness-accounts" / "claude-code"


def _folders(uuid: str, home: Path, environ: dict | None = None) -> list[Path]:
    return [f.config_dir for f in claude_accounts.account_folders(uuid, home=home, environ=environ or {})]


def test_account_folders_cover_every_folder_signed_into_the_account(tmp_path: Path) -> None:
    _state(tmp_path, "personal-uuid")
    _state(tmp_path / ".claude-work", "work-uuid")
    _state(tmp_path / "elsewhere" / "Client", "work-uuid")
    _state(_harness(tmp_path) / "profile-a", "work-uuid")
    _state(_harness(tmp_path) / "profile-b", "other-uuid")
    _state(_harness(tmp_path) / "profile-c", None)  # never signed in
    (_harness(tmp_path) / "profile-d").mkdir()  # no state file at all
    environ = {claude_accounts.EXTRA_DIRS_ENV: str(tmp_path / "elsewhere" / "Client")}
    assert _folders("work-uuid", tmp_path, environ) == [
        tmp_path / ".claude-work", tmp_path / "elsewhere" / "Client", _harness(tmp_path) / "profile-a"]
    assert _folders("other-uuid", tmp_path, environ) == [_harness(tmp_path) / "profile-b"]
    assert _folders("nobody", tmp_path, environ) == []


def test_account_folders_mark_the_primary_profile(tmp_path: Path) -> None:
    _state(tmp_path, "personal-uuid")
    _state(_harness(tmp_path) / "profile-a", "personal-uuid")
    folders = claude_accounts.account_folders("personal-uuid", home=tmp_path, environ={})
    assert [(f.config_dir, f.state_path, f.is_primary) for f in folders] == [
        (tmp_path / ".claude", tmp_path / ".claude.json", True),
        (_harness(tmp_path) / "profile-a", _harness(tmp_path) / "profile-a" / ".claude.json", False)]
    configured = tmp_path / "configured"
    _state(configured, "personal-uuid")
    [primary, *_] = claude_accounts.account_folders("personal-uuid", home=tmp_path,
                                                    environ={"CLAUDE_CONFIG_DIR": str(configured)})
    assert (primary.config_dir, primary.state_path, primary.is_primary) == (configured, configured / ".claude.json", True)


def test_account_folders_are_deduplicated_by_folder(tmp_path: Path) -> None:
    _state(tmp_path / ".claude-work", "work-uuid")
    environ = {claude_accounts.EXTRA_DIRS_ENV: str(tmp_path / ".claude-work"),
               claude_accounts.HARNESS_DIRS_ENV: str(_harness(tmp_path))}
    _state(_harness(tmp_path) / "profile-a", "work-uuid")
    assert _folders("work-uuid", tmp_path, environ) == [tmp_path / ".claude-work", _harness(tmp_path) / "profile-a"]


def test_harness_roots_come_from_traycer_and_the_environment(tmp_path: Path) -> None:
    extra = tmp_path / "other-tool" / "claude"
    _state(extra / "p1", "work-uuid")
    _state(_harness(tmp_path) / "profile-a", "work-uuid")
    environ = {claude_accounts.HARNESS_DIRS_ENV: os.pathsep.join([str(extra), str(tmp_path / "missing")])}
    assert claude_accounts.harness_roots(tmp_path, environ) == [_harness(tmp_path), extra]
    assert _folders("work-uuid", tmp_path, environ) == [_harness(tmp_path) / "profile-a", extra / "p1"]
    assert claude_accounts.harness_roots(tmp_path / "nowhere", {}) == []


def test_linked_harness_folders_are_ignored(tmp_path: Path) -> None:
    real = _state(tmp_path / "real-profile", "work-uuid").parent
    _state(_harness(tmp_path) / "good", "work-uuid")
    _link(_harness(tmp_path) / "linked-dir", real)
    assert _folders("work-uuid", tmp_path) == [_harness(tmp_path) / "good"]


def test_linked_harness_state_files_are_ignored(tmp_path: Path) -> None:
    _state(_harness(tmp_path) / "good", "work-uuid")
    target = _state(tmp_path / "state-target", "work-uuid")
    try:
        (tmp_path / "probe").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create file symlinks here")
    (_harness(tmp_path) / "linked-state").mkdir()
    _link(_harness(tmp_path) / "linked-state" / ".claude.json", target)
    assert _folders("work-uuid", tmp_path) == [_harness(tmp_path) / "good"]


def test_a_linked_harness_root_is_ignored(tmp_path: Path) -> None:
    real = tmp_path / "real-root"
    _state(real / "p1", "work-uuid")
    _harness(tmp_path).parent.mkdir(parents=True)
    _link(_harness(tmp_path), real)
    assert claude_accounts.harness_roots(tmp_path, {}) == []
    assert _folders("work-uuid", tmp_path) == []


def test_harness_children_are_bounded(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(claude_accounts, "MAX_HARNESS_CHILDREN", 3)
    for name in ("a", "b", "c", "d"):
        _state(_harness(tmp_path) / name, "work-uuid")
    assert _folders("work-uuid", tmp_path) == [_harness(tmp_path) / name for name in ("a", "b", "c")]


def test_empty_harness_folders_do_not_crowd_out_live_profiles(tmp_path: Path, monkeypatch) -> None:
    """Hundreds of empty Traycer UUID dirs ahead alphabetically must not hide a live .claude.json folder."""
    monkeypatch.setattr(claude_accounts, "MAX_HARNESS_CHILDREN", 2)
    root = _harness(tmp_path)
    root.mkdir(parents=True)
    for idx in range(25):
        (root / f"000-empty-{idx:03d}").mkdir()
    _state(root / "zzz-active-work", "work-uuid", usage=USAGE, fetched=NOW)
    assert _folders("work-uuid", tmp_path) == [root / "zzz-active-work"]


def test_harness_folders_never_become_lanes(tmp_path: Path) -> None:
    _state(tmp_path, "personal-uuid")
    _state(tmp_path / ".claude-work", "work-uuid")
    before = discover(home=tmp_path, environ={})
    _state(_harness(tmp_path) / "profile-a", "work-uuid")
    _state(_harness(tmp_path) / "profile-b", "brand-new-uuid")
    environ = {claude_accounts.HARNESS_DIRS_ENV: str(_harness(tmp_path))}
    assert discover(home=tmp_path, environ=environ) == before
    assert [a.key for a in before] == ["claude-code-work"]


def test_account_folder_scan_is_cached_until_reset(tmp_path: Path) -> None:
    _state(_harness(tmp_path) / "profile-a", "work-uuid")
    assert _folders("work-uuid", tmp_path) == [_harness(tmp_path) / "profile-a"]
    _state(_harness(tmp_path) / "profile-b", "work-uuid")
    assert _folders("work-uuid", tmp_path) == [_harness(tmp_path) / "profile-a"]
    claude_accounts.reset_cache()
    assert _folders("work-uuid", tmp_path) == [_harness(tmp_path) / "profile-a", _harness(tmp_path) / "profile-b"]
    # A different environment is a different scan, cache or not.
    other = {claude_accounts.HARNESS_DIRS_ENV: str(tmp_path / "x")}
    assert _folders("work-uuid", tmp_path, other) == [_harness(tmp_path) / "profile-a", _harness(tmp_path) / "profile-b"]
