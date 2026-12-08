"""Correcting an ended plan leaves it ended (0.6.20 audit finding T4b-1).

"End plan" keeps the last active day on the plan and leaves the last term's own
date empty. The "Correct" form filled its "Last active day" from the term, so it
opened empty and sent the empty date back, and the server copied that onto the
plan: fixing a price reopened the plan.

The form now shows the plan's last active day. The server moves a plan's end
only when a correction changes the date stored on the last term, and offers
reopening as a second preview with its own token. One plan, $200 a month from
1 August, ended on 20 September, corrected on 15 December:

  form    server  form shows  the user           sends      plan's end after
  0.6.21  0.6.21  20 Sep      fixes the price    20 Sep     20 Sep
  0.6.21  0.6.21  20 Sep      empties the date   empty (*)  none, active again
  0.6.21  0.6.21  20 Sep      types 31 Oct       31 Oct     31 Oct
  0.6.20  0.6.21  empty       fixes the price    empty      20 Sep
  0.6.20  0.6.21  empty       wants it reopened  empty      20 Sep: the same request
  either  0.6.21  20 Sep (+)  empties the date   empty      none, active again
  0.6.21  0.6.20  20 Sep      fixes the price    20 Sep     20 Sep
  0.6.21  0.6.20  20 Sep      empties the date   empty      none, active again

(*) confirmed with the token of the reopen preview. (+) the term has that date
itself: the plan was added with it, or an earlier correction saved it.

A 0.6.20 form on a 0.6.21 server reopens such a plan in two saves: typing the
last active day and saving puts the date on the term, and then it can be emptied.

The server is called on a temporary database. The 0.6.21 form is the page's own
JavaScript under Node, through the harness in ``test_page_math``. What a 0.6.20
form sends is built here the way that form built it, and a 0.6.20 server is
stood in for by an answer of the shape it gives.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from spend_app.aggregate import _subscription_cost
from spend_app.api import create_app
from spend_app.db import connect, initialize
from spend_app.plan_service import PlanError, apply_mutation, list_plans
from spend_app.subscriptions import materialize_subscription_days
from tests_spend.local_client_fixture import local_client
from tests_spend.test_api import make_settings
from tests_spend.test_page_math import run_page

TODAY = date(2026, 12, 15)
ENDED = "2026-09-20"

# $200 a month for all of August and 20 of September's 30 days, then the same at $20.
AT_200_UNTIL_ENDED = Decimal(200) + Decimal(200) * 20 / 30
AT_20_UNTIL_ENDED = Decimal(20) + Decimal(20) * 20 / 30
# $20 a month from 1 August through 15 December.
AT_20_UNTIL_TODAY = Decimal(20) * 4 + Decimal(20) * 15 / 31


def send(database, body: dict) -> dict:
    with connect(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        return apply_mutation(connection, body, TODAY)


def mutate(database, operation: str, **fields) -> dict:
    return send(
        database, {"operation": operation, "request_id": uuid.uuid4().hex} | fields
    )


def plan_values(**changes) -> dict:
    return {
        "name": "ChatGPT Pro",
        "tool_key": "codex",
        "amount_usd": "200.00",
        "cadence": "monthly",
        "start_date": "2026-08-01",
        "end_date": None,
    } | changes


def plan_settings(database) -> dict:
    """What the page loads before it opens the form."""
    with connect(database) as connection:
        return {**list_plans(connection, TODAY), "authority": "local"}


def the_plan(database) -> dict:
    return plan_settings(database)["plans"][0]


def ended_plan(tmp_path):
    """A plan ended with "End plan": the plan carries the date, its term does not."""
    database = tmp_path / "plans.db"
    initialize(database)
    created = mutate(database, "add", values=plan_values())
    mutate(database, "end", plan_id=created["id"], expected_version=1, end_date=ENDED)
    plan = the_plan(database)
    assert (plan["end_date"], plan["terms"][0]["end_date"]) == (ENDED, None)
    assert plan["terms"][0]["status"] == "ended"
    return database


def cost_through_today(database) -> Decimal:
    """Plan cost from 1 August through today, as the reports work it out."""
    start = datetime(2026, 8, 1, tzinfo=UTC)
    end = datetime(TODAY.year, TODAY.month, TODAY.day, tzinfo=UTC) + timedelta(days=1)
    with connect(database) as connection:
        return _subscription_cost(connection, start, end, "UTC")[0]


def same_money(shown: str, expected: Decimal) -> bool:
    return abs(Decimal(shown) - expected) < Decimal("1e-12")


# ---- What a 0.6.20 form sends ------------------------------------------------------


def values_from_a_0620_form(term: dict, **typed) -> dict:
    """Every field, the last active day included, filled from the term."""
    fields = ("name", "tool_key", "amount_usd", "cadence", "start_date")
    return (
        {key: term[key] for key in fields}
        | {"end_date": term["end_date"] or None}
        | typed
    )


def preview(database, values: dict) -> dict:
    plan = the_plan(database)
    return mutate(
        database,
        "correct",
        plan_id=plan["id"],
        expected_version=plan["version"],
        term_id=plan["terms"][-1]["id"],
        values=values,
        preview=True,
    )


def confirm(database, values: dict, token, **more) -> dict:
    plan = the_plan(database)
    return mutate(
        database,
        "correct",
        plan_id=plan["id"],
        expected_version=plan["version"],
        term_id=plan["terms"][-1]["id"],
        values=values,
        **{"confirmed": True, "preview_token": token} | more,
    )


def test_price_fix_from_a_0620_form_leaves_the_plan_ended(tmp_path):
    # The audit's reproduction: before the fix the plan's end became empty and
    # the plan was active again, at $20 a month from 21 September onward.
    database = ended_plan(tmp_path)
    values = values_from_a_0620_form(the_plan(database)["terms"][0], amount_usd="20.00")
    assert values["end_date"] is None

    shown = preview(database, values)
    confirm(database, values, shown["preview_token"])

    plan = the_plan(database)
    assert plan["end_date"] == ENDED
    assert plan["terms"][0]["status"] == "ended"
    assert plan["terms"][0]["amount_usd"] == "20.0"
    # The preview covered the plan's real life, and saving did what it showed.
    assert (shown["from"], shown["through"]) == ("2026-08-01", ENDED)
    assert same_money(shown["before_usd"], AT_200_UNTIL_ENDED)
    assert same_money(shown["after_usd"], AT_20_UNTIL_ENDED)
    assert same_money(shown["after_usd"], cost_through_today(database))


def test_an_empty_date_reopens_only_with_the_reopen_preview_token(tmp_path):
    database = ended_plan(tmp_path)
    values = plan_values(amount_usd="20.00")

    shown = preview(database, values)
    reopen = shown["reopen"]

    assert reopen["preview_token"] != shown["preview_token"]
    assert (reopen["from"], reopen["through"]) == ("2026-08-01", TODAY.isoformat())
    assert same_money(reopen["before_usd"], AT_200_UNTIL_ENDED)
    assert same_money(reopen["after_usd"], AT_20_UNTIL_TODAY)
    for refused in (
        {"token": "0" * 64},
        {"token": None},
        {"token": reopen["preview_token"], "confirmed": False},
        # A token belongs to the figures it was shown with.
        {"token": reopen["preview_token"], "values": plan_values(amount_usd="25.00")},
    ):
        with pytest.raises(PlanError, match="Preview"):
            confirm(
                database,
                refused.get("values", values),
                refused["token"],
                confirmed=refused.get("confirmed", True),
            )
    assert the_plan(database)["end_date"] == ENDED

    confirm(database, values, reopen["preview_token"])

    plan = the_plan(database)
    assert plan["end_date"] is None
    assert plan["terms"][0]["status"] == "active"
    assert same_money(reopen["after_usd"], cost_through_today(database))


def stored_daily_costs(database) -> tuple[int, str, Decimal]:
    """How many days of plan cost are stored, the last of them, and their total."""
    with connect(database) as connection:
        rows = connection.execute(
            "SELECT date, cost_decimal FROM subscription_daily_costs ORDER BY date"
        ).fetchall()
    total = sum((Decimal(row["cost_decimal"]) for row in rows), Decimal(0))
    return len(rows), rows[-1]["date"], total


def test_stored_daily_costs_stop_at_a_kept_end_and_resume_after_a_reopen(tmp_path):
    database = ended_plan(tmp_path)
    with connect(database) as connection:
        materialize_subscription_days(connection, start=date(2026, 8, 1), end=TODAY)
    # 31 days of August and 20 of September.
    assert stored_daily_costs(database)[:2] == (51, ENDED)
    values = plan_values(amount_usd="20.00")

    confirm(database, values, preview(database, values)["preview_token"])

    days, last, total = stored_daily_costs(database)
    assert (days, last) == (51, ENDED)
    assert abs(total - AT_20_UNTIL_ENDED) < Decimal("1e-12")

    confirm(database, values, preview(database, values)["reopen"]["preview_token"])

    # Every day from 1 August through 15 December.
    days, last, total = stored_daily_costs(database)
    assert (days, last) == (137, TODAY.isoformat())
    assert abs(total - AT_20_UNTIL_TODAY) < Decimal("1e-12")


def test_emptying_a_date_the_term_has_reopens_without_another_step(tmp_path):
    # Added with a last active day, so the term has the date and every form
    # shows it. An empty date can only mean the user removed it.
    database = tmp_path / "plans.db"
    initialize(database)
    mutate(database, "add", values=plan_values(end_date=ENDED))
    term = the_plan(database)["terms"][0]
    assert (the_plan(database)["end_date"], term["end_date"]) == (ENDED, ENDED)
    values = values_from_a_0620_form(term, end_date=None)

    shown = preview(database, values)
    confirm(database, values, shown["preview_token"])

    assert "reopen" not in shown
    assert shown["through"] == TODAY.isoformat()
    plan = the_plan(database)
    assert (plan["end_date"], plan["terms"][0]["status"]) == (None, "active")
    assert same_money(shown["after_usd"], cost_through_today(database))


def test_a_0620_form_reopens_an_ended_plan_in_two_saves(tmp_path):
    database = ended_plan(tmp_path)
    typed = values_from_a_0620_form(the_plan(database)["terms"][0], end_date=ENDED)
    confirm(database, typed, preview(database, typed)["preview_token"])
    term = the_plan(database)["terms"][0]
    assert (the_plan(database)["end_date"], term["end_date"]) == (ENDED, ENDED)

    emptied = values_from_a_0620_form(term, end_date=None)
    confirm(database, emptied, preview(database, emptied)["preview_token"])

    plan = the_plan(database)
    assert (plan["end_date"], plan["terms"][0]["status"]) == (None, "active")


def test_a_plan_that_never_ended_is_offered_no_reopen_preview(tmp_path):
    database = tmp_path / "plans.db"
    initialize(database)
    mutate(database, "add", values=plan_values())
    values = plan_values(amount_usd="20.00")

    shown = preview(database, values)
    confirm(database, values, shown["preview_token"])

    assert "reopen" not in shown
    plan = the_plan(database)
    assert (plan["end_date"], plan["terms"][0]["status"]) == (None, "active")


def test_a_hub_reopen_preview_reaches_the_form_through_the_computer(
    tmp_path, monkeypatch
):
    # A paired computer forwards the form's request to its hub and hands the
    # answer back. The reopen preview has to survive that trip.
    from spend_app.setup_wizard import read_setup_state, write_setup_state

    hub = ended_plan(tmp_path)
    computer = tmp_path / "computer.db"
    client = local_client(
        create_app(make_settings(computer), enable_scheduler=False),
        computer,
        base_url="http://localhost",
    )
    with connect(computer) as connection:
        setup = read_setup_state(connection)
        setup["role"] = "spoke"
        setup["account"]["machineId"] = "synthetic-spoke"
        setup["spokeConfig"]["enabled"] = True
        write_setup_state(connection, setup)
    monkeypatch.setattr(
        "spend_app.sync.fetch_from_configured_hub",
        lambda *args, **options: plan_settings(hub),
    )
    monkeypatch.setattr(
        "spend_app.sync.post_to_configured_hub",
        lambda settings, path, body, **options: send(hub, body),
    )
    listing = client.get("/api/subscriptions?manage=true").json()
    assert listing["authority"].startswith("hub-")
    plan = listing["plans"][0]

    def post(**step):
        response = client.post(
            "/api/subscriptions",
            params={"authority": listing["authority"]},
            headers={"Origin": "http://localhost", "X-BURNRATE-Request": "1"},
            json={
                "operation": "correct",
                "request_id": uuid.uuid4().hex,
                "plan_id": plan["id"],
                "expected_version": plan["version"],
                "term_id": plan["terms"][0]["id"],
                "values": plan_values(amount_usd="20.00"),
            }
            | step,
        )
        assert response.status_code == 200, response.text
        return response.json()

    shown = post(preview=True)
    post(confirmed=True, preview_token=shown["reopen"]["preview_token"])

    assert shown["through"] == ENDED
    assert shown["reopen"]["through"] == TODAY.isoformat()
    assert the_plan(hub)["end_date"] is None


# ---- The 0.6.21 form: the page's own JavaScript ------------------------------------

# Opens "Correct" on one term, types the edits, and presses the button until the
# form closes or shows an error. The server's answers are handed in, in order.
CORRECT_IN_THE_FORM = r"""
return (async () => {
  let ids = fixture.attempt * 100;
  globalThis.crypto = { getRandomValues: array => array.fill(++ids) };
  globalThis.FormData = class {
    constructor(form) { this.fields = form.fields; }
    [Symbol.iterator]() { return Object.entries(this.fields)[Symbol.iterator](); }
  };
  const sent = [];
  const answers = [...fixture.answers];
  window.pywebview.api.change_plan = async (authority, body) => {
    sent.push(body);
    return answers.length ? { ok: true, result: answers.shift() } : { ok: false, error: "no answer" };
  };
  const settings = { data: fixture.settings, loading: false, saving: false, editor: null, error: "" };
  state.planSettings = settings;
  const html = () => planEditorHtml(settings.editor, settings.data, false);
  const inputs = () => Object.fromEntries(
    [...html().matchAll(/<input[^>]*\bname="([^"]+)" value="([^"]*)"/g)].map(found => [found[1], found[2]]));

  editPlan("correct", fixture.planId, fixture.termId);
  const shown = inputs();
  Object.assign(settings.editor.values, fixture.edits);   // what the input listener does as the user types
  await submitPlanEdit({ fields: inputs() });              // Preview correction
  let previewShown = null;
  if (settings.editor && settings.editor.preview) {
    previewShown = html().match(/<div class="source-meta">([^<]*)<br>([^<]*)<\/div>/).slice(1);
    await submitPlanEdit({ fields: {} });                  // Confirm correction
  }
  return { shown, sent, previewShown, closed: settings.editor === null };
})();
"""


def correct_in_the_form(
    tmp_path,
    database,
    edits: dict,
    *,
    answers: list | None = None,
    term: dict | None = None,
    attempt: int = 1,
) -> dict:
    """Correct a term in the page. Without ``answers`` the real server replies and saves."""
    settings = plan_settings(database)
    plan = settings["plans"][0]
    fixture = {
        "settings": settings,
        "planId": plan["id"],
        "termId": (term or plan["terms"][-1])["id"],
        "edits": edits,
        "attempt": attempt,
    }

    def run(replies: list) -> dict:
        return run_page(
            tmp_path,
            CORRECT_IN_THE_FORM,
            fixture={**fixture, "answers": replies},
            api=("fetch_usage",),
        )

    if answers is not None:
        return run(answers)
    asked = run([])
    answer = send(database, asked["sent"][0])
    done = run([answer, {"id": plan["id"], "version": plan["version"] + 1}])
    assert done["sent"][0] == asked["sent"][0] and done["closed"]
    send(database, done["sent"][1])
    return {**done, "answer": answer}


def test_form_shows_the_plans_last_active_day_and_a_price_fix_keeps_it(tmp_path):
    database = ended_plan(tmp_path)

    done = correct_in_the_form(tmp_path, database, {"amount_usd": "20.00"})

    assert done["shown"]["end_date"] == ENDED
    preview_request, confirm_request = done["sent"]
    assert preview_request["values"] == plan_values(amount_usd="20.00", end_date=ENDED)
    assert confirm_request["preview_token"] == done["answer"]["preview_token"]
    assert "reopen" not in done["answer"]
    assert done["previewShown"][0] == f"2026-08-01 to {ENDED}"
    plan = the_plan(database)
    assert (plan["end_date"], plan["terms"][0]["status"]) == (ENDED, "ended")
    assert plan["terms"][0]["amount_usd"] == "20.0"
    assert same_money(done["answer"]["after_usd"], cost_through_today(database))


def test_emptying_the_date_in_the_form_reopens_the_plan(tmp_path):
    database = ended_plan(tmp_path)

    done = correct_in_the_form(
        tmp_path, database, {"amount_usd": "20.00", "end_date": ""}
    )

    assert done["shown"]["end_date"] == ENDED
    preview_request, confirm_request = done["sent"]
    assert preview_request["values"]["end_date"] is None
    assert set(preview_request) == {
        "operation",
        "plan_id",
        "expected_version",
        "values",
        "term_id",
        "preview",
        "request_id",
    }
    # The form shows the reopen figures and confirms exactly those.
    reopen = done["answer"]["reopen"]
    assert done["previewShown"] == [
        f"2026-08-01 to {TODAY.isoformat()}",
        f"Accrued cost ${reopen['before_usd']} → ${reopen['after_usd']}",
    ]
    assert confirm_request["preview_token"] == reopen["preview_token"]
    plan = the_plan(database)
    assert (plan["end_date"], plan["terms"][0]["status"]) == (None, "active")
    assert same_money(reopen["after_usd"], cost_through_today(database))


def test_typing_another_last_active_day_in_the_form_moves_the_end(tmp_path):
    database = ended_plan(tmp_path)

    done = correct_in_the_form(tmp_path, database, {"end_date": "2026-10-31"})

    assert done["sent"][0]["values"]["end_date"] == "2026-10-31"
    assert "reopen" not in done["answer"]
    plan = the_plan(database)
    assert (plan["end_date"], plan["terms"][0]["end_date"]) == ("2026-10-31",) * 2
    assert plan["terms"][0]["status"] == "ended"
    assert same_money(done["answer"]["after_usd"], cost_through_today(database))


def test_a_date_saved_from_the_form_can_be_emptied_later(tmp_path):
    database = ended_plan(tmp_path)
    correct_in_the_form(tmp_path, database, {"amount_usd": "20.00"})
    term = the_plan(database)["terms"][0]
    assert term["end_date"] == ENDED  # the saved form put the date on the term

    done = correct_in_the_form(tmp_path, database, {"end_date": ""}, attempt=2)

    assert done["shown"]["end_date"] == ENDED
    assert "reopen" not in done["answer"]
    assert done["previewShown"][0] == f"2026-08-01 to {TODAY.isoformat()}"
    assert the_plan(database)["end_date"] is None


def answer_from_a_0620_server(through: str) -> dict:
    """A 0.6.20 server gives one preview and knows nothing of a reopen preview."""
    return {
        "from": "2026-08-01",
        "through": through,
        "before_usd": "333.33",
        "after_usd": "33.33",
        "note": "Preview covers these calendar dates only.",
        "preview_token": "a" * 64,
    }


@pytest.mark.parametrize(
    ("edits", "sent_end", "through"),
    [
        ({"amount_usd": "20.00"}, ENDED, ENDED),
        # A 0.6.20 server reopens on an empty date, and previews through today.
        ({"amount_usd": "20.00", "end_date": ""}, None, TODAY.isoformat()),
    ],
)
def test_form_asks_a_0620_server_only_for_what_it_understands(
    tmp_path, edits, sent_end, through
):
    database = ended_plan(tmp_path)

    done = correct_in_the_form(
        tmp_path,
        database,
        edits,
        answers=[answer_from_a_0620_server(through), {"id": 1, "version": 3}],
    )

    preview_request, confirm_request = done["sent"]
    assert preview_request["values"] == plan_values(
        amount_usd="20.00", end_date=sent_end
    )
    # Nothing a 0.6.20 server would refuse as an unknown field.
    assert set(confirm_request) == {
        "operation",
        "plan_id",
        "expected_version",
        "values",
        "term_id",
        "preview",
        "confirmed",
        "preview_token",
        "request_id",
    }
    assert confirm_request["values"] == preview_request["values"]
    assert confirm_request["preview_token"] == "a" * 64
    assert done["previewShown"][0] == f"2026-08-01 to {through}"
    assert done["closed"]


def scheduled_change_that_never_started(tmp_path):
    """A price change planned for 1 January, on a plan then ended on 20 December."""
    database = tmp_path / "plans.db"
    initialize(database)
    created = mutate(database, "add", values=plan_values())
    mutate(
        database,
        "schedule",
        plan_id=created["id"],
        expected_version=1,
        effective_date="2027-01-01",
        values={"amount_usd": "250.00", "cadence": "monthly"},
    )
    mutate(
        database,
        "end",
        plan_id=created["id"],
        expected_version=2,
        end_date="2026-12-20",
    )
    return database


def test_form_shows_each_term_the_date_that_ends_it(tmp_path):
    database = scheduled_change_that_never_started(tmp_path)
    first, never_started = the_plan(database)["terms"]
    assert (first["end_date"], never_started["end_date"]) == ("2026-12-31", None)

    def opens_with(term: dict) -> str:
        opened = correct_in_the_form(tmp_path, database, {}, answers=[], term=term)
        return opened["shown"]["end_date"]

    # An earlier term keeps its own date. The plan ended before the last term
    # began, and a last day before the first day could not be saved.
    assert opens_with(first) == "2026-12-31"
    assert opens_with(never_started) == ""


def test_correcting_a_term_that_never_started_leaves_the_plan_ended(tmp_path):
    database = scheduled_change_that_never_started(tmp_path)
    never_started = the_plan(database)["terms"][-1]

    done = correct_in_the_form(
        tmp_path, database, {"amount_usd": "300.00"}, term=never_started
    )

    # The form showed no date, so the empty date it sent was not the user's
    # doing: it takes the first preview, not the reopen one.
    assert done["sent"][0]["values"]["end_date"] is None
    assert done["sent"][1]["preview_token"] == done["answer"]["preview_token"]
    plan = the_plan(database)
    assert plan["end_date"] == "2026-12-20"
    assert [term["amount_usd"] for term in plan["terms"]] == ["200.0", "300.0"]
    assert [term["status"] for term in plan["terms"]] == ["active", "ended"]
