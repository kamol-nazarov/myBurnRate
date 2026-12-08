"""A Claude limit reading keeps the time it was taken, and that time is what gets shown and ranked.

Regression cover for finding T4a-1 of the 0.6.20 audit: a cached Claude plan
reading up to seven days old was stored with the time of the latest poll, so
nothing could tell it from a live one, and a hub showed whichever computer had
polled last.

The tests follow the reading from end to end: what one computer stores, what
its freshness report says, what a hub chooses between computers (through real
pushes, including older computers and a restored hub), how a database from
before this change upgrades, and what the page prints. Everything runs on
temporary databases with injected clocks; the page tests run the page's own
JavaScript under Node through the harness in ``test_page_math``.
"""

from __future__ import annotations

import copy
import json
import random
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from spend_app import (
    aggregate,
    codex_quota,
    freshness,
    hud_data,
    limits,
    quotas,
    reading_age,
    sync,
)
from spend_app.claude_statusline import collect_snapshot
from spend_app.db import (
    UsageEvent,
    backup_database,
    connect,
    initialize,
    upsert_quota,
    upsert_usage_event,
)
from spend_app.pricing import PricingEngine
from spend_app.sync import apply_sync_push, export_sync_batch, sync_once
from spend_app.timeutil import parse_utc
from spend_app.wealthfront.providers import merge_provider_entries
from tests_spend.test_page_math import run_page

ROOT = Path(__file__).resolve().parents[1]
# The page harness runs at this instant too, so server and page agree on "now".
NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)
RESET = NOW + timedelta(days=2)
HUB_URL = "https://hub.test"
MARKER = "quotas.observed_at.v1"
# The keys of one pushed limit reading, and of a whole push, as 0.6.20 sends them.
QUOTA_ROW_0620 = {
    *("provider_key", "limit_key", "label", "used", "allowance", "unit"),
    *("pct", "resets_at", "source", "polled_at", "is_payg"),
}
REQUEST_0620 = {
    *("machine", "usageEvents", "unpricedEvents", "sessions", "agentRuns", "quotas"),
    *("replaceAgentRuns", "usageChanges", "usageContinuity", "providerCosts"),
}


def ago(**span) -> datetime:
    return NOW - timedelta(**span)


def stamp(moment: datetime) -> str:
    """A time in the form observation times are stored in."""
    return (
        moment.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


def reading(pct: float, observed: datetime | None, *, reset: datetime = RESET) -> dict:
    """What a Claude source hands the poller: one weekly window and when it was taken."""
    payload = {
        "status": "exact",
        "windows": [{"key": "weekly", "usedPct": pct, "resetAt": stamp(reset)}],
    }
    if observed is not None:
        payload["observedAt"] = stamp(observed)
    return payload


def poll(
    db: Path, payload: dict, at: datetime, *, source: str = "claude_code_cache"
) -> None:
    """One poll of the Claude lane at ``at``, as the scheduled job stores it."""
    samples = quotas.claude_quota_samples(payload, source=source)
    quotas.poll_quotas(
        db, collectors={"claude-code": lambda: samples}, now=lambda: stamp(at)
    )


def stored(
    db: Path, where: str = "source NOT LIKE 'sync:%'", *, limit: str = "weekly"
) -> list[dict]:
    query = f"SELECT * FROM quotas WHERE provider_key='claude-code' AND limit_key=? AND {where} ORDER BY id"
    with connect(db) as connection:
        return [dict(found) for found in connection.execute(query, (limit,))]


def use_tool(
    db: Path, when: datetime, raw_id: str, *, tool: str = "claude-code"
) -> None:
    occurred = when.isoformat().replace("+00:00", "Z")
    counts = (10, 0, 0, 0, 1, None, None, 0.01)
    event = UsageEvent(
        "claude_local",
        tool,
        "claude-fable-5",
        occurred,
        "session",
        "project",
        *counts,
        raw_id,
        occurred,
    )
    with connect(db) as connection:
        upsert_usage_event(connection, event)


def row(
    machine: str,
    pct: float | None,
    *,
    polled: datetime,
    observed: datetime | None = None,
    **changes,
) -> dict:
    """One computer's reading as a hub holds it."""
    item = {
        "provider_key": "claude-code",
        "limit_key": "weekly",
        "label": "Claude weekly window",
        "used": None,
        "allowance": None,
        "unit": "pct",
        "pct": pct,
        "resets_at": stamp(RESET),
        "source": f"sync:{machine}:claude_code_cache",
        "is_payg": 0,
        "polled_at": stamp(polled),
        "observed_at": None if observed is None else stamp(observed),
    }
    item.update(changes)
    return item


def no_reading(machine: str, *, polled: datetime, **changes) -> dict:
    blank = {
        "unit": "unavailable",
        "resets_at": None,
        "label": "Claude weekly window — no reading yet",
    }
    return row(machine, None, polled=polled, **{**blank, **changes})


def shown(
    rows: list[dict], *, provider: str = "claude-code", limit: str = "weekly", **options
) -> dict:
    """The row of the capacity card a hub builds from ``rows``."""
    cards = aggregate._capacity_from_rows(rows, now=NOW, month_to_date={}, **options)
    card = next(card for card in cards if card["providerKey"] == provider)
    return next(item for item in card["rows"] if item["limitKey"] == limit)


# ---- one computer: the time a reading was taken is stored and survives re-reads ----


def claude_state(
    folder: Path, *, fetched: datetime, weekly: float, five_hour: float
) -> Path:
    """A synthetic Claude Code profile file holding plan usage cached at ``fetched``."""
    folder.mkdir(parents=True, exist_ok=True)
    usage = {
        "five_hour": {
            "utilization": five_hour,
            "resets_at": (fetched + timedelta(hours=3)).isoformat(),
        },
        "seven_day": {"utilization": weekly, "resets_at": RESET.isoformat()},
    }
    cached = {
        "fetchedAtMs": int(fetched.timestamp() * 1000),
        "accountUuid": "acct-1",
        "utilization": usage,
    }
    path = folder / ".claude.json"
    state = {
        "oauthAccount": {"accountUuid": "acct-1"},
        "cachedUsageUtilization": cached,
    }
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def test_a_cached_reading_is_stored_with_the_time_it_was_taken(tmp_path):
    db = tmp_path / "spend.db"
    fetched = ago(days=5)
    state = claude_state(tmp_path / "home", fetched=fetched, weekly=85, five_hour=40)
    payload = limits.claude_cached_usage(
        state, key="claude-code", plan="Claude Max", now=NOW
    )

    for at in (ago(seconds=90), NOW):
        poll(db, payload, at)

    for limit, pct in (("5h", 0.0), ("weekly", 85.0)):
        (kept,) = stored(db, limit=limit)
        # The second poll confirmed the value, so the poll time moved. The reading is still five days old.
        assert (kept["pct"], kept["polled_at"], kept["observed_at"]) == (
            pct,
            stamp(NOW),
            stamp(fetched),
        )
    assert shown(stored(db))["readingAge"] == {
        "observedAt": stamp(fetched),
        "state": "old",
    }


def test_only_a_new_fetch_moves_the_time_a_reading_was_taken(tmp_path):
    db = tmp_path / "spend.db"
    first, again, newer = ago(hours=3), ago(minutes=30), ago(minutes=5)

    def history():
        return [(found["pct"], found["observed_at"]) for found in stored(db)]

    poll(db, reading(40, first), ago(hours=2))
    poll(db, reading(40, first), ago(hours=1))
    assert history() == [(40.0, stamp(first))]
    # The tool fetched again and got the same numbers: the same row, taken later.
    poll(db, reading(40, again), ago(minutes=29))
    assert history() == [(40.0, stamp(again))]
    # An older copy of the same numbers (another folder's cache) does not move it back.
    poll(db, reading(40, first), ago(minutes=20))
    assert history() == [(40.0, stamp(again))]
    # A changed value is a new row with its own time.
    poll(db, reading(55, newer), NOW)
    assert history() == [(40.0, stamp(again)), (55.0, stamp(newer))]


def test_a_reading_of_unknown_age_stays_unknown_until_its_source_states_a_time(
    tmp_path,
):
    db = tmp_path / "spend.db"
    poll(db, reading(40, None), ago(minutes=10))
    (kept,) = stored(db)
    assert kept["observed_at"] is None
    # Never fresh: the poll time is not used in its place.
    assert shown(stored(db))["readingAge"] == {"observedAt": None, "state": "unknown"}

    taken = ago(hours=2)
    poll(db, reading(40, taken), NOW)
    (kept,) = stored(db)
    assert (kept["polled_at"], kept["observed_at"]) == (stamp(NOW), stamp(taken))


def test_only_claude_lanes_store_the_time_with_the_row(tmp_path):
    db = tmp_path / "spend.db"
    taken = stamp(ago(minutes=1))
    common = {
        "limit_key": "weekly",
        "unit": "pct",
        "resets_at": stamp(RESET),
        "observed_at": taken,
    }
    codex = quotas.QuotaSample(
        provider_key="codex", label="Codex weekly window", source="codex_local_telemetry",
        pct=20.0, pool_id="codex", scope="scope", **common,
    )  # fmt: skip
    grok = quotas.QuotaSample(
        provider_key="grok",
        label="Grok Build weekly",
        source="grok_local_billing",
        pct=10.0,
        **common,
    )
    extra = quotas.claude_quota_samples(
        reading(30, ago(minutes=1)),
        source="claude_code_cache",
        provider_key="claude-code-work",
    )
    blank = {
        "status": "unavailable",
        "detail": "No reading.",
        "observedAt": taken,
        "windows": [],
    }
    collectors = {
        "codex": lambda: [codex],
        "grok": lambda: [grok],
        "claude-code-work": lambda: extra,
        "claude-code": lambda: quotas.claude_quota_samples(
            blank, source="claude_code_cache"
        ),
    }

    quotas.poll_quotas(db, collectors=collectors, now=lambda: stamp(NOW))

    with connect(db) as connection:
        found = connection.execute(
            "SELECT provider_key, limit_key, unit, observed_at FROM quotas"
        )
        observed = {(item[0], item[1]): (item[2], item[3]) for item in found}
        codex_record = connection.execute(
            "SELECT value FROM app_meta WHERE key=?", (codex_quota.KEY,)
        ).fetchone()
    assert observed[("claude-code-work", "weekly")] == ("pct", taken)
    # A lane with nothing to read stores no time, whatever its source said.
    assert observed[("claude-code", "weekly")] == ("unavailable", None)
    # Other providers' rows are stored as they always were. Codex keeps its own verified record.
    assert observed[("codex", "weekly")] == ("pct", None)
    assert observed[("grok", "weekly")] == ("pct", None)
    assert json.loads(codex_record[0])["observedAt"] == taken


def traycer_answer(captured: datetime | None) -> dict:
    week = {"usedPercent": 41, "resetsAt": int(RESET.timestamp() * 1000)}
    answer = {
        "rateLimits": {"available": True, "subscriptionType": "max", "sevenDay": week}
    }
    if captured is not None:
        answer["usageUpdatedAt"] = int(captured.timestamp() * 1000)
    return answer


def test_a_traycer_supplied_reading_follows_the_same_age_rule_as_the_cache(tmp_path):
    captured = ago(days=3)
    payload = limits._claude_from_traycer_result(traycer_answer(captured), now=NOW)
    assert payload["status"] == "exact" and parse_utc(payload["observedAt"]) == captured
    # Stored with its capture time, so it is shown as three days old.
    db = tmp_path / "spend.db"
    poll(db, payload, NOW, source="traycer_profile")
    assert shown(stored(db))["readingAge"] == {
        "observedAt": stamp(captured),
        "state": "old",
    }

    with pytest.raises(RuntimeError, match="over a week old"):
        limits._claude_from_traycer_result(
            traycer_answer(ago(days=7, minutes=1)), now=NOW
        )

    # An answer that does not say when it was captured is kept, and its age is unknown, never fresh.
    undated = limits._claude_from_traycer_result(traycer_answer(None), now=NOW)
    assert undated["status"] == "exact" and undated["observedAt"] is None
    other = tmp_path / "undated.db"
    poll(other, undated, NOW, source="traycer_profile")
    assert stored(other)[0]["observed_at"] is None
    assert shown(stored(other))["readingAge"] == {
        "observedAt": None,
        "state": "unknown",
    }


def test_the_status_line_snapshot_carries_its_capture_time():
    at = NOW.timestamp()
    windows = {"seven_day": {"pct": 42, "reset": at + 3600}}
    snapshot = {
        "version": 1,
        "scope": "profile",
        "observed": at - 120,
        "windows": windows,
    }

    payload = collect_snapshot(snapshot, scope="profile", now=at)

    assert payload["status"] == "exact" and parse_utc(payload["observedAt"]) == ago(
        minutes=2
    )
    (weekly,) = [
        item
        for item in quotas.claude_quota_samples(payload, source="s")
        if item.limit_key == "weekly"
    ]
    assert parse_utc(weekly.observed_at) == ago(minutes=2)


# ---- this computer's freshness report ----


def lane_issues(db: Path) -> list[dict]:
    with connect(db) as connection:
        return freshness._lane_issues(connection, NOW)


def test_an_old_reading_is_a_held_meter_only_while_the_tool_is_in_use_here(tmp_path):
    db = tmp_path / "spend.db"
    poll(db, reading(85, ago(days=5)), NOW)

    assert lane_issues(db) == []  # an idle tool's last reading is expected to age
    use_tool(db, ago(minutes=10), "earlier")
    assert lane_issues(db) == []  # used, but not in the last five minutes
    use_tool(db, ago(minutes=1), "m:pc-a:elsewhere")
    assert (
        lane_issues(db) == []
    )  # another computer's usage, held by a hub, is not use here
    use_tool(db, ago(minutes=1), "just-now", tool="codex")
    assert lane_issues(db) == []  # another tool in use says nothing about this one

    use_tool(db, ago(minutes=1), "just-now-here")
    assert lane_issues(db) == [
        {
            "kind": "lane",
            "key": "claude-code:weekly",
            "name": "Claude weekly window",
            "short": "Claude weekly",
            "state": "held",
            "severity": "warn",
            "ageSeconds": 5 * 86400,
            "detail": freshness.OLD_READING_DETAIL,
        }
    ]


def test_a_reading_under_a_day_old_or_of_unknown_age_is_not_reported(tmp_path):
    # Half an hour without a refresh is the cache's ordinary state while the tool is in use,
    # and so is anything else short of a day.
    names = ("half-hour", "under-a-day", "unknown")
    half_hour, under_a_day, unknown = (tmp_path / f"{name}.db" for name in names)
    poll(half_hour, reading(85, ago(minutes=30)), NOW)
    poll(under_a_day, reading(85, ago(hours=23, minutes=59)), NOW)
    poll(unknown, reading(85, None), NOW)
    for db in (half_hour, under_a_day, unknown):
        use_tool(db, ago(minutes=1), "just-now")
        assert lane_issues(db) == []


def test_a_reading_just_over_a_day_old_is_reported_only_while_in_use(tmp_path):
    db = tmp_path / "spend.db"
    poll(db, reading(85, ago(hours=24, minutes=1)), NOW)
    assert lane_issues(db) == []  # idle

    use_tool(db, ago(minutes=1), "just-now")
    (issue,) = lane_issues(db)

    assert (issue["key"], issue["state"], issue["ageSeconds"]) == (
        "claude-code:weekly",
        "held",
        24 * 3600 + 60,
    )
    assert issue["detail"] == freshness.OLD_READING_DETAIL
    assert "more than a day ago" in issue["detail"]


def test_a_meter_that_polls_stopped_confirming_is_still_reported_as_before(tmp_path):
    db = tmp_path / "spend.db"
    poll(db, reading(85, ago(minutes=21)), ago(minutes=20))

    (issue,) = lane_issues(db)

    assert (issue["key"], issue["state"], issue["ageSeconds"]) == (
        "claude-code:weekly",
        "held",
        20 * 60,
    )
    assert (
        issue["detail"]
        == "The meter shows the last confirmed reading; newer polls returned no value."
    )


# ---- which computer's reading a hub shows ----

CHOICES = {
    "both report: the later observation wins over the later poll": (
        row("pc-a", 95.0, polled=ago(seconds=60), observed=ago(seconds=60)),
        row("pc-b", 40.0, polled=ago(seconds=5), observed=ago(days=5)),
        "pc-a",
    ),
    "only one reports: a known time beats an unknown one": (
        row("pc-a", 95.0, polled=ago(minutes=10), observed=ago(days=3)),
        row("pc-b", 40.0, polled=ago(seconds=5)),
        "pc-a",
    ),
    "neither reports: the later poll wins, as before": (
        row("pc-a", 95.0, polled=ago(seconds=60)),
        row("pc-b", 40.0, polled=ago(seconds=5)),
        "pc-b",
    ),
    "equal observation times: the later poll wins": (
        row("pc-a", 95.0, polled=ago(seconds=60), observed=ago(minutes=10)),
        row("pc-b", 40.0, polled=ago(seconds=5), observed=ago(minutes=10)),
        "pc-b",
    ),
    "a time after its own poll is not believed": (
        row("pc-a", 95.0, polled=ago(seconds=60), observed=ago(minutes=10)),
        row("pc-b", 40.0, polled=ago(seconds=5), observed=NOW + timedelta(days=2)),
        "pc-a",
    ),
    "a time just after its poll counts as taken at the poll": (
        row("pc-a", 95.0, polled=ago(seconds=60), observed=ago(seconds=90)),
        row("pc-b", 40.0, polled=ago(seconds=30), observed=ago(seconds=10)),
        "pc-b",
    ),
    "a computer with no reading does not hide one whose time is known": (
        row("pc-a", 95.0, polled=ago(minutes=20), observed=ago(minutes=20)),
        no_reading("pc-b", polled=ago(seconds=5)),
        "pc-a",
    ),
}


@pytest.mark.parametrize("case", list(CHOICES), ids=list(CHOICES))
@pytest.mark.parametrize("stored_first", ["a", "b"])
def test_which_computers_reading_a_hub_shows(case, stored_first):
    first, second, winner = CHOICES[case]
    rows = [first, second] if stored_first == "a" else [second, first]

    assert shown(rows)["source"] == f"sync:{winner}:claude_code_cache"


def test_the_card_row_says_how_old_its_reading_is():
    def age(observed, *, active=None):
        return shown([row("pc-a", 50.0, polled=NOW, observed=observed)], active=active)[
            "readingAge"
        ]

    assert age(ago(minutes=3)) == {
        "observedAt": stamp(ago(minutes=3)),
        "state": "fresh",
    }
    in_use = {"claude-code"}
    # Old starts after a day. Until then a reading is only given its age, in use or idle:
    # half an hour without a refresh is the cache's ordinary state.
    assert age(ago(minutes=30), active=in_use)["state"] == "fresh"
    assert age(ago(hours=23, minutes=59))["state"] == "fresh"
    assert age(ago(hours=23, minutes=59), active=in_use)["state"] == "fresh"
    assert age(ago(hours=24))["state"] == "fresh"
    assert age(ago(hours=24), active=in_use)["state"] == "fresh"
    # Just over a day: old, and flagged only while this tool has usage in the last five minutes.
    assert age(ago(hours=24, minutes=1))["state"] == "old"
    assert age(ago(hours=24, minutes=1), active=in_use)["state"] == "old_in_use"
    assert age(ago(hours=24, minutes=1), active={"codex"})["state"] == "old"
    assert age(ago(days=5), active=in_use) == {
        "observedAt": stamp(ago(days=5)),
        "state": "old_in_use",
    }
    # An age that is not known is never presented as one.
    assert age(None, active={"claude-code"}) == {"observedAt": None, "state": "unknown"}
    assert age(NOW + timedelta(days=2)) == {"observedAt": None, "state": "unknown"}


def test_other_providers_rows_carry_no_reading_age():
    taken = ago(minutes=3)
    grok = row(
        "pc-a",
        12.0,
        polled=NOW,
        observed=taken,
        provider_key="grok",
        label="Grok Build weekly",
    )
    codex = row(
        "pc-a",
        12.0,
        polled=NOW,
        observed=taken,
        provider_key="codex",
        label="Codex weekly window",
    )

    assert "readingAge" not in shown([grok], provider="grok")
    codex_row = shown([codex], provider="codex")
    # Codex keeps the field it always had and gains nothing.
    assert "readingAge" not in codex_row and codex_row["observedAt"] == stamp(taken)
    assert "readingAge" not in shown(
        [no_reading("pc-a", polled=NOW, observed_at=stamp(taken))]
    )


def chosen_before_this_change(rows: list[dict]) -> dict:
    """The row prod picked before reading ages: the later poll, and a real balance over a missing one."""

    def order(item):
        return (
            item["limit_key"] == "balance" and item["unit"] != "unavailable",
            parse_utc(item["polled_at"]),
        )

    picked = rows[0]
    for candidate in rows[1:]:
        if order(candidate) >= order(picked):
            picked = candidate
    return picked


def test_other_providers_are_chosen_exactly_as_before():
    lanes = (
        ("codex", "weekly", "Codex weekly window"),
        ("grok", "weekly", "Grok Build weekly"),
        ("opencode-go", "monthly", "OpenCode Go monthly window"),
        ("openrouter", "balance", "OpenRouter funds remaining"),
    )
    polls = (
        ago(seconds=5),
        ago(seconds=5),
        ago(seconds=60),
        ago(minutes=10),
        ago(days=1),
    )
    times = (None, ago(seconds=1), ago(days=6), NOW + timedelta(days=1))
    rng = random.Random(621)
    for _ in range(400):
        provider, limit, label = rng.choice(lanes)
        rows = []
        for machine in ("pc-a", "pc-b", "pc-c"):
            lane = {"provider_key": provider, "limit_key": limit, "label": label}
            # Some rows carry an observation time, as a Codex row does once it is read. It must not count.
            item = row(
                machine,
                rng.choice((10.0, 55.0)),
                polled=rng.choice(polls),
                observed=rng.choice(times),
                **lane,
            )
            if limit == "balance":
                item.update(pct=None, used=12.5, unit="usd", resets_at=None, is_payg=1)
            if rng.random() < 0.3:
                item.update(pct=None, used=None, unit="unavailable", resets_at=None)
            rows.append(item)

        picked = shown(rows, provider=provider, limit=limit)
        expected = chosen_before_this_change(rows)

        assert (picked["source"], picked["polledAt"]) == (
            expected["source"],
            expected["polled_at"],
        ), rows


# ---- through real pushes ----


@pytest.fixture
def pricing():
    return PricingEngine.load(ROOT / "pricing")


class Hub:
    """The real hub import on a temporary database, behind the HTTP client a computer syncs through."""

    def __init__(self, database: Path, pricing, machine: str):
        self.database, self.pricing, self.machine = database, pricing, machine
        self.clock = NOW
        self.bodies: list[dict] = []
        self.replies: list[dict] = []

    def post(self, _url, *, json, **_kwargs):
        reply = apply_sync_push(
            self.database,
            self.pricing,
            machine_id=self.machine,
            body=json,
            now=self.clock,
        )
        self.bodies.append(json)
        self.replies.append(reply)
        return SimpleNamespace(status_code=200, json=lambda: reply)


def new_hub(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    database = folder / "hub.db"
    initialize(database)
    return database


def computer(folder: Path, hub: Path, pricing, name: str) -> tuple[Path, Hub]:
    database = folder / f"{name}.db"
    initialize(database)
    return database, Hub(hub, pricing, name)


def push(local: Path, client: Hub, pricing, *, at: datetime = NOW) -> dict:
    """One whole sync cycle of ``local``, received by the hub at ``at``."""
    client.clock = at
    token = "br_m_" + client.machine + "_" + "a" * 43
    settings = SimpleNamespace(database_path=local)
    target = {"hub_url": HUB_URL, "token": token, "machine_name": client.machine}
    return sync_once(settings, pricing, **target, collect_local=False, client=client)


def hub_weekly(hub: Path, *, now: datetime = NOW) -> dict:
    """The weekly Claude row of the capacity cards the hub serves to every HUD."""
    snapshot = hud_data.live_snapshot(SimpleNamespace(database_path=hub), now=now)
    card = next(
        card for card in snapshot["capacity"] if card["providerKey"] == "claude-code"
    )
    return next(item for item in card["rows"] if item["limitKey"] == "weekly")


@pytest.mark.parametrize("pushed_last", ["pc-a", "pc-b"])
def test_a_hub_shows_the_reading_observed_last_whichever_computer_pushed_last(
    tmp_path, pricing, pushed_last
):
    hub = new_hub(tmp_path)
    live, live_client = computer(tmp_path, hub, pricing, "pc-a")
    idle, idle_client = computer(tmp_path, hub, pricing, "pc-b")
    poll(live, reading(95, ago(seconds=60)), ago(seconds=58))
    poll(
        idle, reading(40, ago(days=5)), ago(seconds=5)
    )  # an old cache, re-read five seconds ago

    order = [(idle, idle_client), (live, live_client)]
    for local, client in order if pushed_last == "pc-a" else reversed(order):
        push(local, client, pricing)

    weekly = hub_weekly(hub)
    assert (weekly["pct"], weekly["source"]) == (95.0, "sync:pc-a:claude_code_cache")
    assert weekly["readingAge"] == {
        "observedAt": stamp(ago(seconds=60)),
        "state": "fresh",
    }
    (kept,) = stored(hub, "source LIKE 'sync:pc-b:%'")
    assert (kept["pct"], kept["polled_at"], kept["observed_at"]) == (
        40.0,
        stamp(ago(seconds=5)),
        stamp(ago(days=5)),
    )


def test_a_reading_pushed_late_is_ranked_by_when_it_was_taken(tmp_path, pricing):
    # pc-a took the newer reading but was offline and pushes last.
    hub = new_hub(tmp_path / "newer-arrives-late")
    early, early_client = computer(
        tmp_path / "newer-arrives-late", hub, pricing, "pc-b"
    )
    late, late_client = computer(tmp_path / "newer-arrives-late", hub, pricing, "pc-a")
    poll(early, reading(40, ago(minutes=30)), ago(minutes=30))
    push(early, early_client, pricing, at=ago(minutes=29))
    poll(late, reading(95, ago(minutes=10)), ago(minutes=10))
    push(late, late_client, pricing, at=NOW)
    assert hub_weekly(hub)["pct"] == 95.0

    # The other way round: an older reading that arrives last, freshly re-read, does not replace a newer one.
    hub = new_hub(tmp_path / "older-arrives-late")
    early, early_client = computer(
        tmp_path / "older-arrives-late", hub, pricing, "pc-a"
    )
    late, late_client = computer(tmp_path / "older-arrives-late", hub, pricing, "pc-b")
    poll(early, reading(95, ago(minutes=10)), ago(minutes=10))
    push(early, early_client, pricing, at=ago(minutes=9))
    poll(late, reading(40, ago(minutes=30)), NOW)
    push(late, late_client, pricing, at=NOW)
    assert hub_weekly(hub)["pct"] == 95.0


def test_a_computer_whose_clock_runs_ahead_cannot_keep_an_old_reading_on_top(
    tmp_path, pricing
):
    hub = new_hub(tmp_path)
    live, live_client = computer(tmp_path, hub, pricing, "pc-a")
    fast, fast_client = computer(tmp_path, hub, pricing, "pc-b")
    poll(live, reading(95, ago(seconds=60)), ago(seconds=58))
    push(live, live_client, pricing)

    # pc-b's clock is ten days fast. Its reading is five days old, which its own clock dates five days from now.
    ahead = timedelta(days=10)
    times = []
    for minute in range(3):
        real = NOW + timedelta(minutes=minute)
        poll(fast, reading(40, ago(days=5) + ahead), real + ahead)
        push(fast, fast_client, pricing, at=real)
        (kept,) = stored(hub, "source LIKE 'sync:pc-b:%'")
        times.append(kept["observed_at"])
        assert parse_utc(kept["polled_at"]) == real + timedelta(minutes=5)
        assert hub_weekly(hub, now=real)["pct"] == 95.0

    # The hub keeps the age pc-b measured on its own clock, so the time neither lands in the future nor
    # creeps forward with each push.
    assert set(times) == {stamp(NOW + timedelta(minutes=5) - timedelta(days=5))}


def test_a_reading_dated_after_its_own_poll_has_an_unknown_age(tmp_path, pricing):
    hub = new_hub(tmp_path)
    odd, odd_client = computer(tmp_path, hub, pricing, "pc-b")
    # The clock was set back after the tool cached this reading: it claims to be from two days ahead.
    poll(odd, reading(40, NOW + timedelta(days=2)), ago(seconds=5))
    assert shown(stored(odd))["readingAge"] == {"observedAt": None, "state": "unknown"}
    push(odd, odd_client, pricing)
    assert hub_weekly(hub)["readingAge"] == {"observedAt": None, "state": "unknown"}

    live, live_client = computer(tmp_path, hub, pricing, "pc-a")
    poll(live, reading(95, ago(minutes=20)), ago(minutes=20))
    push(live, live_client, pricing)
    assert hub_weekly(hub)["pct"] == 95.0


def test_a_hub_flags_an_old_reading_while_any_computer_is_using_the_tool(
    tmp_path, pricing
):
    hub = new_hub(tmp_path)
    idle, idle_client = computer(tmp_path, hub, pricing, "pc-a")
    busy, busy_client = computer(tmp_path, hub, pricing, "pc-b")
    poll(idle, reading(40, ago(days=2)), NOW)
    push(idle, idle_client, pricing)
    assert hub_weekly(hub)["readingAge"] == {
        "observedAt": stamp(ago(days=2)),
        "state": "old",
    }

    # The same account is used on another computer, which has no reading of its own.
    use_tool(busy, ago(minutes=1), "just-now")
    push(busy, busy_client, pricing)
    assert hub_weekly(hub)["readingAge"] == {
        "observedAt": stamp(ago(days=2)),
        "state": "old_in_use",
    }


def exported(local: Path) -> dict:
    """What ``local`` would push now. Each computer reports its own name, as real ones do."""
    body, _cursor = export_sync_batch(local, cursor=None, limit=1000)
    body["machine"]["name"] = local.stem
    return body


def as_0620_sends(body: dict) -> dict:
    """The same push from a computer on 0.6.20, which knows nothing of reading times."""
    old = copy.deepcopy(body)
    for item in old["quotas"]:
        item.pop("observed_at", None)
        assert set(item) == QUOTA_ROW_0620
    return old


def test_a_new_computer_adds_one_optional_field_to_claude_readings_only(tmp_path):
    local = tmp_path / "local.db"
    taken = ago(minutes=7)
    lane = {
        "limit_key": "weekly",
        "unit": "pct",
        "resets_at": stamp(RESET),
        "observed_at": stamp(taken),
    }
    grok = quotas.QuotaSample(
        provider_key="grok",
        label="Grok Build weekly",
        source="grok_local_billing",
        pct=10.0,
        **lane,
    )
    collectors = {
        "claude-code": lambda: quotas.claude_quota_samples(
            reading(40, taken), source="claude_code_cache"
        ),
        "grok": lambda: [grok],
    }
    quotas.poll_quotas(local, collectors=collectors, now=lambda: stamp(NOW))

    body = exported(local)

    assert set(body) <= REQUEST_0620
    sent = {(item["provider_key"], item["limit_key"]): item for item in body["quotas"]}
    assert set(sent) == {
        ("claude-code", "5h"),
        ("claude-code", "weekly"),
        ("grok", "weekly"),
    }
    assert set(sent[("claude-code", "weekly")]) == QUOTA_ROW_0620 | {"observed_at"}
    assert sent[("claude-code", "weekly")]["observed_at"] == stamp(taken)
    # A lane without a reading, and every other provider, is pushed exactly as 0.6.20 pushes it.
    assert set(sent[("claude-code", "5h")]) == QUOTA_ROW_0620
    assert set(sent[("grok", "weekly")]) == QUOTA_ROW_0620


def test_a_0620_computer_still_syncs_and_its_reading_has_an_unknown_age(
    tmp_path, pricing
):
    hub = new_hub(tmp_path)
    old = tmp_path / "old.db"
    poll(old, reading(40, ago(days=5)), ago(seconds=5))

    reply = apply_sync_push(
        hub, pricing, machine_id="pc-old", body=as_0620_sends(exported(old)), now=NOW
    )

    assert reply["ok"] is True
    (kept,) = stored(hub, "source LIKE 'sync:pc-old:%'")
    assert (kept["pct"], kept["observed_at"]) == (40.0, None)
    weekly = hub_weekly(hub)
    assert (weekly["pct"], weekly["readingAge"]) == (
        40.0,
        {"observedAt": None, "state": "unknown"},
    )

    # Beside a computer that says when its reading was taken, that reading is the one shown,
    # although the 0.6.20 computer polled later.
    new, new_client = computer(tmp_path, hub, pricing, "pc-new")
    poll(new, reading(95, ago(minutes=20)), ago(minutes=20))
    push(new, new_client, pricing)
    weekly = hub_weekly(hub)
    assert (weekly["pct"], weekly["readingAge"]["state"]) == (95.0, "fresh")


def test_two_0620_computers_are_still_ranked_by_their_polls(tmp_path, pricing):
    hub = new_hub(tmp_path)
    for name, pct, polled in (
        ("pc-a", 95, ago(seconds=60)),
        ("pc-b", 40, ago(seconds=5)),
    ):
        local = tmp_path / f"{name}.db"
        poll(local, reading(pct, ago(minutes=1)), polled)
        apply_sync_push(
            hub, pricing, machine_id=name, body=as_0620_sends(exported(local)), now=NOW
        )

    assert hub_weekly(hub)["pct"] == 40.0


@pytest.mark.parametrize(
    "bad",
    [
        "yesterday",
        1796644800,
        "2014-12-31T00:00:00Z",
        "2026-12-07T12:00:00" + "0" * 60 + "Z",
    ],
    ids=["not a time", "not text", "before any release", "too long"],
)
def test_a_malformed_reading_time_is_refused_like_any_other_timestamp(
    tmp_path, pricing, bad
):
    hub = new_hub(tmp_path)
    local = tmp_path / "local.db"
    poll(local, reading(40, ago(minutes=5)), NOW)
    body = exported(local)
    for item in body["quotas"]:
        item["observed_at"] = bad

    with pytest.raises(ValueError):
        apply_sync_push(hub, pricing, machine_id="pc-a", body=body, now=NOW)

    assert stored(hub, "1=1") == []


def test_a_hub_keeps_what_a_computer_said_last(tmp_path, pricing):
    hub = new_hub(tmp_path)
    local = tmp_path / "local.db"
    taken = ago(hours=1)

    def said(*, at: datetime, by_0620: bool = False):
        poll(local, reading(40, taken), at)
        body = as_0620_sends(exported(local)) if by_0620 else exported(local)
        apply_sync_push(hub, pricing, machine_id="pc-a", body=body, now=at)
        (kept,) = stored(hub, "source LIKE 'sync:%'")
        return kept["polled_at"], kept["observed_at"]

    assert said(at=ago(minutes=10)) == (stamp(ago(minutes=10)), stamp(taken))
    # The computer was put back on 0.6.20: its reading is confirmed again, with no time. Unknown, not stale-known.
    assert said(at=ago(minutes=5), by_0620=True) == (stamp(ago(minutes=5)), None)
    assert said(at=NOW) == (stamp(NOW), stamp(taken))
    # Receiving the same push twice changes nothing.
    apply_sync_push(hub, pricing, machine_id="pc-a", body=exported(local), now=NOW)
    assert [
        (found["polled_at"], found["observed_at"]) for found in stored(hub, "1=1")
    ] == [(stamp(NOW), stamp(taken))]


def test_a_hub_stores_a_reading_time_only_with_a_claude_reading(tmp_path, pricing):
    hub = new_hub(tmp_path)
    local = tmp_path / "local.db"
    initialize(local)
    body = exported(local)
    taken = stamp(ago(minutes=5))
    lane = {
        "limit_key": "weekly",
        "polled_at": stamp(NOW),
        "observed_at": taken,
        "is_payg": False,
    }
    body["quotas"] = [
        {
            **lane,
            "provider_key": "codex",
            "label": "Codex weekly window",
            "unit": "pct",
            "pct": 20.0,
            "source": "x",
        },
        {
            **lane,
            "provider_key": "claude-code",
            "label": "Claude weekly window — none",
            "unit": "unavailable",
            "source": "x",
        },
        {
            **lane,
            "provider_key": "claude-code-work",
            "label": "Claude weekly window",
            "unit": "pct",
            "pct": 30.0,
            "source": "x",
        },
    ]

    apply_sync_push(hub, pricing, machine_id="pc-a", body=body, now=NOW)

    with connect(hub) as connection:
        kept = dict(connection.execute("SELECT provider_key, observed_at FROM quotas"))
    assert kept == {"codex": None, "claude-code": None, "claude-code-work": taken}


def test_a_reading_sent_again_after_a_hub_restore_keeps_its_original_time(
    tmp_path, pricing
):
    hub = new_hub(tmp_path)
    local, client = computer(tmp_path, hub, pricing, "laptop")
    taken = ago(days=2)  # an old reading: sending it again must not make it look new

    def record(raw_id: str, when: datetime) -> None:
        use_tool(local, when, raw_id, tool="codex")

    record("a", ago(hours=4))
    poll(local, reading(40, taken), ago(hours=3))
    push(local, client, pricing, at=ago(hours=3))
    backup = Path(backup_database(hub, tmp_path / "hub-backup.db"))
    record("b", ago(hours=3))
    poll(local, reading(40, taken), ago(hours=2))
    push(local, client, pricing, at=ago(hours=2))

    # The hub is rolled back to its backup. The computer has kept re-reading the same cached value.
    restored = Hub(backup, pricing, "laptop")
    record("c", ago(hours=2))
    poll(local, reading(40, taken), NOW)
    result = push(local, restored, pricing, at=NOW)

    # The hub refused the first request and the computer sent again: this is the recovery path.
    assert result["ok"] is True and any(
        reply.get("usageRetry") for reply in restored.replies
    )
    (kept,) = stored(backup, "source LIKE 'sync:laptop:%'")
    assert (kept["pct"], kept["polled_at"], kept["observed_at"]) == (
        40.0,
        stamp(NOW),
        stamp(taken),
    )
    assert hub_weekly(backup)["readingAge"] == {
        "observedAt": stamp(taken),
        "state": "old",
    }


# ---- the HUD's cost ----


def test_the_hud_reads_tool_activity_once_and_no_query_depends_on_reading_times(
    tmp_path, pricing, monkeypatch
):
    statements: list[str] = []
    activity_reads: list[int] = []
    open_readonly, read_activity = (
        hud_data.connect_readonly,
        hud_data.active_provider_keys,
    )

    @contextmanager
    def traced(path):
        with open_readonly(path) as connection:
            connection.set_trace_callback(statements.append)
            yield connection

    def counted(*args, **kwargs):
        activity_reads.append(1)
        return read_activity(*args, **kwargs)

    monkeypatch.setattr(hud_data, "connect_readonly", traced)
    monkeypatch.setattr(hud_data, "active_provider_keys", counted)

    def one_hud_read(folder: Path, *, with_times: bool) -> tuple[int, dict]:
        hub = new_hub(folder)
        for name, pct, taken, polled in (
            ("pc-a", 95, ago(seconds=60), ago(seconds=58)),
            ("pc-b", 40, ago(days=5), ago(seconds=5)),
        ):
            local, client = computer(folder, hub, pricing, name)
            poll(local, reading(pct, taken if with_times else None), polled)
            push(local, client, pricing)
        statements.clear()
        activity_reads.clear()
        weekly = hub_weekly(hub)
        assert activity_reads == [1]
        assert not any("observed_at" in statement for statement in statements)
        return len(statements), weekly

    with_times, shown_with = one_hud_read(tmp_path / "with", with_times=True)
    without, shown_without = one_hud_read(tmp_path / "without", with_times=False)

    # Choosing by observation time happens on rows the HUD had already loaded.
    assert with_times == without and with_times > 0
    assert (shown_with["pct"], shown_without["pct"]) == (95.0, 40.0)


# ---- a database from before this change ----

ROWS_0620 = [
    ("claude-code", "weekly", "Claude weekly window", None, None, "pct", 40.0, stamp(RESET), "claude_code_cache", None, stamp(ago(minutes=3))),
    ("claude-code", "weekly", "Claude weekly window", None, None, "pct", 95.0, stamp(RESET), "sync:pc-a:claude_code_cache", None, stamp(ago(minutes=2))),
    ("codex", "weekly", "Codex weekly window", None, None, "pct", 20.0, stamp(RESET), "sync:pc-a:codex_local_telemetry", None, stamp(ago(minutes=1))),
]  # fmt: skip
COLUMNS_0620 = "provider_key, limit_key, label, used, allowance, unit, pct, resets_at, source, is_payg, polled_at"


def database_from_before(db: Path) -> None:
    """A database as 0.6.20 and today's prod leave it: readings stored, no observed_at column, no marker."""
    initialize(db)
    with connect(db) as connection:
        connection.executemany(
            f"INSERT INTO quotas({COLUMNS_0620}) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ROWS_0620,
        )
        connection.execute("ALTER TABLE quotas DROP COLUMN observed_at")
        connection.execute("DELETE FROM app_meta WHERE key=?", (MARKER,))


def shape(db: Path) -> dict:
    with connect(db) as connection:
        return {
            "columns": [
                found[1] for found in connection.execute("PRAGMA table_info(quotas)")
            ],
            "table": connection.execute(
                "SELECT sql FROM sqlite_master WHERE name='quotas'"
            ).fetchone()[0],
            "marker": connection.execute(
                "SELECT COUNT(*) FROM app_meta WHERE key=?", (MARKER,)
            ).fetchone()[0],
            "rows": [
                tuple(found)
                for found in connection.execute(
                    f"SELECT id, {COLUMNS_0620} FROM quotas ORDER BY id"
                )
            ],
        }


def test_a_database_from_before_this_change_upgrades_in_place_and_only_once(tmp_path):
    db = tmp_path / "spend.db"
    database_from_before(db)
    before = shape(db)
    assert (
        "observed_at" not in before["columns"]
        and before["marker"] == 0
        and len(before["rows"]) == 3
    )

    initialize(db)

    upgraded = shape(db)
    assert upgraded["columns"] == [*before["columns"], "observed_at"]
    assert (upgraded["marker"], upgraded["rows"]) == (1, before["rows"])
    with connect(db) as connection:
        assert {
            found[0] for found in connection.execute("SELECT observed_at FROM quotas")
        } == {None}
    # A reading stored before the upgrade has an unknown age, and loses to nothing it did not lose to before.
    assert shown(stored(db, "1=1"))["readingAge"] == {
        "observedAt": None,
        "state": "unknown",
    }

    # Running the upgrade again changes nothing.
    initialize(db)
    assert shape(db) == upgraded

    # A 0.6.20 build started on the upgraded database still stores its rows: it names its own columns.
    late = (
        "claude-code",
        "5h",
        "Claude 5-hour window",
        None,
        None,
        "pct",
        7.0,
        None,
        "claude_code_cache",
        None,
        stamp(NOW),
    )
    with connect(db) as connection:
        connection.execute(
            f"INSERT INTO quotas({COLUMNS_0620}) VALUES(?,?,?,?,?,?,?,?,?,?,?)", late
        )
    assert stored(db, limit="5h")[0]["observed_at"] is None


def test_an_interrupted_upgrade_changes_nothing_and_can_be_run_again(tmp_path):
    db = tmp_path / "spend.db"
    database_from_before(db)
    untouched = shape(db)
    with connect(db) as connection:
        # Stands in for a crash between adding the column and recording that it was added.
        connection.execute(
            f"CREATE TRIGGER power_cut BEFORE INSERT ON app_meta WHEN NEW.key='{MARKER}' "
            "BEGIN SELECT RAISE(ABORT, 'power cut'); END"
        )

    with pytest.raises(sqlite3.IntegrityError, match="power cut"):
        initialize(db)

    # The column went with the failed transaction: no half-upgraded table is left behind.
    assert shape(db) == untouched
    with connect(db) as connection:
        connection.execute("DROP TRIGGER power_cut")
    initialize(db)
    upgraded = shape(db)
    assert upgraded["columns"][-1] == "observed_at"
    assert (upgraded["marker"], upgraded["rows"]) == (1, untouched["rows"])


def test_a_table_that_already_has_the_column_only_gets_the_marker(tmp_path):
    db = tmp_path / "spend.db"
    initialize(db)
    taken = stamp(ago(hours=1))
    with connect(db) as connection:
        lane = {
            "provider_key": "claude-code",
            "limit_key": "weekly",
            "label": "Claude weekly window",
        }
        upsert_quota(
            connection,
            **lane,
            unit="pct",
            pct=40.0,
            source="claude_code_cache",
            polled_at=stamp(NOW),
            observed_at=taken,
        )
        connection.execute("DELETE FROM app_meta WHERE key=?", (MARKER,))
    before = shape(db)

    initialize(db)

    assert shape(db) == {**before, "marker": 1}
    assert stored(db)[0]["observed_at"] == taken


# ---- a paired computer's own readings beside its hub's ----


def test_a_paired_computer_does_not_put_its_own_older_reading_over_its_hubs(tmp_path):
    real = datetime.now(UTC)  # the overlay reads the clock itself
    reset = real + timedelta(days=2)
    local = tmp_path / "local.db"
    poll(local, reading(40, real - timedelta(days=5), reset=reset), real)
    from_hub = row(
        "pc-a",
        95.0,
        polled=real - timedelta(seconds=60),
        observed=real - timedelta(seconds=60),
        resets_at=stamp(reset),
    )
    cards = [
        card
        for card in aggregate._capacity_from_rows(
            [from_hub], now=real, month_to_date={}
        )
        if card["providerKey"] == "claude-code"
    ]

    def weekly(capacity):
        (card,) = sync._overlay_fresher_local_quotas(local, copy.deepcopy(capacity))
        return next(item for item in card["rows"] if item["limitKey"] == "weekly")

    # This computer polled last, but the hub's reading was taken five days later.
    kept = weekly(cards)
    assert (kept["pct"], kept["source"], kept["readingAge"]["state"]) == (
        95.0,
        "sync:pc-a:claude_code_cache",
        "fresh",
    )

    # A hub that predates reading ages sends none. A local reading with a known time is then shown, with that time.
    old_hub = copy.deepcopy(cards)
    for item in old_hub[0]["rows"]:
        item.pop("readingAge", None)
    own = weekly(old_hub)
    assert (own["pct"], own["source"]) == (40.0, "claude_code_cache")
    assert own["readingAge"] == {
        "observedAt": stamp(real - timedelta(days=5)),
        "state": "old",
    }

    # A local reading taken after the hub's replaces it at once, as before.
    poll(
        local,
        reading(55, real - timedelta(seconds=5), reset=reset),
        real + timedelta(seconds=1),
    )
    newest = weekly(cards)
    assert (newest["pct"], newest["readingAge"]["state"]) == (55.0, "fresh")


@pytest.mark.parametrize("local_polled_seconds_ago, expected", [(5, 12.0), (120, 80.0)])
def test_other_providers_local_readings_overlay_their_hubs_as_before(
    tmp_path, local_polled_seconds_ago, expected
):
    real = datetime.now(UTC)
    reset = stamp(real + timedelta(days=2))
    local = tmp_path / "local.db"
    lane = {
        "provider_key": "grok",
        "limit_key": "weekly",
        "label": "Grok Build weekly",
        "unit": "pct",
    }
    taken = stamp(real - timedelta(days=5))
    sample = quotas.QuotaSample(
        **lane,
        source="grok_local_billing",
        pct=12.0,
        resets_at=reset,
        observed_at=taken,
    )
    polled = real - timedelta(seconds=local_polled_seconds_ago)
    quotas.poll_quotas(
        local, collectors={"grok": lambda: [sample]}, now=lambda: stamp(polled)
    )
    from_hub = row(
        "pc-a", 80.0, polled=real - timedelta(seconds=60), **lane, resets_at=reset
    )
    cards = [
        card
        for card in aggregate._capacity_from_rows(
            [from_hub], now=real, month_to_date={}
        )
        if card["providerKey"] == "grok"
    ]

    (card,) = sync._overlay_fresher_local_quotas(local, copy.deepcopy(cards))

    weekly = next(item for item in card["rows"] if item["limitKey"] == "weekly")
    assert weekly["pct"] == expected and "readingAge" not in weekly


# ---- what the page prints ----

PAGE_CARDS = r"""
return fixture.providers.map((prov, index) => {
  const html = renderLimitGroup(prov, index, false);
  const text = (pattern) => { const found = html.match(pattern); return found ? found[1] : null; };
  return {
    key: prov.key,
    quiet: text(/<span class="provider-sub">([^<]*)<\/span>/),
    warning: text(/<div class="pc-age"[^>]*>([^<]*)<\/div>/),
    warningTitle: text(/<div class="pc-age" title="([^"]*)"/),
    spokenWarning: html.includes('<span class="sr-only">Old reading</span>'),
    bars: Object.fromEntries([...html.matchAll(/data-limit="([^"]*)" role="img" aria-label="([^"]*)"/g)].map(found => [found[1], found[2]])),
  };
});
"""


def test_the_card_shows_the_age_always_and_warns_only_about_an_old_reading_in_use(
    tmp_path,
):
    def lane(key, limit="weekly"):
        return {
            "provider_key": key,
            "limit_key": limit,
            "label": "Claude 5-hour window"
            if limit == "5h"
            else "Claude weekly window",
        }

    rows = [
        row("pc-a", 85.0, polled=NOW, observed=ago(days=5)),  # in use, see active below
        row(
            "pc-a",
            30.0,
            polled=NOW,
            observed=ago(minutes=3),
            **lane("claude-code-work"),
        ),
        row(
            "pc-a",
            30.0,
            polled=NOW,
            observed=ago(seconds=20),
            **lane("claude-code-now"),
        ),
        # In use and 20 hours old: under a day, so only its age is shown.
        row(
            "pc-a", 50.0, polled=NOW, observed=ago(hours=20), **lane("claude-code-home")
        ),
        # Three days old on an idle tool: old, and still no warning.
        row("pc-a", 50.0, polled=NOW, observed=ago(days=3), **lane("claude-code-idle")),
        row("pc-old", 60.0, polled=NOW, **lane("claude-code-lab")),
        # Two limits of one card read at different times: the card states the older one.
        row(
            "pc-a",
            10.0,
            polled=NOW,
            observed=ago(minutes=3),
            **lane("claude-code-two", "5h"),
        ),
        row("pc-a", 20.0, polled=NOW, observed=ago(hours=2), **lane("claude-code-two")),
        # One limit of known age and one of unknown age: the card does not claim an age for both.
        row("pc-old", 10.0, polled=NOW, **lane("claude-code-mixed", "5h")),
        row(
            "pc-a",
            20.0,
            polled=NOW,
            observed=ago(minutes=3),
            **lane("claude-code-mixed"),
        ),
        row(
            "pc-a",
            12.0,
            polled=NOW,
            observed=ago(days=5),
            provider_key="grok",
            label="Grok Build weekly",
        ),
    ]
    in_use = {"claude-code", "claude-code-work", "claude-code-home"}
    cards = aggregate._capacity_from_rows(
        rows, now=NOW, month_to_date={}, active=in_use
    )
    providers = merge_provider_entries({"tools": []}, hud={"capacity": cards}, now=NOW)
    ages = {
        (item["key"], window["limitKey"]): window["readingAge"]
        for item in providers
        for window in item["windows"]
    }
    assert ages[("claude-code", "weekly")] == {
        "observedAt": stamp(ago(days=5)),
        "state": "old_in_use",
    }
    assert ages[("claude-code-home", "weekly")]["state"] == "fresh"
    assert ages[("claude-code-idle", "weekly")]["state"] == "old"
    assert ages[("grok", "weekly")] is None

    page = {
        card["key"]: card
        for card in run_page(tmp_path, PAGE_CARDS, fixture={"providers": providers})
    }

    def quiet(key):
        return page[key]["quiet"].split(" · ")[-1]

    # Under a day old (in use or not), and old while the tool is idle: the age, quietly, at the end
    # of the line under the name.
    assert quiet("claude-code-now") == "last reading just now"
    assert quiet("claude-code-work") == "last reading 3m ago"
    assert quiet("claude-code-home") == "last reading 20h ago"
    assert quiet("claude-code-idle") == "last reading 3d ago"
    assert quiet("claude-code-two") == "last reading 2h ago"
    # Unknown: said in words, never as a time.
    assert quiet("claude-code-lab") == "reading age unknown"
    assert quiet("claude-code-mixed") == "reading age unknown"
    for key in (
        "claude-code-now",
        "claude-code-work",
        "claude-code-home",
        "claude-code-idle",
        "claude-code-two",
        "claude-code-lab",
        "claude-code-mixed",
    ):
        assert page[key]["warning"] is None and page[key]["spokenWarning"] is False

    # Over a day old while the tool is in use: a warning line of its own, in words, also for a
    # screen reader.
    flagged = page["claude-code"]
    assert flagged["warning"] == "Old reading · taken 5d ago"
    assert flagged["spokenWarning"] is True and "reading" not in flagged["quiet"]
    assert flagged["warningTitle"] == (
        "Claude Code is in use, but this reading was taken 5d ago and has not been refreshed since. "
        "It updates the next time Claude Code fetches its plan usage."
    )

    # Every bar says how old its own reading is.
    assert flagged["bars"]["weekly"].startswith("Weekly: 15% left. ")
    assert flagged["bars"]["weekly"].endswith(" · last reading 5d ago")
    assert page["claude-code-two"]["bars"]["5h"].endswith(" · last reading 3m ago")
    assert page["claude-code-mixed"]["bars"]["5h"].endswith(" · reading age unknown")

    # Another provider's card is what it was.
    grok = page["grok"]
    assert grok["warning"] is None and "reading" not in (grok["quiet"] or "")
    assert "reading" not in grok["bars"]["weekly"]


def test_reading_age_is_a_pure_function_of_the_stored_values():
    taken, polled = stamp(ago(hours=1)), stamp(NOW)
    known = {
        "provider_key": "claude-code",
        "unit": "pct",
        "observed_at": taken,
        "polled_at": polled,
    }

    assert reading_age.rank(known) == (1, ago(hours=1), NOW)
    assert reading_age.rank({**known, "observed_at": None}) == (0, NOW, NOW)
    assert reading_age.rank({**known, "unit": "unavailable"}) == (0, NOW, NOW)
    assert reading_age.rank({**known, "provider_key": "codex"}) == (0, NOW, NOW)
    assert reading_age.canonical("2026-12-07T11:00:00+00:00") == taken
    assert reading_age.canonical("soon") is None and reading_age.canonical(None) is None
