"""Read-only diagnostics health check, allowlisted safe repairs, and redacted support bundles.

Never imports ``spend_app.api``, never reads credentials, never creates a missing
database during health checks, and never includes databases, ``.env``,
``access.key``, or unredacted config files in support bundles.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import sqlite3
import stat
import sys
import tempfile
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from spend_app import __version__, db, pricing_audit, pricing_refresh, support_report
from spend_app.config import default_logs_path
from spend_app.connection_paths import is_name_surrogate
from spend_app.local_access import protect_file
from spend_app.pricing import PricingEngine

LOGGER = logging.getLogger(__name__)

WAL_WARN_BYTES = 16 * 1024 * 1024  # 16 MiB
EXPIRING_WARN_DAYS = 30
MAX_BACKUP_SCAN = 50

ALLOWED_REPAIR_ACTIONS = frozenset(
    {"checkpoint_wal", "refresh_pricing", "restart_service", "all_safe"}
)

BUNDLE_LOG_FILES: tuple[str, ...] = (
    "dashboard.log",
    "collector.log",
    "watchdog.log",
    "desktop.log",
)
BUNDLE_LOG_MAX_LINES = 200
BUNDLE_LOG_MAX_LINE_CHARS = 400
BUNDLE_LOG_MAX_BYTES = 120 * 1024  # Strictly under redact.py's 256 KiB cap
_REDACT_CHUNK_BYTES = 64 * 1024
_REDACT_CHUNK_HARD_BYTES = 192 * 1024  # Hard cap under redact.py's 256 KiB limit
_LOG_READ_TAIL_BYTES = 2 * 1024 * 1024
_MAX_RAW_LINE_CHARS = 8192
_WINDOWS_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:(?![\\/])")


def _utc_dt(now: datetime | None = None) -> datetime:
    current = now if now is not None else datetime.now(UTC)
    if current.tzinfo is None:
        return current.replace(tzinfo=UTC)
    return current.astimezone(UTC)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _is_symlink_or_surrogate(path: Path) -> bool:
    """True when ``path`` is a POSIX symlink, Windows junction/surrogate, or uninspectable."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    return is_name_surrogate(path)


def _has_unsafe_ancestor(path: Path) -> bool:
    """True if ``path`` contains ``..``, is drive-relative, or any raw prefix is a symlink/surrogate or non-directory."""
    raw_text = os.fsdecode(os.fspath(path))
    if not raw_text or _WINDOWS_DRIVE_RELATIVE_RE.match(raw_text):
        return True
    raw = Path(raw_text)
    if not raw.parts or ".." in raw.parts:
        return True
    if raw.drive and not raw.root:
        return True

    if raw.is_absolute():
        prefix = Path(raw.anchor)
        steps: list[tuple[str, bool]] = [
            (part, idx == len(raw.parts) - 2)
            for idx, part in enumerate(raw.parts[1:])
        ]
    elif raw.root:
        cwd = Path.cwd()
        prefix = Path(cwd.drive + raw.root) if cwd.drive else Path(raw.root)
        steps = [
            (part, idx == len(raw.parts) - 2)
            for idx, part in enumerate(raw.parts[1:])
        ]
    else:
        cwd = Path.cwd()
        prefix = Path(cwd.anchor)
        steps = [(part, False) for part in cwd.parts[1:]]
        steps.extend(
            (part, idx == len(raw.parts) - 1)
            for idx, part in enumerate(raw.parts)
        )

    if _is_symlink_or_surrogate(prefix):
        return True
    for part, is_leaf in steps:
        prefix = prefix / part
        if _is_symlink_or_surrogate(prefix):
            return True
        if not is_leaf:
            try:
                if prefix.exists() and not prefix.is_dir():
                    return True
            except OSError:
                return True
    return False


def _fmt_bytes(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "0 B"
    value = float(max(0, int(num_bytes)))
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024.0 or unit == "GiB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{int(num_bytes)} B"


def _advance_pending_crossline(pending: bool, raw_line: str) -> bool:
    """Update redact.py's cross-line pending secret state on percent-decoded line content."""
    from spend_app import redact as redact_mod

    decoded = redact_mod._percent_decode(raw_line, max_passes=3)
    sublines = decoded.splitlines() if decoded else [""]
    state = pending
    for sub in sublines:
        if not sub.strip():
            continue
        if state and redact_mod._is_separator_only_line(sub):
            continue
        state = redact_mod._line_sets_pending(sub)
    return state


def _redact_text_chunked(
    text: str, *, extra_hub_urls: list[str] | tuple[str, ...] | None = None
) -> str:
    """Redact arbitrarily long text in <=64 KiB chunks while preserving cross-line secret state."""
    if not text:
        return ""
    from spend_app import redact as redact_mod

    raw_lines = text.splitlines()
    chunks: list[tuple[bool, list[str]]] = []
    current: list[str] = []
    current_bytes = 0
    chunk_starts_pending = False
    pending_crossline = False

    for line in raw_lines:
        oversized = len(line) > _MAX_RAW_LINE_CHARS
        safe_line = "[line omitted]" if oversized else line
        line_bytes = len(safe_line.encode("utf-8", "replace")) + 1
        must_split = bool(
            current and current_bytes + line_bytes > _REDACT_CHUNK_HARD_BYTES
        )
        soft_split = bool(
            current
            and not pending_crossline
            and current_bytes + line_bytes > _REDACT_CHUNK_BYTES
        )
        if must_split or soft_split:
            chunks.append((chunk_starts_pending, current))
            chunk_starts_pending = pending_crossline
            current = [safe_line]
            current_bytes = line_bytes
        else:
            current.append(safe_line)
            current_bytes += line_bytes

        # Track redact.py's cross-line pending secret state on percent-decoded content
        # so chunks never split between a pending secret key/Bearer line and its value.
        pending_crossline = _advance_pending_crossline(pending_crossline, line)

        # Replacing an oversized line with "[line omitted]" strips any trailing secret
        # key or separator before redact.py sees it; flush now so the next chunk carries
        # pending_crossline=True explicitly.
        if oversized and pending_crossline:
            chunks.append((chunk_starts_pending, current))
            chunk_starts_pending = True
            current = []
            current_bytes = 0

    if current:
        chunks.append((chunk_starts_pending, current))

    home = Path.home()
    redacted_parts: list[str] = []
    for carry_pending, chunk in chunks:
        if carry_pending:
            prefixed = redact_mod.redact(
                "secret:\n" + "\n".join(chunk),
                home=home,
                extra_hub_urls=extra_hub_urls,
            )
            _, _, remainder = prefixed.partition("\n")
            redacted_parts.append(remainder)
        else:
            redacted_parts.append(
                redact_mod.redact(
                    "\n".join(chunk),
                    home=home,
                    extra_hub_urls=extra_hub_urls,
                )
            )
    return "\n".join(redacted_parts)


def _redact_value(value, *, extra_hub_urls: list[str] | tuple[str, ...] | None = None):
    if isinstance(value, str):
        return _redact_text_chunked(value, extra_hub_urls=extra_hub_urls)
    if isinstance(value, dict):
        return {
            _redact_text_chunked(str(k), extra_hub_urls=extra_hub_urls): _redact_value(
                v, extra_hub_urls=extra_hub_urls
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item, extra_hub_urls=extra_hub_urls) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item, extra_hub_urls=extra_hub_urls) for item in value]
    return value


def _sanitize_recovery_receipt(raw_value: str) -> dict | None:
    try:
        parsed = json.loads(raw_value)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    cleaned: dict = {}
    for key, val in parsed.items():
        if key == "quarantineDir" and isinstance(val, str):
            # Preserve only redacted directory name so user home paths never leak.
            cleaned[key] = _redact_text_chunked(Path(val).name)
        else:
            cleaned[key] = _redact_value(val)
    return cleaned


def _check_database(
    db_path: Path,
) -> tuple[dict, int | None, dict | None, bool]:
    """Read-only quick_check and last recovery receipt; never creates a missing DB."""
    if _is_symlink_or_surrogate(db_path):
        return (
            {
                "id": "database",
                "name": "Local database",
                "status": "fail",
                "detail": "Database path is a symlink or reparse point.",
            },
            None,
            None,
            False,
        )
    if not db_path.is_file():
        return (
            {
                "id": "database",
                "name": "Local database",
                "status": "warn",
                "detail": "Database has not been created yet.",
            },
            None,
            None,
            False,
        )
    try:
        db_size = int(db_path.stat().st_size)
    except OSError:
        db_size = None

    last_recovery: dict | None = None
    try:
        with db.connect_readonly(db_path, busy_timeout_ms=5000) as conn:
            rows = [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()]
            try:
                rec_row = conn.execute(
                    "SELECT value FROM app_meta WHERE key='db_recovery.last'"
                ).fetchone()
                if rec_row is not None and rec_row[0]:
                    last_recovery = _sanitize_recovery_receipt(str(rec_row[0]))
            except sqlite3.OperationalError:
                last_recovery = None
    except (sqlite3.DatabaseError, OSError):
        return (
            {
                "id": "database",
                "name": "Local database",
                "status": "fail",
                "detail": "Database integrity check could not complete.",
            },
            db_size,
            None,
            False,
        )

    if rows != [("ok",)]:
        return (
            {
                "id": "database",
                "name": "Local database",
                "status": "fail",
                "detail": "Database integrity check failed.",
            },
            db_size,
            last_recovery,
            False,
        )

    detail = f"Integrity OK ({_fmt_bytes(db_size)})."
    if last_recovery is not None:
        action = str(last_recovery.get("action") or "recovered")
        when = str(last_recovery.get("at") or "unknown time")
        detail = f"Integrity OK ({_fmt_bytes(db_size)}); last recovery {action} at {when}."
    return (
        {
            "id": "database",
            "name": "Local database",
            "status": "ok",
            "detail": detail,
        },
        db_size,
        last_recovery,
        True,
    )


def _check_wal(db_path: Path, db_size_bytes: int | None) -> tuple[dict, int | None]:
    wal_path = Path(f"{db_path}-wal")
    if _is_symlink_or_surrogate(wal_path):
        return (
            {
                "id": "wal",
                "name": "Write-ahead log",
                "status": "fail",
                "detail": "WAL sidecar is a symlink or reparse point.",
            },
            None,
        )
    if db_size_bytes is None and not db_path.is_file():
        return (
            {
                "id": "wal",
                "name": "Write-ahead log",
                "status": "ok",
                "detail": "No database file yet.",
            },
            None,
        )
    try:
        wal_size = int(wal_path.stat().st_size) if wal_path.is_file() else 0
    except OSError:
        wal_size = 0

    over_abs = wal_size > WAL_WARN_BYTES
    over_ratio = bool(
        db_size_bytes is not None and db_size_bytes > 0 and wal_size > 2 * db_size_bytes
    )
    if over_abs or over_ratio:
        return (
            {
                "id": "wal",
                "name": "Write-ahead log",
                "status": "warn",
                "detail": (
                    f"WAL is {_fmt_bytes(wal_size)} (DB {_fmt_bytes(db_size_bytes)}); "
                    "checkpoint recommended."
                ),
            },
            wal_size,
        )
    return (
        {
            "id": "wal",
            "name": "Write-ahead log",
            "status": "ok",
            "detail": f"WAL is {_fmt_bytes(wal_size)} (DB {_fmt_bytes(db_size_bytes)}).",
        },
        wal_size,
    )


def _check_pricing(
    settings, *, db_path: Path, db_readable: bool, now_dt: datetime
) -> tuple[dict, int]:
    try:
        engine = PricingEngine.load(settings.pricing_path)
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return (
            {
                "id": "pricing",
                "name": "Pricing cards",
                "status": "fail",
                "detail": "Could not load pricing cards.",
            },
            0,
        )
    if not engine.prices:
        return (
            {
                "id": "pricing",
                "name": "Pricing cards",
                "status": "fail",
                "detail": "No pricing cards loaded.",
            },
            0,
        )

    unpriced_models = 0
    if db_readable and db_path.is_file() and not _is_symlink_or_surrogate(db_path):
        try:
            audit_res = pricing_audit.audit(db_path, engine, now=now_dt)
            unpriced_models = int(audit_res.get("modelsWithoutCurrentRate") or 0)
        except (sqlite3.DatabaseError, OSError, ValueError, KeyError, TypeError):
            return (
                {
                    "id": "pricing",
                    "name": "Pricing cards",
                    "status": "warn",
                    "detail": f"{len(engine.prices)} cards loaded; coverage audit unavailable.",
                },
                0,
            )

    expiring_all: list[dict] = []
    expiring_soon_count = 0
    try:
        expiring_all = pricing_refresh.expiring_cards(
            pricing_refresh.load_card_expiries(settings.pricing_path), now=now_dt
        )
        soon_cutoff = _iso_utc(now_dt + timedelta(days=EXPIRING_WARN_DAYS))
        expiring_soon_count = sum(
            1 for item in expiring_all if str(item.get("expiresAt") or "") <= soon_cutoff
        )
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        expiring_all = []
        expiring_soon_count = 0

    parts = [f"{len(engine.prices)} cards loaded"]
    if unpriced_models > 0:
        parts.append(f"{unpriced_models} unpriced model(s)")
    else:
        parts.append("0 unpriced models")
    if expiring_all:
        parts.append(f"{len(expiring_all)} expiring card(s)")
    detail = "; ".join(parts) + "."
    status = "warn" if (unpriced_models > 0 or expiring_soon_count > 0) else "ok"
    return (
        {
            "id": "pricing",
            "name": "Pricing cards",
            "status": status,
            "detail": detail,
        },
        unpriced_models,
    )


def _check_service(*, port: int | None, client) -> dict:
    request_fn = getattr(client, "request", None) if client is not None else None
    if callable(request_fn):
        try:
            fresh = request_fn("/api/spend/freshness")
            if isinstance(fresh, dict):
                ingest = fresh.get("ingest") if isinstance(fresh.get("ingest"), dict) else {}
                stalled = bool(ingest.get("stalled"))
                fresh_status = str(fresh.get("status") or "ok")
                if stalled:
                    return {
                        "id": "service",
                        "name": "Local service",
                        "status": "warn",
                        "detail": "Local service is running, but collection appears stalled.",
                    }
                return {
                    "id": "service",
                    "name": "Local service",
                    "status": "ok",
                    "detail": f"Local service responding ({fresh_status}).",
                }
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return {
                "id": "service",
                "name": "Local service",
                "status": "warn",
                "detail": "Local service is not responding.",
            }
        return {
            "id": "service",
            "name": "Local service",
            "status": "warn",
            "detail": "Local service returned an unexpected response.",
        }

    if port is not None:
        import httpx

        try:
            with httpx.Client(
                timeout=1.5, trust_env=False, follow_redirects=False
            ) as http:
                resp = http.get(f"http://127.0.0.1:{int(port)}/healthz")
                if resp.status_code == 200:
                    return {
                        "id": "service",
                        "name": "Local service",
                        "status": "ok",
                        "detail": "Local service health endpoint responded OK.",
                    }
        except (httpx.HTTPError, OSError, RuntimeError, ValueError):
            LOGGER.debug("Local service healthz probe failed", exc_info=True)
        return {
            "id": "service",
            "name": "Local service",
            "status": "warn",
            "detail": "Local service is not responding.",
        }

    return {
        "id": "service",
        "name": "Local service",
        "status": "ok",
        "detail": "Service probe skipped (offline check).",
    }


def _check_backups(db_path: Path) -> dict:
    backups_dir = db_path.parent / "backups"
    if _is_symlink_or_surrogate(backups_dir):
        return {
            "id": "backups",
            "name": "Database backups",
            "status": "warn",
            "detail": "Backups directory is a symlink or reparse point (skipped).",
        }
    if not backups_dir.is_dir():
        return {
            "id": "backups",
            "name": "Database backups",
            "status": "ok",
            "detail": "0 verified backups found.",
        }
    verified = 0
    unverified = 0
    scanned = 0
    try:
        entries = sorted(backups_dir.iterdir(), key=lambda p: p.name, reverse=True)
    except OSError:
        return {
            "id": "backups",
            "name": "Database backups",
            "status": "warn",
            "detail": "Could not inspect backups directory.",
        }
    for entry in entries:
        if scanned >= MAX_BACKUP_SCAN:
            break
        if entry.name.startswith("corrupt-") or entry.suffix != ".db":
            continue
        if _is_symlink_or_surrogate(entry) or not entry.is_file():
            continue
        scanned += 1
        try:
            with db.connect_readonly(entry, busy_timeout_ms=2000) as conn:
                rows = [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()]
            if rows == [("ok",)]:
                verified += 1
            else:
                unverified += 1
        except (sqlite3.DatabaseError, OSError):
            unverified += 1

    if unverified and verified == 0:
        return {
            "id": "backups",
            "name": "Database backups",
            "status": "warn",
            "detail": f"0 verified backups ({unverified} unreadable).",
        }
    detail = f"{verified} verified backup(s) available."
    if unverified:
        detail = f"{verified} verified backup(s) available ({unverified} unreadable)."
    return {
        "id": "backups",
        "name": "Database backups",
        "status": "ok",
        "detail": detail,
    }


def run_health_check(
    settings,
    *,
    port: int | None = None,
    client=None,
    now: datetime | None = None,
) -> dict:
    """Run read-only local health checks without modifying state or leaking paths."""
    now_dt = _utc_dt(now)
    db_path = Path(settings.database_path)

    db_check, db_size_bytes, last_recovery, db_readable = _check_database(db_path)
    wal_check, wal_size_bytes = _check_wal(db_path, db_size_bytes)
    pricing_check, unpriced_models = _check_pricing(
        settings, db_path=db_path, db_readable=db_readable, now_dt=now_dt
    )
    service_check = _check_service(port=port, client=client)
    backups_check = _check_backups(db_path)

    return {
        "ok": True,
        "checkedAt": _iso_utc(now_dt),
        "checks": [
            db_check,
            wal_check,
            pricing_check,
            service_check,
            backups_check,
        ],
        "dbSizeBytes": db_size_bytes,
        "walSizeBytes": wal_size_bytes,
        "unpricedModels": unpriced_models,
        "lastRecovery": last_recovery,
        "error": None,
    }


def _repair_checkpoint_wal(settings) -> dict:
    try:
        res = db.maintenance_checkpoint_and_optimize(
            Path(settings.database_path), mode="PASSIVE"
        )
        if not res.get("ok"):
            return {
                "id": "checkpoint_wal",
                "ok": False,
                "detail": "Database file not available for WAL checkpoint.",
            }
        return {
            "id": "checkpoint_wal",
            "ok": True,
            "detail": (
                f"Checkpointed {int(res.get('checkpointedPages', 0))}/"
                f"{int(res.get('walPages', 0))} WAL page(s) and optimized database."
            ),
        }
    except (sqlite3.DatabaseError, OSError, ValueError):
        return {
            "id": "checkpoint_wal",
            "ok": False,
            "detail": "WAL checkpoint could not complete.",
        }


def _repair_refresh_pricing(settings, *, client=None) -> dict:
    if client is not None:
        try:
            res = client.request("/api/spend/pricing/refresh", {})
            if isinstance(res, dict) and res.get("ok") is False:
                return {
                    "id": "refresh_pricing",
                    "ok": False,
                    "detail": str(
                        res.get("error") or "Service could not refresh pricing cards."
                    ),
                }
            repriced = int((res or {}).get("repriced") or 0) if isinstance(res, dict) else 0
            return {
                "id": "refresh_pricing",
                "ok": True,
                "detail": f"Pricing cards refreshed ({repriced} event(s) repriced).",
            }
        except OSError:
            # Local service unreachable; fall through to offline pricing reload/sync/reprice.
            pass
        except RuntimeError as exc:
            # Fall through on DesktopError service-unavailable (503 / APP-901).
            if (
                getattr(exc, "status_code", None) == 503
                or getattr(exc, "code", None) == "APP-901"
            ):
                pass
            else:
                return {
                    "id": "refresh_pricing",
                    "ok": False,
                    "detail": "Could not refresh pricing via local service.",
                }
        except (ValueError, KeyError, TypeError):
            return {
                "id": "refresh_pricing",
                "ok": False,
                "detail": "Could not refresh pricing via local service.",
            }
    try:
        engine = PricingEngine.load(settings.pricing_path)
        if not engine.prices:
            return {
                "id": "refresh_pricing",
                "ok": False,
                "detail": "No pricing rate cards found.",
            }
        db_path = Path(settings.database_path)
        if db_path.is_file() and not _is_symlink_or_surrogate(db_path):
            from spend_app.adapters.common import (
                promote_priced_unpriced_events,
                resolve_pricing_gaps,
            )

            with db.connect(db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                written = db.sync_model_prices(conn, engine)
                repriced = promote_priced_unpriced_events(conn, engine)
                resolve_pricing_gaps(conn, engine)
            try:
                from spend_app.aggregate import evict_database_memo

                evict_database_memo(db_path)
            except (ImportError, OSError, RuntimeError):
                LOGGER.debug("Aggregate memo eviction skipped", exc_info=True)
            return {
                "id": "refresh_pricing",
                "ok": True,
                "detail": (
                    f"Reloaded and synced {written} pricing card(s) "
                    f"({int(repriced)} event(s) repriced)."
                ),
            }
        return {
            "id": "refresh_pricing",
            "ok": True,
            "detail": f"Reloaded {len(engine.prices)} pricing card(s).",
        }
    except (sqlite3.DatabaseError, OSError, RuntimeError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return {
            "id": "refresh_pricing",
            "ok": False,
            "detail": "Could not reload pricing cards.",
        }


def _repair_restart_service(*, client=None) -> dict:
    if client is None:
        return {
            "id": "restart_service",
            "ok": False,
            "detail": "No local service client available.",
        }
    restart_fn = getattr(client, "restart_service", None)
    try:
        if callable(restart_fn):
            res = restart_fn()
            if isinstance(res, dict) and res.get("ok") is False:
                return {
                    "id": "restart_service",
                    "ok": False,
                    "detail": str(
                        res.get("error") or "Could not restart local service."
                    ),
                }
            return {
                "id": "restart_service",
                "ok": True,
                "detail": "Local service restarted.",
            }
        ensure_fn = getattr(client, "ensure_service", None)
        if callable(ensure_fn):
            ensure_fn()
            return {
                "id": "restart_service",
                "ok": True,
                "detail": "Local service verified.",
            }
    except (OSError, RuntimeError, ValueError, TypeError):
        return {
            "id": "restart_service",
            "ok": False,
            "detail": "Could not restart local service.",
        }
    return {
        "id": "restart_service",
        "ok": False,
        "detail": "Service restart is not supported by this client.",
    }


def run_repair_action(
    settings,
    action: str = "all_safe",
    *,
    client=None,
) -> dict:
    """Execute one allowlisted safe repair action and re-run health checks."""
    key = action.strip() if isinstance(action, str) else ""
    if key not in ALLOWED_REPAIR_ACTIONS:
        return {
            "ok": False,
            "actions": [],
            "health": None,
            "error": "Unknown repair action.",
        }

    steps = ("checkpoint_wal", "refresh_pricing") if key == "all_safe" else (key,)
    results: list[dict] = []
    for step in steps:
        if step == "checkpoint_wal":
            results.append(_repair_checkpoint_wal(settings))
        elif step == "refresh_pricing":
            results.append(_repair_refresh_pricing(settings, client=client))
        elif step == "restart_service":
            results.append(_repair_restart_service(client=client))

    health = run_health_check(settings, client=client)
    all_ok = all(bool(item.get("ok")) for item in results)
    error = None if all_ok else next(
        (str(item.get("detail") or "Repair action failed.") for item in results if not item.get("ok")),
        "Repair action failed.",
    )
    return {
        "ok": all_ok,
        "actions": results,
        "health": health,
        "error": error,
    }


def _read_log_tail_redacted(
    path: Path, *, extra_hub_urls: list[str] | tuple[str, ...] | None = None
) -> tuple[str | None, str | None]:
    """Safely read and redact a single log file tail; returns ``(content, skip_reason)``."""
    if _is_symlink_or_surrogate(path):
        return None, "symlink_rejected"
    if not path.exists():
        return None, None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError:
        return None, "unreadable"

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, "not_regular_file"
        with os.fdopen(fd, "rb") as handle:
            fd = -1  # ownership transferred to handle
            truncated_head = info.st_size > _LOG_READ_TAIL_BYTES
            if truncated_head:
                handle.seek(max(0, info.st_size - _LOG_READ_TAIL_BYTES))
            raw_bytes = handle.read(_LOG_READ_TAIL_BYTES)
    except OSError:
        return None, "unreadable"
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    if not raw_bytes:
        return "", None

    if truncated_head:
        newline_idx = raw_bytes.find(b"\n")
        if newline_idx != -1:
            raw_bytes = raw_bytes[newline_idx + 1 :]
        else:
            return "[line omitted]\n", None

    all_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    if not all_lines:
        return "", None

    carry_pending = False
    if len(all_lines) > BUNDLE_LOG_MAX_LINES:
        from spend_app import redact as redact_mod

        raw_lines = all_lines[-BUNDLE_LOG_MAX_LINES:]
        # Preserve cross-line pending secret state from lines immediately preceding
        # the tail window, decoding percent-encoded keys/separators first.
        for prev in reversed(all_lines[:-BUNDLE_LOG_MAX_LINES]):
            decoded_prev = redact_mod._percent_decode(prev, max_passes=3)
            sublines = decoded_prev.splitlines() if decoded_prev else [""]
            decided = False
            for sub in reversed(sublines):
                if not sub.strip() or redact_mod._is_separator_only_line(sub):
                    continue
                carry_pending = redact_mod._line_sets_pending(sub)
                decided = True
                break
            if decided:
                break
    else:
        raw_lines = all_lines

    if carry_pending:
        prefixed = _redact_text_chunked(
            "secret:\n" + "\n".join(raw_lines),
            extra_hub_urls=extra_hub_urls,
        )
        _, _, remainder = prefixed.partition("\n")
        redacted_lines = remainder.splitlines()
    else:
        redacted_lines = _redact_text_chunked(
            "\n".join(raw_lines),
            extra_hub_urls=extra_hub_urls,
        ).splitlines()

    clipped_lines = [line[:BUNDLE_LOG_MAX_LINE_CHARS] for line in redacted_lines]

    # Enforce strict byte budget (< 128 KiB), preserving newest lines first.
    kept_rev: list[str] = []
    used_bytes = 0
    for line in reversed(clipped_lines):
        line_bytes = len(line.encode("utf-8", "replace")) + 1
        if kept_rev and used_bytes + line_bytes > BUNDLE_LOG_MAX_BYTES:
            break
        if line_bytes > BUNDLE_LOG_MAX_BYTES:
            # Extremely wide multibyte line; slice safely by UTF-8 bytes.
            encoded = line.encode("utf-8", "replace")[: BUNDLE_LOG_MAX_BYTES - 1]
            line = encoded.decode("utf-8", "ignore")
            line_bytes = len(line.encode("utf-8", "replace")) + 1
        kept_rev.append(line)
        used_bytes += line_bytes

    kept_rev.reverse()
    return ("\n".join(kept_rev) + "\n") if kept_rev else "", None


def _read_readonly_bundle_metadata(
    settings, *, now_dt: datetime
) -> tuple[dict | None, list[dict], dict, list[str]]:
    """Read strictly non-secret, offline, read-only metadata for a support bundle.

    Never calls ``db.initialize()``, never touches OS keychains/vaults, and
    never initiates outbound network requests. Returns ``(setup_public,
    recent_runs, beat, extra_hub_urls)`` where ``extra_hub_urls`` is used only
    for redaction and never emitted into ``summary.json``.
    """
    from spend_app import freshness

    cadence = int(getattr(settings, "local_ingest_interval_seconds", 300) or 300)
    beat = freshness.heartbeat(now_dt, cadence_seconds=cadence)

    setup_public: dict | None = None
    recent_runs: list[dict] = []
    extra_hub_urls: list[str] = []
    db_path = Path(settings.database_path)
    if not db_path.is_file() or _is_symlink_or_surrogate(db_path):
        return setup_public, recent_runs, beat, extra_hub_urls

    try:
        with db.connect_readonly(db_path, busy_timeout_ms=2000) as conn:
            try:
                row = conn.execute(
                    "SELECT value FROM app_meta "
                    "WHERE key IN ('app_setup.v1', 'setup.state') "
                    "ORDER BY CASE key WHEN 'app_setup.v1' THEN 0 ELSE 1 END "
                    "LIMIT 1"
                ).fetchone()
                if row and row[0]:
                    raw_setup = json.loads(str(row[0]))
                    if isinstance(raw_setup, dict):
                        spoke = (
                            raw_setup.get("spokeConfig")
                            if isinstance(raw_setup.get("spokeConfig"), dict)
                            else {}
                        )
                        for candidate in (
                            spoke.get("hubUrl"),
                            spoke.get("credentialOrigin"),
                            raw_setup.get("hubUrl"),
                            raw_setup.get("credentialOrigin"),
                        ):
                            if isinstance(candidate, str) and candidate.strip():
                                extra_hub_urls.append(candidate.strip())
                        raw_err = spoke.get("lastSyncError")
                        setup_public = {
                            "role": str(raw_setup.get("role") or "standalone"),
                            "completed": bool(raw_setup.get("completed", False)),
                            "spokeEnabled": bool(spoke.get("enabled", False)),
                            "lastSyncAt": (
                                str(spoke["lastSyncAt"])
                                if spoke.get("lastSyncAt")
                                else None
                            ),
                            "lastSyncError": (
                                _redact_text_chunked(
                                    str(raw_err), extra_hub_urls=extra_hub_urls
                                )[:120]
                                if raw_err
                                else None
                            ),
                            "usageChangesPending": bool(
                                spoke.get("usageChangesPending", False)
                            ),
                        }
            except (sqlite3.DatabaseError, ValueError, TypeError):
                setup_public = None

            try:
                rows = conn.execute(
                    "SELECT source, status, started_at, finished_at, error "
                    "FROM ingest_runs ORDER BY id DESC LIMIT 20"
                ).fetchall()
                for source, status, started_at, finished_at, error in rows:
                    recent_runs.append(
                        {
                            "source": str(source or ""),
                            "status": str(status or ""),
                            "startedAt": str(started_at) if started_at else None,
                            "finishedAt": str(finished_at) if finished_at else None,
                            "error": (
                                _redact_text_chunked(
                                    str(error), extra_hub_urls=extra_hub_urls
                                )[:BUNDLE_LOG_MAX_LINE_CHARS]
                                if error
                                else None
                            ),
                        }
                    )
            except (sqlite3.DatabaseError, ValueError, TypeError):
                recent_runs = []
    except (sqlite3.DatabaseError, OSError):
        pass

    return setup_public, recent_runs, beat, extra_hub_urls


def build_support_bundle_zip(
    settings,
    dest_path: Path,
    *,
    log_dir: Path | None = None,
    client=None,
    now: datetime | None = None,
) -> dict:
    """Create a redacted, atomic ``.zip`` support bundle containing summary JSON and log tails.

    Strictly read-only, zero-credential, and offline: never initializes a missing
    database, never reads keychain/vault secrets, and never makes network calls.
    """
    del client  # Bundle generation is strictly offline and zero-credential.
    dest = Path(dest_path)
    if (
        _has_unsafe_ancestor(dest)
        or (dest.exists() and dest.is_dir())
        or (dest.parent.exists() and not dest.parent.is_dir())
    ):
        return {
            "ok": False,
            "filename": None,
            "bytes": None,
            "files": [],
            "error": "Refusing to write support bundle to an unsafe or symlinked path.",
        }

    now_dt = _utc_dt(now)
    resolved_logs = (
        Path(log_dir)
        if log_dir is not None
        else Path(getattr(settings, "logs_path", None) or default_logs_path())
    )

    health = run_health_check(settings, client=None, now=now_dt)
    setup_public, recent_runs, beat, extra_hub_urls = _read_readonly_bundle_metadata(
        settings, now_dt=now_dt
    )

    logs_payload: dict[str, str] = {}
    skipped_logs: list[dict[str, str]] = []
    logs_dir_unsafe = _has_unsafe_ancestor(resolved_logs)
    if logs_dir_unsafe:
        skipped_logs.append({"file": "logs", "reason": "symlink_rejected"})
    elif resolved_logs.is_dir():
        for name in BUNDLE_LOG_FILES:
            candidate = resolved_logs / name
            content, skip_reason = _read_log_tail_redacted(
                candidate, extra_hub_urls=extra_hub_urls
            )
            if skip_reason is not None:
                skipped_logs.append({"file": name, "reason": skip_reason})
            elif content is not None:
                logs_payload[name] = content

    summary_payload = _redact_value(
        {
            "generatedAt": _iso_utc(now_dt),
            "version": __version__,
            "pythonVersion": sys.version.split()[0],
            "platform": platform.system(),
            "health": health,
            "setup": setup_public,
            "recentIngestRuns": recent_runs,
            "ingestHeartbeat": beat,
            "includedLogs": sorted(f"logs/{name}" for name in logs_payload),
            "skippedLogs": skipped_logs,
        },
        extra_hub_urls=extra_hub_urls,
    )
    summary_json = json.dumps(summary_payload, indent=2, sort_keys=True) + "\n"

    fd = -1
    tmp_path: Path | None = None
    written_files: list[str] = []
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Re-check all ancestors right before creating temp file.
        if _has_unsafe_ancestor(dest):
            return {
                "ok": False,
                "filename": None,
                "bytes": None,
                "files": [],
                "error": "Refusing to write support bundle to an unsafe or symlinked path.",
            }

        fd, tmp_name = tempfile.mkstemp(
            prefix=".burnrate-bundle-", suffix=".zip", dir=dest.parent
        )
        tmp_path = Path(tmp_name)
        try:
            protect_file(tmp_path)
        except OSError:
            pass
        with os.fdopen(fd, "w+b") as stream:
            fd = -1  # ownership transferred to stream
            with zipfile.ZipFile(
                stream, mode="w", compression=zipfile.ZIP_DEFLATED
            ) as archive:
                archive.writestr("summary.json", summary_json.encode("utf-8"))
                written_files.append("summary.json")
                for name in BUNDLE_LOG_FILES:
                    if name in logs_payload:
                        member = f"logs/{name}"
                        archive.writestr(member, logs_payload[name].encode("utf-8"))
                        written_files.append(member)
            stream.flush()
            try:
                os.fsync(stream.fileno())
            except OSError:
                pass
        if _has_unsafe_ancestor(dest):
            return {
                "ok": False,
                "filename": None,
                "bytes": None,
                "files": [],
                "error": "Refusing to write support bundle to an unsafe or symlinked path.",
            }
        tmp_path.replace(dest)
        try:
            protect_file(dest)
        except OSError:
            pass
        size_bytes = int(dest.stat().st_size)
    except OSError:
        return {
            "ok": False,
            "filename": None,
            "bytes": None,
            "files": [],
            "error": "Could not write support bundle archive.",
        }
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    return {
        "ok": True,
        "filename": dest.name,
        "bytes": size_bytes,
        "files": written_files,
        "error": None,
    }
