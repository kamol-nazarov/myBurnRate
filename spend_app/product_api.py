"""Local product endpoints. No provider readers or harness mutation."""

import json
import os
import sqlite3
from datetime import UTC, datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from spend_app.db import connect
from spend_app.plan_service import (
    PlanConflict,
    PlanError,
    apply_mutation,
    list_plans,
    plan_authority,
)
from spend_app.plans_value_periods import SUPPORTED_PERIODS
from spend_app.sync import HubMutationError


def product_router(settings, pricing=None):
    router = APIRouter()
    allowed = {"127.0.0.1", "localhost", "::1"}
    allowed.update(
        host.strip().lower()
        for host in os.getenv("BURNRATE_ALLOWED_HOSTS", "").split(",")
        if host.strip()
    )
    external_origins = {
        origin.strip()
        for origin in os.getenv("BURNRATE_ALLOWED_ORIGINS", "").split(",")
        if origin.strip()
    }

    def today():
        return datetime.now(UTC).astimezone(ZoneInfo(settings.timezone)).date()

    @router.get("/api/subscriptions")
    def plans(manage: bool = False):
        from spend_app.setup_wizard import read_setup_state
        from spend_app.sync import fetch_from_configured_hub

        if manage:
            with connect(settings.database_path) as connection:
                authority = plan_authority(read_setup_state(connection))
                if authority == "local":
                    return {**list_plans(connection, today()), "authority": authority}
            hub_data = fetch_from_configured_hub(
                settings, "/api/subscriptions", ttl_seconds=0
            )
            with connect(settings.database_path) as connection:
                if authority != plan_authority(read_setup_state(connection)):
                    return JSONResponse(
                        {"error": "The plan account changed. Reload plans."},
                        status_code=409,
                    )
            if hub_data is None or not isinstance(hub_data.get("plans"), list):
                return JSONResponse(
                    {
                        "error": "Connect to the hub and sign in as the owner to manage plans."
                    },
                    status_code=503,
                )
            return {**hub_data, "authority": authority}

        hub_data = fetch_from_configured_hub(settings, "/api/subscriptions")
        if hub_data is not None and isinstance(hub_data.get("plans"), list):
            return hub_data
        with connect(settings.database_path) as connection:
            return {**list_plans(connection, today()), "timezone": settings.timezone}

    @router.get("/api/subscriptions/value")
    def subscription_value(period: str = "this_month"):
        if period not in SUPPORTED_PERIODS:
            return JSONResponse(
                {
                    "error": (
                        "Invalid period "
                        f"'{period}'. Use 'this_month', 'last_month', or 'this_cycle'."
                    )
                },
                status_code=422,
            )
        from spend_app.sync import fetch_from_configured_hub

        hub_data = fetch_from_configured_hub(
            settings, "/api/subscriptions/value", {"period": period}
        )
        if (
            hub_data is not None
            and hub_data.get("period") == period
            and isinstance(hub_data.get("groups"), list)
            and isinstance(hub_data.get("unassigned"), dict)
        ):
            return JSONResponse(hub_data, headers={"Cache-Control": "no-store"})
        resolved_pricing = pricing
        if resolved_pricing is None:
            from spend_app.pricing import PricingEngine

            resolved_pricing = PricingEngine.load(settings.pricing_path)
        from spend_app.plans_value_store import fetch_plans_value_report

        with connect(settings.database_path) as connection:
            report = fetch_plans_value_report(
                connection=connection,
                settings=settings,
                pricing=resolved_pricing,
                period=period,
                as_of=datetime.now(UTC),
            )
        return JSONResponse(report, headers={"Cache-Control": "no-store"})

    @router.post("/api/subscriptions")
    async def mutate(request: Request, authority: str | None = None):
        # JSON + a non-simple header prevent HTML form CSRF; exact Origin and
        # Host checks also reject DNS rebinding and cross-origin fetches.
        host = request.headers.get("host", "")
        from spend_app.connection_api import _authority_valid

        try:
            parsed = urlsplit("//" + host)
            origin = urlsplit(request.headers.get("origin", ""))
            same_scheme = (
                origin.scheme == request.url.scheme
                or request.headers.get("origin") in external_origins
            )
            trusted = (
                parsed.hostname in allowed
                and _authority_valid(parsed)
                and _authority_valid(origin)
                and origin.scheme in {"http", "https"}
                and same_scheme
                and origin.netloc == host
            )
            trusted = (
                trusted and not origin.path and not origin.query and not origin.fragment
            )
        except ValueError:
            trusted = False
        if not trusted or request.headers.get("x-burnrate-request") != "1":
            return JSONResponse(
                {"error": "Write rejected: use the configured BURNRATE origin"},
                status_code=403,
            )
        if (
            request.headers.get("content-type", "").split(";")[0].strip().lower()
            != "application/json"
        ):
            return JSONResponse({"error": "Use application/json"}, status_code=415)
        raw = await request.body()
        if len(raw) > 16384:
            return JSONResponse({"error": "Request too large"}, status_code=413)
        try:
            body = json.loads(
                raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError())
            )
            if not isinstance(body, dict):
                raise PlanError("Expected a subscription request object")

            def apply_change():
                from spend_app.setup_wizard import read_setup_state
                from spend_app.sync import post_to_configured_hub

                hub_result = None
                if authority != "local":
                    options = (
                        {"expected_plan_authority": authority}
                        if authority is not None
                        else {}
                    )
                    hub_result = post_to_configured_hub(
                        settings,
                        "/api/account/subscriptions",
                        body,
                        strict=True,
                        **options,
                    )
                if hub_result is not None:
                    if (
                        body.get("operation") == "correct"
                        and body.get("preview") is True
                    ):
                        valid = all(
                            isinstance(hub_result.get(key), str) and hub_result[key]
                            for key in (
                                "from",
                                "through",
                                "before_usd",
                                "after_usd",
                                "preview_token",
                            )
                        )
                    else:
                        valid = all(
                            type(hub_result.get(key)) is int and hub_result[key] > 0
                            for key in ("id", "version")
                        )
                    if not valid:
                        raise HubMutationError(
                            "The hub returned an invalid save response. Retry with the same request identifier."
                        )
                    return hub_result
                with connect(settings.database_path) as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    if authority is not None and (
                        authority != "local"
                        or plan_authority(read_setup_state(connection)) != authority
                    ):
                        raise PlanConflict("The plan account changed. Reload plans.")
                    return apply_mutation(connection, body, today())

            result = await run_in_threadpool(apply_change)
            if body.get("preview") is not True:
                request.state.audit_action = "subscription.change"
                if type(result.get("id")) is int:
                    request.state.audit_target = str(result["id"])
            return result
        except HubMutationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status_code)
        except PlanConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except PlanError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except (ValueError, TypeError, KeyError, OverflowError):
            return JSONResponse(
                {"error": "Invalid subscription payload"}, status_code=422
            )
        except sqlite3.Error:
            return JSONResponse(
                {
                    "error": "Could not persist the change. Retry with the same request identifier."
                },
                status_code=503,
            )

    return router
