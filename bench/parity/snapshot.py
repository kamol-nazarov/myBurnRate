"""Replay the synthetic fixtures through one checkout and print its canonical accounting snapshot.

    python bench/parity/snapshot.py --repo <checkout> [--out snapshot.json] [--work <folder>] [--keep]

What runs (all through the checkout's CLI, `serve` processes and SQL reads):

  1. two spoke computers (alpha, beta) collect their own fixture homes;
  2. alpha also pulls the offline OpenAI and Anthropic organisation reports;
  3. both sync to a hub (`serve` with BURNRATE_CENTRAL_SERVER=1, registered over its API);
  4. alpha's same changes are replayed twice more, once from its already-synced
     data and once from a copy taken before the first push: the hub must not double;
  5. the hub and each spoke are read: SQL ledgers and roll-ups, plus the
     /api/spend/summary, /usage and /hud outputs for fixed windows.

Run twice on one checkout the output is byte-identical: the clock is frozen at
fixtures.NOW and every value that is not (random machine ids, this PC's host name,
folder paths, the hub's port) is rewritten by `Normaliser` and listed in
`meta.normalised` with how many times each rule matched.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).parent))

import parity_fixtures as fixtures  # noqa: E402
from parity_harness import Computer, Harness, free_port  # noqa: E402

# usage_events / unpriced_usage_events columns that carry no accounting meaning.
LEDGER_SKIP = {"id", "ingested_at"}
SUMMARY_WINDOWS = ("1d", "1w", "1mo", "mtd", "ytd", "All")
USAGE_PERIODS = ("today", "week", "month", "all")
ADMIN_RANGE = ("2026-11-27T00:00:00Z", "2026-11-30T00:00:00Z")


class Normaliser:
    """Rewrites values that legitimately differ between two identical runs."""

    def __init__(self) -> None:
        self.literals: list[tuple[str, str, str]] = []
        self.patterns: list[tuple[re.Pattern, str, str]] = []
        self.hits: dict[str, int] = defaultdict(int)

    def literal(self, value: str, replacement: str, why: str) -> None:
        if value:
            self.literals.append((value, replacement, why))

    def pattern(self, regex: str, replacement: str, why: str) -> None:
        self.patterns.append((re.compile(regex), replacement, why))

    def text(self, value: str) -> str:
        for old, new, why in self.literals:
            if old in value:
                self.hits[why] += value.count(old)
                value = value.replace(old, new)
        for regex, new, why in self.patterns:
            value, count = regex.subn(new, value)
            if count:
                self.hits[why] += count
        return value

    def apply(self, node):
        if isinstance(node, dict):
            return {self.text(key) if isinstance(key, str) else key: self.apply(value) for key, value in node.items()}
        if isinstance(node, list):
            return [self.apply(item) for item in node]
        return self.text(node) if isinstance(node, str) else node

    def report(self) -> list[dict]:
        rules = [(why, replacement) for _, replacement, why in self.literals] + [(why, replacement) for _, replacement, why in self.patterns]
        return sorted(({"rule": why, "becomes": replacement, "matches": self.hits.get(why, 0)} for why, replacement in dict(rules).items()),
                      key=lambda item: item["rule"])


# ---- SQL reads -------------------------------------------------------------

def _rows(database: Path, table: str) -> list[dict]:
    connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(f"SELECT * FROM {table}")]
    except sqlite3.OperationalError as error:
        return [{"unreadable": str(error)}]
    finally:
        connection.close()


def ledger(database: Path, table: str) -> dict[str, dict]:
    """Every stored event keyed by raw_id, without row ids or ingest stamps and without empty fields."""
    rows = {}
    for row in _rows(database, table):
        key = str(row.get("raw_id", row))
        rows[key] = {name: value for name, value in sorted(row.items()) if name not in LEDGER_SKIP and value is not None}
    return dict(sorted(rows.items()))


def ingest_runs(database: Path) -> list[dict]:
    keep = ("source", "status", "events_written", "error")
    rows = [{name: row.get(name) for name in keep} for row in _rows(database, "ingest_runs")]
    return sorted(rows, key=lambda row: json.dumps(row, sort_keys=True, default=str))


def _decimal(value) -> Decimal:
    return Decimal(repr(value))


def _local_day(stamp: str) -> str:
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return moment.astimezone(ZoneInfo(fixtures.TIMEZONE)).date().isoformat()


def rollups(events: dict[str, dict], unpriced: dict[str, dict], computer_of) -> dict:
    """Exact sums of the priced ledger by computer, provider, model and local day, plus unpriced counts."""
    groups: dict[str, dict] = {}
    tokens = ("input_tokens", "cached_input_tokens", "cache_write_tokens", "cache_write_1h_tokens", "output_tokens", "reasoning_tokens")
    for lane, rows in (("priced", events), ("unpriced", unpriced)):
        for raw_id, row in rows.items():
            key = "|".join((computer_of(raw_id), lane, row.get("source", ""), row.get("tool_key", ""), row.get("model_key", ""),
                            _local_day(row["occurred_at"])))
            group = groups.setdefault(key, {"events": 0, **{name: 0 for name in tokens}, "cost_usd": Decimal(0),
                                            "computed_cost_usd": Decimal(0), "reported_cost_events": 0})
            group["events"] += 1
            for name in tokens:
                group[name] += int(row.get(name) or 0)
            if row.get("cost_usd") is not None:
                group["cost_usd"] += _decimal(row["cost_usd"])
                group["reported_cost_events"] += 1
            group["computed_cost_usd"] += _decimal(row.get("computed_cost_usd") or 0)
    total = {"events": 0, "priced_events": len(events), "unpriced_events": len(unpriced),
             "cost_usd": Decimal(0), "computed_cost_usd": Decimal(0), "cache_read_tokens": 0, "cache_write_tokens": 0}
    for row in events.values():
        total["events"] += 1
        total["cost_usd"] += _decimal(row.get("cost_usd") or 0)
        total["computed_cost_usd"] += _decimal(row.get("computed_cost_usd") or 0)
        total["cache_read_tokens"] += int(row.get("cached_input_tokens") or 0)
        total["cache_write_tokens"] += int(row.get("cache_write_tokens") or 0)
    attribution: dict[str, dict] = {}
    for lane, rows in (("priced", events), ("unpriced", unpriced)):
        for raw_id, row in rows.items():
            key = "|".join((computer_of(raw_id), row.get("tool_key", ""), str(row.get("project")), str(row.get("session_id"))))
            cell = attribution.setdefault(key, {"priced": 0, "unpriced": 0, "computed_cost_usd": Decimal(0)})
            cell[lane] += 1
            cell["computed_cost_usd"] += _decimal(row.get("computed_cost_usd") or 0)
    text = lambda mapping: {key: {name: (str(value) if isinstance(value, Decimal) else value) for name, value in cell.items()}
                            for key, cell in sorted(mapping.items())}
    return {"groups": text(groups), "attribution": text(attribution), "totals": text({"all": total})["all"]}


# ---- API reads -------------------------------------------------------------

def api_reads(api, machines: dict[str, str], *, wide: bool) -> dict:
    """The reports the apps show, for fixed windows (the clock is frozen, so 'now' is fixed too).

    The hub (``wide``) is read for every window, two tool filters and each computer; a spoke for the all-time view.
    """
    out: dict[str, dict] = {}
    for window in SUMMARY_WINDOWS if wide else ("All",):
        out[f"summary window={window}"] = api.get(f"/api/spend/summary?window={window}&tool=all")
    for tool in ("claude-code", "codex") if wide else ():
        out[f"summary window=All tool={tool}"] = api.get(f"/api/spend/summary?window=All&tool={tool}")
    for period in USAGE_PERIODS if wide else ("all",):
        out[f"usage period={period}"] = api.get(f"/api/spend/usage?period={period}")
    for name, machine_id in sorted(machines.items()):
        out[f"summary window=All machine={name}"] = api.get(f"/api/spend/summary?window=All&tool=all&machine={machine_id}")
        out[f"usage period=all machine={name}"] = api.get(f"/api/spend/usage?period=all&machine={machine_id}")
    out["hud"] = api.get("/api/spend/hud")
    out["hud usage"] = api.get("/api/spend/hud/usage")
    return out


# ---- the replay ------------------------------------------------------------

def _sync_result(process) -> dict:
    last = (process.stdout.strip().splitlines() or ["{}"])[-1]
    try:
        body = json.loads(last)
    except ValueError:
        body = {"unparsed": last[:200]}
    keep = ("ok", "eventsWritten", "usageChangesSkipped", "usageRetry", "providerCostsPending", "error")
    return {"exit": process.returncode, **{name: body[name] for name in keep if name in body}}


def _backfill_result(process) -> dict:
    try:
        body = json.loads(process.stdout)
    except ValueError:
        return {"exit": process.returncode, "unparsed": (process.stdout or process.stderr)[-200:]}
    keep = ("source", "status", "eventsSeen", "eventsAccepted", "eventsWritten", "unpricedEventsWritten", "costBucketsSeen",
            "costBucketsWritten", "unpricedModels", "quarantined", "issues", "files", "duplicatesRemoved")
    return {"exit": process.returncode, **{name: body[name] for name in keep if name in body}}


def _copy_data(source: Computer, target: Computer) -> None:
    shutil.rmtree(target.data, ignore_errors=True)
    shutil.copytree(source.data, target.data)


def _add_work_lane(harness: Harness, alpha: Computer) -> dict:
    """Register alpha's second Claude account the way Settings does: add a profile for its folder.

    The serve process sees an empty home, so it collects nothing while the profile is being stored.
    """
    empty = harness.work / "empty-home"
    empty.mkdir(exist_ok=True)
    with alpha.serve(HOME=str(empty), USERPROFILE=str(empty)) as api:
        reply = api.post("/api/connections", {"source": "claude_local", "operation": "add_profile",
                                              "location": str(alpha.home / ".claude-work"), "name": "Work",
                                              "requestId": "5c0ffee5-0000-4000-8000-0000000000a1"})
    connection = reply.get("connection")
    if not isinstance(connection, dict):
        raise SystemExit(f"could not add the Work profile: {reply}")
    return {name: connection.get(name) for name in ("key", "name", "origin", "revision", "enabled")}


def _collect_in_service(spoke: Computer) -> None:
    """Let the running app collect, as it does for a configured account: opening the usage view starts a pass.

    A profile's own folder (alpha's Work account) is read there and not by `sync`. Waits until the pass has
    recorded its runs and nothing more is arriving.
    """
    def runs() -> int:
        connection = sqlite3.connect(f"file:{spoke.database.as_posix()}?mode=ro", uri=True)
        try:
            return connection.execute("SELECT COUNT(*) FROM ingest_runs").fetchone()[0]
        finally:
            connection.close()

    before = runs()
    with spoke.serve() as api:
        api.get("/api/spend/usage?period=all")
        deadline, last, steady = time.monotonic() + 120, before, 0
        while steady < 6 and time.monotonic() < deadline:
            time.sleep(1)
            now = runs()
            steady = steady + 1 if now == last and now > before else 0
            last = now
        if steady < 6:
            raise SystemExit("the app did not finish its collection pass")


def _fresh(work: Path) -> None:
    """Empty a scratch folder left by an earlier run; refuse any folder this harness did not create."""
    marker = work / ".parity-work"
    if work.exists() and any(work.iterdir()):
        if not marker.is_file():
            raise SystemExit(f"{work} is not empty and is not a parity scratch folder; pick another --work")
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    marker.write_text("parity scratch folder\n", encoding="utf-8")


def execute(repo: Path, work: Path) -> dict:
    _fresh(work)
    harness = Harness(repo, work)
    harness.prepare_fixtures()
    hub = harness.computer("hub", central=True)
    spokes = {name: harness.computer(name) for name in fixtures.COMPUTERS}
    dead = f"http://127.0.0.1:{free_port()}"
    sync: dict[str, dict] = {}
    admin: dict[str, dict] = {}
    lane_setup: dict = {}
    names: dict[str, str] = {}
    normaliser = Normaliser()

    with hub.serve() as hub_api:
        hub_url = hub_api.base
        normaliser.literal(hub_url, "<hub-url>", "the hub's loopback port")
        normaliser.literal(dead, "<dead-hub-url>", "an unused loopback port")
        for name, spoke in spokes.items():
            registered = hub_api.post("/api/machines", {"action": "register", "name": name, "os": "win32"})
            spoke.machine_id = registered["machine"]["id"]
            spoke.token_file.write_text(registered["token"], encoding="ascii")
            names[name] = spoke.machine_id
            normaliser.literal(spoke.machine_id, f"<machine:{name}>", f"random machine id the hub issued to {name}")
            normaliser.literal(registered["token"], "<token>", "machine token")
            assert spoke.cli("init").returncode == 0, spoke.cli("init").stderr
        if "alpha" in spokes:
            keys = {"OPENAI_ADMIN_KEY": "sk-parity-openai", "ANTHROPIC_ADMIN_KEY": "sk-parity-anthropic"}
            for source in ("openai-admin", "anthropic-admin"):
                admin[source] = _backfill_result(spokes["alpha"].cli("backfill", source, "--start", ADMIN_RANGE[0], "--end", ADMIN_RANGE[1], **keys))
        if "alpha" in spokes:
            lane_setup = _add_work_lane(harness, spokes["alpha"])
        for name, spoke in spokes.items():
            # Collect every local source, pushing nowhere (nothing listens on the dead address).
            collect = spoke.cli("sync", "--once", "--token-file", str(spoke.token_file), "--name", name, BURNRATE_HUB_URL=dead)
            sync[f"{name} collect only"] = _sync_result(collect)
        if "alpha" in spokes:
            _collect_in_service(spokes["alpha"])
        alpha_copy = harness.computer("alpha-before-push", source="alpha")
        _copy_data(spokes["alpha"], alpha_copy)
        alpha_copy.token_file = spokes["alpha"].token_file
        for name, spoke in spokes.items():
            push = spoke.cli("sync", "--once", "--token-file", str(spoke.token_file), "--name", name, BURNRATE_HUB_URL=hub_url)
            sync[f"{name} first push"] = _sync_result(push)
        hub_database_events = len(ledger(hub.database, "usage_events"))
        sync["alpha push again, nothing new"] = _sync_result(
            spokes["alpha"].cli("sync", "--once", "--token-file", str(spokes["alpha"].token_file), "--name", "alpha", BURNRATE_HUB_URL=hub_url))
        sync["alpha replay of its pre-push data"] = _sync_result(
            alpha_copy.cli("sync", "--once", "--token-file", str(spokes["alpha"].token_file), "--name", "alpha", BURNRATE_HUB_URL=hub_url))
        replay_events = len(ledger(hub.database, "usage_events"))
        machines_listing = hub_api.get("/api/machines")
        normaliser.literal(next((m["name"] for m in machines_listing.get("machines", []) if m.get("isLocal")), ""),
                           "<hub-host-name>", "this PC's host name, used as the hub's own computer name")
        hub_snapshot = {
            "ledger": ledger(hub.database, "usage_events"),
            "unpriced": ledger(hub.database, "unpriced_usage_events"),
            "provider_cost_buckets": _rows(hub.database, "provider_cost_buckets"),
            "pricing_gaps": _rows(hub.database, "pricing_gaps"),
            "machines": machines_listing,
            "api": api_reads(hub_api, names, wide=True),
        }
        hub_snapshot["replay"] = {"hub events before replay": hub_database_events, "hub events after replay": replay_events,
                                  "doubled": replay_events != hub_database_events}

    def hub_computer(raw_id: str) -> str:
        match = re.match(r"m:([^:]+):", raw_id)
        return match.group(1) if match else "hub"

    hub_snapshot["rollups"] = rollups(hub_snapshot["ledger"], hub_snapshot["unpriced"], hub_computer)

    computers: dict[str, dict] = {}
    for name, spoke in spokes.items():
        events, unpriced = ledger(spoke.database, "usage_events"), ledger(spoke.database, "unpriced_usage_events")
        computers[name] = {
            "ledger": events, "unpriced": unpriced, "ingest_runs": ingest_runs(spoke.database),
            "provider_cost_buckets": _rows(spoke.database, "provider_cost_buckets"), "pricing_gaps": _rows(spoke.database, "pricing_gaps"),
            "rollups": rollups(events, unpriced, lambda _raw, name=name: name),
        }
        with spoke.serve() as api:
            computers[name]["api"] = api_reads(api, {}, wide=False)

    snapshot = {
        "meta": {"harness": 1, "seed": fixtures.SEED, "now": fixtures.NOW.isoformat(), "timezone": fixtures.TIMEZONE,
                 "computers": list(fixtures.COMPUTERS)},
        "admin backfill": admin, "claude work lane": lane_setup, "sync": sync, "hub": hub_snapshot, "computers": computers,
    }
    snapshot = normaliser.apply(snapshot)
    snapshot["meta"]["normalised"] = normaliser.report()
    return snapshot


def main() -> int:
    # A report must never crash on a character the console cannot encode.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--repo", required=True, type=Path, help="the checkout to replay the fixtures through")
    parser.add_argument("--out", type=Path, help="write the JSON here instead of standard output")
    parser.add_argument("--work", type=Path, help="scratch folder (default: a new short folder under the temp area)")
    parser.add_argument("--keep", action="store_true", help="leave the scratch folder in place")
    args = parser.parse_args()
    work = args.work or Path(tempfile.mkdtemp(prefix="bp-", dir=_scratch_root()))
    try:
        snapshot = execute(args.repo, work)
    finally:
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
    text = json.dumps(snapshot, indent=1, sort_keys=True) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(text)
    return 0


def _scratch_root() -> Path:
    """BURNRATE_PARITY_WORK when set (keeps scratch out of a deep temp path), else the temp folder."""
    preferred = os.environ.get("BURNRATE_PARITY_WORK")
    if preferred:
        root = Path(preferred)
        root.mkdir(parents=True, exist_ok=True)
        return root
    return Path(tempfile.gettempdir())


if __name__ == "__main__":
    raise SystemExit(main())
