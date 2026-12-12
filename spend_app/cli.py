from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import UTC, date, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from spend_app import __version__
from spend_app.adapters.anthropic_admin import ingest as ingest_anthropic_admin
from spend_app.adapters.codex_local import ingest as ingest_codex_local
from spend_app.adapters.claude_local import ingest as ingest_claude_local
from spend_app.adapters.opencode_local import ingest as ingest_opencode_local
from spend_app.adapters.openai_admin import ingest as ingest_openai_admin
from spend_app.adapters.traycer_local import ingest as ingest_traycer_local
from spend_app.config import Settings, load_settings
from spend_app.db import connect, full_integrity_ok, initialize
from spend_app.exposure import trusted_proxies, validate_bind_host
from spend_app.pricing import PricingEngine
from spend_app.subscriptions import add_subscription, materialize_subscription_days


BACKFILL_SOURCES = (
    "codex-local",
    "claude-local",
    "traycer-local",
    "opencode-local",
    "openai-admin",
    "anthropic-admin",
)

DEFAULT_SERVE_HOST = "127.0.0.1"
DEFAULT_SERVE_PORT = 17331
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_RUNTIME_IMPORTS = (
    "backports.zstd",
    "fastapi",
    "uvicorn",
    "apscheduler",
    "yaml",
    "dotenv",
    "httpx",
    "tzdata",
    "starlette",
)
_DESKTOP_ASSETS = ("wealthfront_ui.html", "tab_ui.html")


def _parse_utc(value: str | None, default: datetime) -> datetime:
    if not value:
        return default
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def default_source_path(source: str, settings: Settings) -> str:
    home = Path.home()
    return {
        "codex-local": str(home / ".codex" / "sessions" / "**" / "*.jsonl"),
        "claude-local": str(home / ".claude" / "projects" / "**" / "*.jsonl"),
        "traycer-local": str(home / ".traycer" / "host" / "epic-state" / "**" / "chat" / "chat.db"),
        "opencode-local": str(home / ".local" / "share" / "opencode" / "opencode.db"),
    }[source]


def _local_path(source: str, session_glob: str | None, settings: Settings) -> str:
    return session_glob if session_glob else default_source_path(source, settings)


def _backfill_direct(args, settings: Settings) -> dict | None:
    """Run the collector that ``backfill --source`` names; None for an unknown source.

    A local source reads a folder or glob. An admin source reads its API key and
    the ``--start``/``--end`` window. The ingest names are read when this runs,
    not kept in a module-level table, so a test can still replace
    ``cli.ingest_<name>``.
    """
    local = {
        "codex-local": (ingest_codex_local, "session_glob"),
        "claude-local": (ingest_claude_local, "session_glob"),
        "traycer-local": (ingest_traycer_local, "database_glob"),
        "opencode-local": (ingest_opencode_local, "source_database"),
    }.get(args.source)
    if local is not None:
        ingest, keyword = local
        pricing = PricingEngine.load(settings.pricing_path)
        location = _local_path(args.source, args.session_glob, settings)
        if keyword == "source_database":
            location = Path(location)
        return ingest(
            database_path=settings.database_path,
            pricing=pricing,
            **{keyword: location},
        )
    admin = {
        "openai-admin": (ingest_openai_admin, "openai_admin_key"),
        "anthropic-admin": (ingest_anthropic_admin, "anthropic_admin_key"),
    }.get(args.source)
    if admin is None:
        return None
    ingest, key_attribute = admin
    end = _parse_utc(args.end, datetime.now(UTC))
    start = _parse_utc(args.start, end - timedelta(hours=2))
    return ingest(
        database_path=settings.database_path,
        pricing=PricingEngine.load(settings.pricing_path),
        admin_key=getattr(settings, key_attribute),
        start=start,
        end=end,
    )


def _display_path(path: Path) -> str:
    candidate = Path(path).expanduser()
    home = Path.home()
    try:
        relative = candidate.relative_to(home)
    except ValueError:
        try:
            relative = candidate.resolve(strict=False).relative_to(home.resolve(strict=False))
        except ValueError:
            return str(candidate)
    return "~" if relative == Path(".") else str(Path("~") / relative)


def _cmd_init(settings: Settings) -> int:
    data_root = settings.database_path.parent
    data_root.mkdir(parents=True, exist_ok=True)
    initialize(settings.database_path)
    print(
        json.dumps(
            {
                "database": _display_path(settings.database_path),
                "dataRoot": _display_path(data_root),
                "status": "initialized",
            }
        )
    )
    return 0


def _check_python() -> dict[str, str]:
    version = ".".join(str(part) for part in sys.version_info[:3])
    if sys.version_info[:2] != (3, 12):
        return {"id": "python", "status": "fail", "detail": f"{version} (need 3.12)"}
    return {"id": "python", "status": "ok", "detail": version}


def _check_imports() -> dict[str, str]:
    missing: list[str] = []
    for name in _RUNTIME_IMPORTS:
        try:
            __import__(name)
        except ImportError:
            missing.append(name)
    if missing:
        return {"id": "imports", "status": "fail", "detail": "missing: " + ", ".join(missing)}
    return {"id": "imports", "status": "ok", "detail": ", ".join(_RUNTIME_IMPORTS)}


def _check_tzdata(timezone: str) -> dict[str, str]:
    try:
        import tzdata  # noqa: F401
        ZoneInfo(timezone)
    except Exception as exc:
        return {"id": "tzdata", "status": "fail", "detail": f"{timezone}: {exc}"}
    return {"id": "tzdata", "status": "ok", "detail": timezone}


def _check_database(database_path: Path) -> dict[str, str]:
    if not database_path.is_file():
        return {
            "id": "database",
            "status": "fail",
            "detail": "not initialized; run burnrate init",
        }
    try:
        uri_path = quote(database_path.resolve().as_posix(), safe="/:.")
        connection = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True)
        try:
            integrity = full_integrity_ok(connection)
        finally:
            connection.close()
    except Exception:
        return {"id": "database", "status": "fail", "detail": "database_check_failed"}
    if not integrity:
        return {"id": "database", "status": "fail", "detail": "database_integrity_failed"}
    return {"id": "database", "status": "ok", "detail": _display_path(database_path)}


def _check_pricing(pricing_path: Path) -> dict[str, str]:
    try:
        engine = PricingEngine.load(pricing_path)
    except Exception:
        return {"id": "pricing", "status": "fail", "detail": "pricing_load_failed"}
    cards = list(Path(pricing_path).glob("*.yaml"))
    if not engine.prices or not cards:
        return {
            "id": "pricing",
            "status": "fail",
            "detail": f"no pricing cards loaded from {_display_path(pricing_path)}",
        }
    return {
        "id": "pricing",
        "status": "ok",
        "detail": f"{len(engine.prices)} prices from {len(cards)} cards",
    }


def _check_desktop_assets() -> dict[str, str]:
    try:
        root = files("spend_app")
    except (ModuleNotFoundError, FileNotFoundError) as exc:
        return {"id": "desktop_assets", "status": "fail", "detail": f"spend_app is not importable: {exc}"}
    missing = [name for name in _DESKTOP_ASSETS if not root.joinpath(name).is_file()]
    if missing:
        return {"id": "desktop_assets", "status": "fail", "detail": "missing " + ", ".join(missing)}
    return {"id": "desktop_assets", "status": "ok", "detail": ", ".join(_DESKTOP_ASSETS)}


def _check_bind() -> dict[str, str]:
    try:
        validate_bind_host(DEFAULT_SERVE_HOST)
    except ValueError as exc:
        return {"id": "bind", "status": "fail", "detail": str(exc)}
    return {
        "id": "bind",
        "status": "ok",
        "detail": f"{DEFAULT_SERVE_HOST}:{DEFAULT_SERVE_PORT}",
    }


def _cmd_doctor(settings: Settings) -> int:
    checks = [
        _check_python(),
        _check_imports(),
        _check_tzdata(settings.timezone),
        _check_database(settings.database_path),
        _check_pricing(settings.pricing_path),
        _check_desktop_assets(),
        _check_bind(),
    ]
    payload = {
        "ok": all(check["status"] == "ok" for check in checks),
        "checks": checks,
    }
    print(json.dumps(payload, indent=2))
    return 0 if payload["ok"] else 1


def _resolve_sync_token(token_file: str | None = None) -> str:
    """Read the machine token from BURNRATE_SYNC_TOKEN or a private token file."""
    env_token = os.getenv("BURNRATE_SYNC_TOKEN", "").strip()
    if env_token:
        return env_token
    if token_file:
        try:
            value = Path(token_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ValueError(f"Could not read the token file: {exc}") from None
        if value:
            return value
    return ""


def _cmd_serve(host: str, port: int) -> int:
    try:
        host = validate_bind_host(host)
        proxies = trusted_proxies()
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if type(port) is not int or not (1 <= port <= 65535):
        print(f"invalid port {port}", file=sys.stderr)
        return 2
    import uvicorn

    from spend_app import service

    uvicorn_kwargs = dict(
        host=host,
        port=port,
        log_level="info",
        proxy_headers=bool(proxies),
        forwarded_allow_ips=list(proxies) if proxies else None,
        timeout_graceful_shutdown=25,
    )
    cleaned_host = service._clean_host(host).lower()
    if cleaned_host in {"127.0.0.1", "localhost"} and service._is_real_uvicorn_run(uvicorn):
        sockets = service.bind_listen_sockets(host, port)
        mutex = False
        pid_path: Path | None = None
        port_path: Path | None = None
        try:
            if service.sockets_bind_ipv4_loopback(sockets):
                try:
                    mutex = service.acquire_mutex(service.mutex_name())
                except OSError:
                    mutex = False
                if mutex:
                    port_path = service.write_port(port)
                    pid_path = service.write_pid()
            print(f"BURNRATE listening on http://{host}:{port}/", flush=True)
            config = uvicorn.Config("spend_app.api:app", **uvicorn_kwargs)
            try:
                uvicorn.Server(config).run(sockets=sockets)
            except KeyboardInterrupt:
                pass
        finally:
            for sock in sockets:
                try:
                    sock.close()
                except OSError:
                    pass
            try:
                if mutex:
                    rdir = service.run_dir()
                    if not service._is_link_or_surrogate(rdir):
                        if pid_path is not None:
                            if (
                                not service._is_link_or_surrogate(pid_path)
                                and service.read_pid(pid_path) == os.getpid()
                            ):
                                pid_path.unlink(missing_ok=True)
                                if (
                                    port_path is not None
                                    and not service._is_link_or_surrogate(port_path)
                                    and service.read_port(port_path) == port
                                ):
                                    port_path.unlink(missing_ok=True)
                        elif (
                            port_path is not None
                            and not service._is_link_or_surrogate(port_path)
                            and service.read_port(port_path) == port
                        ):
                            port_path.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
            finally:
                if mutex:
                    service.release_mutex(mutex)
        return 0

    print(f"BURNRATE listening on http://{host}:{port}/", flush=True)
    uvicorn.run("spend_app.api:app", **uvicorn_kwargs)
    return 0


def database_files(db_path: Path) -> tuple[Path, ...]:
    """The database and every file BURNRATE keeps beside it: SQLite's sidecars and its start-up lock.
    A wipe leaves the lock (see ``main``); the uninstaller removes it."""
    from spend_app.db_lock import OWN_SIDECAR_SUFFIXES

    return (
        Path(db_path),
        Path(f"{db_path}-wal"),
        Path(f"{db_path}-shm"),
        *(Path(f"{db_path}{suffix}") for suffix in OWN_SIDECAR_SUFFIXES),
    )


def main() -> int:
    from spend_app.config import load_user_env
    from spend_app.plan_service import PlanError
    # The coverage command may run before a first install or an upgrade.
    # Do not create an environment file or modify its permissions on a read.
    if sys.argv[1:2] != ["coverage"]:
        load_user_env()
    try:
        return _main()
    except PlanError as exc:
        print(json.dumps({"error": str(exc)}))
        return 2


def _main() -> int:
    parser = argparse.ArgumentParser(prog="burnrate", allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)
    coverage = subparsers.add_parser("coverage", help="Preview local capture, price coverage and call corrections")
    coverage.add_argument("--days", type=int, default=7, help="Rolling days of recorded usage, 1 to 366")
    coverage.add_argument("--database", type=Path, help="Existing BURNRATE database, opened read-only")
    coverage.add_argument("--compare-source", choices=("copilot", "qoder", "codex", "claude"), help="Compare the selected default profile's local files with recorded history")
    coverage.add_argument("--location", help="Local source folder or file for --compare-source")
    subparsers.add_parser("init", aliases=["init-db"], help="Create the local database")
    subparsers.add_parser(
        "doctor",
        help="Check Python, timezone data, existing database, pricing, desktop assets, and localhost bind",
    )
    serve = subparsers.add_parser(
        "serve",
        help="Run the local API service on 127.0.0.1",
        allow_abbrev=False,
    )
    serve.add_argument("--host", default=os.environ.get("BURNRATE_HOST") or DEFAULT_SERVE_HOST)
    serve.add_argument("--port", default=DEFAULT_SERVE_PORT, type=int)
    backfill = subparsers.add_parser(
        "backfill",
        help="Advanced: ingest historical usage from a local or admin source",
    )
    backfill.add_argument("source", choices=list(BACKFILL_SOURCES))
    backfill.add_argument(
        "--session-glob",
        default=None,
        help="Local path or glob. When omitted, each source uses its own default.",
    )
    backfill.add_argument(
        "--start",
        help="UTC start bound for openai-admin and anthropic-admin backfill",
    )
    backfill.add_argument(
        "--end",
        help="UTC end bound for openai-admin and anthropic-admin backfill",
    )
    subscriptions = subparsers.add_parser("subscription")
    subscription_commands = subscriptions.add_subparsers(dest="subscription_command", required=True)
    add = subscription_commands.add_parser("add")
    add.add_argument("--tool-key", required=True)
    add.add_argument("--name", required=True)
    add.add_argument("--amount-usd", required=True, type=float)
    add.add_argument(
        "--cadence", choices=["monthly", "quarterly", "annual"], default="monthly"
    )
    add.add_argument("--start-date", required=True)
    add.add_argument("--end-date")
    subscription_commands.add_parser("list")
    apply = subscription_commands.add_parser("apply", help="Apply a validated effective-dated change; historical corrections require preview and confirmation")
    apply.add_argument("--json", required=True)
    pricing_refresh = subparsers.add_parser(
        "pricing-refresh",
        help="Draft a review diff of captured official provider metadata against the approved rate cards",
    )
    pricing_refresh.add_argument(
        "--snapshot",
        required=True,
        help="Path to a captured metadata snapshot (JSON) from an authorized official source",
    )
    pricing_refresh.add_argument(
        "--provider",
        required=True,
        help="Provider key of the snapshot (e.g. openrouter)",
    )
    pricing_audit = subparsers.add_parser(
        "pricing-audit",
        help="List rate cards approaching expiry; successors are only ever evidenced, never invented",
    )
    sync_parser = subparsers.add_parser(
        "sync",
        help="Stream local usage and agent activity from this computer to a BURNRATE hub",
        allow_abbrev=False,
    )
    sync_parser.add_argument("--token-file", help="Read the machine bearer token from this file")
    sync_parser.add_argument("--name", help="Optional display name override for this computer")
    sync_parser.add_argument("--interval", type=float, default=5.0, help="Sync interval in seconds")
    sync_parser.add_argument("--once", action="store_true", help="Push a single sync batch and exit")
    from spend_app.hub_update import add_parser as add_hub_parser
    add_hub_parser(subparsers)
    machines_parser = subparsers.add_parser("machines", help="Manage connected computers on the hub")
    machines_sub = machines_parser.add_subparsers(dest="machines_command", required=True)
    machines_sub.add_parser("list")
    m_rev = machines_sub.add_parser("revoke")
    m_rev.add_argument("--id", required=True)
    m_delete = machines_sub.add_parser("delete-data", help="Remove one revoked computer's imported data")
    m_delete.add_argument("--id", required=True)
    m_delete.add_argument("--confirm", required=True, help="Repeat the exact computer ID to confirm")
    m_delete.add_argument("--keep-backup", action="store_true", help="Save a verified backup before deleting")
    wipe_parser = subparsers.add_parser(
        "wipe",
        help="Remove BURNRATE OS credential-store secrets and/or local data",
    )
    wipe_parser.add_argument("--credentials", action="store_true", help="Delete BURNRATE-owned OS keychain entries")
    wipe_parser.add_argument("--data", action="store_true", help="Delete local BURNRATE database, auth key, logs, and temp WebView2 cache")
    wipe_parser.add_argument("--yes", action="store_true", help="Confirm destructive wipe")
    desktop_parser = subparsers.add_parser(
        "desktop",
        help="Open the compact native usage application",
        allow_abbrev=False,
    )
    desktop_parser.add_argument("--token-file", help="Read the machine bearer token from this file")
    desktop_parser.add_argument("--check-only", action="store_true", help="Verify native widget support and exit")
    desktop_parser.add_argument("--demo", action="store_true", help="Show sample data without starting collection")
    desktop_parser.add_argument("--port", type=int, help="Local tracker port (default: BURNRATE_PORT or 17331)")
    desktop_parser.add_argument("--smoke-test", action="store_true", help=argparse.SUPPRESS)
    demo_parser = subparsers.add_parser(
        "demo",
        help="Serve the demo API with made-up usage on 127.0.0.1 (use 'burnrate desktop --demo' for the desktop app)",
    )
    demo_parser.add_argument("--port", type=int, default=17377)
    demo_parser.add_argument("--data-root", help="Folder for the demo database (default: a new temporary folder)")
    demo_parser.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.command == "coverage":
        from contextlib import closing
        from spend_app.config import ROOT, default_database_path
        from spend_app.usage_coverage import local_coverage, pricing_preview, preview_calls

        if not 1 <= args.days <= 366 or bool(args.compare_source) != bool(args.location):
            parser.error("Choose 1 to 366 days and supply --compare-source and --location together.")
        database_path = args.database or default_database_path()
        try:
            with closing(sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only=ON")
                connection.execute("BEGIN")
                moment = datetime.now(UTC)
                report = local_coverage(connection, now=moment, days=args.days)
                pricing = PricingEngine.load(Path(os.getenv("SPEND_PRICING_PATH", ROOT / "pricing")))
                report["pricingPreview"] = pricing_preview(
                    connection, pricing, start=moment - timedelta(days=args.days), end=moment,
                )
                if args.compare_source:
                    report["reconciliation"] = preview_calls(
                        connection, args.compare_source + "_local", args.location
                    )
            print(json.dumps(report, indent=2))
            return 0
        except (sqlite3.Error, OSError, ValueError):
            print(json.dumps({"error": "Could not inspect the selected local database or source. No changes made."}))
            return 2

    if args.command == "serve":
        return _cmd_serve(args.host, args.port)
    if args.command == "demo":
        from spend_app.demo import run as run_demo

        return run_demo(port=args.port, data_root=Path(args.data_root) if args.data_root else None,
                        open_browser=not args.no_browser)

    settings = load_settings()
    if args.command == "pricing-refresh":
        from spend_app.pricing_refresh import (
            approved_rates_at,
            draft_refresh,
            expiring_cards,
            load_card_expiries,
            snapshot_observed_at,
        )

        snapshot_path = Path(args.snapshot)
        if not snapshot_path.is_file():
            print(json.dumps({"error": f"Snapshot file not found: {snapshot_path}"}))
            return 2
        try:
            snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        except ValueError:
            print(json.dumps({"error": "Snapshot is not valid JSON"}))
            return 2
        if not isinstance(snapshot, dict):
            print(json.dumps({"error": "Snapshot must be a JSON object"}))
            return 2
        now = datetime.now(UTC)
        try:
            observed_at = snapshot_observed_at(snapshot, fallback=now)
        except ValueError as exc:
            print(json.dumps({"error": str(exc)}))
            return 2
        approved_cards, approved_model_names = approved_rates_at(
            PricingEngine.load(settings.pricing_path),
            provider=args.provider,
            observed_at=observed_at,
        )
        draft = draft_refresh(
            snapshot=snapshot,
            provider=args.provider,
            approved_cards=approved_cards,
            observed_at=observed_at,
            approved_model_names=approved_model_names,
        )
        expiring = load_card_expiries(settings.pricing_path)

        payload = json.loads(draft.to_json())
        payload["expiring"] = expiring_cards(expiring, now=now)
        payload["note"] = (
            "Draft for review only: nothing is applied automatically. Effective times require "
            "provider documentation; model-created times are provenance, never price starts."
        )
        print(json.dumps(payload, indent=2))
        return 0
    if args.command == "pricing-audit":
        from spend_app.pricing_refresh import expiring_cards, load_card_expiries

        expiring = expiring_cards(load_card_expiries(settings.pricing_path), now=datetime.now(UTC))
        print(json.dumps({"expiring": expiring, "generatedAt": datetime.now(UTC).isoformat()}, indent=2))
        return 0
    if args.command in {"init", "init-db"}:
        return _cmd_init(settings)
    if args.command == "doctor":
        return _cmd_doctor(settings)
    if args.command == "backfill":
        from spend_app.connections import Store, execute, Conflict
        from spend_app.providers import REGISTRY
        source = args.source.replace("-", "_")
        spec = REGISTRY.get(source)
        if spec and spec.connection:
            managed = Store(settings.database_path).read()["bindings"].get(source)
            # A default Codex backfill must discover the same active and
            # archived rollouts as a scheduled pass, including CODEX_HOME.
            # Explicit file selections keep their original narrow scope.
            if managed or (source == "codex_local" and not args.session_glob):
                if args.session_glob:
                    print(json.dumps({"error": "Change the managed location in Connect harness before overriding it."}))
                    return 2
                end = _parse_utc(args.end, datetime.now(UTC))
                start = _parse_utc(args.start, end - timedelta(hours=2))
                result = execute(settings, PricingEngine.load(settings.pricing_path), spec, spec.ingest, {"start": start, "end": end})
                print(json.dumps(result, indent=2))
                return 2 if result["status"] == "failed" else 0
        result = _backfill_direct(args, settings)
        if result is not None:
            print(json.dumps(result, indent=2))
            return 2 if result["status"] == "failed" else 0
    if args.command == "subscription":
        initialize(settings.database_path)
        with connect(settings.database_path) as connection:
            if args.subscription_command == "apply":
                from spend_app.plan_service import apply_mutation, PlanError
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    payload = apply_mutation(connection, json.loads(args.json), datetime.now(UTC).astimezone(ZoneInfo(settings.timezone)).date())
                    connection.commit()
                    print(json.dumps(payload))
                    return 0
                except (PlanError, ValueError, TypeError):
                    connection.rollback()
                    print(json.dumps({"error": "Invalid or stale plan change; use preview for historical correction"}))
                    return 2
            if args.subscription_command == "add":
                subscription_id = add_subscription(
                    connection,
                    tool_key=args.tool_key,
                    name=args.name,
                    amount_usd=args.amount_usd,
                    cadence=args.cadence,
                    start_date=args.start_date,
                    end_date=args.end_date,
                )
                materialize_subscription_days(
                    connection,
                    start=date.fromisoformat(args.start_date),
                    end=date.today() + timedelta(days=40),
                )
                print(json.dumps({"id": subscription_id, "status": "created"}))
                return 0
            from spend_app.plan_service import effective_terms
            rows = effective_terms(connection)
            print(json.dumps(rows, indent=2))
            return 0
    if args.command == "hub" and args.hub_command == "update":
        from spend_app.hub_update import update_hub
        return update_hub(ssh=args.ssh, path=args.path, service=args.service, branch=args.branch,
                          tag=args.tag, push_local=args.push_local,
                          require_host_preflight=args.require_host_preflight, dry_run=args.dry_run)
    if args.command == "hub" and args.hub_command == "reset-password":
        from spend_app.hub_update import reset_hub_password
        return reset_hub_password(settings.database_path, args.email)
    if args.command == "hub" and args.hub_command == "create-owner":
        from spend_app.hub_update import create_hub_owner
        return create_hub_owner(settings.database_path, args.email)
    if args.command == "hub" and args.hub_command == "delete-owner":
        from spend_app.hub_update import delete_hub_owner
        return delete_hub_owner(settings.database_path, args.email, confirm=bool(args.yes))
    if args.command == "wipe":
        import shutil
        import tempfile
        from spend_app.connection_secrets import wipe_all_credentials
        from spend_app.db_lock import OWN_SIDECAR_SUFFIXES

        if not args.yes or (not args.credentials and not args.data):
            print(
                "Pass --yes with --credentials and/or --data to wipe BURNRATE state.",
                file=sys.stderr,
            )
            return 2
        outcome: dict[str, object] = {"ok": True}
        if args.credentials:
            outcome["credentials"] = wipe_all_credentials(settings.database_path)
        if args.data:
            db_path = Path(settings.database_path)
            data_dir = db_path.parent
            removed_paths: list[str] = []
            kept_paths: list[str] = []
            for target_file in (
                *database_files(db_path),
                data_dir / ".env",
                data_dir / "native-window.json",
            ):
                try:
                    if target_file.name.endswith(OWN_SIDECAR_SUFFIXES):
                        # A wipe does not know that every process using the database has stopped, and
                        # a lock file unlinked under a holder splits the next lock onto another file.
                        # It stays (it holds nothing); the uninstaller, which does stop the app, removes it.
                        if target_file.exists():
                            kept_paths.append(target_file.name)
                    elif target_file.exists() and not target_file.is_symlink():
                        target_file.unlink()
                        removed_paths.append(target_file.name)
                except OSError:
                    pass
            for sub in (".burnrate-auth", "logs", "run", "backups", "snapshots", "updates"):
                folder = data_dir / sub
                try:
                    if folder.exists() and not folder.is_symlink():
                        shutil.rmtree(folder)
                        removed_paths.append(sub)
                except OSError:
                    pass
            wv2 = Path(tempfile.gettempdir()) / "burnrate-wv2-sessions"
            try:
                if wv2.exists() and not wv2.is_symlink():
                    shutil.rmtree(wv2)
                    removed_paths.append("burnrate-wv2-sessions")
            except OSError:
                pass
            outcome["data"] = {"removed": removed_paths, **({"kept": kept_paths} if kept_paths else {})}
        print(json.dumps(outcome, indent=2))
        return 0
    if args.command == "machines":
        from spend_app.sync import list_machines, revoke_machine

        if args.machines_command == "delete-data":
            from spend_app.auth_model import Principal
            from spend_app.connection_api import central_server
            from spend_app.machine_data import delete_machine_data
            from spend_app.redact import redact

            if not central_server() or args.confirm != args.id:
                print("Run this command on the hub and confirm the exact computer ID.", file=sys.stderr)
                return 1
            try:
                result = delete_machine_data(
                    settings.database_path,
                    args.id,
                    actor=Principal("system", "local-cli"),
                    create_backup=bool(getattr(args, "keep_backup", False)),
                )
            except (ValueError, OSError, sqlite3.Error) as error:
                print("Computer data removal failed: " + redact(str(error)), file=sys.stderr)
                return 1
            print(json.dumps(result, indent=2))
            if result.get("backupsNotRemoved"):
                print(
                    "These older backups could not be removed and may still hold this computer's data; "
                    "delete them from the backups folder by hand: " + ", ".join(result["backupsNotRemoved"]),
                    file=sys.stderr,
                )
            return 0
        initialize(settings.database_path)
        if args.machines_command == "revoke":
            from spend_app.auth_model import Principal
            out = revoke_machine(settings.database_path, machine_id=args.id, actor=Principal("system", "local-cli"))
            print(json.dumps(out, indent=2))
            return 0
        with connect(settings.database_path) as connection:
            print(json.dumps({"machines": list_machines(connection)}, indent=2))
        return 0
    if args.command == "sync":
        import time as _time
        from spend_app.config import resolve_hub_url
        from spend_app.redact import redact
        from spend_app.sync import sync_once

        try:
            hub_url = resolve_hub_url()
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": redact(exc)}), file=sys.stderr)
            return 2
        if not hub_url:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "No hub is configured. Set BURNRATE_HUB_URL.",
                    }
                ),
                file=sys.stderr,
            )
            return 2
        try:
            token = _resolve_sync_token(args.token_file)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": redact(exc)}), file=sys.stderr)
            return 2
        if not token:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "Provide --token-file or BURNRATE_SYNC_TOKEN.",
                    }
                ),
                file=sys.stderr,
            )
            return 2
        pricing = PricingEngine.load(settings.pricing_path)
        while True:
            try:
                out = sync_once(
                    settings,
                    pricing,
                    hub_url=hub_url,
                    token=token,
                    machine_name=args.name,
                )
                print(json.dumps(out), flush=True)
                if args.once:
                    # A cycle the hub refused is reported in the result, not raised.
                    return 2 if out.get("ok") is False else 0
            except Exception as exc:
                print(json.dumps({"ok": False, "error": redact(exc)}), file=sys.stderr, flush=True)
                if args.once:
                    return 2
            _time.sleep(max(1.0, float(args.interval)))
    if args.command == "desktop":
        if args.check_only:
            try:
                from tkinter import TkVersion, ttk
                del ttk
            except ImportError:
                print(json.dumps({"ok": False, "error": "Install Python with Tcl/Tk support."}))
                return 2
            print(json.dumps({"ok": True, "interface": "native", "toolkit": "ttk", "tkVersion": TkVersion}))
            return 0
        if not args.demo and args.token_file:
            from spend_app.config import resolve_hub_url
            from spend_app.redact import redact

            try:
                hub_url = resolve_hub_url()
                token = _resolve_sync_token(args.token_file)
            except ValueError as exc:
                print(json.dumps({"error": redact(exc)}))
                return 2
            if not hub_url or not token:
                print(json.dumps({"error": "Configure a hub and provide --token-file, or sign in from Settings."}))
                return 2
            from spend_app.connection_secrets import publish_spoke_credentials
            from spend_app.error_codes import CodedError, format_error

            def _apply_cli_token(_conn, state):
                state["role"] = "spoke"
                spoke_cfg = dict(state.get("spokeConfig") or {})
                spoke_cfg.update(hubUrl=hub_url, hubConfigured=True, enabled=True)
                state["spokeConfig"] = spoke_cfg

            try:
                publish_spoke_credentials(
                    settings.database_path,
                    machine_token=token,
                    apply_state=_apply_cli_token,
                )
            except CodedError as exc:
                print(json.dumps({"ok": False, "code": exc.code, "error": format_error(exc.code)}))
                return 2
        from spend_app.native_desktop import main as native_main
        return native_main(settings, demo=args.demo, port=args.port, smoke_test=args.smoke_test)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
