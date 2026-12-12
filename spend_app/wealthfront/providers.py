"""Provider entry merging and analytics window helpers for the desktop HUD."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime

from spend_app.opencode_providers import provider_tool_name
from spend_app.provider_urgency import (
    PROFILE_FAMILIES,
    assign_display_rank,
    build_funds_runway,
    build_pace,
    compute_urgency,
    window_has_current_reading,
)
from spend_app.wealthfront import _wf_attr


EDGE_HITS = {
    "left": 10,
    "right": 11,
    "top": 12,
    "topleft": 13,
    "topright": 14,
    "bottom": 15,
    "bottomleft": 16,
    "bottomright": 17,
}

SHORT_WINDOW_LABELS = {
    "5h": "5h",
    "weekly": "7d",
    "weekly-fable": "Fable 7d",
    "monthly": "30d",
    "gemini-5h": "Gemini 5h",
    "gemini-weekly": "Gemini 7d",
    "3p-5h": "3P 5h",
    "3p-weekly": "3P 7d",
    "balance": "Balance",
}

WINDOW_TIE_ORDER = {
    "5h": 0,
    "gemini-5h": 1,
    "3p-5h": 2,
    "weekly": 3,
    "weekly-fable": 4,
    "gemini-weekly": 5,
    "3p-weekly": 6,
    "monthly": 7,
}

SESSION_KEYS = ("5h", "gemini-5h", "3p-5h")
WEEKLY_KEYS = ("weekly", "weekly-fable", "gemini-weekly", "3p-weekly")
LABEL_SEPARATOR = " \u2014 "


def _compact_count(value: float | None) -> str:
    if value is None:
        return "0"
    num = float(value)
    if not math.isfinite(num):
        return "0"
    if abs(num) >= 1e9:
        return f"{num / 1e9:.1f}B"
    if abs(num) >= 1e6:
        return f"{num / 1e6:.1f}M"
    if abs(num) >= 1e3:
        return f"{num / 1e3:.1f}K"
    return f"{num:,.0f}"


def _clean_window_label(raw_label: str, limit_key: str) -> tuple[str, str]:
    text = str(raw_label or "").strip()
    reason = ""
    if LABEL_SEPARATOR in text:
        text, _, reason = text.partition(LABEL_SEPARATOR)
        text = text.strip()
        reason = reason.strip()
    text = (
        text.replace("Antigravity Gemini models · ", "Gemini · ")
        .replace("Antigravity Claude & GPT models · ", "Claude & GPT · ")
        .replace("Antigravity Claude/GPT models · ", "Claude / GPT · ")
        .replace(" remaining", "")
    )
    if not text:
        text = SHORT_WINDOW_LABELS.get(limit_key, limit_key or "Window")
    return text, reason


def _combine_tool_entries(tool_map: dict[str, dict], keys: tuple[str, ...]) -> dict:
    present = [tool_map[k] for k in keys if k in tool_map]
    if not present:
        return {}
    if len(present) == 1:
        return dict(present[0])
    tokens_sum = sum(int(item.get("tokens") or 0) for item in present)
    values = [
        float(item["valueUsd"])
        for item in present
        if isinstance(item.get("valueUsd"), (int, float))
    ]
    models: list[dict] = []
    for item in present:
        models.extend(m for m in (item.get("models") or []) if isinstance(m, dict))
    reasoning_vals = [
        int(item["reasoning"])
        for item in present
        if isinstance(item.get("reasoning"), (int, float))
    ]
    return {
        "key": keys[0],
        "name": present[0].get("name") or keys[0],
        "tokens": tokens_sum,
        "valueUsd": round(sum(values), 4) if values else None,
        "complete": all(item.get("complete", True) for item in present),
        "events": sum(int(item.get("events") or 0) for item in present),
        "unpricedEvents": sum(int(item.get("unpricedEvents") or 0) for item in present),
        "organization": any(bool(item.get("organization")) for item in present),
        "input": sum(int(item.get("input") or 0) for item in present),
        "cached": sum(int(item.get("cached") or 0) for item in present),
        "writes": sum(int(item.get("writes") or 0) for item in present),
        "output": sum(int(item.get("output") or 0) for item in present),
        "unclassified": sum(int(item.get("unclassified") or 0) for item in present),
        "reasoning": sum(reasoning_vals) if reasoning_vals else None,
        "models": models,
    }


_SOURCE_DISPLAY_NAMES = {
    "claude_local": ("claude-code", "Claude Code"),
    "codex_local": ("codex", "Codex"),
    "opencode_local": ("opencode-go", "OpenCode Go"),
    "zcode_local": ("zcode", "Z.AI Coding Plan"),
    "grok_local": ("grok", "Grok Build"),
    "antigravity_local": ("antigravity", "Antigravity"),
    "muse_local": ("muse", "Muse Code"),
    "copilot_local": ("copilot", "GitHub Copilot"),
    "qoder_local": ("qoder", "Qoder"),
    "minimax_local": ("minimax", "MiniMax Agent"),
    "openrouter": ("openrouter", "OpenRouter"),
    "deepseek": ("deepseek", "DeepSeek"),
}
_MULTI_PRIMARY_KEYS = PROFILE_FAMILIES


def _store_profile_index(connections: list[dict] | None) -> dict[str, dict]:
    """Map profile tool_keys (default and extra) to their store profile names."""
    index: dict[str, dict] = {}
    if not isinstance(connections, list):
        return index
    for conn in connections:
        if not isinstance(conn, dict):
            continue
        source = str(conn.get("source") or "").strip()
        default_key, default_display = _SOURCE_DISPLAY_NAMES.get(
            source, ("", str(conn.get("name") or source))
        )
        profiles = conn.get("profiles")
        if not isinstance(profiles, list):
            continue
        for prof in profiles:
            if not isinstance(prof, dict):
                continue
            pkey = str(prof.get("key") or "").strip()
            if not pkey:
                continue
            tkey = default_key if pkey == "default" else pkey
            if not tkey:
                continue
            index[tkey] = {
                "source": source,
                "profileKey": pkey,
                "name": str(prof.get("name") or "").strip(),
                "providerName": default_display,
                "plan": prof.get("plan"),
                "state": prof.get("state"),
            }
        removed = conn.get("removedProfileKeys")
        if isinstance(removed, list):
            for key in removed:
                if isinstance(key, str) and key:
                    index.setdefault(key, {"state": "disabled"})
    return index


_API_PROVIDER_SOURCE_MAP = {
    "openrouter": "openrouter",
    "api:openrouter": "openrouter",
    "deepseek": "deepseek",
    "api:deepseek": "deepseek",
    "openai_admin": "openai_admin",
    "api:openai_admin": "openai_admin",
    "openai": "openai_admin",
    "anthropic_admin": "anthropic_admin",
    "api:anthropic_admin": "anthropic_admin",
    "anthropic": "anthropic_admin",
}

_API_AUTH_SOURCES = frozenset(
    {"openrouter", "deepseek", "openai_admin", "anthropic_admin"}
)

_DEFAULT_KEY_TO_SOURCE = {
    default_key: source
    for source, (default_key, _display) in _SOURCE_DISPLAY_NAMES.items()
    if default_key
}

_AUTH_ERROR_PHRASES = (
    "rejected the key",
    "rejected the credential",
    "credential or its read scope",
    "authentication failed",
    "unauthorized",
    "forbidden",
    "invalid api key",
    "invalid key",
    "key was rejected",
    "key rejected",
    "replace it in connections",
    "key expired",
    "api key expired",
    "expired key",
    "expired api key",
    "token expired",
    "credential expired",
)
_AUTH_STATUS_RE = re.compile(r"\b(?:http\s*)?40[13]\b", re.IGNORECASE)


def _text_indicates_auth_error(text: object) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if any(phrase in low for phrase in _AUTH_ERROR_PHRASES):
        return True
    return bool(_AUTH_STATUS_RE.search(raw))


def _connection_index(connections: list[dict] | None) -> dict[str, dict]:
    index: dict[str, dict] = {}
    if not isinstance(connections, list):
        return index
    for conn in connections:
        if not isinstance(conn, dict):
            continue
        source = str(conn.get("source") or "").strip()
        if source:
            index[source] = conn
    return index


def _resolve_source_key(
    key: str,
    *,
    conn_by_source: dict[str, dict],
    store_profiles: dict[str, dict],
) -> str | None:
    prof = store_profiles.get(key)
    if isinstance(prof, dict) and prof.get("source"):
        return str(prof["source"])
    low = key.lower().strip()
    if low in _API_PROVIDER_SOURCE_MAP:
        return _API_PROVIDER_SOURCE_MAP[low]
    if key in conn_by_source:
        return key
    if low in _DEFAULT_KEY_TO_SOURCE:
        return _DEFAULT_KEY_TO_SOURCE[low]
    for default_key, source in _DEFAULT_KEY_TO_SOURCE.items():
        if low.startswith(default_key + "-"):
            return source
    return None


def _provider_auth_info(
    key: str,
    *,
    windows: list[dict],
    card: dict | None,
    conn_by_source: dict[str, dict],
    store_profiles: dict[str, dict],
) -> tuple[bool, str | None]:
    source_key = _resolve_source_key(
        key, conn_by_source=conn_by_source, store_profiles=store_profiles
    )
    conn = conn_by_source.get(source_key) if source_key else None
    is_api_source = bool(
        (isinstance(conn, dict) and str(conn.get("kind") or "").strip().lower() == "api")
        or (source_key in _API_AUTH_SOURCES)
    )
    if not is_api_source:
        return False, None
    auth_error = False
    if isinstance(conn, dict):
        conn_state = str(conn.get("state") or "").strip().lower()
        prof_states = {
            str(p.get("state") or "").strip().lower()
            for p in (conn.get("profiles") or [])
            if isinstance(p, dict)
        }
        in_attention = conn_state in {"needs_attention", "error"} or bool(
            prof_states & {"needs_attention", "error"}
        )
        if in_attention and (
            _text_indicates_auth_error(conn.get("detail"))
            or _text_indicates_auth_error(conn.get("error"))
            or any(
                str(p.get("state") or "").strip().lower() in {"needs_attention", "error"}
                and (
                    _text_indicates_auth_error(p.get("detail"))
                    or _text_indicates_auth_error(p.get("error"))
                )
                for p in (conn.get("profiles") or [])
                if isinstance(p, dict)
            )
        ):
            auth_error = True
    if not auth_error:
        for win in windows:
            if not isinstance(win, dict):
                continue
            if _text_indicates_auth_error(win.get("reason")) or _text_indicates_auth_error(
                win.get("label")
            ):
                auth_error = True
                break
    if not auth_error and isinstance(card, dict):
        if _text_indicates_auth_error(card.get("detail")) or _text_indicates_auth_error(
            card.get("error")
        ):
            auth_error = True
    return auth_error, source_key


def _default_provider_rank(key: str) -> tuple[int, str]:
    k = key.lower()
    if k == "claude-code":
        return (10, k)
    if k.startswith("claude-code-"):
        return (11, k)
    if k == "opencode-go":
        return (20, k)
    if k.startswith("opencode-go-"):
        return (21, k)
    if k == "opencode":
        return (22, k)
    if k.startswith("opencode-provider:"):
        return (23, k)
    if k == "zcode":
        return (24, k)
    if k.startswith("zcode-"):
        return (25, k)
    if k == "codex":
        return (30, k)
    if k.startswith("codex-"):
        return (31, k)
    if k == "antigravity":
        return (40, k)
    if k.startswith("antigravity-"):
        return (41, k)
    if k == "grok":
        return (50, k)
    if k.startswith("grok-"):
        return (51, k)
    if k == "openrouter":
        return (60, k)
    if k == "deepseek":
        return (70, k)
    if k == "muse":
        return (80, k)
    if k.startswith("muse-"):
        return (81, k)
    if k == "copilot" or k.startswith("copilot-"):
        return (82, k)
    if k == "qoder" or k.startswith("qoder-"):
        return (84, k)
    if k == "minimax" or k.startswith("minimax-"):
        return (86, k)
    return (90, k)

# Qoder credit-only rows store their pack list value as ``cost_usd``
# (adapters/qoder_local.py: ``original_credits``, else ``credits``, at
# $20/1,500 credits). Inverting that documented rate recovers the list
# credits. Token-bearing Qoder rows are priced normally and never take
# this path, and no other tool does either: a real zero-token day on a
# token-metered tool must not turn into "credits".
QODER_USD_PER_CREDIT = 20.0 / 1500.0
# Mirrors limits.ANTIGRAVITY_TRANSIENT_DETAIL; legacy stored failure labels
# collapse to this one note until the next CLI poll overwrites them.
ANTIGRAVITY_TRANSIENT_DETAIL = "Antigravity quota is temporarily unavailable."


def _is_qoder_key(key: str) -> bool:
    text = str(key or "").lower()
    return text == "qoder" or text.startswith("qoder-")


def _entry_has_usage(entry: dict | None) -> bool:
    if not entry:
        return False
    if int(entry.get("events") or 0) > 0:
        return True
    tokens = entry.get("tokens")
    if isinstance(tokens, (int, float)) and not isinstance(tokens, bool) and tokens > 0:
        return True
    value = entry.get("valueUsd")
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and value > 0
    )


def _credits_for_entry(key: str, entry: dict | None) -> float | None:
    """Reported list credits, including windows with both token and credit calls.

    Exact by construction: the adapter stored
    ``list_credits * (20/1500)`` as the row cost, so dividing the summed
    value by the same rate gives the summed list credits back.
    """
    if not entry or not _is_qoder_key(key):
        return None
    reported = entry.get("credits")
    if type(reported) in (int, float) and math.isfinite(reported) and reported >= 0:
        return round(float(reported), 4)
    tokens = entry.get("tokens")
    value = entry.get("valueUsd")
    if (
        isinstance(tokens, (int, float))
        and not isinstance(tokens, bool)
        and float(tokens) == 0
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) > 0
    ):
        return round(float(value) / QODER_USD_PER_CREDIT, 4)
    return None


def _models_with_credits(key: str, models) -> list[dict]:
    enriched: list[dict] = []
    for model in models or []:
        if not isinstance(model, dict):
            continue
        item = dict(model)
        credits = _credits_for_entry(key, item)
        if credits is not None:
            item["credits"] = credits
        enriched.append(item)
    return enriched


def _fallback_models(
    key: str, *, period_is_today: bool, today_fetched: bool, today_entry, week_entry
) -> list[dict]:
    """Last-7-days model rows for a Today view with no usage today.

    Requires today's report to have been fetched: without it, "no usage
    today" is unknown, not measured.
    """
    if not period_is_today or not today_fetched:
        return []
    if _entry_has_usage(today_entry) or not _entry_has_usage(week_entry):
        return []
    return _models_with_credits(key, week_entry.get("models") or [])


def _antigravity_quota_note(key: str, windows: list[dict]) -> str | None:
    """The plain quota-unavailable note for Antigravity, when no window reads.

    The note is the stored reason itself (update-the-CLI / sign-in /
    temporarily-unavailable, as limits.py wrote it), with the exception
    class name stripped from legacy labels and legacy failure wording
    collapsed to the transient note.
    """
    text = str(key or "").lower()
    if not (text == "antigravity" or text.startswith("antigravity-")):
        return None
    if not windows:
        return None
    for window in windows:
        if (
            window.get("remainingPct") is not None
            or window.get("remainingUsd") is not None
        ) and not window.get("unavailable") and window.get("unit") != "unavailable":
            return None
    for window in windows:
        reason = str(window.get("reason") or "")
        if not reason:
            continue
        if "quota lookup failed" in reason:
            return ANTIGRAVITY_TRANSIENT_DETAIL
        return _clean_antigravity_reason(reason)
    return None


def _clean_antigravity_reason(reason: str) -> str:
    """Drop the exception class name from a legacy stored failure reason."""
    return re.sub(r"quota lookup failed \(\w+\)\.", "quota lookup failed.", reason)


def _usage_telemetry(
    entry: dict,
    *,
    day_tokens: int | None,
    week_tokens: int | None,
    week_basis: str | None,
    session_tokens: int | None = None,
    has_session: bool = False,
    day_credits: float | None = None,
    week_credits: float | None = None,
) -> dict:
    credit_metered = day_credits is not None or week_credits is not None
    return {
        **{key: entry[key] for key in ("credits", "billedCredits", "knownBilledCredits",
                                      "creditEvents", "unknownBilledCreditEvents") if key in entry},
        "organization": bool(entry.get("organization")),
        "burn": {
            "dayTokens": day_tokens,
            "sessionTokens": session_tokens,
            "hasSession": has_session,
            "weekTokens": week_tokens,
            "weekBasis": week_basis,
            **({"creditMetered": True} if credit_metered else {}),
            **({"dayCredits": day_credits} if day_credits is not None else {}),
            **({"weekCredits": week_credits} if week_credits is not None else {}),
        },
        "tokens": int(entry.get("tokens") or 0),
        "valueUsd": entry.get("valueUsd"),
        "complete": entry.get("complete", True),
        "input": int(entry.get("input") or 0),
        "cached": int(entry.get("cached") or 0),
        "writes": int(entry.get("writes") or 0),
        "output": int(entry.get("output") or 0),
        **({"unclassified": int(entry["unclassified"])} if entry.get("unclassified") else {}),
        "reasoning": entry.get("reasoning"),
        "models": entry.get("models") or [],
    }


def merge_provider_entries(
    period_report: dict,
    hud: dict | None = None,
    hud_usage: dict | None = None,
    today_report: dict | None = None,
    week_report: dict | None = None,
    provider_order: list[str] | None = None,
    connections: list[dict] | None = None,
    local_machine_id: str = "local",
    machine: str = "all",
    *,
    now: datetime | None = None,
) -> list[dict]:
    """Merge live quota/balance lanes with recorded token telemetry across accounts."""
    now = now or datetime.now(UTC)
    capacity = (hud or {}).get("capacity") if isinstance(hud, dict) else []
    if not isinstance(capacity, list):
        capacity = []
    window_tokens_all = (
        (hud_usage or {}).get("windowTokens") if isinstance(hud_usage, dict) else {}
    )
    if not isinstance(window_tokens_all, dict):
        window_tokens_all = {}

    store_profiles = _store_profile_index(connections)
    conn_by_source = _connection_index(connections)
    hidden = set()
    if machine in ("all", local_machine_id) or period_report.get("scope") == "local-fallback":
        hidden = {key for key, profile in store_profiles.items() if profile["state"] == "disabled"}
    if hidden and machine == "all" and period_report.get("scope") != "local-fallback":
        # Keep readings from other computers even when this computer stopped tracking the provider.
        scoped_capacity = []
        for card in capacity:
            key = str(card.get("providerKey") or "").strip() if isinstance(card, dict) else ""
            if key not in hidden:
                scoped_capacity.append(card)
                continue
            rows = []
            for row in card.get("rows") or []:
                source = str(row.get("source") or "") if isinstance(row, dict) else ""
                kind, _, origin = source.partition(":")
                origin = origin.partition(":")[0]
                if kind == "sync" and origin and origin != local_machine_id:
                    rows.append(row)
            if rows:
                hidden.discard(key)
                balance = next((row.get("used") for row in rows if row.get("limitKey") == "balance"), None)
                scoped_capacity.append({**card, "rows": rows, "fundsRemainingUsd": balance, "fundsRunway": None})
        capacity = scoped_capacity

    period_tools = {
        str(t["key"]): t
        for t in (period_report.get("tools") or [])
        if isinstance(t, dict) and t.get("key")
    }
    today_tools = {
        str(t["key"]): t
        for t in ((today_report or {}).get("tools") or [])
        if isinstance(t, dict) and t.get("key")
    }
    week_tools = {
        str(t["key"]): t
        for t in ((week_report or {}).get("tools") or [])
        if isinstance(t, dict) and t.get("key")
    }
    period_is_today = (
        str(period_report.get("period") or "") == "today" or period_report is today_report
    )

    capacity_keys = {
        str(c.get("providerKey") or "").strip()
        for c in capacity
        if isinstance(c, dict) and c.get("providerKey") and c["providerKey"] not in hidden
    }
    multi_primary_keys = {
        pk
        for pk in _MULTI_PRIMARY_KEYS
        if pk in capacity_keys and any(k.startswith(pk + "-") for k in capacity_keys)
    }

    consumed_usage_keys: set[str] = set()
    providers: list[dict] = []

    for card in capacity:
        if not isinstance(card, dict):
            continue
        key = str(card.get("providerKey") or "").strip()
        if not key or key in hidden:
            continue

        if key == "opencode" and "zcode" not in capacity_keys:
            usage_keys: tuple[str, ...] = ("opencode", "zcode")
        else:
            usage_keys = (key,)
        consumed_usage_keys.update(usage_keys)

        period_entry = _combine_tool_entries(period_tools, usage_keys)
        today_entry = _combine_tool_entries(today_tools, usage_keys)
        week_entry = _combine_tool_entries(week_tools, usage_keys)

        raw_title = str(
            card.get("title")
            or card.get("providerName")
            or period_entry.get("name")
            or key
        ).strip()
        acct_label = str(card.get("accountLabel") or "").strip()
        if acct_label and raw_title.endswith(" · " + acct_label):
            display_name = raw_title[: -(len(acct_label) + 3)].strip()
            badge = acct_label
        elif " · " in raw_title and any(
            key.startswith(pk + "-") for pk in _MULTI_PRIMARY_KEYS
        ):
            display_name, _, tail_label = raw_title.partition(" · ")
            display_name = display_name.strip()
            badge = acct_label or tail_label.strip()
        else:
            display_name = raw_title
            badge = acct_label

        store_prof = store_profiles.get(key)
        if store_prof and store_prof.get("name"):
            if store_prof["profileKey"] != "default":
                badge = store_prof["name"]
                if display_name == key or display_name == raw_title:
                    display_name = store_prof["providerName"]
            elif store_prof["name"] != "Default":
                badge = store_prof["name"]

        if key in multi_primary_keys and not badge:
            badge = "Primary"
        elif key == "opencode" and not badge:
            if "z.ai" in display_name.lower():
                badge = "OpenCode"
            elif "opencode-go" in capacity_keys and card.get("plan"):
                badge = str(card["plan"])

        wt_provider = window_tokens_all.get(key)
        if not isinstance(wt_provider, dict):
            wt_provider = {}

        windows: list[dict] = []
        for row in card.get("rows") or []:
            if not isinstance(row, dict):
                continue
            limit_key = str(row.get("limitKey") or "").strip()
            clean_lbl, reason = _clean_window_label(
                str(row.get("label") or ""), limit_key
            )
            unit = str(row.get("unit") or "pct")
            unavailable = bool(row.get("unavailable"))
            raw_pct = row.get("pct")
            if (
                unit != "usd"
                and not unavailable
                and isinstance(raw_pct, (int, float))
                and math.isfinite(float(raw_pct))
            ):
                used_pct: float | None = max(0.0, min(100.0, float(raw_pct)))
                rem_pct: float | None = max(0.0, min(100.0, 100.0 - used_pct))
            else:
                used_pct = None
                rem_pct = None

            used_amt = (
                float(row["used"])
                if isinstance(row.get("used"), (int, float))
                and math.isfinite(float(row["used"]))
                else None
            )
            allowance = (
                float(row["allowance"])
                if isinstance(row.get("allowance"), (int, float))
                and math.isfinite(float(row["allowance"]))
                else None
            )
            rem_credits = (
                max(0.0, allowance - used_amt)
                if unit == "credits" and allowance is not None and used_amt is not None
                else None
            )
            rem_usd = used_amt if unit == "usd" else None

            wt_entry = wt_provider.get(limit_key)
            win_tok = (
                int(wt_entry["tokens"])
                if isinstance(wt_entry, dict)
                and isinstance(wt_entry.get("tokens"), (int, float))
                else None
            )
            forecast_line = (
                str(row["forecast"].get("line") or "")
                if isinstance(row.get("forecast"), dict)
                else ""
            )
            runway_line = (
                str(row["runway"].get("line") or "")
                if isinstance(row.get("runway"), dict)
                else ""
            )

            windows.append(
                {
                    "limitKey": limit_key,
                    "shortLabel": SHORT_WINDOW_LABELS.get(
                        limit_key, clean_lbl[:12] or "Window"
                    ),
                    "label": clean_lbl,
                    "reason": reason,
                    "unit": unit,
                    "usedPct": round(used_pct, 1) if used_pct is not None else None,
                    "remainingPct": rem_pct,
                    "used": used_amt,
                    "allowance": allowance,
                    "remainingCredits": rem_credits,
                    "remainingUsd": rem_usd,
                    "resetsAt": row.get("resetsAt"),
                    "unavailable": unavailable,
                    "stale": bool(row.get("stale")),
                    # How old the reading is, for lanes that say (the Claude lanes). Every
                    # other window is sent exactly as before, without the key.
                    **({"readingAge": row["readingAge"]} if isinstance(row.get("readingAge"), dict) else {}),
                    "windowTokens": win_tok,
                    "forecast": forecast_line,
                    "runway": runway_line,
                    "pace": build_pace(row.get("forecast")),
                }
            )

        quota_note = _antigravity_quota_note(key, windows)
        if quota_note is None and not windows and (key == "antigravity" or key.startswith("antigravity-")):
            # The HUD capacity path already dropped Antigravity's
            # unavailable windows and carries the same plain note on the
            # card; keep showing it here instead of an idle placeholder.
            carried = card.get("quotaNote")
            if isinstance(carried, str) and carried.strip():
                quota_note = carried
        if quota_note is None and (key == "antigravity" or key.startswith("antigravity-")):
            for window in windows:
                if window.get("reason"):
                    window["reason"] = _clean_antigravity_reason(str(window["reason"]))
        if quota_note is not None:
            # No quota can be read: the plain note replaces the dashed
            # placeholder windows entirely.
            windows = []

        # Hover token burn telemetry: Day, Session (5h), Weekly session
        has_session = any(w["limitKey"] in SESSION_KEYS for w in windows)
        session_readings = [
            int(wt_provider[lk]["tokens"])
            for lk in SESSION_KEYS
            if isinstance(wt_provider.get(lk), dict)
            and isinstance(wt_provider[lk].get("tokens"), (int, float))
        ]
        session_tokens = (
            sum(session_readings) if has_session and session_readings else None
        )

        day_from_windows: list[int] = []
        week_from_windows: list[int] = []
        has_parent_weekly = isinstance(wt_provider.get("weekly"), dict)
        for lk in WEEKLY_KEYS:
            if has_parent_weekly and lk.startswith("weekly-"):
                continue
            entry = wt_provider.get(lk)
            if isinstance(entry, dict):
                if isinstance(entry.get("tokens"), (int, float)):
                    week_from_windows.append(int(entry["tokens"]))
                today_sub = entry.get("today")
                if isinstance(today_sub, dict) and isinstance(
                    today_sub.get("tokens"), (int, float)
                ):
                    day_from_windows.append(int(today_sub["tokens"]))

        day_candidates = [sum(day_from_windows)] if day_from_windows else []
        if isinstance(today_entry.get("tokens"), (int, float)):
            day_candidates.append(int(today_entry["tokens"]))
        day_tokens = max(day_candidates) if day_candidates else None
        if week_from_windows:
            # A quota window can have reset today, so it can legitimately be
            # smaller than the calendar-day total, including a measured zero.
            week_tokens = sum(week_from_windows)
            week_basis = "window"
        elif isinstance(week_entry.get("tokens"), (int, float)):
            week_tokens = int(week_entry["tokens"])
            week_basis = "rolling"
        else:
            week_tokens = None
            week_basis = None
        # Measured zero versus no reading: a fetched today report with no
        # entry for a provider that does record usage in the shown period
        # (or the week) means the tool simply was not used today; likewise
        # the week cell needs the week report. Each cell's zero requires
        # its own report: a failed fetch is no reading (None), never a
        # measurement borrowed from the other report.
        usage_source = (
            _entry_has_usage(week_entry)
            or _entry_has_usage(today_entry)
            or _entry_has_usage(period_entry)
        )
        if day_tokens is None and today_report is not None and usage_source:
            day_tokens = 0
        if week_tokens is None and week_report is not None and usage_source:
            week_tokens = 0
            week_basis = "rolling"
        day_credits = _credits_for_entry(key, today_entry)
        week_credits = _credits_for_entry(key, week_entry)
        if (
            day_credits is None
            and today_report is not None
            and day_tokens == 0
            and week_credits is not None
        ):
            day_credits = 0.0
        if week_credits is None and week_tokens == 0 and day_credits is not None:
            week_credits = 0.0

        # Primary Remaining Usage headline
        funds_usd = card.get("fundsRemainingUsd")
        has_funds = isinstance(funds_usd, (int, float)) and math.isfinite(
            float(funds_usd)
        )
        measured_windows = [w for w in windows if window_has_current_reading(w, now)]

        if has_funds:
            bal = max(0.0, float(funds_usd))
            funds_runway = (
                str(card["fundsRunway"].get("line") or "")
                if isinstance(card.get("fundsRunway"), dict)
                else ""
            )
            tone = "danger" if bal < 1.0 else "warn" if bal < 5.0 else "mint"
            bar_pct = 100.0 if bal >= 25.0 else max(8.0, (bal / 25.0) * 100.0)
            remaining = {
                "kind": "balance",
                "headline": f"${bal:,.2f}",
                "sub": "balance left",
                "barPct": round(bar_pct, 1),
                "tone": tone,
                "resetsAt": None,
                "summary": funds_runway or "Prepaid API balance",
            }
        elif measured_windows:
            primary = min(
                measured_windows,
                key=lambda w: (
                    round(float(w["remainingPct"]), 1),
                    WINDOW_TIE_ORDER.get(w["limitKey"], 99),
                ),
            )
            rem_val = float(primary["remainingPct"])
            tone = (
                "danger" if rem_val <= 8.0 else "warn" if rem_val <= 20.0 else "accent"
            )
            if (
                primary["unit"] == "credits"
                and primary.get("remainingCredits") is not None
            ):
                summary = f"{_compact_count(primary['remainingCredits'])} cr left · {card.get('plan') or 'Plan'}"
            elif len(measured_windows) > 1:
                peers = [
                    f"{w['shortLabel']} {float(w['remainingPct']):.0f}%"
                    for w in measured_windows
                    if w is not primary
                ][:2]
                summary = " · ".join(peers)
                if card.get("plan") and len(peers) == 1:
                    summary += f" · {card['plan']}"
            else:
                summary = str(card.get("plan") or primary["label"] or "Active quota")

            remaining = {
                "kind": "quota",
                "headline": f"{rem_val:.0f}% left",
                "sub": primary["shortLabel"],
                "barPct": round(rem_val, 1),
                "tone": tone,
                "resetsAt": primary.get("resetsAt"),
                "summary": summary,
            }
        else:
            first_reason = quota_note or next(
                (w["reason"] for w in windows if w.get("reason")), ""
            )
            lower_reason = first_reason.lower()
            if "not been used recently" in lower_reason:
                summary = "Meter wakes on next session"
            elif (
                "wait for a fresh" in lower_reason
                or "bounded local sample" in lower_reason
                or "reset" in lower_reason
            ):
                summary = "Waiting for fresh reading"
            elif first_reason:
                summary = (
                    first_reason[:44] + "…" if len(first_reason) > 44 else first_reason
                )
            else:
                summary = str(card.get("plan") or "Connected")

            remaining = {
                "kind": "idle",
                "headline": "No key" if card.get("isPayg") else "Idle",
                "sub": str(card.get("plan") or "meter idle"),
                "barPct": 0.0,
                "tone": "muted",
                "resetsAt": None,
                "summary": summary,
            }

        is_profile_member = key in multi_primary_keys or any(
            key.startswith(pk + "-") for pk in _MULTI_PRIMARY_KEYS
        )
        auth_error, source_key = _provider_auth_info(
            key,
            windows=windows,
            card=card,
            conn_by_source=conn_by_source,
            store_profiles=store_profiles,
        )
        provider = {
            "key": key,
            "name": display_name,
            "badge": badge,
            "profile": badge if is_profile_member and badge else None,
            "plan": str(card.get("plan") or ""),
            "inUse": bool(card.get("inUse")),
            "isPayg": bool(card.get("isPayg")),
            "authError": auth_error,
            "sourceKey": source_key,
            "fundsRemainingUsd": float(funds_usd) if has_funds else None,
            "fundsRunwayInfo": build_funds_runway(card.get("fundsRunway"))
            if has_funds
            else None,
            "remaining": remaining,
            "windows": windows,
            **_usage_telemetry(
                period_entry,
                day_tokens=day_tokens,
                session_tokens=session_tokens,
                has_session=has_session,
                week_tokens=week_tokens,
                week_basis=week_basis,
                day_credits=day_credits,
                week_credits=week_credits,
            ),
        }
        provider["models"] = _models_with_credits(key, provider["models"])
        fallback = _fallback_models(
            key,
            period_is_today=period_is_today,
            today_fetched=today_report is not None,
            today_entry=today_entry,
            week_entry=week_entry,
        )
        if fallback:
            provider["fallbackModels"] = fallback
            provider["fallbackPeriod"] = "Last 7 days"
        if quota_note is not None:
            provider["quotaNote"] = quota_note
        provider["urgency"] = compute_urgency(provider, now)
        providers.append(provider)

    # Include any recorded-usage tools that do not have a quota card (e.g. Org API feeds).
    # On a Today view, a tool used only in the last 7 days still gets its
    # card (with fallback models below) instead of vanishing entirely.
    usage_loop_keys = list(period_tools)
    if period_is_today:
        usage_loop_keys.extend(k for k in week_tools if k not in period_tools)
    for key in usage_loop_keys:
        if key in consumed_usage_keys or key in hidden:
            continue
        period_tool = period_tools.get(key) or {}
        tool = period_tool or (week_tools.get(key) or {})
        opencode_provider = key.startswith("opencode-provider:")
        is_extra_profile = any(key.startswith(pk + "-") for pk in _MULTI_PRIMARY_KEYS)
        store_prof = store_profiles.get(key)
        raw_tool_name = str(tool.get("name") or key)
        badge = "Org API" if tool.get("organization") else ""
        plan_label = "Recorded usage" if opencode_provider else "API"
        is_payg = not opencode_provider
        if (
            store_prof
            and store_prof.get("name")
            and (
                store_prof["profileKey"] != "default"
                or store_prof["name"] != "Default"
            )
        ):
            name = store_prof["providerName"]
            if not badge:
                badge = store_prof["name"]
            if is_extra_profile:
                plan_label = str(store_prof.get("plan") or "Recorded usage")
                is_payg = False
        elif is_extra_profile and " · " in raw_tool_name:
            base_name, _, tail_label = raw_tool_name.partition(" · ")
            name = base_name.strip()
            if not badge:
                badge = tail_label.strip()
            plan_label = "Recorded usage"
            is_payg = False
        else:
            name = provider_tool_name(key) or raw_tool_name
        today_entry = today_tools.get(key) or {}
        week_entry = week_tools.get(key) or {}
        today_value = today_entry.get("tokens")
        week_value = week_entry.get("tokens")
        day_tok = int(today_value) if isinstance(today_value, (int, float)) else None
        week_tok = int(week_value) if isinstance(week_value, (int, float)) else None
        usage_source = (
            _entry_has_usage(week_entry)
            or _entry_has_usage(today_entry)
            or _entry_has_usage(period_tool)
        )
        if day_tok is None and today_report is not None and usage_source:
            day_tok = 0
        if week_tok is None and week_report is not None and usage_source:
            week_tok = 0
        day_credits = _credits_for_entry(key, today_entry)
        week_credits = _credits_for_entry(key, week_entry)
        if (
            day_credits is None
            and today_report is not None
            and day_tok == 0
            and week_credits is not None
        ):
            day_credits = 0.0
        if week_credits is None and week_tok == 0 and day_credits is not None:
            week_credits = 0.0
        val_usd = period_tool.get("valueUsd")
        has_val = isinstance(val_usd, (int, float)) and math.isfinite(float(val_usd))
        headline = f"${float(val_usd):,.2f}" if has_val else "Tracked"
        auth_error, source_key = _provider_auth_info(
            key,
            windows=[],
            card=tool if isinstance(tool, dict) else None,
            conn_by_source=conn_by_source,
            store_profiles=store_profiles,
        )
        provider = {
            "key": key,
            "name": name,
            "badge": badge,
            "profile": badge if is_extra_profile and badge else None,
            "plan": plan_label,
            "inUse": False,
            "isPayg": is_payg,
            "authError": auth_error,
            "sourceKey": source_key,
            "fundsRemainingUsd": None,
            "fundsRunwayInfo": None,
            "remaining": {
                "kind": "usage_only",
                "headline": headline,
                "sub": "API value" if has_val else "usage only",
                "barPct": 100.0 if day_tok is not None and day_tok > 0 else 0.0,
                "tone": "muted",
                "resetsAt": None,
                "summary": "Organization API feed"
                if tool.get("organization")
                else f"{len(tool.get('models') or [])} models recorded",
            },
            "windows": [],
            **_usage_telemetry(
                period_tool,
                day_tokens=day_tok,
                week_tokens=week_tok,
                week_basis="rolling" if week_tok is not None else None,
                day_credits=day_credits,
                week_credits=week_credits,
            ),
        }
        provider["models"] = _models_with_credits(key, provider["models"])
        fallback = _fallback_models(
            key,
            period_is_today=period_is_today,
            today_fetched=today_report is not None,
            today_entry=today_entry,
            week_entry=week_entry,
        )
        if fallback:
            provider["fallbackModels"] = fallback
            provider["fallbackPeriod"] = "Last 7 days"
        provider["urgency"] = compute_urgency(provider, now)
        providers.append(provider)

    order_list = [
        str(k) for k in (provider_order or []) if isinstance(k, str) and k.strip()
    ]
    order_index = {k: idx for idx, k in enumerate(order_list)}

    providers.sort(
        key=lambda item: (
            0 if item["key"] in order_index else 1,
            order_index.get(item["key"], 0),
            *_wf_attr("_default_provider_rank", _default_provider_rank)(item["key"]),
        )
    )
    assign_display_rank(providers, now)
    return providers


# H9 analytics
ANALYTICS_WINDOW_ALIASES = {
    "today": "1d",
    "week": "1w",
    "month": "mtd",
    "7d": "1w",
    "30d": "1mo",
    "mtd": "mtd",
    "MTD": "mtd",
    "ytd": "ytd",
    "YTD": "ytd",
    "all": "all",
    "All": "all",
}
ANALYTICS_WINDOWS = (
    "15m",
    "30m",
    "1h",
    "3h",
    "6h",
    "12h",
    "1d",
    "1w",
    "1mo",
    "mtd",
    "ytd",
    "all",
)


def normalize_analytics_window(value: object) -> str:
    raw = str(value or "").strip()
    if raw in ANALYTICS_WINDOWS:
        return raw
    if raw in ANALYTICS_WINDOW_ALIASES:
        return ANALYTICS_WINDOW_ALIASES[raw]
    low = raw.lower()
    if low in ANALYTICS_WINDOWS:
        return low
    if low in ANALYTICS_WINDOW_ALIASES:
        return ANALYTICS_WINDOW_ALIASES[low]
    return "1d"


def period_for_analytics_window(window_key: str) -> str:
    win = normalize_analytics_window(window_key)
    if win in {"15m", "30m", "1h", "3h", "6h", "12h", "1d"}:
        return "today"
    if win == "1w":
        return "week"
    if win in {"1mo", "mtd"}:
        return "month"
    return "all"
