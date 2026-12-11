"""First-run data for the native window's onboarding screen.

Combines the service's ``/api/connections`` rows with a read-only look at the
supported local command-line tools. The look is existence-only: whether the
program is on ``PATH`` and whether its default data folder exists. No file under
those folders is opened, listed or read, and no credential location is touched.
"""

from __future__ import annotations

import ntpath
import os
import shutil
from collections.abc import Callable, Mapping
from pathlib import Path, PureWindowsPath

#: Connection states in which BURNRATE is already collecting from a source.
ACTIVE_STATES = frozenset(
    {"already_monitored", "awaiting_ingest", "waiting_activity", "receiving_usage"}
)
#: Grouped profile states that count as connected/active on this PC.
ACTIVE_PROFILE_STATES = frozenset({"receiving", "added"})
#: States in which an API (balance) source holds a working credential.
API_CONNECTED_STATES = frozenset(
    {
        "awaiting_ingest",
        "waiting_activity",
        "receiving_usage",
        "balance_available",
        "connected",
    }
)
STATE_LABELS = {
    "already_monitored": "Monitored on this PC",
    "awaiting_ingest": "Connected, waiting for the first import",
    "waiting_activity": "Connected, waiting for activity",
    "receiving_usage": "Receiving usage",
}

#: All 11 non-retired local harnesses:
#: (connection source, display name, executables, data-folder kind, headline, manual_only)
LOCAL_TOOLS = (
    ("claude_local", "Claude Code", ("claude",), "claude", True, False),
    ("codex_local", "Codex", ("codex",), "codex", True, False),
    ("opencode_local", "OpenCode", ("opencode",), "opencode", True, False),
    ("zcode_local", "ZCode", ("zcode",), "zcode", False, False),
    ("grok_local", "Grok Build", ("grok",), "grok", False, False),
    ("traycer_local", "Traycer", ("traycer",), "traycer", False, False),
    ("muse_local", "Muse Code", ("muse",), "muse", False, False),
    ("copilot_local", "GitHub Copilot CLI", ("copilot",), "copilot", False, False),
    ("qoder_local", "Qoder", ("qoder",), "qoder", False, False),
    ("minimax_local", "MiniMax Agent", ("minimax",), "minimax", False, False),
    ("antigravity_local", "Antigravity", (), "antigravity", False, True),
)

_BRANDS = {
    "claude_local": "claude",
    "codex_local": "codex",
    "opencode_local": "opencode-go",
    "zcode_local": "zcode",
    "grok_local": "grok",
    "muse_local": "muse",
    "copilot_local": "copilot",
    "qoder_local": "qoder",
    "minimax_local": "minimax",
    "antigravity_local": "antigravity",
    "cursor_local": "cursor",
    "traycer_local": "traycer",
    "openrouter": "openrouter",
    "deepseek": "deepseek",
    "openai_admin": "openai",
    "anthropic_admin": "anthropic",
}


def brand_for(source: str) -> str:
    """The logo key the page's ``resolveBrand`` understands for ``source``."""
    key = str(source or "").lower().strip()
    if key in _BRANDS:
        return _BRANDS[key]
    for needle, brand in (
        ("deepseek", "deepseek"),
        ("anthropic", "anthropic"),
        ("claude", "claude"),
        ("openai", "openai"),
        ("codex", "codex"),
        ("opencode", "opencode-go"),
        ("muse", "muse"),
        ("copilot", "copilot"),
        ("qoder", "qoder"),
        ("minimax", "minimax"),
        ("grok", "grok"),
        ("zcode", "zcode"),
        ("antigravity", "antigravity"),
        ("cursor", "cursor"),
        ("traycer", "traycer"),
        ("gemini", "gemini"),
        ("openrouter", "openrouter"),
    ):
        if needle in key:
            return brand
    return "custom"


def _env_path(env: Mapping[str, str], var: str, home: Path) -> Path | None:
    raw = str(env.get(var) or "").strip()
    if not raw:
        return None
    if raw == "~":
        return home
    if raw.startswith("~/") or raw.startswith("~\\"):
        return home / raw[2:]
    return Path(raw).expanduser()


def _data_folders(kind: str, env: Mapping[str, str], home: Path) -> tuple[Path, ...]:
    if kind == "claude":
        return (_env_path(env, "CLAUDE_CONFIG_DIR", home) or home / ".claude",)
    if kind == "codex":
        return (_env_path(env, "CODEX_HOME", home) or home / ".codex",)
    if kind == "opencode":
        base = _env_path(env, "XDG_DATA_HOME", home) or (home / ".local" / "share")
        return (base / "opencode",)
    if kind == "zcode":
        return (home / ".zcode",)
    if kind == "grok":
        return (_env_path(env, "GROK_HOME", home) or home / ".grok",)
    if kind == "traycer":
        return (home / ".traycer",)
    if kind == "muse":
        base = _env_path(env, "XDG_DATA_HOME", home) or (home / ".local" / "share")
        return (base / "muse",)
    if kind == "copilot":
        return (home / ".copilot",)
    if kind == "qoder":
        return (home / ".qoder",)
    if kind == "minimax":
        return (home / ".minimax",)
    if kind == "antigravity":
        folders = [
            home / "BURNRATE-imports" / "antigravity",
            home / "AppData" / "Roaming" / "Antigravity",
            home / "Library" / "Application Support" / "Antigravity",
            home / ".config" / "Antigravity",
        ]
        appdata = _env_path(env, "APPDATA", home)
        if appdata is not None:
            extra = appdata / "Antigravity"
            if extra not in folders:
                folders.append(extra)
        return tuple(folders)
    base = _env_path(env, "XDG_DATA_HOME", home) or (home / ".local" / "share")
    return (base / kind,)


def _data_folder(kind: str, env: Mapping[str, str], home: Path) -> Path:
    return _data_folders(kind, env, home)[0]


def _is_windows_drive_path(raw: str) -> bool:
    return len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in ("\\", "/")


def _normalize_path_for_display(path: Path) -> Path:
    expanded = path.expanduser()
    try:
        resolved = expanded.resolve(strict=False)
    except OSError:
        resolved = expanded
    return Path(os.path.normpath(str(resolved)))


def _format_home_relative(folder: Path, home: Path) -> str:
    raw_folder = str(folder)
    raw_home = str(home)
    if _is_windows_drive_path(raw_folder) and _is_windows_drive_path(raw_home):
        win_folder = PureWindowsPath(ntpath.normpath(raw_folder))
        win_home = PureWindowsPath(ntpath.normpath(raw_home))
        f_parts = win_folder.parts
        h_parts = win_home.parts
        if len(f_parts) >= len(h_parts) and all(
            a.casefold() == b.casefold() for a, b in zip(f_parts, h_parts)
        ):
            tail = f_parts[len(h_parts) :]
            return "~/" + "/".join(tail) if tail else "~"
        return str(win_folder)

    norm_folder = _normalize_path_for_display(folder)
    norm_home = _normalize_path_for_display(home)
    try:
        rel = norm_folder.relative_to(norm_home).as_posix()
        return f"~/{rel}" if rel and rel != "." else "~"
    except ValueError:
        pass
    if os.name == "nt":
        f_parts = norm_folder.parts
        h_parts = norm_home.parts
        if len(f_parts) >= len(h_parts) and all(
            a.casefold() == b.casefold() for a, b in zip(f_parts, h_parts)
        ):
            tail = f_parts[len(h_parts) :]
            return "~/" + "/".join(tail) if tail else "~"
    return str(norm_folder)


def _default_location_display(kind: str, env: Mapping[str, str], home: Path) -> str:
    folder = _data_folder(kind, env, home)
    return _format_home_relative(folder, home)


def _has_data_folder(kind: str, env: Mapping[str, str], home: Path) -> bool:
    for folder in _data_folders(kind, env, home):
        try:
            if folder.is_dir():
                return True
        except OSError:
            continue
    return False


def _path_is_existing_dir(raw: str, home: Path) -> bool:
    text = str(raw or "").strip()
    if not text:
        return False
    if text == "~":
        candidate = home
    elif text.startswith("~/") or text.startswith("~\\"):
        candidate = home / text[2:]
    else:
        candidate = Path(text).expanduser()
    try:
        return candidate.is_dir()
    except OSError:
        return False


def probe_tools(
    *,
    which: Callable[[str], str | None] = shutil.which,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, bool]:
    """``{source: detected}`` from PATH and default-folder existence only."""
    env = os.environ if env is None else env
    home = home or Path.home()
    found: dict[str, bool] = {}
    for source, _name, programs, kind, _headline, _manual_only in LOCAL_TOOLS:
        on_path = any(which(program) for program in programs)
        has_folder = _has_data_folder(kind, env, home)
        found[source] = bool(on_path or has_folder)
    return found


def _tool_detail(
    row: dict | None,
    detected: bool,
    active: bool,
    *,
    manual_only: bool = False,
) -> str:
    state = str((row or {}).get("state") or "")
    if active:
        return STATE_LABELS.get(state, "Collecting usage")
    if state == "needs_attention":
        return str(row.get("detail") or "Needs attention")
    if state == "disabled":
        return "Disconnected. Existing history is kept."
    if state == "externally_managed":
        return "Configured outside BURNRATE"
    if detected:
        if manual_only:
            return "Found on this PC — import manually in Settings"
        return "Found on this PC, not connected yet"
    return "Not found on this PC"


def demo_onboarding_data() -> dict:
    """Representative sample data for ``--demo``; nothing on this PC is probed."""
    demo_state = {
        "claude_local": (True, True, "~/.claude"),
        "codex_local": (True, True, "~/.codex"),
        "opencode_local": (True, False, "~/.local/share/opencode"),
        "zcode_local": (False, False, "~/.zcode"),
        "grok_local": (False, False, "~/.grok"),
        "traycer_local": (False, False, "~/.traycer"),
        "muse_local": (False, False, "~/.local/share/muse"),
        "copilot_local": (False, False, "~/.copilot"),
        "qoder_local": (False, False, "~/.qoder"),
        "minimax_local": (False, False, "~/.minimax"),
        "antigravity_local": (False, False, "~/BURNRATE-imports/antigravity"),
    }
    apis = [
        ("openrouter", "OpenRouter balance", True),
        ("deepseek", "DeepSeek balance", True),
        ("openai_admin", "OpenAI Admin", False),
        ("anthropic_admin", "Anthropic Admin", False),
    ]
    tools_out = []
    for source, name, _programs, _kind, headline, manual_only in LOCAL_TOOLS:
        is_detected, active, location = demo_state[source]
        tools_out.append(
            {
                "source": source,
                "name": name,
                "brand": brand_for(source),
                "headline": headline,
                "manualOnly": manual_only,
                "detected": is_detected,
                "active": active,
                "canConnect": bool(is_detected and not active and not manual_only),
                "location": location,
                "revision": 0,
                "detail": _tool_detail(
                    {"state": "receiving_usage"} if active else None,
                    is_detected,
                    active,
                    manual_only=manual_only,
                ),
                "detectedProfiles": [],
            }
        )
    return {
        "ok": True,
        "tools": tools_out,
        "apiSources": [
            {
                "source": source,
                "name": name,
                "brand": brand_for(source),
                "connected": connected,
                "credentialHelp": "Sample data: connections are disabled in the demo.",
                "revision": 0,
            }
            for source, name, connected in apis
        ],
        "hubConnected": True,
    }


def _row_revision(row: dict | None) -> int:
    if not isinstance(row, dict):
        return 0
    if row.get("revision") is not None:
        return int(row.get("revision") or 0)
    profiles = [p for p in (row.get("profiles") or []) if isinstance(p, dict)]
    for prof in profiles:
        if prof.get("key") == "default":
            return int(prof.get("revision") or 0)
    if profiles:
        return int(profiles[0].get("revision") or 0)
    return 0


def _detected_profiles(row: dict | None) -> list[dict]:
    if not isinstance(row, dict):
        return []
    out: list[dict] = []
    for item in row.get("detected") or []:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("candidateId") or "").strip()
        folder = str(item.get("folder") or "").strip()
        if not cid and not folder:
            continue
        out.append(
            {
                "candidateId": cid,
                "folder": folder,
                "plan": item.get("plan"),
                "sameAccountAs": item.get("sameAccountAs"),
            }
        )
    return out


def _tool_location(
    row: dict | None,
    profiles: list[dict],
    kind: str,
    env: Mapping[str, str],
    home: Path,
) -> str:
    if isinstance(row, dict):
        direct = str(row.get("location") or "").strip()
        if direct:
            return direct
    for prof in profiles:
        if prof.get("key") == "default":
            loc = str(prof.get("location") or "").strip()
            if loc:
                return loc
    if profiles:
        loc = str(profiles[0].get("location") or "").strip()
        if loc:
            return loc
    return _default_location_display(kind, env, home)


def build_onboarding_data(
    client,
    *,
    demo: bool = False,
    which: Callable[[str], str | None] = shutil.which,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> dict:
    """The ``get_onboarding_data`` payload. Never raises; a service failure
    still returns the local probe with ``ok`` False and an ``error``."""
    if demo:
        return demo_onboarding_data()
    eff_env = os.environ if env is None else env
    eff_home = home or Path.home()
    detected = probe_tools(which=which, env=eff_env, home=eff_home)

    rows: list[dict] = []
    error = ""
    hub_connected = False
    try:
        data = client.request("/api/connections")
        rows = [r for r in (data.get("connections") or []) if isinstance(r, dict)]
    except Exception as exc:  # noqa: BLE001 -- surfaced to the page as text
        error = str(exc) or "Could not read connections."
    if not error:
        try:
            setup = client.request("/api/setup/state").get("setup") or {}
            spoke = setup.get("spokeConfig") or {}
            hub_connected = bool(spoke.get("enabled") and (spoke.get("hubConfigured") or spoke.get("hubUrl")))
        except Exception:  # noqa: BLE001 -- the hub flag alone degrades to False
            hub_connected = False

    by_source = {str(r.get("source")): r for r in rows}
    tools = []
    for source, name, _programs, kind, headline, static_manual_only in LOCAL_TOOLS:
        row = by_source.get(source)
        profiles = [p for p in (row.get("profiles") or []) if isinstance(p, dict)] if row else []
        default_prof = next(
            (p for p in profiles if p.get("key") == "default"),
            profiles[0] if profiles else None,
        )
        row_state = str((row or {}).get("state") or "").strip().lower()
        prof_state = str((default_prof or {}).get("state") or "").strip().lower()
        blocked_state = (
            row_state in {"externally_managed", "disabled"}
            or prof_state in {"externally_managed", "disabled"}
        )
        active = bool(
            row
            and (
                str(row.get("state") or "") in ACTIVE_STATES
                or any(str(p.get("state") or "") in ACTIVE_PROFILE_STATES for p in profiles)
            )
        )
        det_profiles = _detected_profiles(row)
        has_folder = _has_data_folder(kind, eff_env, eff_home)
        has_row_folder = bool(
            (
                default_prof
                and str(default_prof.get("location") or "").strip()
                and prof_state not in {"", "not_found", "disabled", "externally_managed"}
            )
            or (
                isinstance(row, dict)
                and _path_is_existing_dir(str(row.get("location") or ""), eff_home)
            )
        )
        has_row_candidate = any(not p.get("sameAccountAs") for p in det_profiles)
        is_detected = bool(
            detected.get(source)
            or active
            or has_folder
            or has_row_folder
            or det_profiles
        )
        can_connect = bool(
            is_detected
            and not active
            and not static_manual_only
            and not error
            and not blocked_state
            and (has_folder or has_row_folder)
        )
        has_connectable_profile = bool(
            not static_manual_only
            and not error
            and not blocked_state
            and has_row_candidate
        )
        manual_only = bool(
            static_manual_only
            or (
                is_detected
                and not active
                and not can_connect
                and not blocked_state
                and not error
                and not has_connectable_profile
            )
        )
        tools.append(
            {
                "source": source,
                "name": name,
                "brand": brand_for(source),
                "headline": headline,
                "manualOnly": manual_only,
                "detected": is_detected,
                "active": active,
                "canConnect": can_connect,
                "location": _tool_location(row, profiles, kind, eff_env, eff_home),
                "revision": _row_revision(row),
                "detail": _tool_detail(row, is_detected, active, manual_only=manual_only),
                "detectedProfiles": det_profiles,
            }
        )

    api_sources = [
        {
            "source": str(row.get("source")),
            "name": str(row.get("name") or row.get("source")),
            "brand": brand_for(str(row.get("source"))),
            "connected": (
                str(row.get("state") or "") in API_CONNECTED_STATES
                or any(
                    str(p.get("state") or "") in ACTIVE_PROFILE_STATES
                    for p in (row.get("profiles") or [])
                    if isinstance(p, dict)
                )
            ),
            "credentialHelp": str(row.get("credentialHelp") or ""),
            "revision": _row_revision(row),
        }
        for row in rows
        if row.get("kind") == "api"
    ]
    payload = {
        "ok": not error,
        "tools": tools,
        "apiSources": api_sources,
        "hubConnected": hub_connected,
    }
    if error:
        payload["error"] = error
    return payload

# H11 settings
def demo_setup_scan_data() -> dict:
    """Representative setup scan payload for ``--demo``."""
    return {
        "ok": True,
        "lanes": [
            {
                "key": "claude-code",
                "name": "Claude",
                "plan": "Claude Max 20x",
                "tool": "claude-code",
                "usage": {"state": "ok", "text": "Reading ~/.claude"},
                "meter": {"state": "ok", "text": "72% remaining (5h)", "detail": None, "fix": None},
                "consent": None,
            },
            {
                "key": "codex",
                "name": "Codex",
                "plan": "ChatGPT Plus",
                "tool": "codex",
                "usage": {"state": "waiting", "text": "Found — no usage yet"},
                "meter": {
                    "state": "unavailable",
                    "text": "No current reading",
                    "detail": "No reading yet.",
                    "fix": "Finish a Codex turn. The meter comes from Codex's own session log.",
                },
                "consent": None,
            },
            {
                "key": "opencode",
                "name": "Z.AI",
                "plan": None,
                "tool": "opencode",
                "usage": {"state": "ok", "text": "Reading OpenCode DB"},
                "meter": {"state": "held", "text": "Held on previous reading", "detail": "Updated 20m ago", "fix": None},
                "consent": "zai",
            },
            {
                "key": "opencode-go",
                "name": "OpenCode Go",
                "plan": None,
                "tool": "opencode-go",
                "usage": {"state": "ok", "text": "Reading OpenCode DB"},
                "meter": {
                    "state": "unavailable",
                    "text": "No current reading",
                    "detail": "Off until enabled below.",
                    "fix": "Sign in to OpenCode with your Console account.",
                },
                "consent": "opencode_go",
            },
        ],
        "usageOnly": [
            {
                "key": "cursor_local",
                "name": "Cursor",
                "tool": "cursor",
                "usage": {"state": "ok", "text": "Reading usage", "path": "~/.cursor"},
            }
        ],
        "notFound": ["Antigravity", "Muse"],
        "consent": [
            {
                "key": "zai",
                "label": "Read Z.AI credits with your Coding Plan key",
                "detail": "Uses the Z.AI key that OpenCode, ZCode or glm-acp-agent already stores to ask Z.AI for your 5-hour and weekly credits.",
                "enabled": True,
                "lanes": ["opencode"],
            },
            {
                "key": "opencode_go",
                "label": "Read OpenCode Go usage with OpenCode's sign-in",
                "detail": "Uses the OpenCode Console key each OpenCode profile stores to ask opencode.ai for its Go usage.",
                "enabled": False,
                "lanes": ["opencode-go", "opencode-go-*"],
            },
        ],
        "checkedAt": "2026-11-16T12:00:00Z",
        "progress": {
            "heartbeat": {"lastPassAt": "2026-11-16T12:00:00Z"},
            "sources": [
                {"source": "claude_local", "name": "Claude Code", "status": "success", "startedAt": "2026-11-16T11:59:58Z", "finishedAt": "2026-11-16T12:00:00Z", "events": 42},
                {"source": "codex_local", "name": "Codex", "status": "success", "startedAt": "2026-11-16T11:59:58Z", "finishedAt": "2026-11-16T12:00:00Z", "events": 0},
            ],
        },
        "sources": [
            {
                "source": "claude_local",
                "state": "healthy",
                "path": "~/.claude/projects",
                "nextAction": "No action needed for usage. Quota availability and pricing are reported separately.",
                "lastAttempt": "2026-11-16T12:00:00Z",
                "lastSuccess": "2026-11-16T12:00:00Z",
                "reason": None,
            },
            {
                "source": "codex_local",
                "state": "detected_without_history",
                "path": "~/.codex/sessions",
                "nextAction": "Complete a supported turn and recheck.",
                "lastAttempt": None,
                "lastSuccess": None,
                "reason": None,
            },
        ],
        "sourceDetails": {
            "claude_local": {
                "source": "claude_local",
                "state": "healthy",
                "path": "~/.claude/projects",
                "nextAction": "No action needed for usage. Quota availability and pricing are reported separately.",
                "lastAttempt": "2026-11-16T12:00:00Z",
                "lastSuccess": "2026-11-16T12:00:00Z",
                "reason": None,
            },
            "codex_local": {
                "source": "codex_local",
                "state": "detected_without_history",
                "path": "~/.codex/sessions",
                "nextAction": "Complete a supported turn and recheck.",
                "lastAttempt": None,
                "lastSuccess": None,
                "reason": None,
            },
        },
        "plans": {"active": [], "suggestions": []},
    }


def _safe_setup_request(client, path: str) -> dict | None:
    try:
        res = client.request(path)
        return res if isinstance(res, dict) else None
    except Exception:  # noqa: BLE001 -- degraded partial scan fields are safe
        return None


def _normalize_plans(raw: object) -> dict:
    if not isinstance(raw, dict):
        return {"active": [], "suggestions": []}
    active = raw.get("active") if isinstance(raw.get("active"), list) else []
    suggestions = raw.get("suggestions") if isinstance(raw.get("suggestions"), list) else []
    return {"active": active, "suggestions": suggestions}


def build_setup_scan_data(client, *, demo: bool = False) -> dict:
    """Assemble ``/api/setup/check``, ``/api/setup/progress`` and ``/api/onboarding`` details."""
    if demo:
        return demo_setup_scan_data()
    try:
        check = client.request("/api/setup/check")
    except Exception as exc:  # noqa: BLE001 -- surfaced to the UI
        out = {"ok": False, "error": str(exc) or "Could not check this computer."}
        code = getattr(exc, "code", None)
        if code:
            out["code"] = code
        return out
    if not isinstance(check, dict):
        return {"ok": False, "error": "Could not check this computer."}

    progress = _safe_setup_request(client, "/api/setup/progress")
    onboarding = _safe_setup_request(client, "/api/onboarding")
    sources = [
        item
        for item in ((onboarding or {}).get("sources") or [])
        if isinstance(item, dict) and item.get("source")
    ]
    source_details = {
        str(item["source"]): {
            "source": str(item["source"]),
            "state": item.get("state"),
            "path": item.get("path"),
            "nextAction": item.get("nextAction"),
            "lastAttempt": item.get("lastAttempt"),
            "lastSuccess": item.get("lastSuccess"),
            "reason": item.get("reason"),
            "detected_without_history": item.get("state") == "detected_without_history",
            **(
                {"standing": item["standing"]}
                if isinstance(item.get("standing"), list) and item["standing"]
                else {}
            ),
        }
        for item in sources
    }
    return {
        "ok": True,
        "lanes": check.get("lanes") if isinstance(check.get("lanes"), list) else [],
        "usageOnly": check.get("usageOnly") if isinstance(check.get("usageOnly"), list) else [],
        "notFound": check.get("notFound") if isinstance(check.get("notFound"), list) else [],
        "consent": check.get("consent") if isinstance(check.get("consent"), list) else [],
        "plans": _normalize_plans(check.get("plans")),
        "checkedAt": check.get("checkedAt"),
        "progress": progress if isinstance(progress, dict) else {"heartbeat": {}, "sources": []},
        "sources": list(source_details.values()),
        "sourceDetails": source_details,
    }
