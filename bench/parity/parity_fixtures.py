"""Deterministic synthetic usage sources for the accounting parity replay.

``write_computer(root, name)`` lays out one computer's home folder with a
source file for every local collector, in each tool's own on-disk format:

    claude  <home>/.claude/projects/<project>/<session>.jsonl   (+ sub-agent and workflow transcripts)
    codex   <home>/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl
    muse    <home>/.local/share/muse/<folder>/*.jsonl
    grok    <home>/.grok/logs/unified.jsonl
    zcode   <home>/.zcode/cli/db/db.sqlite
    opencode <home>/.local/share/opencode/opencode.db
    traycer <home>/.traycer/app-assets/app-assets.db

and ``write_admin_reports(root)`` writes the organisation usage and cost pages
the launcher serves in place of api.openai.com and api.anthropic.com.

Only the standard library is used, so the files are identical whichever
checkout the harness is testing. Everything is derived from SEED and the two
computer names; no clock, no machine path and no network is involved.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

SEED = 20261208
# The moment every checkout's clock is frozen at while the replay runs.
NOW = datetime(2026, 12, 1, 18, 30, tzinfo=UTC)
# The configured time zone. Its midnight is 05:00Z in winter and 04:00Z in summer time.
TIMEZONE = "America/New_York"
COMPUTERS = ("alpha", "beta")
# Everything is stamped before this instant so no source file looks newer than the frozen clock.
FILE_TIME = datetime(2026, 11, 30, 12, 0, tzinfo=UTC).timestamp()

# Hours before NOW at which turns happen: ordinary hours, the local-midnight
# edge (04:59:30Z and 05:00:30Z on 2026-11-28), the UTC-midnight edge, the end of summer time
# (2026-11-01, a 25-hour local day) and a turn on the current local day.
MOMENTS = (
    datetime(2026, 10, 31, 13, 0, tzinfo=UTC),
    datetime(2026, 11, 1, 4, 30, tzinfo=UTC),
    datetime(2026, 11, 1, 5, 30, tzinfo=UTC),
    datetime(2026, 11, 1, 6, 30, tzinfo=UTC),
    datetime(2026, 11, 9, 15, 0, tzinfo=UTC),
    datetime(2026, 11, 17, 9, 15, tzinfo=UTC),
    datetime(2026, 11, 24, 23, 59, 30, tzinfo=UTC),
    datetime(2026, 11, 25, 0, 0, 30, tzinfo=UTC),
    datetime(2026, 11, 28, 4, 59, 30, tzinfo=UTC),
    datetime(2026, 11, 28, 5, 0, 30, tzinfo=UTC),
    datetime(2026, 11, 29, 17, 45, tzinfo=UTC),
    datetime(2026, 11, 30, 3, 20, tzinfo=UTC),
    datetime(2026, 11, 30, 22, 10, tzinfo=UTC),
    datetime(2026, 12, 1, 3, 5, tzinfo=UTC),
    datetime(2026, 12, 1, 14, 40, tzinfo=UTC),
)

# Working folders as the tools record them: plain folders, T3 / Orca / Claude Code worktrees
# (each counts toward its repository) and a path written on another operating system.
PROJECTS = {
    "alpha": (r"C:\parity\northwind", r"C:\parity\.t3\worktrees\harbor-api\feat-a", r"C:\parity\notes-site\.claude\worktrees\spike-1"),
    "beta": ("/home/dev/northwind/src", r"D:\orca\workspaces\ledger-cli\pr-12", r"C:\parity\kiosk"),
}
# Known prices, one price the pricing cards do not list, and one model with a price in no card.
CLAUDE_MODELS = ("claude-opus-5", "claude-sonnet-5-5", "claude-haiku-4-5", "claude-parity-unlisted-9")
CODEX_MODELS = ("gpt-5.6-sol", "gpt-6.2-sol", "gpt-parity-unlisted-1")


def _uuid(rng: random.Random) -> str:
    return str(__import__("uuid").UUID(int=rng.getrandbits(128), version=4))


def _iso(moment: datetime, *, milli: bool = False) -> str:
    text = moment.strftime("%Y-%m-%dT%H:%M:%S")
    return text + (f".{moment.microsecond // 1000:03d}" if milli else "") + "Z"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    os.utime(path, (FILE_TIME, FILE_TIME))


def _jsonl(records) -> str:
    return "".join(json.dumps(record, sort_keys=True) + "\n" for record in records)


def _tokens(rng: random.Random, big: bool = False) -> tuple[int, int, int, int]:
    """(fresh input, cache read, cache write, output) tokens for one turn."""
    scale = 40 if big else 1
    return (rng.randint(5, 4000) * scale, rng.choice((0, 0, rng.randint(100, 90000))),
            rng.choice((0, rng.randint(50, 20000))), rng.randint(1, 3000) * scale)


# ---- Claude Code -----------------------------------------------------------

def _claude_record(rng, *, sid, cwd, model, when, request, usage, message=None):
    return {
        "type": "assistant", "timestamp": _iso(when, milli=True), "sessionId": sid, "cwd": cwd,
        "requestId": request, "uuid": _uuid(rng),
        "message": {"id": message or f"msg_{request}", "model": model, "usage": usage},
    }


def _claude_usage(fresh, read, write, out, *, hour: bool = False):
    usage = {"input_tokens": fresh, "cache_read_input_tokens": read,
             "cache_creation_input_tokens": write, "output_tokens": out}
    if write:
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": 0 if hour else write,
                                   "ephemeral_1h_input_tokens": write if hour else 0}
    return usage


def _write_claude(home: Path, name: str, rng: random.Random) -> None:
    projects = PROJECTS[name]
    root = home / ".claude" / "projects"
    default_sessions: list[str] = []
    for index, when in enumerate(MOMENTS):
        cwd = projects[index % len(projects)]
        # Claude Code names the folder after the working directory; shortened here so deep trees stay under Windows' path limit.
        folder = root / (re.sub(r"[^A-Za-z0-9]", "-", cwd)[-20:] + "-" + hashlib.sha1(cwd.encode()).hexdigest()[:6])
        sid = _uuid(rng)
        default_sessions.append(sid)
        model = CLAUDE_MODELS[index % len(CLAUDE_MODELS)]
        records = []
        for turn in range(1 + index % 3):
            moment = when + timedelta(seconds=40 * turn)
            fresh, read, write, out = _tokens(rng)
            request = f"req_{name}_{index}_{turn}"
            usage = _claude_usage(fresh, read, write, out, hour=bool(turn % 2))
            records.append(_claude_record(rng, sid=sid, cwd=cwd, model=model, when=moment, request=request, usage=usage))
            if turn == 0:
                # A streamed revision: the same request again with the final output count.
                revised = json.loads(json.dumps(records[-1]))
                revised["message"]["usage"]["output_tokens"] = out + 7
                revised["timestamp"] = _iso(moment + timedelta(seconds=2), milli=True)
                records.append(revised)
        records.append({"type": "assistant", "timestamp": _iso(when), "sessionId": sid, "uuid": _uuid(rng),
                        "message": {"id": f"synthetic_{index}", "model": "<synthetic>", "usage": {"input_tokens": 9}}})
        records.append({"type": "user", "timestamp": _iso(when), "sessionId": sid, "message": {"content": "no usage here"}})
        _write(folder / f"{sid}.jsonl", _jsonl(records))
        if index % 4 == 1:
            # The same transcript resumed under another session file: every turn is a replay.
            _write(folder / f"{_uuid(rng)}.jsonl", _jsonl(records))
        if index % 3 == 0:
            agent = [_claude_record(rng, sid=sid, cwd=cwd, model="claude-haiku-4-5", when=when + timedelta(minutes=2, seconds=n),
                                    request=f"req_{name}_{index}_agent{n}", usage=_claude_usage(*_tokens(rng), hour=bool(n % 2)))
                     for n in range(2)]
            _write(folder / sid / "subagents" / f"agent-{index:02d}.jsonl", _jsonl(agent))
        if index % 5 == 2:
            run = f"wf_{name}_{index}"
            flow = [_claude_record(rng, sid=sid, cwd=cwd, model="claude-sonnet-5-5", when=when + timedelta(minutes=3),
                                   request=f"req_{name}_{index}_flow", usage=_claude_usage(*_tokens(rng, big=True)))]
            base = folder / sid / "subagents" / "workflows" / run
            _write(base / "agent-flow.jsonl", _jsonl(flow))
            _write(base / "agent-flow.meta.json", json.dumps({"agent": "flow"}))
            _write(base / "journal.jsonl", _jsonl([{"type": "journal", "timestamp": _iso(when)}]))
    if name == "alpha":
        _write_work_account(home, rng, default_sessions)
    # One transcript with a line that is not JSON and a record with no usable timestamp.
    _write(root / "parity-broken" / f"{_uuid(rng)}.jsonl",
           "{not json\n" + _jsonl([{"type": "assistant", "sessionId": "x", "message": {"id": "m", "model": "claude-opus-5",
                                    "usage": {"input_tokens": 5, "output_tokens": 5}}}]))


def _write_work_account(home: Path, rng: random.Random, default_sessions: list[str]) -> None:
    """A second signed-in Claude account ("Work", ~/.claude-work) beside the personal one.

    Claude Code writes every transcript under ~/.claude/projects and records which account ran a session in
    that account's session-env folder, so sessions 3 and 6 above (in the personal projects folder) belong to Work;
    session 4 is personal. Work also has transcripts of its own.
    """
    _write(home / ".claude.json", json.dumps({"oauthAccount": {"accountUuid": "uuid-personal"}}))
    work = home / ".claude-work"
    _write(work / ".claude.json", json.dumps({"oauthAccount": {"accountUuid": "uuid-work"}}))
    for sid in (default_sessions[3], default_sessions[6]):
        _write(work / "session-env" / sid / ".keep", "")
    _write(home / ".claude" / "session-env" / default_sessions[4] / ".keep", "")
    cwd = PROJECTS["alpha"][1]
    for index, moment in enumerate((MOMENTS[5], MOMENTS[9], MOMENTS[12])):
        sid = _uuid(rng)
        records = [_claude_record(rng, sid=sid, cwd=cwd, model="claude-opus-5", when=moment + timedelta(minutes=10, seconds=30 * turn),
                                  request=f"req_work_{index}_{turn}", usage=_claude_usage(*_tokens(rng), hour=bool(turn % 2)))
                   for turn in range(3)]
        _write(work / "projects" / f"work-{index}" / f"{sid}.jsonl", _jsonl(records))


# ---- Codex -----------------------------------------------------------------

def _write_codex(home: Path, name: str, rng: random.Random) -> None:
    projects = PROJECTS[name]
    for index, when in enumerate(MOMENTS):
        sid = _uuid(rng)
        cwd = projects[(index + 1) % len(projects)]
        model = CODEX_MODELS[index % len(CODEX_MODELS)]
        records = [
            {"timestamp": _iso(when), "type": "session_meta",
             "payload": {"id": sid, "timestamp": _iso(when), "cwd": cwd, "originator": "codex_cli_rs"}},
            {"timestamp": _iso(when + timedelta(seconds=1)), "type": "turn_context", "payload": {"model": model, "turn_id": f"t{index}"}},
        ]
        for turn in range(2 + index % 2):
            fresh, read, write, out = _tokens(rng)
            inp = fresh + read
            event = {"timestamp": _iso(when + timedelta(seconds=10 * (turn + 1))), "type": "event_msg",
                     "payload": {"type": "token_count", "info": {"last_token_usage": {
                         "input_tokens": inp, "cached_input_tokens": read, "cache_write_input_tokens": write,
                         "output_tokens": out, "reasoning_output_tokens": out // 4,
                         "total_tokens": inp + write + out}}}}
            records.append(event)
            if turn == 0:
                records.append(event)  # the same record logged twice
        day = when.strftime("%Y/%m/%d")
        stamp = when.strftime("%Y-%m-%dT%H-%M-%S")
        _write(home / ".codex" / "sessions" / day / f"rollout-{stamp}-{sid}.jsonl", _jsonl(records))
        if index % 5 == 3:
            forked = json.loads(json.dumps(records))
            child = _uuid(rng)
            forked[0]["payload"].update(id=child, forked_from_id=sid)
            _write(home / ".codex" / "sessions" / day / f"rollout-{stamp}-{child}.jsonl", _jsonl(forked))


# ---- Muse Code -------------------------------------------------------------

def _write_muse(home: Path, name: str, rng: random.Random) -> None:
    models = ("muse-ember-1.0", "muse-spark-1.3", "muse-parity-unlisted-4")
    for index, when in enumerate(MOMENTS[::2]):
        sid = f"muse-{name}-{index}"
        records = []
        for turn in range(2):
            fresh, read, write, out = _tokens(rng)
            records.append({
                "recorded_at": int((when + timedelta(seconds=30 * turn)).timestamp() * 1_000_000),
                "payload_type": "runtime.session", "stream": {"id": sid},
                "payload": {"event": {"id": f"turn-{index}-{turn}", "kind": "model_completed",
                                      "model": models[index % len(models)], "cwd": PROJECTS[name][index % 3],
                                      "usage": {"input_tokens": fresh + read, "cached_tokens": read, "cache_read_tokens": read,
                                                "cache_write_tokens": write, "output_tokens": out, "reasoning_tokens": out // 5}}},
            })
        records.append({"recorded_at": int(when.timestamp() * 1_000_000) + 5, "payload_type": "runtime.session",
                        "stream": {"id": sid}, "payload": {"event": {"id": "checkpoint", "kind": "context_projection_checkpoint",
                                                                    "usage": {"input_tokens": 9_000_000, "output_tokens": 40_000}}}})
        _write(home / ".local" / "share" / "muse" / "workspace" / f"{sid}.jsonl", _jsonl(records))


# ---- Grok Build ------------------------------------------------------------

def _write_grok(home: Path, name: str, rng: random.Random) -> None:
    def line(ts, msg, ctx, sid):
        return {"ts": _iso(ts, milli=True), "src": "shell", "pid": 4242, "lvl": "info", "msg": msg, "ctx": ctx, "sid": sid}

    records = []
    for index, when in enumerate(MOMENTS[1::3]):
        sid = f"01a05fb0-{name[0]}{index:03d}-79a3-b111-1a1572034fe8"
        records.append(line(when - timedelta(seconds=40), "model changed", {"model": ("grok-4.6", "grok-parity-unlisted-5")[index % 2]}, sid))
        records.append(line(when - timedelta(seconds=30), "session created", {"cwd": PROJECTS[name][index % 3]}, sid))
        for turn in range(3):
            fresh, read, _write_tokens, out = _tokens(rng)
            records.append(line(when + timedelta(seconds=20 * turn), "shell.turn.inference_done",
                                {"loop_index": turn + 1, "model_elapsed_ms": 100 + turn, "attempts": 1, "prompt_tokens": fresh + read,
                                 "cached_prompt_tokens": read, "completion_tokens": out, "reasoning_tokens": out // 3,
                                 "tokens_per_sec": 99.5}, sid))
        records.append(line(when + timedelta(minutes=2), "shell.turn.inference_done",
                            {"loop_index": 9, "prompt_tokens": 0, "cached_prompt_tokens": 0, "completion_tokens": 0}, sid))
    _write(home / ".grok" / "logs" / "unified.jsonl", _jsonl(records))


# ---- SQLite sources --------------------------------------------------------

def _database(path: Path, statements, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with sqlite3.connect(path) as connection:
        for statement in statements:
            connection.execute(statement)
        for sql, values in rows:
            connection.executemany(sql, values)
    os.utime(path, (FILE_TIME, FILE_TIME))


def _write_zcode(home: Path, name: str, rng: random.Random) -> None:
    sessions, usage = [], []
    for index, when in enumerate(MOMENTS[::2]):
        sid = f"zc-{name}-{index}"
        sessions.append((sid, PROJECTS[name][index % 3].replace("\\", "/")))
        for turn in range(2):
            fresh, read, write, out = _tokens(rng)
            model = ("GLM-5.3-Flash", "glm-parity-unlisted-2")[(index + turn) % 2]
            status = "cancelled" if (index, turn) == (1, 1) else "completed"
            usage.append((f"zc-{name}-{index}-{turn}", sid, "builtin:zai-coding-plan", model, status,
                          int((when + timedelta(seconds=turn * 15)).timestamp() * 1000), fresh, out, out // 4, write, read,
                          json.dumps({"inputTokens": fresh, "cacheReadTokens": read})))
    _database(home / ".zcode" / "cli" / "db" / "db.sqlite", [
        "CREATE TABLE session(id TEXT PRIMARY KEY,directory TEXT)",
        "CREATE TABLE model_usage(id TEXT,session_id TEXT,provider_id TEXT,model_id TEXT,status TEXT,completed_at INTEGER,"
        "input_tokens INTEGER,output_tokens INTEGER,reasoning_tokens INTEGER,cache_creation_input_tokens INTEGER,"
        "cache_read_input_tokens INTEGER,raw_usage_json TEXT)"],
        [("INSERT INTO session VALUES(?,?)", sessions), ("INSERT INTO model_usage VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", usage)])


def _write_opencode(home: Path, name: str, rng: random.Random) -> None:
    sessions, messages = [], []
    for index, when in enumerate(MOMENTS[1::2]):
        sid = f"oc-{name}-{index}"
        model = ("glm-5.3-flash", "glm-parity-unlisted-3")[index % 2]
        totals = [0, 0, 0, 0]
        for turn in range(2):
            fresh, read, write, out = _tokens(rng)
            created = int((when + timedelta(seconds=turn * 20)).timestamp() * 1000)
            messages.append((f"om-{sid}-{turn}", sid, json.dumps({
                "id": f"om-{sid}-{turn}", "sessionID": sid, "role": "assistant", "providerID": "zai-coding-plan",
                "modelID": model, "tokens": {"input": fresh, "output": out, "reasoning": out // 4, "cache": {"read": read, "write": write}},
                "time": {"created": created, "completed": created + 900}})))
            totals = [totals[0] + fresh, totals[1] + out, totals[2] + read, totals[3] + write]
        done = int((when + timedelta(seconds=45)).timestamp() * 1000)
        sessions.append((sid, None, PROJECTS[name][index % 3].replace("\\", "/"), None,
                         json.dumps({"id": model, "providerID": "zai-coding-plan"}), None,
                         totals[0], totals[1], 0, totals[2], totals[3], done))
    _database(home / ".local" / "share" / "opencode" / "opencode.db", [
        "CREATE TABLE session(id TEXT, project_id TEXT, directory TEXT, path TEXT, model TEXT, cost REAL, tokens_input INTEGER,"
        " tokens_output INTEGER, tokens_reasoning INTEGER, tokens_cache_read INTEGER, tokens_cache_write INTEGER, time_updated INTEGER)",
        "CREATE TABLE message(id TEXT, session_id TEXT, data TEXT)"],
        [("INSERT INTO session VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", sessions), ("INSERT INTO message VALUES(?,?,?)", messages)])


def _write_traycer(home: Path, name: str, rng: random.Random) -> None:
    facts = []
    for index, when in enumerate(MOMENTS):
        for harness, model in (("claude", "claude-opus-5"), ("codex", "gpt-5.6-sol"), ("grok", "grok-parity-unlisted-5")):
            fresh, read, write, out = _tokens(rng)
            provider_cost = round(rng.uniform(0.01, 2.0), 4) if harness == "claude" and index % 2 else None
            facts.append((f"fact-{name}-{index}-{harness}", int(when.timestamp() * 1000) + 1000, f"chat-{name}-{index}", harness, model,
                          "measured" if index % 7 else "absent", fresh, read, write, out, out // 3, provider_cost,
                          "providerReported" if provider_cost else "modelPriced", f"tui-{name}-{index}"))
    _database(home / ".traycer" / "app-assets" / "app-assets.db", [
        "CREATE TABLE usage_analytics_facts(fact_id TEXT, occurred_at INTEGER, chat_id TEXT, harness_id TEXT, model TEXT,"
        " usage_completeness TEXT, uncached_input_tokens INTEGER, cache_read_input_tokens INTEGER, cache_creation_tokens INTEGER,"
        " output_tokens INTEGER, reasoning_tokens INTEGER, cost_usd REAL, cost_provenance TEXT, tui_session_id TEXT)"],
        [("INSERT INTO usage_analytics_facts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", facts)])


def write_computer(root: Path, name: str) -> Path:
    """Write computer ``name``'s home folder under ``root`` and return it."""
    home = Path(root) / name / "home"
    digest = hashlib.sha256(f"{SEED}:{name}".encode()).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    for writer in (_write_claude, _write_codex, _write_muse, _write_grok, _write_zcode, _write_opencode, _write_traycer):
        writer(home, name, rng)
    return home


# ---- Organisation usage reports -------------------------------------------

def write_admin_reports(directory: Path) -> None:
    """Pages for the OpenAI and Anthropic organisation reports (two usage pages, one cost page each)."""
    rng = random.Random(SEED)
    openai, anthropic = Path(directory) / "api.openai.com", Path(directory) / "api.anthropic.com"

    def hour(day, offset):
        return int(datetime(2026, 11, day, offset, tzinfo=UTC).timestamp())

    def openai_bucket(day, offset, model, project):
        start = hour(day, offset)
        return {"object": "bucket", "start_time": start, "end_time": start + 3600, "results": [{
            "object": "organization.usage.completions.result", "input_tokens": rng.randint(100, 9000),
            "output_tokens": rng.randint(10, 900), "input_cached_tokens": rng.randint(0, 80),
            "input_cache_write_tokens": rng.randint(0, 30), "num_model_requests": rng.randint(1, 9),
            "project_id": project, "model": model, "batch": False, "service_tier": "default"}]}

    pages = (
        [openai_bucket(27, 4, "gpt-5.6-sol", "proj_a"), openai_bucket(28, 5, "gpt-parity-unlisted-1", "proj_a")],
        [openai_bucket(29, 17, "gpt-6.2-sol", "proj_b")],
    )
    _write(openai / "v1_organization_usage_completions.1.json",
           json.dumps({"object": "page", "data": pages[0], "has_more": True, "next_page": "cursor-2"}))
    _write(openai / "v1_organization_usage_completions.cursor-2.json",
           json.dumps({"object": "page", "data": pages[1], "has_more": False, "next_page": None}))
    day = hour(28, 0)
    _write(openai / "v1_organization_costs.1.json", json.dumps({"object": "page", "has_more": False, "next_page": None, "data": [{
        "object": "bucket", "start_time": day, "end_time": day + 86400, "results": [
            {"object": "organization.costs.result", "amount": {"value": 12.3456789, "currency": "usd"}, "line_item": "completions", "project_id": "proj_a"},
            {"object": "organization.costs.result", "amount": {"value": 0.000001, "currency": "usd"}, "line_item": "images", "project_id": "proj_b"}]}]}))

    def anthropic_bucket(day, model, workspace):
        start = datetime(2026, 11, day, tzinfo=UTC)
        return {"starting_at": _iso(start), "ending_at": _iso(start + timedelta(days=1)), "results": [{
            "model": model, "workspace_id": workspace, "api_key_id": "apikey_parity", "uncached_input_tokens": rng.randint(100, 9000),
            "cache_read_input_tokens": rng.randint(0, 500), "cache_creation": {"ephemeral_5m_input_tokens": rng.randint(0, 300),
                                                                              "ephemeral_1h_input_tokens": rng.randint(0, 300)},
            "output_tokens": rng.randint(10, 900), "service_tier": "standard", "context_window": "0-200k",
            "server_tool_use": {"web_search_requests": 2}}]}

    _write(anthropic / "v1_organizations_me.1.json", json.dumps({"type": "organization", "id": "org_parity", "name": "Parity"}))
    _write(anthropic / "v1_organizations_usage_report_messages.1.json", json.dumps({"data": [
        anthropic_bucket(27, "claude-opus-5", "wrkspc_a"), anthropic_bucket(28, "claude-parity-unlisted-9", "wrkspc_a"),
        anthropic_bucket(29, "claude-sonnet-5-5", "wrkspc_b")], "has_more": False, "next_page": None}))
    start = datetime(2026, 11, 28, tzinfo=UTC)
    _write(anthropic / "v1_organizations_cost_report.1.json", json.dumps({"data": [{
        "starting_at": _iso(start), "ending_at": _iso(start + timedelta(days=1)), "results": [
            {"amount": "250.5", "currency": "USD", "description": "Claude Opus 5 token usage", "model": "claude-opus-5",
             "workspace_id": "wrkspc_a", "cost_type": "tokens", "token_type": "uncached_input_tokens"},
            {"amount": "0.0000125", "currency": "USD", "description": "Web search", "model": None,
             "workspace_id": "wrkspc_b", "cost_type": "web_search", "token_type": None}]}], "has_more": False, "next_page": None}))
