"""Reconcile partial per-call records for Copilot CLI and Qoder.

Strong identifiers win over fallbacks. An edge exists only when the source
provided both identifiers on a single record. Never match on text, time, token
totals or model. Store scoped hashes and measurement metadata only.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime

from spend_app.adapters.common import INCOMPLETE_TELEMETRY_ISSUE, UsageRow, stable_id
from spend_app.adapters.event_identity import stored_event
from spend_app.adapters.usage_repair import delete_event, read_meta, write_meta
from spend_app.credit_usage import decode_credit, reconcile_credit
from spend_app.db import TOOL_KEY_OVERRIDES
from spend_app.timeutil import iso_utc, parse_utc

# An index in this tuple is the rank of the identifier, strongest first.
Key = tuple[int, str]
INPUT, READ, WRITE, OUTPUT = 1, 2, 4, 8


@dataclass(frozen=True)
class Call:
    row: UsageRow
    keys: tuple[Key, ...]
    legacy: str | None
    measured: int = 0
    charge: int = 0  # missing, reconstructed from rates, or provider-metered
    credit_at: datetime | None = None
    credit_conflict: bool = False


def identifiers(
    tool: str, session: str, values: tuple
) -> tuple[tuple[Key, ...], str | None]:
    scope = (TOOL_KEY_OVERRIDES.get() or {}).get(tool, tool)
    prefix = f"{tool}-local"
    keys = []
    legacy = None
    for level, value in enumerate(values):
        if type(value) is int and value >= 0:
            normalized = str(value)
        elif isinstance(value, str) and value.strip():
            normalized = value.strip()
        else:
            continue
        if legacy is None:
            legacy = stable_id(
                prefix,
                session,
                value if tool == "copilot" and level == 0 else normalized,
            )
        keys.append((level, stable_id(prefix, scope, session, level, normalized)))
    return tuple(keys), legacy


def _parts(row):
    return (
        row.input_tokens - row.cached_input_tokens,
        row.cached_input_tokens,
        row.cache_write_tokens,
        row.output_tokens,
    )


def _merge_copilot(calls, issues):
    def rank(item):
        row = item.row
        return (
            item.measured.bit_count(),
            item.charge,
            row.occurred_at,
            _parts(row),
            row.reasoning_tokens if row.reasoning_tokens is not None else -1,
            row.cost_usd if row.cost_usd is not None else -1,
            row.model_key,
            row.project or "",
        )

    ordered = sorted(calls, key=rank, reverse=True)
    base = ordered[0]
    measured = 0
    components = []
    for index, bit in enumerate((INPUT, READ, WRITE, OUTPUT)):
        reported = [_parts(c.row)[index] for c in ordered if c.measured & bit]
        if reported:
            measured |= bit
        if len(set(reported)) > 1:
            issues.append("copilot_conflicting_token_counts")
        components.append(reported[0] if reported else 0)
    fresh, cached, writes, output = components
    metered = [c for c in ordered if c.charge == 2]
    if len({c.row.cost_usd for c in metered}) > 1:
        issues.append("copilot_conflicting_metered_costs")
    # A partial rate breakdown cannot be extrapolated to a fuller call.
    charge = next(iter(metered), None) or next(
        (c for c in ordered if c.charge == 1 and _parts(c.row) == tuple(components)),
        None,
    )
    reasoning = next(
        (
            c.row.reasoning_tokens
            for c in ordered
            if c.row.reasoning_tokens is not None and c.row.reasoning_tokens <= output
        ),
        None,
    )
    models = [c.row.model_key for c in ordered if c.row.model_key != "copilot:unknown"]
    if len(set(models)) > 1:
        issues.append("copilot_conflicting_models")
    row = replace(
        base.row,
        model_key=models[0] if models else base.row.model_key,
        input_tokens=fresh + cached,
        cached_input_tokens=cached,
        cache_write_tokens=writes,
        output_tokens=output,
        reasoning_tokens=reasoning,
        project=next((c.row.project for c in ordered if c.row.project), None),
        cost_usd=charge.row.cost_usd if charge else None,
        telemetry_complete=bool(measured & INPUT and measured & OUTPUT),
    )
    return replace(
        base, row=row, measured=measured, charge=charge.charge if charge else 0
    )


def _merge_qoder(calls, issues):
    def rank(item):
        row = item.row
        credit = decode_credit(row.credit_usage)
        amount = credit.list_credits if credit else 0
        return (
            row.input_tokens + row.output_tokens + row.cache_write_tokens,
            amount,
            credit is not None and credit.billable is not None,
            row.occurred_at,
            row.credit_usage or "",
            _parts(row),
            row.cache_write_1h_tokens,
            row.model_key,
            row.project or "",
        )

    ordered = sorted(calls, key=rank, reverse=True)
    best = ordered[0]
    if any(_parts(best.row)):
        components = list(_parts(best.row))
        measured = best.measured
        hour = best.row.cache_write_1h_tokens
        for i, bit in enumerate((INPUT, READ, WRITE, OUTPUT)):
            supplied = [c for c in ordered if c.measured & bit]
            if not supplied:
                continue
            if len({_parts(c.row)[i] for c in supplied}) > 1:
                issues.append("qoder_conflicting_token_counts")
            components[i] = _parts(supplied[0].row)[i]
            if bit == WRITE:
                hour = supplied[0].row.cache_write_1h_tokens
            measured |= bit
        fresh, cached, writes, output = components
        row = replace(
            best.row,
            input_tokens=fresh + cached,
            cached_input_tokens=cached,
            cache_write_tokens=writes,
            cache_write_1h_tokens=hour,
            output_tokens=output,
            telemetry_complete=bool(measured & INPUT and measured & OUTPUT),
            cost_usd=None,
        )
        best = replace(best, row=row, measured=measured)
    # Tokens and credit evidence can arrive on separate frames. Preserve
    # both, but the token-bearing call still has only one valuation.
    credits = [
        (item.credit_at or item.row.occurred_at, value, item.credit_conflict)
        for item in calls
        if (value := decode_credit(item.row.credit_usage)) is not None
    ]
    if credits:
        at, credit, conflict = reconcile_credit(credits)
        if conflict:
            issues.append("qoder_conflicting_credit_readings")
        best = replace(
            best,
            row=replace(best.row, credit_usage=credit.encode()),
            credit_at=at,
            credit_conflict=conflict,
        )
    return best


def _saved(connection, raw_id, incoming, meta):
    saved = stored_event(connection, raw_id)
    if saved is None:
        return None
    scope = (TOOL_KEY_OVERRIDES.get() or {}).get(incoming.tool_key, incoming.tool_key)
    if (saved["source"], saved["tool_key"], saved["session_id"]) != (
        incoming.source,
        scope,
        incoming.session_id,
    ):
        return None
    when = parse_utc(saved["occurred_at"])
    if when is None:
        return None
    row = replace(
        incoming,
        occurred_at=when,
        model_key=saved["model_key"],
        project=saved["project"],
        input_tokens=saved["input_tokens"],
        cached_input_tokens=saved["cached_input_tokens"],
        cache_write_tokens=saved["cache_write_tokens"],
        cache_write_1h_tokens=saved["cache_write_1h_tokens"],
        output_tokens=saved["output_tokens"],
        reasoning_tokens=saved["reasoning_tokens"],
        cost_usd=saved["cost_usd"],
        raw_id=raw_id,
        credit_usage=saved.get("credit_usage"),
        telemetry_complete=bool(saved.get("telemetry_complete", True)),
    )
    # Legacy zeros may mean that a thin duplicate arrived first.
    mask = sum(bit for bit, n in zip((INPUT, READ, WRITE, OUTPUT), _parts(row)) if n)
    return Call(
        row,
        (),
        None,
        meta.get("measured", mask),
        meta.get("charge", int(row.cost_usd is not None)),
        parse_utc(meta.get("credit_at")),
        meta.get("credit_conflict", False),
    )


def reconcile_calls(
    calls: list[Call], issues: list[str], connection=None, *, preview=None, counts=None
) -> list[UsageRow]:
    """Pure for file inspection, transactional with persisted aliases during collection."""
    if not calls:
        return []
    source = calls[0].row.source

    def meta_key(kind, key):
        return f"usage.{kind}.v1:" + stable_id(source, "call-v2", key)

    def read(kind, key):
        return (
            read_meta(connection, meta_key(kind, key), None)
            if connection is not None
            else None
        )

    def put(kind, key, value):
        if connection is not None and preview is None:
            write_meta(connection, meta_key(kind, key), value)

    candidates = defaultdict(set)
    pending = set()
    for item in calls:
        pending.update(item.keys)
        for k in item.keys[1:]:
            candidates[k].add(item.keys[0])
    # Follow stored edges even when this pass has only an old, weaker copy.
    stored = {}
    while pending:
        key = pending.pop()
        if key in stored:
            continue
        saved = read("alias", key[1]) if key[0] else None
        stored[key] = saved
        if saved:
            parent = tuple(saved)
            if parent[0] < key[0]:
                candidates[key].add(parent)
                pending.add(parent)
    owners = {}
    for key in sorted(stored):
        options = {owners.get(k, k) for k in candidates[key]}
        if stored[key] is False or len(options) > 1 or None in options:
            # The same message/usage id was seen with different strong IDs.
            # Keep the strong calls independent. Never reassign an ambiguous fallback.
            issues.append(f"{source}_ambiguous_call_identity")
            owners[key] = None
            if stored[key] is not False:
                put("alias", key[1], False)
        elif options:
            owner = next(iter(options))
            owners[key] = owner
            if stored[key] != list(owner):
                put("alias", key[1], list(owner))
        else:
            owners[key] = key

    groups = defaultdict(list)
    previous_keys = defaultdict(set)
    legacy_owners = defaultdict(set)
    for item in calls:
        owner = owners[item.keys[0]]
        if owner is not None:
            groups[owner].append(item)
            if item.legacy:
                legacy_owners[item.legacy].add(owner)
    for key, owner in owners.items():
        if owner is not None:
            previous_keys[owner].add(key)

    if counts is not None:
        accepted = sum(len(group) for group in groups.values())
        counts.update(
            observations=len(calls),
            calls=len(groups),
            merged=accepted - len(groups),
            unresolved=len(calls) - accepted,
            newCalls=0,
            correctedCalls=0,
            duplicateRows=0,
        )
    changes = preview if preview is not None else counts
    rows = []
    for owner, incoming in groups.items():
        combined = list(incoming)
        previous = {}
        primary = owner[1]
        current = None
        if connection is not None:
            for key in sorted(previous_keys[owner]):
                meta = read("identity", key[1])
                if key == owner:
                    current = meta
                if meta:
                    # Sorted strongest first. A former fallback can refer
                    # to the same target but still have an older field mask.
                    previous.setdefault(meta["raw_id"], meta)
            for item in incoming:
                if item.legacy and len(legacy_owners[item.legacy]) == 1:
                    previous.setdefault(item.legacy, {})
            for raw_id, meta in previous.items():
                old = _saved(connection, raw_id, incoming[0].row, meta)
                if old is not None:
                    if len(combined) == len(incoming):
                        primary = old.row.raw_id
                    combined.append(old)

        best = (
            _merge_copilot(combined, issues)
            if source == "copilot_local"
            else _merge_qoder(combined, issues)
        )
        result = replace(best.row, raw_id=primary)
        if not result.telemetry_complete:
            issues.append(f"{source.removesuffix('_local')}_incomplete_usage")
        saved = combined[len(incoming) :]
        if changes is not None:
            if not saved:
                changes["newCalls"] += 1
            elif saved[0].row != result:
                changes["correctedCalls"] += 1
            changes["duplicateRows"] += max(0, len(saved) - 1)
        if preview is None and connection is not None:
            for old in saved:
                if old.row.raw_id != primary:
                    delete_event(connection, old.row.raw_id)
                elif not old.row.telemetry_complete and result.telemetry_complete:
                    connection.execute(
                        "DELETE FROM coverage_gap_events WHERE raw_id=? AND issue=?",
                        (primary, INCOMPLETE_TELEMETRY_ISSUE),
                    )
            state = {
                "raw_id": primary,
                "measured": best.measured,
                "charge": best.charge,
            }
            if best.credit_at and best.credit_at != result.occurred_at:
                state["credit_at"] = iso_utc(best.credit_at)
            if best.credit_conflict:
                state["credit_conflict"] = True
            if state != current:
                put("identity", owner[1], state)
        rows.append(result)
    return sorted(rows, key=lambda r: (r.occurred_at, r.raw_id))
