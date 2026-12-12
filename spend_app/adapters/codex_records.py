"""Codex rollout reducer. Schema/reset/fork evidence: pinned Tokscale 4.15.1.

Known CLI originator codex_cli_rs also appears in OpenAI codex state/extract.rs
at 6924ce636b2186948f2332ac9460b5871b50aa2f. See NOTICE.
"""
import re
from dataclasses import dataclass, field, replace
from datetime import datetime

from spend_app.adapters.common import UsageRow, stable_id
from spend_app.adapters.event_identity import Observation
from spend_app.adapters.local_common import count, project_name
from spend_app.source_health import quarantine
from spend_app.timeutil import parse_utc

PARSER_VERSION = "codex-rollout-5"
ORIGINATORS = frozenset({"Codex Desktop", "codex_cli_rs", "codex-tui", "codex_exec", "T3 Code", "codex_sdk_ts"})
KINDS = frozenset({"cli", "exec", "vscode"})


def known_source(payload):
    origin = payload.get("originator")
    source = payload.get("source")
    if origin:
        return origin in ORIGINATORS
    if isinstance(source, str):
        return source in KINDS
    spawn = source.get("subagent", {}).get("thread_spawn") if isinstance(source, dict) and isinstance(source.get("subagent"), dict) else None
    return isinstance(spawn, dict) and isinstance(spawn.get("parent_thread_id"), str)


def parent_id(payload):
    if isinstance(payload.get("forked_from_id"), str):
        return payload["forked_from_id"]
    source = payload.get("source")
    agent = source.get("subagent") if isinstance(source, dict) else None
    spawn = agent.get("thread_spawn") if isinstance(agent, dict) else None
    return spawn.get("parent_thread_id") if isinstance(spawn, dict) else None


def uuid_millis(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-7[0-9a-fA-F]{3}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", value):
        return None
    return int(value.replace("-", "")[:12], 16)


def model_from(payload):
    info = payload.get("model_info")
    for value in (payload.get("model"), payload.get("model_name"), info.get("slug") if isinstance(info, dict) else None):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def usage_vector(raw):
    if not isinstance(raw, dict):
        return None
    inp, out = count(raw.get("input_tokens")), count(raw.get("output_tokens"))
    cache = count(raw.get("cached_input_tokens", raw.get("cache_read_input_tokens")))
    write = count(raw.get("cache_write_input_tokens", 0))
    total = count(raw.get("total_tokens"))
    if inp is None and out is None and total is None:
        return None
    if inp is not None and cache is not None and cache > inp:
        return None
    complete = all(value is not None for value in (inp, out, cache, write))
    values = (inp or 0, cache or 0, write or 0, out or 0)
    measured = total if total is not None else (values[0] + values[2] + values[3])
    if measured < values[0] + values[2] + values[3]:
        return {"values": (0, 0, 0, 0), "known": (False, False, False, False), "total": measured,
                "complete": False, "reasoning": None, "conflict": True}
    if measured != values[0] + values[2] + values[3]:
        complete = False
    return {"values": values, "known": tuple(value is not None for value in (inp, cache, write, out)), "total": measured, "complete": complete, "reasoning": count(raw.get("reasoning_output_tokens"))}


class ReplayRequired(Exception):
    """A revision reaches behind the retained tail, so reduce the whole file."""


@dataclass
class RolloutState:
    """Reduction boundary after a complete JSONL line. Never holds input records."""

    session: dict = field(default_factory=dict)
    current_model: str | None = None
    legacy_model: str | None = None
    legacy_session: str | None = None
    turn: str | None = None
    previous: dict | None = None
    accounted: tuple = (0, 0, 0, 0)
    accounted_total: int = 0
    # Last-only records already billed between cumulative snapshots.
    pending_values: tuple = (0, 0, 0, 0)
    pending_total: int = 0
    pending_complete: bool = True
    pending_known: tuple = (True, True, True, True)
    pending_reasoning: int | None = 0
    latest_time: datetime | None = None
    epoch: str = "initial"
    legacy_index: int = 0
    at_timestamp: dict = field(default_factory=dict)
    tail: Observation | None = None
    seen: frozenset[str] = frozenset()
    resumable: bool = False


def reduce_records(records, health, fallback_session, *, checkpoint=None):
    state = checkpoint if checkpoint is not None else RolloutState()
    session = state.session.copy()
    observations, aliases = {}, {}
    replaying = False  # never checkpoint while still replaying a fork
    own_turns = set()
    current_model, legacy_model = state.current_model, state.legacy_model
    legacy_session, turn = state.legacy_session, state.turn
    previous = state.previous
    accounted, accounted_total = state.accounted, state.accounted_total
    pending_values, pending_total = state.pending_values, state.pending_total
    pending_complete, pending_known = state.pending_complete, state.pending_known
    pending_reasoning = state.pending_reasoning
    latest_time, epoch = state.latest_time, state.epoch
    legacy_index = state.legacy_index
    at_timestamp = state.at_timestamp.copy()
    previous_key = None
    # A repeated counter can add legacy aliases or complete a coarse tail.
    # Never mutate the committed checkpoint, even on a failed transaction.
    prior_tail = state.tail
    if prior_tail is not None:
        previous_key = prior_tail.row.raw_id
        observations[previous_key] = prior_tail
        aliases[previous_key] = list(prior_tail.aliases)
    prior_count = len(state.seen) - len(observations)
    for outer in records:
        payload = outer.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = outer.get("type")
        when = parse_utc(str(outer.get("timestamp") or payload.get("timestamp") or ""))
        if kind == "session_meta":
            sid = payload.get("id") or payload.get("session_id") or fallback_session
            if not isinstance(sid, str) or not sid:
                health.note(quarantine("codex_session_identity_missing"))
                continue
            if not session:
                session = {"id": sid, "started_at": when, "project": None, "originator": payload.get("originator"), "supported_origin": known_source(payload), "forked_from_id": parent_id(payload), "thread_source": payload.get("thread_source")}
                cwd = payload.get("cwd")
                if isinstance(cwd, str):
                    session["project"] = project_name(cwd)
                replaying = bool(session["forked_from_id"])
                current_model = model_from(payload)
            if when is not None:
                legacy_session = sid
            continue
        if not session or not session["supported_origin"]:
            continue
        event = payload.get("type")
        if kind == "event_msg" and event == "task_started":
            tid = payload.get("turn_id")
            root_ms = uuid_millis(session["id"])
            turn_ms = uuid_millis(tid)
            start = payload.get("started_at")
            valid_start = isinstance(start, (int, float)) and session["started_at"] and start >= session["started_at"].timestamp()
            if not replaying or (root_ms is not None and turn_ms is not None and turn_ms >= root_ms) or valid_start:
                own_turns.add(tid)
            continue
        if kind == "turn_context":
            if payload.get("model"):
                legacy_model = str(payload["model"])
            turn = payload.get("turn_id") or turn
            if replaying:
                own = turn in own_turns
                root_ms, turn_ms = uuid_millis(session["id"]), uuid_millis(turn)
                if session.get("thread_source") == "user" and root_ms is not None and turn_ms is not None and turn_ms > root_ms:
                    own = True
                if own:
                    replaying = False
                    current_model = None
            current_model = model_from(payload) or current_model
            continue
        if kind != "event_msg" or event != "token_count":
            continue
        info = payload.get("info")
        if not isinstance(info, dict) or when is None:
            health.note(quarantine("codex_token_metadata_invalid"))
            continue
        current_model = model_from(payload) or model_from(info) or current_model
        last = usage_vector(info.get("last_token_usage"))
        cumulative = usage_vector(info.get("total_token_usage"))
        if (last and last.get("conflict")) or (cumulative and cumulative.get("conflict")):
            health.note(quarantine("codex_reported_total_component_conflict"))
        request = payload.get("request_id") or info.get("request_id")
        request = request if isinstance(request, str) and request else None
        legacy = None
        from spend_app.adapters.local_common import number as legacy_number
        old_last = info.get("last_token_usage")
        if isinstance(old_last, dict) and legacy_model and legacy_session and legacy_number(old_last.get("cached_input_tokens")) <= legacy_number(old_last.get("input_tokens")):
            # Preserve the index progression of the 0.3.0 parser, including
            # repeated snapshots that the new reducer no longer emits.
            legacy = f"codex-local:{legacy_session}:{outer.get('timestamp')}:{legacy_index}"
            legacy_index += 1
        if replaying:
            previous = cumulative or previous
            session["inherited_skipped"] = session.get("inherited_skipped", 0) + 1
            continue
        if latest_time and when < latest_time:
            health.note(quarantine("codex_stale_snapshot"))
            if legacy and previous_key:
                aliases.setdefault(previous_key, []).append(legacy)
            continue
        if not last and not cumulative:
            health.note(quarantine("codex_usage_components_unavailable"))
            continue
        model = current_model or "unknown"
        if model == "unknown":
            health.note(quarantine("codex_historical_model_unavailable"))
        selected = last
        form = "last"
        if cumulative:
            base = previous or {"values": accounted, "known": (True, True, True, True), "total": accounted_total, "complete": True, "reasoning": 0}
            if previous is not None and pending_total:
                base = {
                    **previous,
                    "values": tuple(a + b for a, b in zip(previous["values"], pending_values)),
                    "known": tuple(a and b for a, b in zip(previous["known"], pending_known)),
                    "total": previous["total"] + pending_total,
                    "complete": previous["complete"] and pending_complete,
                    "reasoning": (previous["reasoning"] + pending_reasoning
                                  if previous["reasoning"] is not None and pending_reasoning is not None else None),
                }
            delta_total = cumulative["total"] - base["total"]
            if delta_total < 0:
                # An evidenced hard reset starts with last == the new totals.
                # Otherwise retain the established counter, never append a guess.
                if last and last["complete"] and cumulative["complete"] and last["values"] == cumulative["values"] and last["total"] == cumulative["total"]:
                    epoch = stable_id(session["id"], turn, outer.get("timestamp"), "reset")
                    base = {"values": (0, 0, 0, 0), "known": (True, True, True, True), "total": 0, "complete": True, "reasoning": 0}
                    delta_total = cumulative["total"]
                else:
                    health.note(quarantine("codex_counter_regression_ignored"))
                    if legacy and previous_key:
                        aliases.setdefault(previous_key, []).append(legacy)
                    continue
            key = stable_id("codex-counter", session["id"], epoch, cumulative["total"])
            if delta_total == 0:
                if legacy and previous_key:
                    aliases.setdefault(previous_key, []).append(legacy)
                # A single coarse total can acquire its component breakdown.
                if key in observations and not observations[key].row.telemetry_complete and cumulative["complete"] and accounted_total == cumulative["total"] and prior_count + len(observations) == 1:
                    row = observations[key].row
                    values = cumulative["values"]
                    observations[key] = replace(observations[key], row=replace(row, input_tokens=values[0], cached_input_tokens=values[1], cache_write_tokens=values[2], output_tokens=values[3], unclassified_tokens=0, telemetry_complete=True))
                previous = cumulative
                pending_values, pending_total = (0, 0, 0, 0), 0
                pending_complete, pending_known, pending_reasoning = True, (True, True, True, True), 0
                continue
            values = tuple(value - prior for value, prior in zip(cumulative["values"], base["values"]))
            complete = cumulative["complete"] and base["complete"] and min(values) >= 0
            if complete:
                reasoning = None if cumulative["reasoning"] is None or base["reasoning"] is None or cumulative["reasoning"] < base["reasoning"] else cumulative["reasoning"]-base["reasoning"]
                selected = {"values": values, "total": delta_total, "complete": True, "reasoning": reasoning}
            elif last and last["total"] == delta_total:
                selected = last
            else:
                known = cumulative["known"]
                prior_known = base.get("known", (True, True, True, True))
                partial = tuple(value if known[i] and prior_known[i] and value >= 0 else 0 for i, value in enumerate(values))
                selected = {"values": partial, "total": delta_total, "complete": False, "reasoning": None}
            previous = cumulative
            pending_values, pending_total = (0, 0, 0, 0), 0
            pending_complete, pending_known, pending_reasoning = True, (True, True, True, True), 0
            form = "cumulative_delta"
        else:
            stamp = when.isoformat()
            index = at_timestamp.get((turn, stamp), 0)
            at_timestamp[(turn, stamp)] = index + 1
            key = stable_id("codex-request", session["id"], request or turn, None if request else stamp, None if request else index)
        counter_alias = None
        if request and form == "cumulative_delta" and last:
            if selected["total"] == last["total"] and selected["values"] == last["values"]:
                # An explicit request plus its matching per-request counter
                # delta proves the representation transition, not amounts alone.
                counter_alias = key
                key = stable_id("codex-request", session["id"], request, None, None)
                aliases.setdefault(key, []).append(counter_alias)
            elif base["total"] == 0:
                health.note(quarantine("codex_request_counter_interval_ambiguous"))
                selected, form = last, "last"
                key = stable_id("codex-request", session["id"], request, None, None)
        values = selected["values"]
        if values[1] > values[0]:
            values = (values[0], 0, values[2], values[3])
            selected = {**selected, "complete": False}
        unknown = max(0, selected["total"]-values[0]-values[2]-values[3]) if not selected["complete"] else 0
        row = UsageRow(source="codex_local", tool_key="codex", model_key=model, occurred_at=when, session_id=session["id"], project=session["project"], input_tokens=values[0], cached_input_tokens=values[1], cache_write_tokens=values[2], cache_write_1h_tokens=0, output_tokens=values[3], reasoning_tokens=selected["reasoning"], cost_usd=None, raw_id=key, telemetry_complete=selected["complete"], unclassified_tokens=unknown)
        components = (("counter_scope", stable_id(session["id"], epoch)), ("counter_start", base["total"]), ("counter_end", cumulative["total"]), ("counter_reset", epoch != "initial")) if form == "cumulative_delta" else ()
        if counter_alias:
            components += (("request_equivalent_counter", counter_alias),)
        if key in state.seen:
            # Corrections can affect old observations and their counter chain.
            # Replay the original order instead of guessing an earlier revision.
            raise ReplayRequired
        earlier = observations.get(key)
        old_values = (earlier.row.input_tokens, earlier.row.cached_input_tokens, earlier.row.cache_write_tokens, earlier.row.output_tokens) if earlier else (0, 0, 0, 0)
        old_total = earlier.row.input_tokens + earlier.row.cache_write_tokens + earlier.row.output_tokens + earlier.row.unclassified_tokens if earlier else 0
        if cumulative is None and previous is not None:
            if earlier and dict(earlier.components).get("counter_scope"):
                components = earlier.components
            elif not earlier and selected["total"]:
                # This last-only request occupies the next known interval.
                # Retaining it in the counter ledger also lets a full replay
                # refine an older, inflated interval when upgrading parsers.
                start = previous["total"] + pending_total
                components = (("counter_scope", stable_id(session["id"], epoch)),
                              ("counter_start", start), ("counter_end", start + selected["total"]),
                              ("counter_reset", epoch != "initial"))
        if earlier and old_values == values and old_total == selected["total"]:
            components = tuple({**dict(earlier.components), **dict(components)}.items())
        observations[key] = Observation(row, (), when.timestamp(), form, components=components)
        if legacy:
            aliases.setdefault(key, []).append(legacy)
        accounted = tuple(a+b-old for a,b,old in zip(accounted, values, old_values))
        accounted_total += selected["total"] - old_total
        if cumulative is None and previous is not None:
            pending_values = tuple(a + b - old for a, b, old in zip(pending_values, values, old_values))
            pending_total += selected["total"] - old_total
            pending_complete = pending_complete and selected["complete"]
            pending_known = tuple(a and b for a, b in zip(pending_known, selected["known"]))
            old_reasoning = earlier.row.reasoning_tokens if earlier else 0
            pending_reasoning = (pending_reasoning + selected["reasoning"] - old_reasoning
                                 if pending_reasoning is not None and selected["reasoning"] is not None
                                 and old_reasoning is not None else None)
        latest_time = when
        previous_key = key
        session["started_at"] = session["started_at"] or when
        health.note_ok()
    result = [replace(value, aliases=tuple(aliases.get(key, ()))) for key, value in observations.items()]
    if checkpoint is not None:
        state.resumable = bool(session.get("supported_origin") and not replaying)
        state.session = session.copy()
        state.current_model, state.legacy_model = current_model, legacy_model
        state.legacy_session, state.turn = legacy_session, turn
        state.previous = previous
        state.accounted, state.accounted_total = accounted, accounted_total
        state.pending_values, state.pending_total = pending_values, pending_total
        state.pending_complete, state.pending_known = pending_complete, pending_known
        state.pending_reasoning = pending_reasoning
        state.latest_time, state.epoch = latest_time, epoch
        state.legacy_index = legacy_index
        # Earlier timestamps cannot acquire new ordinals (stale guard above).
        stamp = latest_time.isoformat() if latest_time else None
        state.at_timestamp = {k: n for k, n in at_timestamp.items() if k[1] == stamp}
        state.seen = state.seen.union(observations)
        if previous_key:
            state.tail = replace(observations[previous_key], aliases=tuple(aliases.get(previous_key, ())))
        if prior_tail is not None and result[0] == prior_tail:
            result.pop(0)
    return session, result
