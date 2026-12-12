from __future__ import annotations

import asyncio
import hmac
import inspect
import logging
import math
import os
import threading
from contextlib import ExitStack, asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware

from spend_app import __version__, schema_handoff
from spend_app.bounded_reads import BoundedReadExecutor, ReadCapacityExceeded
from spend_app.build import build_id
from spend_app.error_codes import HUB_PROTOCOL_VERSION, error_payload, error_response
from spend_app.native_launch import evaluate as evaluate_native_binary
from spend_app.native_launch import locked_binary


from spend_app.db import UserFacingError  # re-exported
GZIP_MINIMUM_SIZE = 1024
# How long a paired Spoke's HUD may show its last Hub copy while renewing it.
HUD_HUB_STALE_SECONDS = 300
# The usage aggregate on the Hub can take much longer than a live meter read.
HUD_USAGE_HUB_READ_TIMEOUT = 60.0
# One heavy read runs at a time. A paired computer asks its hub for the HUD
# limits and the HUD usage back to back, so the second arrives while the first
# is still running: it waits its turn instead of being refused at once. Both
# the number waiting and the wait are bounded, and the wait stays well under
# the shortest timeout a computer uses for these reads (8 seconds).
BOUNDED_READ_QUEUE = 8
BOUNDED_READ_WAIT_SECONDS = 3.0
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; "
    "object-src 'none'; frame-ancestors 'none'"
)
SCHEDULER_SHUTDOWN_TIMEOUT_SECONDS = 5.0


def _env_nonneg_float(name: str, default: float, *, maximum: float | None = None) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    clamped = max(0.0, value)
    return min(maximum, clamped) if maximum is not None else clamped


def _scheduler_shutdown_timeout_seconds() -> float:
    return _env_nonneg_float("BURNRATE_SCHEDULER_SHUTDOWN_SECONDS", SCHEDULER_SHUTDOWN_TIMEOUT_SECONDS)


def _scheduler_accepts_timeout(shutdown_fn) -> bool:
    try:
        sig = inspect.signature(shutdown_fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == "timeout" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


async def _run_daemon_with_timeout(
    func,
    *args,
    timeout: float,
    thread_name: str = "burnrate-scheduler-shutdown",
    **kwargs,
) -> None:
    """Run a blocking shutdown step on a daemon thread with a hard asyncio timeout.

    Unlike ``asyncio.to_thread``, a timed-out call does not pin the event loop's
    default ``ThreadPoolExecutor`` during loop/process shutdown.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[None] = loop.create_future()

    def _finish(exc: BaseException | None) -> None:
        if done.done():
            return
        if exc is not None:
            done.set_exception(exc)
        else:
            done.set_result(None)

    def _runner() -> None:
        exc: BaseException | None = None
        try:
            func(*args, **kwargs)
        except BaseException as err:
            exc = err
        try:
            loop.call_soon_threadsafe(_finish, exc)
        except RuntimeError:
            pass

    threading.Thread(
        target=_runner,
        name=thread_name,
        daemon=True,
    ).start()
    await asyncio.wait_for(done, timeout=timeout)


def _stamp_hub_age(payload: dict, *, now, stamp: str | None = None) -> dict:
    """Add a data-age stamp to a Hub payload that predates the fields.

    A spoke can be upgraded before its Hub. The HUD must not silently trust
    that older payload: derive the age from the payload's own timestamps so
    the footer and the stale alarm keep working during the rollout.
    """
    if not isinstance(payload, dict) or "lastIngestAgeSeconds" in payload:
        return payload
    from spend_app.hud_data import DATA_STALE_AFTER_SECONDS
    from spend_app.aggregate import _parse

    if not stamp:
        stamps = [
            row.get("polledAt")
            for card in payload.get("capacity") or ()
            for row in card.get("rows") or ()
            if isinstance(row, dict) and row.get("polledAt")
        ]
        if stamps:
            # Use the newest meter: one deliberately stale optional lane
            # (for example a disconnected Antigravity host) must not make the
            # whole live feed look days old. Per-lane held state is shown on
            # the row itself and in the freshness report.
            try:
                stamp = max(stamps, key=_parse)
            except (TypeError, ValueError):
                stamp = None
        if not stamp:
            stamp = payload.get("generatedAt")
    if not stamp:
        return payload
    try:
        age = max(0, int((now - _parse(stamp)).total_seconds()))
    except (TypeError, ValueError):
        return payload
    stamped = {**payload}
    stamped["lastIngestAt"] = stamp
    stamped["lastIngestAgeSeconds"] = age
    stamped["stale"] = age > DATA_STALE_AFTER_SECONDS
    stamped["dataSource"] = "hub"
    return stamped


from spend_app.aggregate import (
    WINDOW_SPECS,
    aggregate_entity,
    aggregate_health_cached,
    aggregate_nav,
    aggregate_summary_cached,
    canonicalize_window,
    data_clock,
    record_summary_request,
)
from spend_app.config import Settings, demo_mode, load_settings
from spend_app.db import initialize
from spend_app.pricing import PricingEngine
from spend_app.limits import snapshot_limits
from spend_app.scheduler import HistoryDemand, create_scheduler


SPEND_WINDOWS = set(WINDOW_SPECS) | {"7d", "30d", "MTD", "YTD", "All"}


def security_header_map(*, include_no_store: bool = False) -> dict[str, str]:
    """The headers every local and cloud response carries."""
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    }
    if include_no_store:
        headers["Cache-Control"] = "no-store"
    return headers


async def apply_security_headers(request, call_next):
    """HTTP middleware shared by the local and cloud apps: security headers, no-store on /api/."""
    response = await call_next(request)
    for name, value in security_header_map().items():
        response.headers[name] = value
    if request.url.path.startswith("/api/") and "cache-control" not in response.headers:
        response.headers["Cache-Control"] = "no-store"
    return response


async def not_found_handler(request: Request, exc: StarletteHTTPException):
    """A missing page gets the coded 404; every other HTTP error keeps FastAPI's default."""
    if exc.status_code == 404 and not request.url.path.startswith("/api/"):
        return error_response("REQ-404", status_code=404, include_message=True)
    return await http_exception_handler(request, exc)


def resolve_spend_window(window: str) -> str:
    if window not in SPEND_WINDOWS:
        raise HTTPException(status_code=400, detail="unsupported spend window")
    return canonicalize_window(window)


def hub_info_response(**extra: str) -> JSONResponse:
    return JSONResponse(
        {"service": "burnrate", "protocolVersion": HUB_PROTOCOL_VERSION, **extra},
        headers={
            "Cache-Control": "no-store",
            "X-BURNRATE-Protocol": str(HUB_PROTOCOL_VERSION),
        },
    )


def create_app(
    settings: Settings | None = None,
    *,
    enable_scheduler: bool = True,
    now: datetime | None = None,
) -> FastAPI:
    from spend_app.cloud import cloud_server_enabled

    if cloud_server_enabled():
        from spend_app.cloud.app import create_cloud_app

        return create_cloud_app(settings=settings, now=now)

    settings = settings or load_settings()
    from spend_app.exposure import TrustedProxyHeadersMiddleware, trusted_proxies

    trusted_proxies()
    initialize(settings.database_path)
    from spend_app.sync import migrate_legacy_spoke_secrets

    migrate_legacy_spoke_secrets(settings.database_path)
    from spend_app.db import connect
    from spend_app.setup_wizard import deprecated_account_env_warnings

    for warning in deprecated_account_env_warnings():
        logging.getLogger("burnrate.setup").warning(warning)
    pricing = PricingEngine.load(settings.pricing_path)
    bounded_reads = BoundedReadExecutor(
        max_workers=1, max_queued=BOUNDED_READ_QUEUE, max_wait=BOUNDED_READ_WAIT_SECONDS
    )

    async def _run_bounded_read(function, *args):
        try:
            return await bounded_reads.run(function, *args)
        except ReadCapacityExceeded:
            raise HTTPException(status_code=503, detail="Spend data is temporarily busy; retry shortly.",
                                headers={"Retry-After": "1"}) from None

    history_demand = HistoryDemand()
    scheduler = create_scheduler(settings, pricing, history_active=history_demand.active) if enable_scheduler else None

    def request_collection():
        if history_demand.touch() and scheduler:
            from spend_app.freshness import collection_resumed

            collection_resumed()
            for job_id in ("local-ingest", "provider-admin"):
                try:
                    scheduler.modify_job(job_id, next_run_time=datetime.now(UTC))
                except Exception:
                    # A handoff removes the jobs; a viewer asking then must not 500.
                    pass

    def force_collection() -> None:
        """A user asked for a refresh: every source runs on the next pass, which starts now."""
        if scheduler is None:
            return
        cadence = getattr(scheduler, "cadence", None)
        if cadence is not None:
            cadence.request_refresh()
        try:
            scheduler.modify_job("local-ingest", next_run_time=datetime.now(UTC))
        except Exception:
            pass

    def collect_now():
        # The setup wizard's "check again": run the next collection pass and
        # quota poll now instead of waiting for their interval.
        if scheduler is None:
            return
        from spend_app.freshness import collection_resumed

        cadence = getattr(scheduler, "cadence", None)
        if cadence is not None:
            cadence.request_refresh()  # a check again reads every source, however idle
        history_demand.touch()
        collection_resumed()
        for job_id in ("local-ingest", "quota-poll"):
            try:
                scheduler.modify_job(job_id, next_run_time=datetime.now(UTC))
            except Exception:
                pass

    def request_history(request: Request):
        # Dashboard views opt in explicitly. The HUD's separate usage read
        # also keeps collection active, without building dashboard summaries.
        if request.headers.get("x-burnrate-view") == "dashboard":
            request_collection()
    from spend_app.diagnostics import source_reports

    def source_guidance():
        presence = {}
        with connect(settings.database_path) as connection:
            return source_reports(connection, current_now(), presence, settings=settings, pricing=pricing)
    resource_stack = ExitStack()

    def current_now() -> datetime:
        return (now or datetime.now(UTC)).astimezone(UTC)

    def slot_now() -> datetime:
        # Live requests describe the data as of the latest completed ingest
        # cycle, so every viewer and the pre-warm job share one clock until
        # the next cycle; an injected clock (tests) is passed through untouched.
        if now is not None:
            return current_now()
        return data_clock(settings.database_path, settings.local_ingest_interval_seconds)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if scheduler:
            scheduler.start()
        try:
            yield
        finally:
            try:
                if scheduler:
                    drain_timeout = _scheduler_shutdown_timeout_seconds()
                    if _scheduler_accepts_timeout(scheduler.shutdown):
                        try:
                            await _run_daemon_with_timeout(
                                partial(scheduler.shutdown, wait=True, timeout=drain_timeout),
                                timeout=drain_timeout + 2.0,
                            )
                        except TimeoutError:
                            logging.getLogger("burnrate.api").warning(
                                "Scheduler shutdown did not finish within %.1fs; proceeding with teardown",
                                drain_timeout + 2.0,
                            )
                    else:
                        try:
                            await _run_daemon_with_timeout(
                                scheduler.shutdown,
                                wait=True,
                                timeout=drain_timeout,
                            )
                        except TimeoutError:
                            logging.getLogger("burnrate.api").warning(
                                "Scheduler shutdown did not finish within %.1fs; falling back to non-blocking shutdown",
                                drain_timeout,
                            )
                            try:
                                await _run_daemon_with_timeout(
                                    scheduler.shutdown,
                                    wait=False,
                                    timeout=1.0,
                                )
                            except Exception:
                                pass
            finally:
                try:
                    await _run_daemon_with_timeout(bounded_reads.close, timeout=3.0)
                except TimeoutError:
                    logging.getLogger("burnrate.api").warning(
                        "Bounded read pool close timed out on shutdown; proceeding with teardown"
                    )
                    try:
                        bounded_reads._executor.shutdown(wait=False, cancel_futures=True)
                    except Exception:
                        pass
                finally:
                    resource_stack.close()

    app = FastAPI(title="BURNRATE", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.history_demand = history_demand
    app.state.scheduler = scheduler
    app.state.collector_worker = getattr(scheduler, "collector_worker", None)
    from spend_app.connections import Store
    Store(settings.database_path).bootstrap()
    from spend_app.connection_api import central_server, connection_router
    _central = central_server()
    app.include_router(connection_router(settings, request_collection=force_collection))
    from spend_app.product_api import product_router
    app.include_router(product_router(settings, pricing=pricing))
    from spend_app.attention_api import attention_router
    app.include_router(attention_router(settings, pricing))
    from spend_app.capacity_forecast import forecast_router
    app.include_router(forecast_router(settings))
    from spend_app.sync import sync_router
    app.include_router(sync_router(settings, pricing))
    from spend_app.auth_api import auth_router
    app.include_router(auth_router(settings, central=_central))
    from spend_app.redact import install_log_redaction
    install_log_redaction()
    from spend_app.setup_wizard import setup_router
    app.include_router(setup_router(settings, pricing, collect_now=collect_now))
    app.state._resource_stack = resource_stack
    # Compress JSON payloads for clients that accept it.
    app.add_middleware(GZipMiddleware, minimum_size=GZIP_MINIMUM_SIZE)

    app.middleware("http")(apply_security_headers)

    def boundary_error(
        status: int,
        message: str,
        *,
        retry_after: str | None = None,
        code: str | None = None,
        include_message: bool = False,
    ) -> JSONResponse:
        """Boundary rejections still carry the security headers."""
        headers = security_header_map(include_no_store=True)
        if retry_after is not None:
            headers["Retry-After"] = retry_after
        payload = (
            error_payload(code, include_message=include_message)
            if code is not None
            else {"error": message}
        )
        return JSONResponse(payload, status_code=status, headers=headers)

    def database_upgraded_response() -> JSONResponse:
        """The one answer an older process gives once a newer version owns the database."""
        return boundary_error(
            503,
            "BURNRATE was updated — restart to continue.",
            code=schema_handoff.ERROR_CODE,
            include_message=True,
        )

    # The local listener and the central hub have distinct credentials.
    _access_token = os.getenv("BURNRATE_ACCESS_TOKEN", "").strip()
    _local_key = ""
    local_subject = ""
    if not _central:
        from spend_app.auth_model import digest
        from spend_app.local_access import ensure_local_key, remove_hub_credentials

        _local_key = ensure_local_key(settings.database_path)
        local_subject = "local-install-" + digest(_local_key)
        remove_hub_credentials(settings.database_path)

    @app.middleware("http")
    async def access_boundary(request, call_next):
        if request.url.path.startswith("/api/") and schema_handoff.is_upgraded(
            settings.database_path
        ):
            # A newer BURNRATE version has upgraded the database: answer every API
            # call with the one stable code instead of a 500 traceback per request.
            return database_upgraded_response()
        from spend_app.auth_model import (
            COOKIE, LEGACY_COOKIE, Principal, authenticate_session, audit, break_glass_matches,
            scoped_machine_read,
        )
        from spend_app.connection_api import (
            _MACHINE_READ_PATHS, access_allowed, csrf_mutation_allowed, host_allowed, trusted,
        )
        if not host_allowed(request.headers.get("host", "")):
            return boundary_error(403, "Request rejected: unrecognized Host header.", code="NET-002")
        auth = request.headers.get("authorization", "")
        bearer = auth[7:].strip() if auth.startswith("Bearer ") else ""
        cookie = request.cookies.get(COOKIE) or request.cookies.get(LEGACY_COOKIE, "")
        principal = Principal()
        request.state.principal = principal
        request.state.machine_id = None

        async def recorded(response, *, routed=False):
            path = request.url.path
            action = None
            anonymous = request.state.principal.kind == "unauthenticated"
            account_attempt = path in {"/api/account/login", "/api/account/register"}
            if anonymous and response.status_code in {401, 403}:
                app.state.unauthenticated_denials = min(
                    getattr(app.state, "unauthenticated_denials", 0) + 1, 2**31 - 1
                )
                if not routed or not account_attempt:
                    return response
            elif anonymous:
                return response
            if request.method == "POST":
                if account_attempt:
                    action = "login" if path.endswith("login") else "account.register"
                elif path in {"/api/account/subscriptions", "/api/connections", "/api/subscriptions"}:
                    action = getattr(request.state, "audit_action", None)
                elif path == "/api/account/password":
                    action = "account.password_change"
                elif path == "/api/account/email":
                    action = "account.email_set"
                elif path.startswith("/api/setup/"):
                    action = "setup.change"
                elif path == "/api/machines":
                    action = getattr(request.state, "audit_action", "machine.change")
                elif path == "/api/machines/self/revoke":
                    action = getattr(request.state, "audit_action", "machine.revoke")
                elif path == "/api/auth/machine/rotate":
                    action = "machine.rotate"
                elif path in {"/api/auth/logout", "/api/auth/sessions/revoke"}:
                    action = "session.revoke"
                elif path == "/api/auth/rotate":
                    action = "token.rotate"
                elif path == "/api/auth/session/rotate" and response.status_code >= 400:
                    action = "session.rotate"
                elif path == "/api/auth/bootstrap" and response.status_code >= 400:
                    action = "login"
            if getattr(request.state, "audit_recorded", False):
                action = None
            if action:
                from spend_app.exposure import resolve_client_ip

                with connect(settings.database_path) as connection:
                    audit(connection, request.state.principal, action,
                          getattr(request.state, "audit_target", "setup" if action == "setup.change" else path),
                          "success" if response.status_code < 400 else "failure", source=resolve_client_ip(request))
            return response

        if _local_key and bearer and hmac.compare_digest(bearer.encode("utf-8"), _local_key.encode("ascii")):
            via = "local-bootstrap" if request.url.path == "/api/auth/bootstrap" else "bearer"
            principal = Principal("owner", local_subject, "owner", via=via)
        elif bearer and not _central:
            principal = await asyncio.to_thread(authenticate_session, settings.database_path, bearer)
            if not principal or principal.id != local_subject:
                return await recorded(boundary_error(401, "Invalid local credential.", code="AUTH-107"))
        elif bearer:
            machine_address = None
            if bearer.startswith("br_m_"):
                from spend_app.exposure import resolve_client_ip
                from spend_app.sync import machine_bearer_allowed

                machine_address = resolve_client_ip(request)
                if not machine_bearer_allowed(settings.database_path, machine_address):
                    return boundary_error(429, "Too many invalid machine credentials.", retry_after="60")
            if await asyncio.to_thread(break_glass_matches, settings.database_path, bearer, _access_token):
                automation = os.getenv("BURNRATE_ALLOW_ADMIN_BEARER", "0").lower() in {"1", "true", "yes"}
                if automation or request.url.path in {"/api/auth/bootstrap", "/api/auth/rotate", "/api/account/register"}:
                    principal = Principal("owner", "break-glass", "owner", via="break-glass")
            elif bearer.startswith("br_m_"):
                from spend_app.sync import authenticate_machine_token
                mid = await asyncio.to_thread(authenticate_machine_token, settings.database_path, bearer)
                if mid:
                    principal = Principal("machine", mid, via="bearer")
            elif bearer.startswith("br_s_"):
                principal = await asyncio.to_thread(authenticate_session, settings.database_path, bearer)
            if not principal or principal.kind == "unauthenticated":
                if machine_address is not None:
                    machine_bearer_allowed(settings.database_path, machine_address, failed=True)
                err_code = "DEV-301" if bearer.startswith("br_m_") else "AUTH-107"
                return await recorded(boundary_error(401, "Invalid, expired or revoked credential.", code=err_code))
        elif cookie:
            principal = await asyncio.to_thread(authenticate_session, settings.database_path, cookie, via="cookie")
            if not principal or (not _central and principal.id != local_subject):
                # Login remains available when a browser's previous session expires.
                if request.url.path not in {"/api/account/login", "/api/account/register"} and request.url.path.startswith("/api/"):
                    return await recorded(boundary_error(401, "Session expired or revoked. Sign in again.", code="AUTH-107"))
                principal = Principal()
        request.state.principal = principal
        request.state.machine_id = principal.id if principal.kind == "machine" else None
        request.state.auth_kind = "machine" if principal.kind == "machine" else principal.kind
        bearer_ok = principal.via in {"bearer", "break-glass", "local-bootstrap"}
        if not csrf_mutation_allowed(request, bearer_ok=bearer_ok):
            return await recorded(boundary_error(403, "Request rejected: use the configured BURNRATE origin.", code="NET-002"))
        if (principal.via == "cookie" and request.method not in {"GET", "HEAD", "OPTIONS"}
                and (not trusted(request) or urlsplit(request.headers.get("origin", "")).scheme != request.url.scheme)):
            return await recorded(boundary_error(403, "Cookie mutations require the same origin."))
        if not access_allowed(request, None, central=_central, principal=principal):
            return await recorded(boundary_error(
                403 if principal.kind != "unauthenticated" else 401,
                "Permission denied." if principal.kind != "unauthenticated" else "Authentication required for the API",
                code="DEV-301" if principal.kind == "machine" else "AUTH-107",
            ))
        if principal.kind == "machine" and request.method in {"GET", "HEAD"} and request.url.path in _MACHINE_READ_PATHS:
            data = await asyncio.to_thread(scoped_machine_read, settings, pricing, principal, request)
            return JSONResponse(data, headers=security_header_map(include_no_store=True))
        response = await call_next(request)
        return await recorded(response, routed=True)

    app.exception_handler(StarletteHTTPException)(not_found_handler)

    @app.exception_handler(schema_handoff.DatabaseUpgradedError)
    async def database_upgraded_handler(_request, exc: schema_handoff.DatabaseUpgradedError):
        # The request that first met the newer schema: record the one WARNING and
        # answer with the stable code instead of an unhandled 500 traceback.
        schema_handoff.record(exc, settings.database_path)
        return database_upgraded_response()

    @app.exception_handler(ValueError)
    async def value_error_handler(_request, exc: ValueError):
        if isinstance(exc, UserFacingError):
            return JSONResponse(status_code=400, content={"error": str(exc)})
        logging.getLogger("burnrate.api").exception("Unhandled ValueError in request handler")
        return JSONResponse(status_code=400, content={"error": "invalid_request"})

    def _spend_summary_sync(
        resolved: str,
        tool: str,
        machine: str,
    ) -> dict:
        local_machine, scope, _own = _spoke_fallback_scope(machine)
        report = aggregate_summary_cached(
            database_path=settings.database_path,
            pricing=pricing,
            window_key=resolved,
            tool=tool,
            timezone=settings.timezone,
            cache_threshold=settings.cache_hit_threshold,
            cadence_seconds=settings.local_ingest_interval_seconds,
            now=slot_now(),
            machine=local_machine,
        )
        if scope.get("scope") == "unavailable":
            report = {
                **_empty_analytics_series(report),
                "capacity": [],
                "activity": [],
                "capacityForecast": None,
                "navigation": {**report["navigation"], "dayCoverage": []},
                "totals": {**report["totals"], "reportedChargesUsd": None, "trackedValue": None},
                "projected": {**report["projected"], "value": None},
            }
            if report.get("today"):
                today = report["today"]
                report["today"] = {
                    **today,
                    "series": [],
                    "totals": {**today["totals"], "trackedValue": None},
                }
        return {**report, **scope}


    @app.get("/api/spend/summary")
    async def spend_summary(
        request: Request,
        window: str = Query(default="1d"),
        tool: str = Query(default="all"),
        machine: str = Query(default="all"),
    ) -> dict:
        resolved = resolve_spend_window(window)
        request_history(request)
        from spend_app.sync import fetch_from_configured_hub
        hub_data = await asyncio.to_thread(
            fetch_from_configured_hub,
            settings,
            "/api/spend/summary",
            {"window": resolved, "tool": tool, "machine": machine},
            ttl_seconds=10.0,
        )
        if hub_data is not None:
            return hub_data
        if machine == "all":
            record_summary_request(resolved, tool)
        return await _run_bounded_read(_spend_summary_sync, resolved, tool, machine)

    @app.get("/api/spend/nav")
    def spend_nav(request: Request) -> dict:
        request_history(request)
        from spend_app.sync import fetch_from_configured_hub
        hub_data = fetch_from_configured_hub(settings, "/api/spend/nav")
        if hub_data is not None:
            return hub_data
        return aggregate_nav(
            database_path=settings.database_path,
            pricing=pricing,
            timezone=settings.timezone,
            cadence_seconds=settings.local_ingest_interval_seconds,
            now=current_now(),
        )

    def _native_usage_sync(period: str, machine: str) -> dict:
        from spend_app.native_usage import usage_report

        local_machine, scope, own_id = _spoke_fallback_scope(machine)
        report = usage_report(settings, pricing, now=slot_now(), period=period, machine=local_machine)
        if scope:
            own = next((row for row in report["machines"] if row["id"] == "local"), None)
            machines = [{**own, "id": own_id}] if own and own_id else []
            return {**report, "machine": machine, "machines": machines, **scope}
        return report

    @app.get("/api/spend/usage")
    async def native_usage(period: str = Query(default="today", pattern="^(today|week|month|all)$"),
                           machine: str = Query(default="all")) -> dict:
        from spend_app.sync import fetch_from_configured_hub

        request_collection()
        hub = await asyncio.to_thread(
            fetch_from_configured_hub,
            settings,
            "/api/spend/usage",
            {"period": period, "machine": machine},
            ttl_seconds=10.0,
            read_timeout=20.0,
        )
        if hub is not None and isinstance(hub.get("total"), dict):
            _local_machine, _scope, own_id = await asyncio.to_thread(_spoke_fallback_scope, machine)
            return {
                **hub,
                "scope": "all-computers" if machine == "all" else "computer",
                "localMachineId": own_id or "local",
            }
        return await _run_bounded_read(_native_usage_sync, period, machine)

    @app.get("/api/spend/entity")
    def spend_entity(
        request: Request,
        kind: str = Query(..., pattern="^(model|tool)$"),
        key: str = Query(..., min_length=1),
        window: str = Query(default="1d"),
        machine: str = Query(default="all"),
        tool: str | None = Query(default=None, min_length=1),
    ) -> dict:
        resolved = resolve_spend_window(window)
        request_history(request)
        from spend_app.sync import fetch_from_configured_hub
        selected_tool = tool if kind == "model" and tool != "all" else None
        params = {"kind": kind, "key": key, "window": resolved, "machine": machine}
        if selected_tool:
            params["tool"] = selected_tool
        hub_data = fetch_from_configured_hub(
            settings,
            "/api/spend/entity",
            params,
        )
        if hub_data is not None:
            if selected_tool and hub_data.get("selectedTool") != selected_tool:
                return {"scope": "unavailable", "warning": "The hub could not provide this profile's model history."}
            return hub_data
        local_machine, scope, _own = _spoke_fallback_scope(machine)
        report = aggregate_entity(
            database_path=settings.database_path,
            pricing=pricing,
            kind=kind,
            key=key,
            window_key=resolved,
            timezone=settings.timezone,
            cache_threshold=settings.cache_hit_threshold,
            now=slot_now(),
            machine=local_machine,
            tool=selected_tool,
        )
        if scope.get("scope") == "unavailable":
            report = {**_empty_analytics_series(report), "providerLimits": [], "value": None}
        return {**report, **scope}

    @app.get("/api/spend/health")
    def spend_health(request: Request) -> dict:
        request_history(request)
        payload = aggregate_health_cached(
            database_path=settings.database_path,
            timezone=settings.timezone,
            now=slot_now(),
            pricing=pricing,
        )
        return {**payload, "sources": source_guidance()}

    @app.get("/api/spend/coverage")
    def spend_coverage(days: int = Query(default=7, ge=1, le=366)) -> dict:
        """On-demand diagnostics on this computer. Do not proxy or open provider files."""
        from spend_app.db import connect_readonly
        from spend_app.usage_coverage import local_coverage

        with connect_readonly(settings.database_path) as connection:
            connection.execute("BEGIN")
            return local_coverage(connection, now=current_now(), days=days)

    @app.get("/api/spend/freshness")
    def spend_freshness(view: str = Query(default="dashboard", pattern="^(dashboard|hud)$")) -> dict:
        # This computer's own collection, quota and sync state. Never proxied:
        # on a spoke the hub cannot see that a local source or meter stalled.
        from spend_app.freshness import report

        # Collection is unconditional; the heartbeat is never masked, so the
        # freshness report and the watchdog always see collection as it is.
        collecting = True
        return report(settings, history_active=collecting if scheduler else True,
                      include_history=view != "hud" or collecting)

    def _spoke_fallback_scope(machine: str) -> tuple[str, dict, str | None]:
        from spend_app.setup_wizard import read_setup_state
        with connect(settings.database_path) as connection:
            setup = read_setup_state(connection)
        if setup.get("role") != "spoke" or not setup.get("spokeConfig", {}).get("enabled"):
            return machine, {}, None
        own_id = str(setup.get("account", {}).get("machineId") or "")
        # Hub 'local' denotes the hub computer. The only safe fallback is
        # this spoke's own unprefixed history, omitting any old hub imports.
        if machine == "all" or (own_id and machine == own_id):
            return "local", {
                "scope": "local-fallback",
                "warning": "Showing this computer's recorded usage only. Sign in from Settings for All computers, or reconnect your hub.",
            }, own_id
        return "_unavailable", {
            "scope": "unavailable",
            "warning": "This computer's history is unavailable until the hub reconnects.",
        }, own_id

    def _empty_analytics_series(report: dict) -> dict:
        # The all-time start comes from this database's history. It cannot
        # describe a different computer while that computer is unavailable.
        window = {**report["window"], "buckets": 0}
        if window["key"] == "all":
            window["from"] = window["to"]
        return {**report, "window": window, "series": []}

    def _spend_hud_live_sync(machine: str = Query(default="all")) -> dict:
        from spend_app.hud_data import live_snapshot

        local_machine, scope, _own = _spoke_fallback_scope(machine)
        report = live_snapshot(settings, now=current_now(), machine=local_machine)
        if scope.get("scope") == "unavailable":
            report.update(status="unavailable", capacity=[], activity=[])
        return {**report, **scope}


    @app.get("/api/spend/hud")
    async def spend_hud_live(machine: str = Query(default="all")) -> dict:
        from spend_app.sync import fetch_from_configured_hub

        # The HUD polls every few seconds: serve the last Hub copy at once
        # and renew it in the background rather than wait on the network.
        hub = await asyncio.to_thread(
            fetch_from_configured_hub,
            settings,
            "/api/spend/hud",
            {"machine": machine},
            stale_seconds=HUD_HUB_STALE_SECONDS,
        )
        if hub is not None:
            # An older hub still sends Antigravity's unavailable windows;
            # drop them here too so this spoke's HUD never draws them.
            # The field this adds (quotaNote) is optional for older readers.
            if isinstance(hub.get("capacity"), list):
                from spend_app.hud_data import apply_antigravity_hud_quota

                hub = {**hub, "capacity": apply_antigravity_hud_quota(hub["capacity"])}
            scoped = {"scope": "all-computers" if machine == "all" else "computer", **hub}
            return _stamp_hub_age(scoped, now=current_now())
        return await _run_bounded_read(_spend_hud_live_sync, machine)

    def _spend_hud_usage_sync(machine: str = Query(default="all")) -> dict:
        from spend_app.hud_data import recorded_usage

        local_machine, scope, _own = _spoke_fallback_scope(machine)
        report = recorded_usage(settings, pricing, now=current_now(), machine=local_machine)
        if scope.get("scope") == "unavailable":
            report["windowTokens"] = {}
        return {**report, **scope}


    @app.get("/api/spend/hud/usage")
    async def spend_hud_usage(machine: str = Query(default="all")) -> dict:
        from spend_app.sync import fetch_from_configured_hub

        # Renew on every poll, including on paired spokes before the hub
        # read. The collector runs asynchronously; return recorded data now.
        request_collection()
        hub = await asyncio.to_thread(
            fetch_from_configured_hub,
            settings,
            "/api/spend/hud/usage",
            {"machine": machine},
            stale_seconds=HUD_HUB_STALE_SECONDS,
            read_timeout=HUD_USAGE_HUB_READ_TIMEOUT,
        )
        if hub is not None:
            return _stamp_hub_age(hub, now=current_now(), stamp=hub.get("historyUpdatedAt"))
        return await _run_bounded_read(_spend_hud_usage_sync, machine)

    @app.get("/api/spend/share/week")
    def spend_share_week(machine: str = Query(default="all")) -> dict:
        from spend_app.hud_data import week_card
        from spend_app.sync import fetch_from_configured_hub

        hub = fetch_from_configured_hub(settings, "/api/spend/share/week", {"machine": machine})
        if hub is not None and "usd" in hub:
            return hub
        local_machine, scope, _own = _spoke_fallback_scope(machine)
        report = week_card(settings, pricing, now=current_now(), machine=local_machine)
        if scope.get("scope") == "unavailable":
            report.update(usd=None, complete=False)
        if scope:
            report["planUsd"] = None
        return {**report, **scope}

    @app.get("/api/onboarding")
    def onboarding():
        from spend_app.diagnostics import integration_reports, HELP_URL
        from spend_app.connections import Store
        from spend_app.sync import fetch_from_configured_hub, list_machines
        from spend_app.setup_wizard import public_setup_state, read_setup_state
        with connect(settings.database_path) as connection:
            history = connection.execute("SELECT EXISTS(SELECT 1 FROM usage_events) OR EXISTS(SELECT 1 FROM unpriced_usage_events)").fetchone()[0]
            machines = list_machines(connection)
            raw_setup = read_setup_state(connection)
            setup_completed = bool(raw_setup.get("completed"))
            public_setup = public_setup_state(raw_setup, database_path=settings.database_path)
        hub_onboarding = fetch_from_configured_hub(settings, "/api/onboarding")
        if hub_onboarding is not None:
            if isinstance(hub_onboarding.get("machines"), list):
                machines = hub_onboarding["machines"]
            history = bool(history or hub_onboarding.get("hasHistory"))
        return {"timezone": settings.timezone, "timezoneSetting": "SPEND_TIMEZONE in your BURNRATE environment configuration",
                "hasHistory": bool(history), "sources": source_guidance(),
                "integrations": integration_reports(settings, bindings=Store(settings.database_path).read()["bindings"]),
                "machines": machines,
                "setupCompleted": setup_completed,
                "setup": public_setup,
                "documentation": HELP_URL,
                "detail": "BURNRATE stores usage locally. Provider network integrations are optional and remain under your existing configuration."}

    @app.post("/api/spend/quotas/refresh")
    def refresh_quotas() -> dict:
        from spend_app.quotas import nudge_quota_lanes, poll_quotas
        from spend_app.setup_wizard import maybe_run_configured_spoke_sync
        from spend_app.sync import STREAM_BROKER, expire_hub_proxy_cache

        now_val = current_now()
        stamp = now_val.astimezone(UTC).isoformat().replace("+00:00", "Z")
        if demo_mode():
            # The demo's meters are made up; polling would read this computer's accounts.
            return {"ok": True, "refreshedAt": stamp, "providersPolled": 0, "polledProviders": [], "syncResult": None}
        # The window's Refresh button: local usage too, not only the meters.
        force_collection()
        try:
            nudge_quota_lanes(database_path=settings.database_path, reset_failure_backoff=True)
        except Exception:
            pass
        try:
            outcomes = poll_quotas(database_path=settings.database_path, now=lambda: stamp, settings=settings)
        except Exception:
            outcomes = {}
        from spend_app.sync_backoff import reset_spoke_sync_backoff

        reset_spoke_sync_backoff(settings.database_path)
        sync_res = maybe_run_configured_spoke_sync(settings, pricing, reset_backoff=True)
        expire_hub_proxy_cache()
        from spend_app import aggregate as _agg
        _agg.reset_memo()
        polled_list = outcomes.get("polledProviders", []) if isinstance(outcomes, dict) else []
        STREAM_BROKER.publish({"type": "quota_refresh", "at": stamp})
        return {
            "ok": True,
            "refreshedAt": stamp,
            "providersPolled": len(polled_list),
            "polledProviders": polled_list,
            "syncResult": sync_res,
        }

    @app.post("/api/spend/pricing/refresh")
    def refresh_pricing(request: Request) -> JSONResponse:
        if request.headers.get("x-burnrate-request") != "1":
            return boundary_error(
                403,
                "Request rejected: missing X-BURNRATE-Request header.",
                code="NET-002",
            )
        now_val = current_now()
        stamp = now_val.astimezone(UTC).isoformat().replace("+00:00", "Z")
        if demo_mode():
            return JSONResponse(
                {
                    "ok": True,
                    "refreshedAt": stamp,
                    "repriced": 0,
                    "remainingUnpriced": 0,
                    "remainingUnpricedModels": [],
                    "expiringSoon": [],
                },
                headers={"Cache-Control": "no-store"},
            )
        try:
            fresh_pricing = PricingEngine.load(settings.pricing_path)
        except Exception:
            logging.getLogger("burnrate.api").warning(
                "Could not reload pricing rate cards from %s",
                settings.pricing_path,
                exc_info=True,
            )
            return JSONResponse(
                {"ok": False, "error": "Could not reload pricing rate cards."},
                status_code=500,
                headers={"Cache-Control": "no-store"},
            )
        if not fresh_pricing.prices:
            logging.getLogger("burnrate.api").warning(
                "Pricing reload from %s returned zero rate cards; keeping live pricing table",
                settings.pricing_path,
            )
            return JSONResponse(
                {"ok": False, "error": "Pricing rate cards could not be loaded."},
                status_code=500,
                headers={"Cache-Control": "no-store"},
            )

        from spend_app import aggregate as _agg
        from spend_app import pricing_audit
        from spend_app.adapters.common import (
            promote_priced_unpriced_events,
            resolve_pricing_gaps,
        )
        from spend_app.db import sync_model_prices
        from spend_app.plans_value_store import clear_plans_value_cache
        from spend_app.pricing_refresh import expiring_cards
        from spend_app.setup_wizard import maybe_run_configured_spoke_sync
        from spend_app.sync import STREAM_BROKER, expire_hub_proxy_cache

        with connect(settings.database_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            sync_model_prices(connection, fresh_pricing)
            repriced_count = promote_priced_unpriced_events(connection, fresh_pricing)
            resolve_pricing_gaps(connection, fresh_pricing)

        pricing.replace_with(fresh_pricing)
        collector_worker = getattr(app.state, "collector_worker", None)
        if collector_worker is not None and hasattr(collector_worker, "reload_pricing"):
            try:
                collector_worker.reload_pricing()
            except Exception:
                logging.getLogger("burnrate.api").warning(
                    "Collector worker pricing reload failed",
                    exc_info=True,
                )

        _agg.reset_memo()
        if hasattr(_agg, "_enrich_one") and hasattr(_agg._enrich_one, "cache_clear"):
            _agg._enrich_one.cache_clear()
        clear_plans_value_cache()
        if repriced_count > 0:
            try:
                maybe_run_configured_spoke_sync(settings, pricing)
            except Exception:
                logging.getLogger("burnrate.api").warning(
                    "Post-pricing-refresh spoke sync failed",
                    exc_info=True,
                )
        expire_hub_proxy_cache()

        audit_report = pricing_audit.audit(
            settings.database_path, fresh_pricing, now=now_val
        )
        remaining_unpriced = sorted(
            {
                str(row["model"])
                for row in (audit_report.get("models") or [])
                if row.get("model") and int(row.get("missingRateRecords") or 0) > 0
            }
        )
        expiring_soon = expiring_cards(
            [
                {"model_key": p.model_key, "effective_to": p.effective_to}
                for p in fresh_pricing.prices
                if p.effective_to is not None
            ],
            now=now_val,
        )
        STREAM_BROKER.publish({"type": "pricing_refresh", "at": stamp})
        return JSONResponse(
            {
                "ok": True,
                "refreshedAt": stamp,
                "repriced": int(repriced_count),
                "remainingUnpriced": len(remaining_unpriced),
                "remainingUnpricedModels": remaining_unpriced,
                "expiringSoon": expiring_soon,
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/spend/limits")
    def spend_limits() -> dict:
        from spend_app.sync import fetch_from_configured_hub
        hub_data = fetch_from_configured_hub(settings, "/api/spend/limits")
        if hub_data is not None:
            return hub_data
        # Persisted-snapshot read only (Release A A01): a GET never launches
        # credential-bearing probes; the scheduled poller stores snapshots.
        return snapshot_limits(settings.database_path)

    @app.get("/api/spend")
    def spend_root() -> dict:
        return {
            "service": "BURNRATE",
            "version": __version__,
            "build": build_id(),
            "endpoints": [
                "/api/spend/summary",
                "/api/spend/nav",
                "/api/spend/entity",
                "/api/spend/health",
                "/api/spend/limits",
            ],
        }

    @app.get("/api/hub/info")
    async def hub_info(request: Request) -> JSONResponse:
        return hub_info_response()

    @app.get("/healthz")
    async def healthz(request: Request, supervisor: bool = False) -> dict:
        if not supervisor:
            return {"status": "ok"}
        if not request.state.principal.permits("hub.read"):
            # Liveness stays public. Process and ingest detail is owner-only.
            raise HTTPException(status_code=401, detail="Authentication required for supervisor health")
        from spend_app.freshness import heartbeat

        return {"status": "ok", "application": "burnrate", "pid": os.getpid(),
                "protocolVersion": HUB_PROTOCOL_VERSION,
                "collectorEnabled": scheduler is not None,
                "ingest": heartbeat(current_now(), cadence_seconds=settings.local_ingest_interval_seconds)
                if scheduler is not None else None}

    @app.post("/api/hud/native")
    async def launch_native_hud(request: Request) -> dict:
        import subprocess
        import sys

        if os.getenv("BURNRATE_CENTRAL_SERVER", "").strip().lower() in {"1", "true", "yes"}:
            return {"ok": False, "reason": "central_server"}
        # A demo in a browser must not open or control the real desktop HUD.
        if demo_mode():
            return {"ok": False, "reason": "demo"}
        from spend_app.setup_wizard import RequestTooLargeError, _bounded_json
        try:
            body = await _bounded_json(request, require_mutation_header=False)
        except RequestTooLargeError:
            return error_response("REQ-401", status_code=422)
        except ValueError:
            return error_response("APP-901", status_code=422)
        action = str((body or {}).get("action") or "open").strip().lower()
        if action not in {"open", "show", "pin"}:
            return {"ok": False, "reason": "unsupported_action"}
        local_app_data = Path(os.getenv("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        programs_exe = local_app_data / "Programs" / "BURNRATE" / "BURNRATE.exe"
        exe_path = programs_exe if programs_exe.is_file() else None
        if exe_path is not None:
            try:
                # Hold the file without write sharing so the binary checked
                # below is the binary CreateProcess runs.
                with locked_binary(exe_path):
                    trusted, signature = await asyncio.to_thread(evaluate_native_binary, exe_path)
                    if not trusted:
                        return {"ok": False, "reason": "binary_refused", "state": signature}
                    si = None
                    if sys.platform == "win32":
                        si = subprocess.STARTUPINFO()
                        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                        si.wShowWindow = 5
                    subprocess.Popen(
                        [str(exe_path)],
                        cwd=str(exe_path.parent),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        startupinfo=si,
                    )
                    return {"ok": True, "state": signature}
            except OSError:
                return {"ok": False, "reason": "binary_busy"}
            except Exception:
                return {"ok": False, "reason": "launch_failed"}
        return {"ok": False, "reason": "not_found"}

    app.add_middleware(TrustedProxyHeadersMiddleware)
    return app


_DEFAULT_APP: FastAPI | None = None


def __getattr__(name: str):
    global _DEFAULT_APP
    if name == "app":
        if _DEFAULT_APP is None:
            _DEFAULT_APP = create_app()
        return _DEFAULT_APP
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
