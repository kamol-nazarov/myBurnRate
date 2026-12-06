"""Multi-profile connection state store and v1 -> v2 migration.

Persists v2 connection state under ``app_meta["connections.v2"]``:
    {
        "version": 2,
        "profiles": {provider: {profileKey: {...record...}}},
        "dismissed": {provider: {candidateId: iso}},
        "requests": {...},
        "legacy": [...],
        "cleanup": [...],
        "retiredProfiles": {provider: {profileKey: {...identity and revision...}}},
    }

``connections.v1`` is left untouched in ``app_meta`` for rollback. Read-only
paths compute the migrated v2 view in memory without writing.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from spend_app import claude_accounts, opencode_profiles
from spend_app.connection_paths import (
    LocationError,
    _resolve,
    identity,
    is_name_surrogate,
    normalize,
    slug_from_name,
    stat_path,
)

KEY = "connections.v2"
V1_KEY = "connections.v1"
MIGRATED_KEY = "profiles.migrated.v1"

DEFAULT_TOOL_KEYS: dict[str, str] = {
    "claude_local": "claude-code",
    "codex_local": "codex",
    "opencode_local": "opencode-go",
    "zcode_local": "zcode",
    "grok_local": "grok",
    "antigravity_local": "antigravity",
    "muse_local": "muse",
}


class FolderInUse(ValueError):
    """Raised when a resolved folder already belongs to another profile."""


def supports_profiles(provider: str) -> bool:
    """True when ``provider`` is a single-key local adapter supporting profiles."""
    return provider in DEFAULT_TOOL_KEYS


@dataclass(frozen=True)
class Profile:
    provider: str
    key: str
    name: str
    location: str | None
    origin: str
    enabled: bool
    revision: int
    account_digest: str | None
    tool_key: str | None
    cutover_at: str | None = None


def profile_tool_key(provider: str, key: str) -> str | None:
    if key == "default":
        return DEFAULT_TOOL_KEYS.get(provider)
    return key


def profile_key_for_folder(
    provider: str, folder: Path, existing: Iterable[str] = ()
) -> str:
    """Derive a collision-free profile key from a folder path."""
    path = Path(folder)
    if provider == "claude_local":
        base = f"{DEFAULT_TOOL_KEYS['claude_local']}-{claude_accounts.slug_for(path)}"
    elif provider == "opencode_local":
        base = f"{DEFAULT_TOOL_KEYS['opencode_local']}-{opencode_profiles.slug_for(path)}"
    else:
        tool_prefix = DEFAULT_TOOL_KEYS.get(provider)
        if not tool_prefix:
            raise ValueError(f"Provider {provider!r} does not support multiple profiles")
        slug = slug_from_name(
            path.name.lstrip("."),
            prefixes=(f"{tool_prefix}-", f"{tool_prefix}_"),
            fallback="profile",
        )
        base = f"{tool_prefix}-{slug}"

    used = set(existing) | {"default", *DEFAULT_TOOL_KEYS.values()}
    if base not in used:
        return base
    counter = 2
    while f"{base}-{counter}" in used:
        counter += 1
    return f"{base}-{counter}"


def source_identity(location: Path) -> str | None:
    """Identify the approved file or directory without widening its scope."""
    try:
        if location.is_symlink() or is_name_surrogate(location):
            return None
        info = stat_path(location)
    except OSError:
        return None
    if not info.st_ino:
        return None
    if stat.S_ISREG(info.st_mode):
        kind = "file"
    elif stat.S_ISDIR(info.st_mode):
        kind = "directory"
    else:
        return None
    birth = getattr(info, "st_birthtime_ns", None)
    if birth is None:
        # Without a creation time, a reused inode is ambiguous. Accept only
        # an unchanged stat identity, even if that rejects a legitimate move.
        birth = f"ctime:{info.st_ctime_ns}"
    return hashlib.sha256(f"{kind}:{info.st_dev}:{info.st_ino}:{birth}".encode()).hexdigest()


def _resolve_soft(raw: str | Path) -> Path:
    path = Path(raw).expanduser()
    try:
        return _resolve(path, strict=False)
    except (OSError, ValueError):
        return path


def profile_folder_for(provider: str, location: str | Path) -> Path:
    path = Path(location).expanduser()
    name = path.name.lower()
    if provider == "claude_local" and name in {"projects", "transcripts"} and path.parent != path:
        return path.parent
    if provider == "codex_local" and name in {"sessions", "archived_sessions"} and path.parent != path:
        return path.parent
    if provider == "opencode_local" and name.endswith((".db", ".sqlite", ".json")) and path.parent != path:
        if (
            path.parent.name.lower() == "opencode"
            and path.parent.parent != path.parent
            and path.parent.parent.name.lower().startswith(".opencode-")
        ):
            return path.parent.parent
        return path.parent
    if provider == "zcode_local" and len(path.parts) >= 3:
        if tuple(part.lower() for part in path.parts[-3:]) == ("cli", "db", "db.sqlite"):
            return path.parents[2]
    return path


def _folder_identities(raw: str | Path | None, provider: str | None = None) -> set[str]:
    """Return normalized identities for ``raw`` and its provider profile root."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return set()
    resolved = _resolve_soft(raw)
    ids = {identity(resolved)}
    name = resolved.name.lower()
    if provider in (None, "claude_local") and name in {"projects", "transcripts"}:
        if resolved.parent != resolved:
            ids.add(identity(resolved.parent))
    if provider in (None, "codex_local") and name in {"sessions", "archived_sessions"}:
        if resolved.parent != resolved:
            ids.add(identity(resolved.parent))
    if provider in (None, "opencode_local") and name.endswith((".db", ".sqlite", ".json")):
        if resolved.parent != resolved:
            ids.add(identity(resolved.parent))
            if (
                resolved.parent.name.lower() == "opencode"
                and resolved.parent.parent != resolved.parent
                and resolved.parent.parent.name.lower().startswith(".opencode-")
            ):
                ids.add(identity(resolved.parent.parent))
    if provider in (None, "zcode_local") and len(resolved.parts) >= 3:
        if tuple(part.lower() for part in resolved.parts[-3:]) == ("cli", "db", "db.sqlite"):
            ids.add(identity(resolved.parents[2]))
    return ids


def assert_folder_free(
    state: dict,
    provider: str,
    folder: str | Path,
    exclude_key: str | None = None,
) -> None:
    """Raise ``FolderInUse`` when ``folder`` already belongs to another profile."""
    target_ids = _folder_identities(folder, provider)
    if not target_ids:
        return

    raw_profiles = (state or {}).get("profiles") or {}
    for prov, provider_map in raw_profiles.items():
        if not isinstance(provider_map, dict):
            continue
        for key, record in provider_map.items():
            if prov == provider and exclude_key is not None and key == exclude_key:
                continue
            if not isinstance(record, dict):
                continue
            loc = record.get("location")
            if not loc:
                continue
            if target_ids & _folder_identities(loc, prov):
                raise FolderInUse("This folder is already used by another profile.")

    raw_bindings = (state or {}).get("bindings") or {}
    for prov, record in raw_bindings.items():
        if prov in raw_profiles and isinstance(raw_profiles[prov], dict) and "default" in raw_profiles[prov]:
            continue
        if prov == provider and exclude_key == "default":
            continue
        if not isinstance(record, dict):
            continue
        loc = record.get("location")
        if not loc:
            continue
        if target_ids & _folder_identities(loc, prov):
            raise FolderInUse("This folder is already used by another profile.")


def empty_state() -> dict:
    return {
        "version": 2,
        "profiles": {},
        "dismissed": {},
        "requests": {},
        "legacy": [],
        "cleanup": [],
        "retiredProfiles": {},
    }


def _validate_binding_record(record: object) -> None:
    if (
        not isinstance(record, dict)
        or type(record.get("enabled")) is not bool
        or type(record.get("revision")) is not int
    ):
        raise LocationError(
            "Connection binding metadata is corrupted; defaults were not enabled."
        )


def decode(raw: str | None) -> dict:
    state = json.loads(raw) if raw is not None else empty_state()
    if not isinstance(state, dict) or state.get("version") != 2:
        raise LocationError("Connection settings require a newer BURNRATE version.")
    if (
        not isinstance(state.get("profiles"), dict)
        or not isinstance(state.get("dismissed"), dict)
        or not isinstance(state.get("requests"), dict)
        or not isinstance(state.get("legacy"), list)
        or not isinstance(state.get("cleanup"), list)
    ):
        raise LocationError(
            "Connection settings are corrupted; restore or repair them before collecting."
        )
    for provider_profiles in state["profiles"].values():
        if not isinstance(provider_profiles, dict):
            raise LocationError(
                "Connection settings are corrupted; restore or repair them before collecting."
            )
        for record in provider_profiles.values():
            _validate_binding_record(record)
    retired = state.setdefault("retiredProfiles", {})
    if not isinstance(retired, dict) or any(
        not isinstance(reservations, dict) or any(
            not isinstance(record, dict)
            or type(record.get("revision")) is not int
            or not isinstance(record.get("toolKey"), str)
            or not (record.get("sourceIdentity") is None or isinstance(record["sourceIdentity"], str))
            for record in reservations.values()
        )
        for reservations in retired.values()
    ):
        raise LocationError("Profile history metadata is corrupted.")
    if "bindings" in state:
        if not isinstance(state["bindings"], dict):
            raise LocationError(
                "Connection settings are corrupted; restore or repair them before collecting."
            )
        for binding in state["bindings"].values():
            _validate_binding_record(binding)
    cleaned = {k: v for k, v in state.items() if k != "bindings"}
    return cleaned


def encode(state: dict) -> str:
    persisted = {k: v for k, v in state.items() if k != "bindings"}
    raw = json.dumps(persisted, ensure_ascii=False)
    decode(raw)
    return raw


def with_bindings_view(state: dict) -> dict:
    """Attach the derived, never-persisted ``bindings`` compatibility view."""
    view = dict(state)
    bindings: dict[str, dict] = {}
    for provider, provider_profiles in (state.get("profiles") or {}).items():
        if isinstance(provider_profiles, dict) and isinstance(
            provider_profiles.get("default"), dict
        ):
            bindings[provider] = provider_profiles["default"]
    view["bindings"] = bindings
    return view


def sync_bindings_view(state: dict, initial_bindings: dict | None = None) -> dict:
    """Propagate ``state["bindings"]`` mutations into ``state["profiles"]`` and strip ``bindings``."""
    bindings = state.get("bindings")
    if isinstance(bindings, dict):
        profiles_map = state.setdefault("profiles", {})
        if initial_bindings is None:
            for provider, record in bindings.items():
                if isinstance(record, dict):
                    provider_profiles = profiles_map.setdefault(provider, {})
                    merged = dict(record)
                    merged.setdefault("source", provider)
                    merged.setdefault("name", "Default")
                    merged.setdefault("origin", "default")
                    merged.setdefault("toolKey", profile_tool_key(provider, "default"))
                    provider_profiles["default"] = merged
        elif bindings != initial_bindings:
            for provider, record in bindings.items():
                if provider not in initial_bindings or initial_bindings[provider] != record:
                    if isinstance(record, dict):
                        provider_profiles = profiles_map.setdefault(provider, {})
                        merged = dict(record)
                        merged.setdefault("source", provider)
                        merged.setdefault("name", "Default")
                        merged.setdefault("origin", "default")
                        merged.setdefault(
                            "toolKey", profile_tool_key(provider, "default")
                        )
                        provider_profiles["default"] = merged
            for provider in set(initial_bindings) - set(bindings):
                provider_profiles = profiles_map.get(provider)
                if isinstance(provider_profiles, dict):
                    provider_profiles.pop("default", None)
    return {k: v for k, v in state.items() if k != "bindings"}


def _decode_v1(raw: str | None, *, allow_missing_version: bool = False) -> dict | None:
    if raw is None:
        return None
    state = json.loads(raw)
    if not isinstance(state, dict):
        raise LocationError("Connection settings require a newer BURNRATE version.")
    version = state.get("version")
    if version != 1 and not (allow_missing_version and version is None):
        raise LocationError("Connection settings require a newer BURNRATE version.")
    if (
        not isinstance(state.get("bindings"), dict)
        or not isinstance(state.get("legacy", []), list)
    ):
        raise LocationError(
            "Connection settings are corrupted; restore or repair them before collecting."
        )
    if "requests" in state and not isinstance(state["requests"], dict):
        raise LocationError(
            "Connection settings are corrupted; restore or repair them before collecting."
        )
    if "cleanup" in state and not isinstance(state["cleanup"], list):
        raise LocationError(
            "Connection settings are corrupted; restore or repair them before collecting."
        )
    for binding in state["bindings"].values():
        _validate_binding_record(binding)
    return state


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _claude_folder_from_location(location: str | None) -> Path | None:
    if not isinstance(location, str) or not location.strip():
        return None
    path = Path(location.strip()).expanduser()
    if path.name.lower() in {"projects", "transcripts"} and path.parent != path:
        return path.parent
    return path


def _claude_digest_for_location(
    location: str | None, *, is_default: bool = False
) -> str | None:
    folder = _claude_folder_from_location(location)
    if folder is None:
        return None
    candidates = [folder / ".claude.json"]
    if is_default and folder.name == ".claude" and folder.parent != folder:
        candidates.append(folder.parent / ".claude.json")
    for candidate in candidates:
        try:
            data = claude_accounts.read_state(candidate)
        except OSError:
            continue
        uid = claude_accounts.account_uuid(data)
        if uid:
            return _sha256_hex(uid)
    return None


def _location_matches(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    try:
        return identity(a) == identity(b)
    except Exception:
        return False


def migrate_v1_to_v2(
    v1_state: dict | None,
    legacy_sources: Iterable[str] = (),
    *,
    discover: bool = True,
    known_tool_keys: Iterable[str] = (),
) -> dict:
    """Convert a v1 connection state (and optional discovered profiles) into v2."""
    state = empty_state()
    if v1_state is not None:
        v1_bindings = v1_state.get("bindings", {})
        state["requests"] = copy.deepcopy(v1_state.get("requests") or {})
        state["cleanup"] = list(v1_state.get("cleanup") or [])
        merged_legacy = list(v1_state.get("legacy") or [])
    else:
        v1_bindings = {}
        merged_legacy = []

    for src in legacy_sources:
        if src not in merged_legacy:
            merged_legacy.append(src)
    state["legacy"] = merged_legacy

    alt_binding: dict | None = None
    for provider, binding in v1_bindings.items():
        if provider == "claude_local_alt":
            alt_binding = copy.deepcopy(binding)
            continue
        record = copy.deepcopy(binding)
        record["source"] = provider
        record["name"] = record.get("name") or "Default"
        record["origin"] = "default"
        record["toolKey"] = profile_tool_key(provider, "default")
        if provider == "claude_local":
            record["accountDigest"] = _claude_digest_for_location(
                record.get("location"), is_default=True
            )
        else:
            record.setdefault("accountDigest", None)
        state["profiles"].setdefault(provider, {})["default"] = record

    if alt_binding is not None:
        claude_profiles = state["profiles"].setdefault("claude_local", {})
        loc = alt_binding.get("location")
        folder = _claude_folder_from_location(loc) or Path(".claude-alt")
        key = profile_key_for_folder(
            "claude_local", folder, existing=claude_profiles.keys()
        )
        slug = claude_accounts.slug_for(folder)
        fallback_name = (
            f"Profile {slug}" if slug.isdigit() else claude_accounts.label_for(slug)
        )
        record = copy.deepcopy(alt_binding)
        record["source"] = "claude_local"
        record["bindingId"] = f"claude_local:{key}"
        record["name"] = alt_binding.get("name") or fallback_name
        record["origin"] = "manual"
        record["toolKey"] = key
        record["accountDigest"] = _claude_digest_for_location(loc, is_default=False)
        record["cutoverAt"] = alt_binding.get("cutoverAt") or (
            datetime.now(UTC).isoformat().replace("+00:00", "Z")
        )
        claude_profiles[key] = record

    known_keys = {str(k) for k in known_tool_keys if k}
    allow_all_discovered = v1_state is not None
    if discover and (allow_all_discovered or known_keys):
        for account in claude_accounts.extra_accounts():
            if not allow_all_discovered and account.key not in known_keys:
                continue
            claude_profiles = state["profiles"].setdefault("claude_local", {})
            digest = _sha256_hex(account.account_uuid)
            acc_location = str(account.config_dir)
            duplicate = any(
                (digest and existing.get("accountDigest") == digest)
                or _location_matches(existing.get("location"), acc_location)
                or _location_matches(
                    str(_claude_folder_from_location(existing.get("location")) or ""),
                    acc_location,
                )
                for existing in claude_profiles.values()
            )
            if duplicate:
                continue
            key = account.key
            if key in claude_profiles:
                key = profile_key_for_folder(
                    "claude_local", account.config_dir, existing=claude_profiles.keys()
                )
            claude_profiles[key] = {
                "source": "claude_local",
                "bindingId": f"claude_local:{key}",
                "name": account.label,
                "location": acc_location,
                "origin": "detected",
                "mode": "detected",
                "enabled": True,
                "revision": 1,
                "state": "awaiting_ingest",
                "detail": "Detected Claude Code profile.",
                "lastVerification": None,
                "lastImport": None,
                "importRevision": None,
                "capabilities": ["usage"],
                "accountDigest": digest,
                "toolKey": key,
            }

        for prof in opencode_profiles.extra_profiles():
            if not allow_all_discovered and prof.key not in known_keys:
                continue
            oc_profiles = state["profiles"].setdefault("opencode_local", {})
            prof_location = str(prof.database)
            duplicate = any(
                _location_matches(existing.get("location"), prof_location)
                for existing in oc_profiles.values()
            )
            if duplicate:
                continue
            key = prof.key
            if key in oc_profiles:
                key = profile_key_for_folder(
                    "opencode_local", prof.data_dir, existing=oc_profiles.keys()
                )
            oc_profiles[key] = {
                "source": "opencode_local",
                "bindingId": f"opencode_local:{key}",
                "name": prof.label,
                "location": prof_location,
                "origin": "detected",
                "mode": "detected",
                "enabled": True,
                "revision": 1,
                "state": "awaiting_ingest",
                "detail": "Detected OpenCode profile.",
                "lastVerification": None,
                "lastImport": None,
                "importRevision": None,
                "capabilities": ["usage"],
                "accountDigest": None,
                "toolKey": key,
            }

    return state


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _read_legacy_sources(connection: sqlite3.Connection) -> list[str]:
    if not _table_exists(connection, "ingest_runs"):
        return []
    return [
        row[0]
        for row in connection.execute(
            "SELECT DISTINCT source FROM ingest_runs "
            "WHERE status IN ('success','partial') AND source NOT LIKE 'sync:%'"
        )
    ]


def _read_existing_tool_keys(connection: sqlite3.Connection) -> set[str]:
    keys: set[str] = set()
    queries = (
        (
            "ingest_runs",
            "SELECT DISTINCT source FROM ingest_runs "
            "WHERE status IN ('success','partial') AND source NOT LIKE 'sync:%'",
        ),
        (
            "sessions",
            "SELECT DISTINCT tool_key FROM sessions WHERE session_id NOT LIKE 'm:%'",
        ),
        (
            "quotas",
            "SELECT DISTINCT provider_key FROM quotas WHERE source NOT LIKE 'sync:%'",
        ),
        (
            "usage_events",
            "SELECT DISTINCT tool_key FROM usage_events WHERE raw_id NOT LIKE 'm:%'",
        ),
        (
            "unpriced_usage_events",
            "SELECT DISTINCT tool_key FROM unpriced_usage_events WHERE raw_id NOT LIKE 'm:%'",
        ),
    )
    for table, sql in queries:
        if not _table_exists(connection, table):
            continue
        for row in connection.execute(sql):
            if row[0]:
                keys.add(str(row[0]))
    return keys


def retire_v1_credential_refs(connection: sqlite3.Connection, refs: set[str] | list[str]) -> int:
    """Clear explicitly revoked/replaced Vault refs from frozen ``connections.v1``.

    Untouched bindings stay intact for legacy rollback, while an explicit
    disconnect or key replacement clears the ref so Vault deletion actually runs.
    """
    targets = {r for r in refs if isinstance(r, str) and r}
    if not targets or not _table_exists(connection, "app_meta"):
        return 0
    row = connection.execute(
        "SELECT value FROM app_meta WHERE key=?", (V1_KEY,)
    ).fetchone()
    if row is None or not row[0]:
        return 0
    try:
        v1 = json.loads(row[0])
    except ValueError:
        return 0
    bindings = v1.get("bindings") if isinstance(v1, dict) else None
    if not isinstance(bindings, dict):
        return 0
    changed = 0
    for binding in bindings.values():
        if isinstance(binding, dict) and binding.get("credentialRef") in targets:
            binding["credentialRef"] = None
            binding["enabled"] = False
            binding["state"] = "disabled"
            changed += 1
    if changed:
        connection.execute(
            "UPDATE app_meta SET value=? WHERE key=?",
            (json.dumps(v1, sort_keys=True), V1_KEY),
        )
    return changed


def load(connection: sqlite3.Connection) -> dict:
    """Return v2 state from ``connection``; migrates v1 in memory on read-only DBs."""
    if not _table_exists(connection, "app_meta"):
        return empty_state()
    row = connection.execute(
        "SELECT value FROM app_meta WHERE key=?", (KEY,)
    ).fetchone()
    if row is not None:
        return decode(row[0])
    migrated_row = connection.execute(
        "SELECT value FROM app_meta WHERE key=?", (MIGRATED_KEY,)
    ).fetchone()
    if migrated_row is not None:
        return empty_state()
    v1_row = connection.execute(
        "SELECT value FROM app_meta WHERE key=?", (V1_KEY,)
    ).fetchone()
    v1_state = _decode_v1(v1_row[0]) if v1_row is not None else None
    legacy_sources = _read_legacy_sources(connection)
    known_tool_keys = _read_existing_tool_keys(connection)
    return migrate_v1_to_v2(
        v1_state,
        legacy_sources,
        discover=True,
        known_tool_keys=known_tool_keys,
    )


def _meta_rows_by_key(connection: sqlite3.Connection, *keys: str) -> tuple[dict[str, str | None], list[str | None]]:
    rows = list(
        connection.execute(
            f"SELECT key,value FROM app_meta WHERE key IN ({','.join('?' for _ in keys)})",
            keys,
        )
    )
    by_key: dict[str, str | None] = {}
    unkeyed: list[str | None] = []
    for row in rows:
        if isinstance(row, dict):
            if "key" in row:
                by_key[row["key"]] = row.get("value")
            else:
                unkeyed.append(row.get("value"))
        elif isinstance(row, sqlite3.Row):
            row_keys = row.keys()
            if "key" in row_keys:
                by_key[row["key"]] = row["value"]
            else:
                unkeyed.append(row["value"])
        else:
            by_key[row[0]] = row[1]
    return by_key, unkeyed


def load_config_if_present(connection: sqlite3.Connection) -> dict | None:
    """Load connection config for read-only consumers without filesystem discovery.

    Returns v2 state with the derived ``bindings`` view if either ``connections.v2``
    or ``connections.v1`` is stored in ``app_meta``, else ``None``.
    """
    by_key, _ = _meta_rows_by_key(connection, KEY, V1_KEY)
    if KEY in by_key:
        return with_bindings_view(decode(by_key[KEY]))
    if V1_KEY not in by_key:
        return None
    v1_state = _decode_v1(by_key[V1_KEY], allow_missing_version=True)
    return with_bindings_view(migrate_v1_to_v2(v1_state, discover=False))


def load_bindings_map(connection: sqlite3.Connection) -> dict[str, dict]:
    """Return ``{provider: binding}`` from v2 or v1 without touching the filesystem."""
    by_key, unkeyed = _meta_rows_by_key(connection, KEY, V1_KEY)
    candidates: list[str | None] = []
    if KEY in by_key:
        candidates.append(by_key[KEY])
    if V1_KEY in by_key:
        candidates.append(by_key[V1_KEY])
    candidates.extend(unkeyed)
    for raw in candidates:
        if not raw:
            return {}
        state = json.loads(raw)
        if not isinstance(state, dict):
            return {}
        if isinstance(state.get("profiles"), dict):
            return {
                provider: records["default"]
                for provider, records in state["profiles"].items()
                if isinstance(records, dict) and isinstance(records.get("default"), dict)
            }
        if isinstance(state.get("bindings"), dict):
            return {
                provider: binding
                for provider, binding in state["bindings"].items()
                if isinstance(binding, dict)
            }
        return {}
    return {}


def default_binding_from_records(records: dict[str, str], provider: str) -> dict | None:
    """Extract a provider's default binding from raw ``app_meta`` records."""
    raw_v2 = records.get(KEY)
    if raw_v2 is not None:
        conn_data = json.loads(raw_v2)
        if not isinstance(conn_data, dict):
            raise ValueError("Invalid connection metadata")
        if "profiles" in conn_data:
            profiles_map = conn_data["profiles"]
            if not isinstance(profiles_map, dict):
                raise ValueError("Invalid connection metadata")
            provider_map = profiles_map.get(provider)
            if provider_map is None:
                return None
            if not isinstance(provider_map, dict):
                raise ValueError("Invalid connection metadata")
            return provider_map.get("default")
        if "bindings" in conn_data:
            bindings_map = conn_data["bindings"]
            if not isinstance(bindings_map, dict):
                raise ValueError("Invalid connection metadata")
            return bindings_map.get(provider)
        return None
    raw_v1 = records.get(V1_KEY)
    if raw_v1 is not None:
        conn_data = json.loads(raw_v1)
        if not isinstance(conn_data, dict):
            raise ValueError("Invalid connection metadata")
        bindings_map = conn_data.get("bindings", {})
        if not isinstance(bindings_map, dict):
            raise ValueError("Invalid connection metadata")
        return bindings_map.get(provider)
    return None


def ensure_migrated(connection: sqlite3.Connection) -> dict:
    """Persist v1 -> v2 migration inside the caller's write transaction, idempotently."""
    v2_row = connection.execute(
        "SELECT value FROM app_meta WHERE key=?", (KEY,)
    ).fetchone()
    migrated_row = connection.execute(
        "SELECT value FROM app_meta WHERE key=?", (MIGRATED_KEY,)
    ).fetchone()
    if v2_row is not None:
        state = decode(v2_row[0])
        if migrated_row is None:
            connection.execute(
                "INSERT OR IGNORE INTO app_meta(key,value) VALUES(?,?)",
                (MIGRATED_KEY, "1"),
            )
        return state
    if migrated_row is not None:
        state = empty_state()
        connection.execute(
            "INSERT OR IGNORE INTO app_meta(key,value) VALUES(?,?)",
            (KEY, encode(state)),
        )
        return state

    v1_row = connection.execute(
        "SELECT value FROM app_meta WHERE key=?", (V1_KEY,)
    ).fetchone()
    v1_state = _decode_v1(v1_row[0]) if v1_row is not None else None
    legacy_sources = _read_legacy_sources(connection)
    known_tool_keys = _read_existing_tool_keys(connection)
    state = migrate_v1_to_v2(
        v1_state,
        legacy_sources,
        discover=True,
        known_tool_keys=known_tool_keys,
    )
    connection.execute(
        "INSERT INTO app_meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (MIGRATED_KEY, "1"),
    )
    connection.execute(
        "INSERT INTO app_meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, encode(state)),
    )
    return state


def profiles(state: dict, provider: str | None = None) -> list[Profile]:
    """Return ``Profile`` objects from a decoded v2 ``state``."""
    raw_profiles = state.get("profiles") or {}
    if provider is not None:
        items = [(provider, raw_profiles.get(provider) or {})]
    else:
        items = list(raw_profiles.items())
    result: list[Profile] = []
    for prov, provider_map in items:
        if not isinstance(provider_map, dict):
            continue
        for key, record in provider_map.items():
            if not isinstance(record, dict):
                continue
            tool_key = (
                record["toolKey"]
                if "toolKey" in record
                else profile_tool_key(prov, key)
            )
            result.append(
                Profile(
                    provider=prov,
                    key=key,
                    name=str(record.get("name") or ("Default" if key == "default" else key)),
                    location=record.get("location"),
                    origin=str(
                        record.get("origin") or ("default" if key == "default" else "manual")
                    ),
                    enabled=bool(record.get("enabled", False)),
                    revision=int(record.get("revision", 0)),
                    account_digest=record.get("accountDigest"),
                    tool_key=tool_key,
                    cutover_at=record.get("cutoverAt"),
                )
            )
    return result


def location_unchanged(profile: Profile | object, connection_spec) -> bool:
    """True only when ``profile.location`` resolves to the same physical directory as saved."""
    raw = getattr(profile, "location", profile) if profile is not None else None
    spec = getattr(connection_spec, "connection", connection_spec)
    if not isinstance(raw, str) or not raw.strip() or spec is None:
        return False
    saved = Path(raw.strip()).expanduser()
    if (
        getattr(spec, "home_name", "")
        and getattr(spec, "child", "")
        and saved.name.lower() == spec.home_name.lower()
    ):
        saved = saved / spec.child
    try:
        normalized = normalize(raw, spec)
    except LocationError:
        return False
    if identity(normalized) != identity(saved):
        return False
    try:
        if not os.path.samefile(saved, normalized):
            return False
    except OSError:
        return False
    candidate = saved
    while candidate.parent != candidate:
        try:
            if candidate.is_symlink() or is_name_surrogate(candidate):
                return False
        except OSError:
            return False
        candidate = candidate.parent
    return True


def store_profiles(
    provider: str,
    database_path: Path | str | None = None,
    *,
    include_default: bool = False,
) -> list[Profile]:
    """Read-only lookup of persisted ``Profile`` entries for ``provider``."""
    raw = database_path if database_path is not None else os.environ.get("SPEND_DATABASE_PATH")
    if not raw:
        return []
    db_path = Path(raw)
    try:
        db_path.stat()
    except OSError:
        return []
    try:
        with closing(sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            state = load_config_if_present(db)
    except Exception:
        return []
    if not state:
        return []
    found = profiles(state, provider=provider)
    return found if include_default else [profile for profile in found if profile.key != "default"]


def store_sharing_info(
    provider: str,
    primary_key: str,
    key: str,
    database_path: Path | str | None = None,
) -> dict | None:
    """Return quota-sharing metadata when ``key`` shares an account digest with an earlier profile."""
    all_profiles = [p for p in store_profiles(provider, database_path, include_default=True) if p.enabled]
    if not all_profiles:
        return None
    ordered = sorted(all_profiles, key=lambda p: 0 if p.key == "default" else 1)
    seen: dict[str, tuple[str, str]] = {}
    for profile in ordered:
        tkey = profile.tool_key or (primary_key if profile.key == "default" else profile.key)
        digest = profile.account_digest
        if not digest:
            continue
        if digest in seen:
            if tkey == key:
                owner_key, owner_name = seen[digest]
                return {
                    "sharesLimitsWith": owner_key,
                    "sharesLimitsLabel": f"Shares limits with {owner_name}",
                }
        else:
            seen[digest] = (tkey, profile.name or ("Default" if profile.key == "default" else tkey))
    return None


def enabled_profiles(database_path: str | Path) -> list[Profile]:
    """Open a read-only connection and return all enabled ``Profile`` entries."""
    path = Path(database_path)
    try:
        path.stat()
    except FileNotFoundError:
        return []
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        state = load(db)
    return [profile for profile in profiles(state) if profile.enabled]


__all__ = (
    "DEFAULT_TOOL_KEYS",
    "FolderInUse",
    "KEY",
    "MIGRATED_KEY",
    "Profile",
    "V1_KEY",
    "assert_folder_free",
    "decode",
    "default_binding_from_records",
    "empty_state",
    "enabled_profiles",
    "encode",
    "ensure_migrated",
    "load",
    "load_bindings_map",
    "load_config_if_present",
    "location_unchanged",
    "migrate_v1_to_v2",
    "profile_folder_for",
    "profile_key_for_folder",
    "profile_tool_key",
    "profiles",
    "store_profiles",
    "store_sharing_info",
    "supports_profiles",
    "sync_bindings_view",
    "with_bindings_view",
)
