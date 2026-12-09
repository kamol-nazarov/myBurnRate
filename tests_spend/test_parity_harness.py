"""Fast checks that the accounting parity replay (bench/parity) is deterministic.

The full replay starts a hub and several BURNRATE processes and takes about
half a minute, so it is not run here: `python bench/parity/compare.py <baseline>
<candidate>` does that. These tests cover the parts that make its answer
trustworthy: identical fixtures every time, a clock that cannot move, a
network that cannot be reached, and a diff that sees a one-field change.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BENCH = Path(__file__).resolve().parents[1] / "bench" / "parity"


@pytest.fixture(scope="module")
def parity():
    """The harness modules, imported by path so they never shadow another test's imports."""
    sys.path.insert(0, str(BENCH))
    try:
        import compare, parity_fixtures, snapshot  # noqa: E401
        yield type("Parity", (), {"compare": compare, "fixtures": parity_fixtures, "snapshot": snapshot})
    finally:
        sys.path.remove(str(BENCH))
        for name in ("compare", "parity_fixtures", "parity_harness", "snapshot"):
            sys.modules.pop(name, None)


def _digest(root: Path) -> dict[str, str]:
    """A hash per file; SQLite files are hashed by their contents, not their page layout."""
    out = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix in {".db", ".sqlite"}:
            with sqlite3.connect(path) as connection:
                data = "\n".join(connection.iterdump()).encode()
        else:
            data = path.read_bytes()
        out[path.relative_to(root).as_posix()] = hashlib.sha256(data).hexdigest()
    return out


def test_fixtures_are_identical_on_every_run(parity, tmp_path):
    for name in parity.fixtures.COMPUTERS:
        parity.fixtures.write_computer(tmp_path / "one", name)
        parity.fixtures.write_computer(tmp_path / "two", name)
    parity.fixtures.write_admin_reports(tmp_path / "one" / "admin")
    parity.fixtures.write_admin_reports(tmp_path / "two" / "admin")
    first, second = _digest(tmp_path / "one"), _digest(tmp_path / "two")
    assert first == second
    assert len(first) > 100


def test_fixtures_cover_every_collector_and_the_hard_cases(parity, tmp_path):
    home = parity.fixtures.write_computer(tmp_path, "alpha")
    files = {path.relative_to(home).as_posix() for path in home.rglob("*") if path.is_file()}
    for expected in (".grok/logs/unified.jsonl", ".zcode/cli/db/db.sqlite", ".local/share/opencode/opencode.db",
                     ".traycer/app-assets/app-assets.db"):
        assert expected in files
    kinds = {
        "claude main": lambda name: name.startswith(".claude/projects/") and "/subagents/" not in name and name.endswith(".jsonl"),
        "claude sub-agent": lambda name: "/subagents/agent-" in name,
        "claude workflow": lambda name: "/subagents/workflows/" in name and name.endswith("agent-flow.jsonl"),
        "codex": lambda name: name.startswith(".codex/sessions/"),
        "muse": lambda name: name.startswith(".local/share/muse/"),
    }
    for label, matches in kinds.items():
        assert any(matches(name) for name in files), label
    # A second Claude account: its own folder and transcripts, plus sessions of the personal folder it ran.
    assert ".claude-work/.claude.json" in files and ".claude/session-env" not in files
    assert any(name.startswith(".claude-work/session-env/") for name in files)
    assert any(name.startswith(".claude-work/projects/") for name in files)
    transcripts = "".join(path.read_text(encoding="utf-8") for path in (home / ".claude").rglob("*.jsonl"))
    for needle in ("cache_creation_input_tokens", "ephemeral_1h_input_tokens", "claude-parity-unlisted-9", "<synthetic>"):
        assert needle in transcripts
    # Turns on both sides of the configured zone's midnight (05:00Z) and of a UTC midnight.
    stamps = {moment.isoformat() for moment in parity.fixtures.MOMENTS}
    assert "2026-11-28T04:59:30+00:00" in stamps and "2026-11-28T05:00:30+00:00" in stamps
    assert "2026-11-24T23:59:30+00:00" in stamps and "2026-11-25T00:00:30+00:00" in stamps
    assert max(parity.fixtures.MOMENTS) < parity.fixtures.NOW


def test_normaliser_rewrites_and_reports_each_rule(parity):
    normaliser = parity.snapshot.Normaliser()
    normaliser.literal("machine-abc123", "<machine:alpha>", "machine id")
    normaliser.pattern(r"dev-[0-9a-f]{8}", "<device>", "device stream")
    out = normaliser.apply({"machine-abc123": ["m:machine-abc123:x", {"s": "dev-0123abcd/dev-ffffffff"}], "n": 3})
    assert out == {"<machine:alpha>": ["m:<machine:alpha>:x", {"s": "<device>/<device>"}], "n": 3}
    assert {rule["rule"]: rule["matches"] for rule in normaliser.report()} == {"machine id": 2, "device stream": 2}


def test_diff_reports_the_path_of_every_difference(parity):
    old = {"hub": {"ledger": {"a": {"cost": "1.5", "tokens": 10}, "b": {"cost": "2"}}, "rows": [1, 2]}, "same": [1]}
    new = {"hub": {"ledger": {"a": {"cost": "1.6", "tokens": 10}, "c": {"cost": "2"}}, "rows": [1]}, "same": [1], "extra": 0}
    found = dict(parity.compare.differences(old, new))
    assert found["hub.ledger.a.cost"] == '"1.5" != "1.6"'
    assert found["hub.ledger.b"].endswith("(only in baseline)")
    assert found["hub.ledger.c"].endswith("(only in candidate)")
    assert found["hub.rows[1]"].endswith("(only in baseline)")
    assert found["extra"].endswith("(only in candidate)")
    assert len(found) == 5
    assert list(parity.compare.differences(old, json.loads(json.dumps(old)))) == []


def test_compare_exit_status_follows_the_differences(parity, tmp_path, capsys, monkeypatch):
    base, same, other = (tmp_path / name for name in ("base.json", "same.json", "other.json"))
    base.write_text('{"cost": "1.5"}')
    same.write_text('{"cost": "1.5"}')
    other.write_text('{"cost": "1.51"}')
    for candidate, status in ((same, 0), (other, 1)):
        monkeypatch.setattr(sys, "argv", ["compare.py", str(base), str(candidate), "--work", str(tmp_path / "w")])
        assert parity.compare.main() == status
    assert 'cost: "1.5" != "1.51"' in capsys.readouterr().out


def _run_launcher_code(code: str, **env: str) -> subprocess.CompletedProcess:
    environment = {key: os.environ[key] for key in ("SYSTEMROOT", "PATH") if key in os.environ}
    environment.update(env)
    return subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(BENCH)!r}); import launcher\n{code}"],
                          env=environment, capture_output=True, text=True, timeout=60)


def test_launcher_freezes_the_clock_and_keeps_zone_info():
    result = _run_launcher_code(
        "launcher._freeze_clock()\n"
        "import datetime, time, zoneinfo\n"
        "zone = zoneinfo.ZoneInfo('America/New_York')\n"
        "first = datetime.datetime.now(datetime.UTC)\n"
        "time.sleep(0.05)\n"
        "second = datetime.datetime.now(zone)\n"
        "print(first.isoformat(), second.isoformat(), second.tzinfo is zone, isinstance(datetime.datetime(2020, 1, 1), datetime.datetime))\n",
        PARITY_NOW="2026-12-01T18:30:00Z",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["2026-12-01T18:30:00+00:00", "2026-12-01T13:30:00-05:00", "True", "True"]


def test_launcher_refuses_any_address_outside_loopback():
    result = _run_launcher_code(
        "launcher._block_network()\n"
        "import socket\n"
        "for host in ('93.184.216.34', '10.0.0.5'):\n"
        "    try:\n"
        "        socket.create_connection((host, 80), timeout=1)\n"
        "    except OSError as error:\n"
        "        print('blocked' if 'parity harness' in str(error) else 'other:' + str(error))\n"
        "    else:\n"
        "        print('connected')\n"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["blocked", "blocked"]


def test_difference_report_survives_a_console_that_cannot_encode_it(tmp_path):
    base, other = tmp_path / "base.json", tmp_path / "other.json"
    base.write_text('{"label": "a \\u2248 b"}', encoding="ascii")
    other.write_text('{"label": "a \\u2260 b"}', encoding="ascii")
    result = subprocess.run([sys.executable, str(BENCH / "compare.py"), str(base), str(other), "--work", str(tmp_path / "w")],
                            env={**os.environ, "PYTHONIOENCODING": "cp1252"}, capture_output=True, timeout=60)
    assert result.returncode == 1, result.stderr
    assert b"1 difference(s)" in result.stdout
