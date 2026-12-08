import sqlite3
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from spend_app.aggregate import (
    _range_fingerprint,
    _subscription_cost,
    aggregate_summary,
)
from spend_app.api import create_app
from spend_app.db import _initialize_base, connect, initialize
from spend_app.plan_service import (
    PlanConflict,
    PlanError,
    apply_mutation,
    effective_terms,
    list_plans,
)
from spend_app.subscriptions import daily_cost, materialize_subscription_days
from tests_spend.local_client_fixture import local_client
from tests_spend.test_api import make_settings

TODAY = date(2026, 9, 1)


@pytest.fixture(autouse=True)
def empty_configured_plans(monkeypatch):
    # Shared fixtures remain synthetic even in the private legacy wrapper.
    monkeypatch.setattr("spend_app.subscriptions.SUBSCRIPTION_SEEDS", ())


def values(**changes):
    return {
        "name": "Example plan",
        "tool_key": "codex",
        "amount_usd": "100.00",
        "cadence": "monthly",
        "start_date": "2026-09-01",
        "end_date": None,
    } | changes


def mutate(db, operation, **fields):
    body = dict(operation=operation, request_id=uuid.uuid4().hex, **fields)
    with connect(db) as c:
        c.execute("BEGIN IMMEDIATE")
        return apply_mutation(c, body, TODAY)


def test_effective_history_calendar_cost_and_end_reconciliation(tmp_path):
    db = tmp_path / "plans.db"
    initialize(db)
    plan = mutate(db, "add", values=values())
    with connect(db) as c:
        materialize_subscription_days(c, start=TODAY, end=date(2026, 9, 30))
    mutate(
        db,
        "schedule",
        plan_id=plan["id"],
        expected_version=1,
        effective_date="2026-09-15",
        values={"amount_usd": "150", "cadence": "monthly"},
    )
    mutate(db, "end", plan_id=plan["id"], expected_version=2, end_date="2026-09-20")
    with connect(db) as c:
        a, b = datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 10, 1, tzinfo=UTC)
        actual, _ = _subscription_cost(c, a, b, "UTC")
        expected = Decimal(100) * 14 / 30 + Decimal(150) * 6 / 30
        assert abs(actual - expected) < Decimal("1e-24")
        daily = c.execute(
            "SELECT date,cost_usd FROM subscription_daily_costs ORDER BY date"
        ).fetchall()
        assert len(daily) == 20 and daily[-1]["date"] == "2026-09-20"
        assert abs(
            sum(Decimal(str(r["cost_usd"])) for r in daily) - expected
        ) < Decimal("1e-12")
        exact_daily = c.execute(
            "SELECT cost_decimal FROM subscription_daily_costs"
        ).fetchall()
        assert abs(sum(Decimal(r[0]) for r in exact_daily) - expected) < Decimal(
            "1e-24"
        )
        before = [tuple(r) for r in daily]
        materialize_subscription_days(c, start=TODAY, end=date(2026, 9, 30))
        assert before == [
            tuple(r)
            for r in c.execute(
                "SELECT date,cost_usd FROM subscription_daily_costs ORDER BY date"
            )
        ]
        terms = list_plans(c, date(2026, 9, 22))["plans"][0]["terms"]
        assert (
            terms[0]["amount_usd"] == "100.0" and terms[0]["end_date"] == "2026-09-14"
        )
        assert all(t["status"] == "ended" for t in terms)


def test_end_today_leaves_current_plans_but_preserves_the_last_days_cost(tmp_path):
    from spend_app.pricing import PricingEngine

    db = tmp_path / "end-today.db"
    initialize(db)
    first = mutate(db, "add", values=values(name="Ends today"))
    second = mutate(db, "add", values=values(name="Ends tomorrow"))
    mutate(
        db, "end", plan_id=first["id"], expected_version=1, end_date=TODAY.isoformat()
    )
    mutate(db, "end", plan_id=second["id"], expected_version=1, end_date="2026-09-02")
    with connect(db) as connection:
        plans = list_plans(connection, TODAY)["plans"]
        assert [plan["terms"][0]["status"] for plan in plans] == ["ended", "active"]
        assert [row["name"] for row in effective_terms(connection)] == [
            "Ends today",
            "Ends tomorrow",
        ]

    summary = aggregate_summary(
        database_path=db,
        pricing=PricingEngine.load(make_settings(db).pricing_path),
        window_key="1d",
        tool="all",
        timezone="UTC",
        cache_threshold=0.75,
        now=datetime(2026, 9, 1, 12, tzinfo=UTC),
    )
    assert [row["name"] for row in summary["subscriptions"]] == ["Ends tomorrow"]
    assert summary["totals"]["subscriptionUsd"] == pytest.approx(100 / 30)


@pytest.mark.parametrize(
    "day,cadence,days",
    [
        (date(2024, 2, 29), "monthly", 29),
        (date(2024, 2, 29), "quarterly", 91),
        (date(2024, 12, 31), "annual", 366),
        (date(2025, 1, 1), "annual", 365),
        (date(2026, 10, 1), "quarterly", 92),
    ],
)
def test_calendar_boundaries(day, cadence, days):
    assert daily_cost("100.01", cadence, day) == Decimal("100.01") / days


def test_multiple_shared_plans_and_dst_day(tmp_path):
    db = tmp_path / "s.db"
    initialize(db)
    mutate(db, "add", values=values(tool_key="opencode", start_date="2026-01-01"))
    mutate(db, "add", values=values(tool_key="zcode", start_date="2026-01-01"))
    with connect(db) as c:
        from zoneinfo import ZoneInfo

        zone = ZoneInfo("America/New_York")
        start = datetime(2026, 3, 8, tzinfo=zone).astimezone(UTC)
        end = datetime(2026, 3, 9, tzinfo=zone).astimezone(UTC)
        total, by_tool = _subscription_cost(c, start, end, "America/New_York")
        assert abs(total - Decimal(200) / 31) < Decimal("1e-24")
        assert set(by_tool) == {"opencode"}  # Two real plans, one shared association.


def test_schedule_then_end_before_scheduled_term_preserves_history(tmp_path):
    db = tmp_path / "s.db"
    initialize(db)
    p = mutate(db, "add", values=values())
    mutate(
        db,
        "schedule",
        plan_id=p["id"],
        expected_version=1,
        effective_date="2026-10-01",
        values={"amount_usd": "150", "cadence": "annual"},
    )
    mutate(db, "end", plan_id=p["id"], expected_version=2, end_date="2026-09-20")
    with connect(db) as c:
        assert len(list_plans(c, TODAY)["plans"][0]["terms"]) == 2
        assert len(effective_terms(c)) == 1
    mutate(db, "end", plan_id=p["id"], expected_version=3, end_date="2026-10-20")
    with connect(db) as c:
        assert len(effective_terms(c)) == 2


def test_correction_preview_confirmation_conflict_and_retry(tmp_path):
    db = tmp_path / "s.db"
    initialize(db)
    p = mutate(db, "add", values=values())
    with connect(db) as c:
        term = list_plans(c, TODAY)["plans"][0]["terms"][0]
        before = _range_fingerprint(
            c,
            datetime(2026, 9, 1, tzinfo=UTC),
            datetime(2026, 10, 1, tzinfo=UTC),
            "all",
        )
    args = {
        "plan_id": p["id"],
        "expected_version": 1,
        "term_id": term["id"],
        "values": values(amount_usd="90"),
    }
    with pytest.raises(PlanError, match="Preview"):
        mutate(db, "correct", **args)
    preview = mutate(db, "correct", preview=True, **args)
    assert Decimal(preview["after_usd"]) < Decimal(preview["before_usd"])
    body = dict(
        operation="correct",
        request_id="repeatable-123",
        confirmed=True,
        preview_token=preview["preview_token"],
        **args,
    )
    with connect(db) as c:
        c.execute("BEGIN IMMEDIATE")
        first = apply_mutation(c, body, TODAY)
    with connect(db) as c:
        assert apply_mutation(c, body, TODAY) == first
        after = _range_fingerprint(
            c,
            datetime(2026, 9, 1, tzinfo=UTC),
            datetime(2026, 10, 1, tzinfo=UTC),
            "all",
        )
        assert after != before
    with pytest.raises(PlanConflict):
        mutate(db, "end", plan_id=p["id"], expected_version=1, end_date=None)


def test_clearing_the_last_term_end_reopens_the_plan(tmp_path):
    db = tmp_path / "reopen.db"
    initialize(db)
    created = mutate(db, "add", values=values())
    mutate(
        db,
        "end",
        plan_id=created["id"],
        expected_version=1,
        end_date="2026-09-20",
    )
    with connect(db) as c:
        ended = list_plans(c, date(2026, 9, 25))["plans"][0]
        assert ended["end_date"] == "2026-09-20"
        assert ended["terms"][0]["status"] == "ended"
        term_id = ended["terms"][0]["id"]
        version = ended["version"]
    preview = mutate(
        db,
        "correct",
        plan_id=created["id"],
        expected_version=version,
        term_id=term_id,
        preview=True,
        values=values(end_date=None),
    )
    # "End plan" left the term's own date empty, so this request is also what a
    # form sends when it only fixes a price. The reopen preview tells them apart.
    mutate(
        db,
        "correct",
        plan_id=created["id"],
        expected_version=version,
        term_id=term_id,
        confirmed=True,
        preview_token=preview["reopen"]["preview_token"],
        values=values(end_date=None),
    )
    with connect(db) as c:
        reopened = list_plans(c, date(2026, 9, 25))["plans"][0]
        assert reopened["end_date"] is None
        assert reopened["terms"][0]["status"] == "active"
        assert reopened["terms"][0]["end_date"] is None


@pytest.mark.parametrize(
    "amount", ["NaN", "Infinity", "-1", "1000001", "1.234", True, None]
)
def test_invalid_money_rolls_back(tmp_path, amount):
    db = tmp_path / "s.db"
    initialize(db)
    with pytest.raises((ValueError, TypeError)):
        mutate(db, "add", values=values(amount_usd=amount))
    with connect(db) as c:
        assert list_plans(c, TODAY)["plans"] == []


def test_actual_v9_upgrade_backup_repeatability_and_failure(tmp_path, monkeypatch):
    db = tmp_path / "v9.db"
    _initialize_base(db)
    with connect(db) as c:
        c.execute("UPDATE app_meta SET value='9' WHERE key='schema_version'")
        c.execute(
            "INSERT INTO subscriptions(name,tool_key,amount_usd,cadence,start_date,end_date) VALUES('Legacy','codex',100,'monthly','2026-09-01','2026-09-20')"
        )
    import spend_app.db as module

    original = module.backup_database
    monkeypatch.setattr(
        module, "backup_database", lambda *a: (_ for _ in ()).throw(OSError("denied"))
    )
    with pytest.raises(RuntimeError, match="backup failed"):
        initialize(db)
    with sqlite3.connect(db) as c:
        assert "plan_id" not in {
            r[1] for r in c.execute("PRAGMA table_info(subscriptions)")
        }
        assert (
            c.execute(
                "SELECT value FROM app_meta WHERE key='schema_version'"
            ).fetchone()[0]
            == "9"
        )
    monkeypatch.setattr(module, "backup_database", original)
    initialize(db)
    initialize(db)
    with connect(db) as c:
        p = list_plans(c, TODAY)["plans"][0]
        assert p["id"] == 1 and p["end_date"] == "2026-09-20" and len(p["terms"]) == 1
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    backups = list((tmp_path / "backups").glob("*.db"))
    assert len(backups) == 1
    backups[0].unlink()  # Disposable backup must not retain a Windows file lock.


def test_current_terms_do_not_reenter_legacy_normalization(tmp_path, monkeypatch):
    db = tmp_path / "current.db"
    initialize(db)
    import spend_app.db as module

    monkeypatch.setattr(
        module,
        "_initialize_base",
        lambda p: (_ for _ in ()).throw(AssertionError("legacy normalization called")),
    )
    initialize(db)


def test_api_write_boundaries_and_safe_reads(tmp_path, monkeypatch):
    db = tmp_path / "http.db"
    app = create_app(make_settings(db), enable_scheduler=False)
    client = local_client(app, db, base_url="http://localhost")
    headers = {"Origin": "http://localhost", "X-BURNRATE-Request": "1"}
    body = {
        "operation": "add",
        "request_id": "request-add-123",
        "values": values(name="<img src=x onerror=alert(1)>"),
    }
    assert client.post("/api/subscriptions", json=body).status_code == 403
    assert (
        client.post(
            "/api/subscriptions",
            headers=headers | {"Origin": "http://evil.example"},
            json=body,
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/subscriptions", headers=headers | {"Host": "evil.example"}, json=body
        ).status_code
        == 403
    )
    assert (
        client.post("/api/subscriptions", headers=headers, data="x").status_code == 415
    )
    assert (
        client.post(
            "/api/subscriptions", headers=headers, json=body | {"secret": "no"}
        ).status_code
        == 422
    )
    first = client.post("/api/subscriptions", headers=headers, json=body)
    assert first.status_code == 200
    assert (
        client.post("/api/subscriptions", headers=headers, json=body).json()
        == first.json()
    )
    assert len(client.get("/api/subscriptions").json()["plans"]) == 1
    assert (
        client.get("/api/subscriptions").json()["plans"][0]["terms"][0]["name"]
        == body["values"]["name"]
    )


def test_configured_tls_termination_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("BURNRATE_ALLOWED_HOSTS", "dashboard.example.invalid")
    monkeypatch.setenv("BURNRATE_ALLOWED_ORIGINS", "https://dashboard.example.invalid")
    db = tmp_path / "proxy.db"
    app = create_app(make_settings(db), enable_scheduler=False)
    client = local_client(app, db, base_url="http://dashboard.example.invalid")
    headers = {"Origin": "https://dashboard.example.invalid", "X-BURNRATE-Request": "1"}
    body = {"operation": "add", "request_id": "proxy-add-123", "values": values()}
    assert (
        client.post("/api/subscriptions", headers=headers, json=body).status_code == 200
    )
    assert (
        client.post(
            "/api/subscriptions",
            headers=headers | {"Origin": "https://evil.example"},
            json=body,
        ).status_code
        == 403
    )


def test_managed_plans_follow_the_same_authority_for_reads_and_writes(
    tmp_path, monkeypatch
):
    from spend_app.setup_wizard import read_setup_state, write_setup_state

    db = tmp_path / "managed.db"
    app = create_app(make_settings(db), enable_scheduler=False)
    client = local_client(app, db, base_url="http://localhost")
    headers = {"Origin": "http://localhost", "X-BURNRATE-Request": "1"}
    list_path = "/api/subscriptions?manage=true"
    local_write = "/api/subscriptions?authority=local"
    body = {"operation": "add", "request_id": "managed-plan-add", "values": values()}
    assert client.get(list_path).json()["authority"] == "local"
    assert client.post(local_write, headers=headers, json=body).status_code == 200

    with connect(db) as connection:
        setup = read_setup_state(connection)
        setup["role"] = "spoke"
        setup["account"]["machineId"] = "synthetic-spoke"
        setup["spokeConfig"]["enabled"] = True
        write_setup_state(connection, setup)

    monkeypatch.setattr(
        "spend_app.sync.fetch_from_configured_hub", lambda *a, **kw: None
    )
    assert client.get(list_path).status_code == 503
    assert client.post(local_write, headers=headers, json=body).status_code == 409
    monkeypatch.setattr(
        "spend_app.sync.fetch_from_configured_hub", lambda *a, **kw: {"plans": []}
    )
    listing = client.get(list_path).json()
    assert listing["plans"] == [] and listing["authority"].startswith("hub-")

    with connect(db) as connection:
        setup = read_setup_state(connection)
        setup["account"]["machineId"] = "another-synthetic-spoke"
        write_setup_state(connection, setup)
    assert (
        client.post(
            "/api/subscriptions",
            params={"authority": listing["authority"]},
            headers=headers,
            json=body,
        ).status_code
        == 409
    )
    with connect(db) as connection:
        assert len(list_plans(connection, TODAY)["plans"]) == 1


def test_unknown_existing_schema_requires_backup_and_stops(tmp_path):
    db = tmp_path / "unknown.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE unrelated(value TEXT)")
    with pytest.raises(RuntimeError, match="identified"):
        initialize(db)
    assert len(list((tmp_path / "backups").glob("*.db"))) == 1
    with sqlite3.connect(db) as c:
        assert c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall() == [("unrelated",)]


def test_upgrade_reconciliation_failure_rolls_back(tmp_path, monkeypatch):
    db = tmp_path / "rollback.db"
    _initialize_base(db)
    with connect(db) as c:
        c.execute("UPDATE app_meta SET value='9' WHERE key='schema_version'")
        sid = c.execute(
            "INSERT INTO subscriptions(name,tool_key,amount_usd,cadence,start_date) VALUES('Old','codex',100,'monthly','2026-09-01')"
        ).lastrowid
        c.execute(
            "INSERT INTO subscription_daily_costs(subscription_id,tool_key,date,cost_usd,raw_id) VALUES(?,'codex','2026-09-01',1,'old-daily')",
            (sid,),
        )
    monkeypatch.setattr(
        "spend_app.subscriptions.materialize_subscription_days",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("reconcile failed")),
    )
    with pytest.raises(RuntimeError, match="reconcile failed"):
        initialize(db)
    with connect(db) as c:
        assert (
            c.execute(
                "SELECT value FROM app_meta WHERE key='schema_version'"
            ).fetchone()[0]
            == "9"
        )
        assert "plan_id" not in {
            r[1] for r in c.execute("PRAGMA table_info(subscriptions)")
        }


def test_subscription_plans_missing_end_date_column_is_repaired(tmp_path):
    db = tmp_path / "missing_end_date.db"
    initialize(db)
    with connect(db) as c:
        c.execute("ALTER TABLE subscription_plans DROP COLUMN end_date")
    initialize(db)
    with connect(db) as c:
        plan_columns = {
            r[1] for r in c.execute("PRAGMA table_info(subscription_plans)")
        }
        assert "end_date" in plan_columns
        assert effective_terms(c) == []
