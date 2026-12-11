"""Collect usage from enabled non-default provider profiles.

The default collectors (``key == "default"``) run on the registry pass and read
only each provider's default profile. This step runs each enabled non-default
profile through its provider's own adapter ``ingest()``, confined to that
profile's location and tagged with the profile's ``tool_key`` via
``TOOL_KEY_OVERRIDES`` so per-card burn, run-out forecasts and the Hub can tell
profiles apart while model keys and prices remain unchanged.

Runs at the start of a pass, before the default collectors, so each default
source's own run stays its latest health record.

Each extra profile is its own lane to the collection cadence (``spend_app.cadence``):
a profile that wrote nothing for a day is read every five minutes, not on every pass.
"""

from __future__ import annotations

from pathlib import Path

NAME = "profiles_local"


def lanes(database_path) -> list:
    """The extra profiles this step runs, in order. Reading only: nothing is collected."""
    from spend_app.profile_store import DEFAULT_TOOL_KEYS, enabled_profiles, supports_profiles
    from spend_app.providers import REGISTRY

    found = []
    for profile in enabled_profiles(database_path):
        if profile.key == "default" or not supports_profiles(profile.provider):
            continue
        if not profile.location or not profile.tool_key:
            continue
        spec = REGISTRY.get(profile.provider)
        if spec is None or not spec.has_ingest or spec.connection is None:
            continue
        if not DEFAULT_TOOL_KEYS.get(profile.provider):
            continue
        found.append(profile)
    return found


def lane_key(profile) -> str:
    """The cadence key of one extra profile: the provider it reads and the profile's own name."""
    return f"{profile.provider}:{profile.key}"


def _profile_folder_and_patterns(
    provider: str, path: Path, meta
) -> tuple[str, list[str] | None, str | Path]:
    from spend_app.connection_paths import transcript_patterns

    if path.is_file():
        folder = str(path.parent)
        patterns = [path.name] if meta.argument == "session_glob" else None
        arg_value: str | Path = (
            str(path) if meta.argument in {"session_glob", "database_glob"} else path
        )
        return folder, patterns, arg_value

    folder = str(path)
    if provider in {"codex_local", "claude_local"}:
        patterns = transcript_patterns(provider, path, meta.suffix or "**/*.jsonl")
    elif provider == "muse_local":
        patterns = (
            ["sessions/**/*.jsonl"] if (path / "sessions").is_dir() else ["**/*.jsonl"]
        )
    else:
        patterns = None

    if meta.suffix and meta.argument != "import_path":
        arg_value = str(path / meta.suffix)
    elif meta.argument in {"session_glob", "database_glob"}:
        arg_value = str(path)
    else:
        arg_value = path
    return folder, patterns, arg_value


def _has_local_tool_usage(database_path: Path, tool_key: str) -> bool:
    """True when local usage for ``tool_key`` was already recorded (e.g. via session-lane splitting)."""
    from spend_app.db import connect

    try:
        with connect(database_path) as connection:
            for table in ("usage_events", "unpriced_usage_events"):
                hit = connection.execute(
                    f"SELECT 1 FROM {table} WHERE tool_key=? AND raw_id NOT LIKE 'm:%' LIMIT 1",
                    (tool_key,),
                ).fetchone()
                if hit is not None:
                    return True
    except Exception:
        return False
    return False


def ingest(*, database_path: Path, pricing, only=None, lane_results=None, known=None) -> dict:
    """Collect every extra profile, or only the lanes whose ``lane_key`` is in ``only``.

    ``lane_results`` receives ``{lane key: {"written": rows, "status": ...}}`` for the lanes that ran.
    ``known`` is the list ``lanes()`` returns, for a caller that has already read it.
    """
    from spend_app.adapters.file_cache import merge_results
    from spend_app.connection_paths import MissingLocation, approved, normalize
    from spend_app.connections import Store, record_completion
    from spend_app.db import PRESERVE_EXISTING_TOOL_KEYS, TOOL_KEY_OVERRIDES
    from spend_app.profile_store import DEFAULT_TOOL_KEYS, location_unchanged
    from spend_app.providers import REGISTRY

    store = Store(database_path)
    results: list[dict] = []
    for profile in known if known is not None else lanes(database_path):
        if only is not None and lane_key(profile) not in only:
            continue
        spec = REGISTRY.get(profile.provider)
        default_tool_key = DEFAULT_TOOL_KEYS.get(profile.provider)

        try:
            normalized = normalize(profile.location, spec.connection)
            if not location_unchanged(profile, spec.connection):
                result = {
                    "source": spec.key,
                    "status": "failed",
                    "reason": "location_changed",
                    "eventsSeen": 0,
                    "eventsWritten": 0,
                    "unpricedEventsWritten": 0,
                    "issues": [f"{profile.key}:location_changed"],
                }
            else:
                folder, patterns, arg_value = _profile_folder_and_patterns(
                    profile.provider, Path(normalized), spec.connection
                )
                kwargs = {
                    "database_path": database_path,
                    "pricing": pricing,
                    spec.connection.argument: arg_value,
                }
                token = TOOL_KEY_OVERRIDES.set({default_tool_key: profile.tool_key})
                preserve_token = PRESERVE_EXISTING_TOOL_KEYS.set(bool(profile.cutover_at))
                try:
                    with approved(folder, profile.revision, patterns):
                        result = spec.ingest(**kwargs)
                finally:
                    PRESERVE_EXISTING_TOOL_KEYS.reset(preserve_token)
                    TOOL_KEY_OVERRIDES.reset(token)
        except MissingLocation:
            record_completion(
                store, spec.key, profile.revision,
                {"status": "failed", "reason": "location_missing"}, profile=profile.key,
            )
            # Record the configured profile's failure without treating the
            # optional profiles step as a provider-wide ingest failure.
            if lane_results is not None:
                lane_results[lane_key(profile)] = {"written": 0, "status": "failed"}
            continue
        except Exception as exc:
            result = {
                "source": spec.key,
                "status": "failed",
                "eventsSeen": 0,
                "eventsWritten": 0,
                "unpricedEventsWritten": 0,
                "issues": [f"{profile.key}:{type(exc).__name__}"],
            }
        if lane_results is not None:
            lane_results[lane_key(profile)] = {
                "written": (result.get("eventsWritten") or 0) + (result.get("unpricedEventsWritten") or 0),
                "status": result.get("status"),
            }
        if result.get("status") != "skipped":
            completion = result
            if (
                profile.provider == "claude_local"
                and result.get("status") in {"success", "partial"}
                and not result.get("eventsAccepted", result.get("eventsSeen", 0))
                and not result.get("issues")
                and _has_local_tool_usage(database_path, profile.tool_key)
            ):
                completion = {**result, "eventsAccepted": 1}
            record_completion(store, spec.key, profile.revision, completion, profile=profile.key)
            results.append(result)

    if not results:
        # Nothing to read: no run is recorded for a step that is not a source.
        return {"status": "skipped", "eventsWritten": 0, "unpricedEventsWritten": 0}
    return merge_results(results)
