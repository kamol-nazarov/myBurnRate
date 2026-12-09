from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
from spend_app import __version__

from spend_app.adapters.common import CostRow, UsageRow, stable_id
from spend_app.adapters.report_pages import (
    bucket_results as _bucket_results,
    collect_and_persist_admin,
    iter_buckets as _iter_buckets,
    make_admin_client,
    nonneg_int as _nonneg_int,
    parse_float as _parse_float,
)
from spend_app.organization import clean_context_window, clean_request_count, organization_scope
from spend_app.pricing import PricingEngine


SOURCE = "anthropic_admin"
BASE_URL = "https://api.anthropic.com"


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _cents_to_usd(value: object) -> float | None:
    # Official Cost API amount is a decimal string in lowest units (cents),
    # including fractional cents such as "123.78912".
    cents = _parse_float(value)
    return None if cents is None else cents / 100


def parse_usage(payload: dict) -> list[UsageRow]:
    rows: list[UsageRow] = []
    for bucket in _iter_buckets(payload):
        occurred_at = _time(bucket["starting_at"])
        for result in _bucket_results(bucket):
            model = result.get("model")
            if not model:
                continue
            cache_creation = result.get("cache_creation") or {}
            if not isinstance(cache_creation, dict):
                cache_creation = {}
            write_5m = _nonneg_int(cache_creation.get("ephemeral_5m_input_tokens"))
            write_1h = _nonneg_int(cache_creation.get("ephemeral_1h_input_tokens"))
            cached = _nonneg_int(result.get("cache_read_input_tokens"))
            uncached = _nonneg_int(result.get("uncached_input_tokens"))
            raw_id = stable_id(
                "anthropic-usage",
                bucket.get("starting_at"),
                bucket.get("ending_at"),
                model,
                result.get("workspace_id"),
                result.get("api_key_id"),
                result.get("service_tier"),
                result.get("context_window"),
            )
            rows.append(
                UsageRow(
                    source=SOURCE,
                    tool_key="claude-code",
                    model_key=str(model),
                    occurred_at=occurred_at,
                    session_id=None,
                    project=result.get("workspace_id"),
                    input_tokens=uncached + cached,
                    cached_input_tokens=cached,
                    cache_write_tokens=write_5m + write_1h,
                    cache_write_1h_tokens=write_1h,
                    output_tokens=_nonneg_int(result.get("output_tokens")),
                    reasoning_tokens=None,
                    cost_usd=None,
                    raw_id=raw_id,
                    admin_request_count=clean_request_count(result.get("num_model_requests")),
                    admin_context_window=clean_context_window(SOURCE, result.get("context_window")),
                )
            )
    return rows


def parse_costs(payload: dict) -> list[CostRow]:
    rows: list[CostRow] = []
    for bucket in _iter_buckets(payload):
        start = _time(bucket["starting_at"])
        end = _time(bucket["ending_at"])
        for result in _bucket_results(bucket):
            if str(result.get("currency", "USD")).upper() != "USD":
                continue
            cost_usd = _cents_to_usd(result.get("amount"))
            if cost_usd is None:
                continue
            raw_id = stable_id(
                "anthropic-cost",
                bucket.get("starting_at"),
                bucket.get("ending_at"),
                result.get("workspace_id"),
                result.get("description"),
                result.get("model"),
                result.get("cost_type"),
                result.get("token_type"),
            )
            rows.append(
                CostRow(
                    source=SOURCE,
                    starting_at=start,
                    ending_at=end,
                    project_id=result.get("workspace_id"),
                    line_item=result.get("description") or result.get("cost_type"),
                    model_key=result.get("model"),
                    cost_usd=cost_usd,
                    raw_id=raw_id,
                )
            )
    return rows


def fetch_pages(client: httpx.Client, *, path: str, params: dict) -> list[dict]:
    from spend_app.adapters.report_pages import fetch
    return fetch(client, url=f"{BASE_URL}{path}", params=params)


def make_client(admin_key: str) -> httpx.Client:
    return make_admin_client(
        {
            "x-api-key": admin_key,
            "anthropic-version": "2023-06-01",
            "User-Agent": f"BURNRATE/{__version__}",
        }
    )


def _fetch_organization_scope(client: httpx.Client) -> str | None:
    """Identity lookup. None when it fails; the caller decides how that pass is filed."""
    try:
        response = client.get(f"{BASE_URL}/v1/organizations/me", timeout=5)
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("type") != "organization":
        return None
    return organization_scope(SOURCE, payload.get("id"))


def ingest(
    *,
    database_path: Path,
    pricing: PricingEngine,
    admin_key: str | None,
    start: datetime,
    end: datetime,
    client: httpx.Client | None = None,
    credential_ref: str | None = None,
) -> dict:
    def run_collect(active: httpx.Client):
        scope = _fetch_organization_scope(active)
        usage_rows: list[UsageRow] = []
        cost_rows: list[CostRow] = []
        for payload in fetch_pages(
            active,
            path="/v1/organizations/usage_report/messages",
            params={
                "starting_at": start.isoformat().replace("+00:00", "Z"),
                "ending_at": end.isoformat().replace("+00:00", "Z"),
                "bucket_width": "1h",
                "group_by[]": ["model", "workspace_id", "service_tier", "context_window"],
                "limit": 168,
            },
        ):
            usage_rows.extend(parse_usage(payload))
        start_day = start.replace(hour=0, minute=0, second=0, microsecond=0)
        end_day = end.replace(hour=0, minute=0, second=0, microsecond=0)
        if end_day <= start_day:
            return usage_rows, cost_rows, scope
        for payload in fetch_pages(
            active,
            path="/v1/organizations/cost_report",
            params={
                "starting_at": start_day.isoformat().replace("+00:00", "Z"),
                "ending_at": end_day.isoformat().replace("+00:00", "Z"),
                "bucket_width": "1d",
                "group_by[]": ["workspace_id", "description"],
                "limit": 31,
            },
        ):
            cost_rows.extend(parse_costs(payload))
        return usage_rows, cost_rows, scope

    return collect_and_persist_admin(
        database_path=database_path,
        pricing=pricing,
        source=SOURCE,
        client=client,
        make_client=make_client,
        admin_key=admin_key,
        run_collect=run_collect,
        credential_ref=credential_ref,
    )
