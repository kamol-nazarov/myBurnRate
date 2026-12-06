"""Bounded reporting pagination. No retries, provider probes or writes here."""
from dataclasses import replace
import time
from datetime import timedelta

from spend_app.adapters.common import failed_result, persist_rows, public_error
from spend_app.organization import scoped_raw_id


def nonneg_int(value: object) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def bucket_results(bucket: dict) -> list[dict]:
    raw = bucket.get("results")
    if raw is None:
        raw = bucket.get("result")
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def collect_and_persist_admin(
    *,
    database_path,
    pricing,
    source: str,
    client,
    make_client,
    admin_key: str,
    run_collect,
) -> dict:
    """Run an admin reporting pass, tag rows with org scope, and persist atomically."""
    try:
        if client is not None:
            usage_rows, cost_rows, scope = run_collect(client)
        else:
            with make_client(admin_key) as owned:
                usage_rows, cost_rows, scope = run_collect(owned)
    except Exception as exc:
        return failed_result(
            database_path=database_path,
            source=source,
            reason=public_error(exc),
        )
    if scope:
        usage_rows = [
            replace(row, raw_id=scoped_raw_id(row.raw_id, scope), organization_scope=scope)
            for row in usage_rows
        ]
        cost_rows = [
            replace(row, raw_id=scoped_raw_id(row.raw_id, scope), organization_scope=scope)
            for row in cost_rows
        ]
    return persist_rows(
        database_path=database_path,
        pricing=pricing,
        source=source,
        usage_rows=usage_rows,
        cost_rows=cost_rows,
    )


def reporting_window(now):
    """Revisit completed UTC hours for late reports, without shifting buckets."""
    from datetime import UTC
    end = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return end.replace(hour=0) - timedelta(days=7), end


class IncompleteReport(ValueError):
    def __init__(self, message, pages=()):
        super().__init__(message)
        self.partial_pages = tuple(pages)  # Never interpolated into logs/errors.


def fetch(client, *, url, params, max_pages=100, seconds=20, clock=time.monotonic, observe_response=None):
    pages, seen, page = [], set(), None
    deadline = clock() + seconds
    for _ in range(max_pages):
        remaining = deadline - clock()
        if remaining <= 0:
            raise IncompleteReport("Reporting deadline reached; historical coverage is incomplete.", pages)
        response = client.get(url, params={**params, **({"page": page} if page else {})}, timeout=min(10, remaining))
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list) or type(payload.get("has_more")) is not bool:
            raise IncompleteReport("Invalid reporting page; previous accepted history was preserved.", pages)
        if observe_response is not None:
            observe_response(response)
        pages.append(payload)
        if not payload["has_more"]:
            return pages
        page = payload.get("next_page")
        if not isinstance(page, str) or not page or page in seen:
            raise IncompleteReport("Missing or repeated reporting cursor; partial pages are not complete coverage.", pages)
        seen.add(page)
    raise IncompleteReport("Reporting page limit reached; historical coverage is incomplete.", pages)
