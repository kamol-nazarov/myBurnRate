"""Headless checks for the native Tk client and its local HTTP boundary."""

import time
from typing import ClassVar

import pytest

from spend_app.error_codes import HUB_PROTOCOL_VERSION
from spend_app.native_desktop import (
    DemoClient,
    DesktopError,
    NativeClient,
    UsageWindow,
    money,
    tokens,
)
from tests_spend.test_api import make_settings


class Response:
    def __init__(self, status=200, payload=None, *, invalid_json=False, headers=None, cookies=None):
        self.status_code = status
        self.payload = payload
        self.invalid_json = invalid_json
        self.headers = headers or {}
        self.cookies = cookies or {}
        self.is_success = 200 <= status < 300

    def json(self):
        if self.invalid_json:
            raise ValueError("not JSON")
        return self.payload


class FakeHttpClient:
    instances: ClassVar[list] = []
    response = Response(payload={"total": {"events": 0}, "tools": []})

    def __init__(self, *args, **kwargs):
        self.options = kwargs
        self.calls = []
        self.__class__.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.response

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        if url.endswith("/api/auth/bootstrap"):
            return Response(payload={"ok": True}, cookies={"burnrate_access": "synthetic-owner-session"})
        return self.response


def _client(tmp_path, port=17331):
    settings = make_settings(tmp_path / "native-client.db")
    return NativeClient(settings, port=port)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0"),
        (999, "999"),
        (1000, "1.00K"),
        (1_250_000, "1.25M"),
        (-2_500_000, "-2.50M"),
        (float("nan"), "—"),
        (None, "—"),
    ],
)
def test_token_formatting(value, expected):
    assert tokens(value) == expected


def test_money_formatting_distinguishes_zero_and_partial_values():
    assert money(0) == "$0.00"
    assert money(0.001) == "<$0.01"
    assert money(0.001, complete=False) == "Partial <$0.01"
    assert money(12.345, complete=True) == "$12.35"
    assert money(12.345, complete=False) == "≥$12.35"
    assert money(None) == "Unpriced"
    assert money(float("inf")) == "Unpriced"


def test_demo_client_returns_independent_sample_data_and_disables_writes():
    demo = DemoClient()
    first = demo.snapshot("today", "all")
    assert first["scope"] == "all-computers"
    assert first["total"]["valueUsd"] > 0
    first["tools"].clear()
    assert len(demo.snapshot("today", "all")["tools"]) == 5
    assert demo.request("/api/connections")["connections"]
    with pytest.raises(DesktopError, match="disabled"):
        demo.request("/api/connections", {"operation": "disable"})


def test_native_client_uses_loopback_and_disables_redirects_and_proxy_environment(
    tmp_path, monkeypatch
):
    import spend_app.native_desktop as desktop

    FakeHttpClient.instances.clear()
    FakeHttpClient.response = Response(payload={"total": {}, "tools": []})
    monkeypatch.setattr(desktop.httpx, "Client", FakeHttpClient)
    monkeypatch.setenv("BURNRATE_ACCESS_TOKEN", "local-secret")
    client = _client(tmp_path, port=17432)
    result = client.snapshot("all", "all")
    assert result["tools"] == []
    transport = FakeHttpClient.instances[-1]
    method, url, kwargs = transport.calls[-1]
    assert method == "GET"
    assert url.startswith("http://127.0.0.1:17432/api/spend/usage?")
    assert "period=all" in url and "machine=all" in url
    assert kwargs["headers"] == {
        "Origin": "http://127.0.0.1:17432",
        "X-BURNRATE-Request": "1",
        "Authorization": "Bearer synthetic-owner-session",
    }
    assert transport.options["trust_env"] is False
    assert transport.options["follow_redirects"] is False


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (Response(status=401, payload={}), "Error AUTH-107"),
        (Response(status=302, payload={}), "Error APP-901"),
        (Response(status=200, payload=[]), "Error APP-901"),
        (Response(status=200, invalid_json=True), "Error APP-901"),
        (Response(status=503, payload={"error": "maintenance"}), "Error APP-901"),
    ],
)
def test_native_client_reports_http_and_payload_failures(
    tmp_path, monkeypatch, response, message
):
    import spend_app.native_desktop as desktop

    FakeHttpClient.instances.clear()
    FakeHttpClient.response = response
    monkeypatch.setattr(desktop.httpx, "Client", FakeHttpClient)
    client = _client(tmp_path)
    with pytest.raises(DesktopError, match=message):
        client.snapshot("today", "all")


def test_native_client_rejects_non_api_paths_without_network(tmp_path, monkeypatch):
    import spend_app.native_desktop as desktop

    def unexpected(*args, **kwargs):
        raise AssertionError("HTTP client must not be created")

    monkeypatch.setattr(desktop.httpx, "Client", unexpected)
    with pytest.raises(ValueError, match="Only local BURNRATE API"):
        _client(tmp_path).request("https://example.invalid/api/spend/usage")


def test_native_client_renews_expired_local_recovery_session(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import spend_app.native_desktop as desktop
    from spend_app.api import create_app
    from spend_app.db import connect
    from spend_app.local_access import key_path

    monkeypatch.setenv("BURNRATE_ACCESS_TOKEN", "synthetic-local-recovery-authority")
    monkeypatch.delenv("BURNRATE_ALLOW_ADMIN_BEARER", raising=False)
    client = _client(tmp_path)
    app = create_app(client.settings, enable_scheduler=False)
    with TestClient(app, base_url=client.base_url) as application:
        calls = []

        class LocalClient:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, url, **kwargs):
                response = application.get(url, **kwargs)
                calls.append(("GET", response.status_code))
                return response

            def post(self, url, **kwargs):
                assert url.endswith("/api/auth/bootstrap")
                response = application.post(url, **kwargs)
                calls.append(("bootstrap", response.status_code))
                return response

        monkeypatch.setattr(desktop.httpx, "Client", lambda **kwargs: LocalClient())
        assert client.snapshot("today", "all")["tools"] == []
        with connect(client.settings.database_path) as db:
            db.execute("UPDATE owner_sessions SET expires_at='2000-01-01T00:00:00Z'")

        assert client.snapshot("today", "all")["tools"] == []
        assert calls == [
            ("bootstrap", 200),
            ("GET", 200),
            ("GET", 401),
            ("bootstrap", 200),
            ("GET", 200),
        ]
        with connect(client.settings.database_path) as db:
            assert db.execute("SELECT count(*) FROM owner_sessions").fetchone()[0] == 2
            db.execute("UPDATE owner_sessions SET expires_at='2000-01-01T00:00:00Z'")
        key_path(client.settings.database_path).write_text("0" * 64, encoding="ascii")

        calls.clear()
        with pytest.raises(DesktopError, match="Error AUTH-107"):
            client.snapshot("today", "all")
        assert calls == [("GET", 401), ("bootstrap", 401)]


def test_late_unauthorized_read_does_not_invalidate_renewed_session(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    import spend_app.native_desktop as desktop

    old_requests = Barrier(2)
    renewed_read = Event()
    bootstraps = []
    success = Response(payload={"total": {}, "tools": []})

    class ConcurrentClient(FakeHttpClient):
        def post(self, url, **kwargs):
            assert url.endswith("/api/auth/bootstrap")
            session = f"synthetic-owner-{len(bootstraps) + 1}"
            bootstraps.append(session)
            return Response(cookies={"burnrate_access": session})

        def get(self, url, *, headers):
            session = headers["Authorization"]
            if "period=today" in url:
                return success
            if session == "Bearer synthetic-owner-1":
                old_requests.wait(timeout=5)
                if "period=all" in url:
                    assert renewed_read.wait(timeout=5)
                return Response(status=401, payload={})
            assert session == "Bearer synthetic-owner-2"
            renewed_read.set()
            return success

    monkeypatch.setattr(desktop.httpx, "Client", ConcurrentClient)
    monkeypatch.setenv("BURNRATE_ACCESS_TOKEN", "synthetic-local-recovery-authority")
    client = _client(tmp_path)
    client.snapshot("today", "all")
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.snapshot, "week", "all")
        late = pool.submit(client.snapshot, "all", "all")
        assert first.result(timeout=10)["tools"] == []
        assert late.result(timeout=10)["tools"] == []

    assert bootstraps == ["synthetic-owner-1", "synthetic-owner-2"]


def test_native_client_does_not_replay_unauthorized_mutation(tmp_path, monkeypatch):
    import spend_app.native_desktop as desktop

    FakeHttpClient.instances.clear()
    monkeypatch.setattr(FakeHttpClient, "response", Response(status=401, payload={}))
    monkeypatch.setattr(desktop.httpx, "Client", FakeHttpClient)
    monkeypatch.setenv("BURNRATE_ACCESS_TOKEN", "synthetic-local-recovery-authority")
    client = _client(tmp_path)

    with pytest.raises(DesktopError, match="Error AUTH-107"):
        client.request("/api/auth/logout", {})

    requests = [
        (method, url.removeprefix(client.base_url))
        for method, url, _ in FakeHttpClient.instances[0].calls
    ]
    assert requests == [
        ("POST", "/api/auth/bootstrap"),
        ("POST", "/api/auth/logout"),
    ]


def test_native_usage_accepts_install_key_instead_of_machine_bearers(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import spend_app.native_desktop as desktop
    from spend_app.api import create_app
    from spend_app.db import initialize
    from spend_app.sync import register_machine

    monkeypatch.delenv("BURNRATE_ACCESS_TOKEN", raising=False)
    settings = make_settings(tmp_path / "machine-auth.db")
    initialize(settings.database_path)
    valid_token = register_machine(
        settings.database_path, name="Paired", os_name="test"
    )["token"]
    application = TestClient(create_app(settings, enable_scheduler=False))

    class LocalClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            return application.get(url, **kwargs)

        def post(self, url, **kwargs):
            return application.post(url, **kwargs)

    monkeypatch.setattr(desktop.httpx, "Client", lambda **kwargs: LocalClient())
    client = _client(tmp_path)
    try:
        denied = application.get("/api/spend/hud/usage", headers={"Authorization": "Bearer " + valid_token})
        assert denied.status_code == 401
        monkeypatch.setenv("BURNRATE_ACCESS_TOKEN", valid_token)
        assert client.snapshot("all", "all")["tools"] == []
    finally:
        application.close()


def test_service_health_refuses_another_process_without_spawning(tmp_path, monkeypatch):
    import spend_app.native_desktop as desktop

    FakeHttpClient.instances.clear()
    FakeHttpClient.response = Response(payload={"service": "other-app"})
    monkeypatch.setattr(desktop.httpx, "Client", FakeHttpClient)
    monkeypatch.setattr(
        desktop.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail(
            "must not spawn over a foreign local service"
        ),
    )
    with pytest.raises(DesktopError, match="Another service"):
        _client(tmp_path).ensure_service()
    request = FakeHttpClient.instances[0]
    assert request.calls[0][1] == "http://127.0.0.1:17331/healthz?supervisor=1"


def test_service_health_accepts_real_burnrate_supervisor_response(
    tmp_path, monkeypatch
):
    from fastapi.testclient import TestClient

    import spend_app.native_desktop as desktop
    from spend_app.api import create_app
    from spend_app.db import initialize

    settings = make_settings(tmp_path / "owned-service.db")
    initialize(settings.database_path)
    application = TestClient(create_app(settings, enable_scheduler=False))

    class LocalClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            return application.get(url, **kwargs)

    monkeypatch.setattr(desktop.httpx, "Client", lambda **kwargs: LocalClient())
    monkeypatch.setattr(
        desktop.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("healthy BURNRATE service must be reused"),
    )
    try:
        from spend_app.local_access import read_local_key

        probe = application.get("/healthz?supervisor=1", headers={
            "Authorization": "Bearer " + read_local_key(settings.database_path)
        })
        assert probe.status_code == 200
        assert probe.json()["protocolVersion"] == HUB_PROTOCOL_VERSION
        _client(tmp_path).ensure_service()
    finally:
        application.close()


class Label:
    def __init__(self):
        self.text = ""

    def configure(self, **kwargs):
        if "text" in kwargs:
            self.text = kwargs["text"]


class Tree:
    def __init__(self):
        self.rows = {}
        self.roots = []
        self.selected = ()
        self.next_id = 0

    def get_children(self, item=""):
        if item:
            return self.rows[item]["children"]
        return self.roots

    def item(self, item, option=None, **kwargs):
        row = self.rows[item]
        if kwargs:
            row.update(kwargs)
        return row.get(option) if option else row

    def delete(self, *items):
        for item in items:
            if item in self.roots:
                self.roots.remove(item)
            self.rows.pop(item, None)

    def insert(self, parent, _index, *, text, values, open=False, image=None, tags=()):
        self.next_id += 1
        key = str(self.next_id)
        self.rows[key] = {
            "parent": parent,
            "text": text,
            "values": values,
            "open": open,
            "children": [],
        }
        (self.rows[parent]["children"] if parent else self.roots).append(key)
        return key

    def selection(self):
        return self.selected

    def selection_set(self, item):
        self.selected = (item,)


class Picker:
    def configure(self, **kwargs):
        self.values = kwargs.get("values", [])


class StringVar:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def test_tk_close_preserves_shared_desktop_preferences(tmp_path):
    from types import SimpleNamespace

    from spend_app.native_prefs import store_for
    from spend_app.wealthfront_window import DesktopBridge

    preferences = tmp_path / "native-window.json"
    saved = {
        "period": "today",
        "topmost": False,
        "theme": "dark",
        "window": {"x": 10, "y": 20, "width": 480, "height": 700},
        "surface": "tab",
        "closeToTray": False,
        "lowQuotaAlerts": False,
        "futurePreference": {"enabled": True},
    }
    store = store_for(preferences)
    store.update(saved)
    app = UsageWindow.__new__(UsageWindow)
    app.preferences = preferences
    app.period = StringVar("week")
    app.topmost = StringVar(True)
    app.worker = SimpleNamespace(shutdown=lambda **kwargs: None)
    app.root = SimpleNamespace(destroy=lambda: None)

    app.close()

    assert store.read() == {**saved, "period": "week", "topmost": True}
    state = DesktopBridge(DemoClient(), preferences=preferences, demo=True).get_initial_state()
    assert state["theme"] == "dark"
    assert state["surface"] == "tab"
    assert state["lowQuotaAlerts"] is False


def test_usage_window_renders_local_totals_and_selected_reasoning_without_tk_root():
    app = object.__new__(UsageWindow)
    app.tree = Tree()
    app.items = {}
    app.machine_ids = {"All computers": "all"}
    app.selected_machine = "all"
    app.computer = StringVar("All computers")
    app.machine_picker = Picker()
    app.value = Label()
    app.count = Label()
    app.notice = Label()
    app.detail = Label()
    app.status = Label()
    app.live_status = Label()
    app.metric_labels = [Label() for _ in range(3)]
    app._tool_image = lambda key: ""
    app._fit_numeric_columns = lambda: None
    app.compact = False
    app.demo = False
    app.report = None
    tool = {
        "key": "codex",
        "name": "Codex",
        "tokens": 1_200_000,
        "valueUsd": 1.23,
        "complete": False,
        "events": 2,
        "unpricedEvents": 1,
        "input": 500,
        "cached": 200,
        "writes": 30,
        "output": 100,
        "reasoning": 40,
        "organization": False,
        "models": [
            {
                "key": "gpt-test",
                "name": "GPT Test",
                "tokens": 1_200_000,
                "valueUsd": 1.23,
                "complete": False,
                "input": 500,
                "cached": 200,
                "writes": 30,
                "output": 100,
                "reasoning": 40,
                "unpricedEvents": 1,
            }
        ],
    }
    report = {
        "total": {
            "valueUsd": 1.23,
            "complete": False,
            "events": 2,
            "tokens": 1_200_000,
        },
        "tools": [tool],
        "generatedAt": "2026-11-13T12:00:00Z",
        "machines": [{"id": "local", "name": "Desktop", "online": True}],
    }

    app.render(report)
    root = app.tree.get_children()[0]
    assert app.value.text == "≥$1.23"
    assert app.count.text == "Measured tokens, valued at API rates."
    assert [label.text for label in app.metric_labels] == ["1.20M", "1", "1"]
    assert "known subtotal" in app.notice.text
    assert "1 offline" not in app.status.text
    assert app.tree.rows[root]["text"] == "Codex"
    model = app.tree.get_children(root)[0]
    app.tree.selection_set(model)
    app.selection()
    assert "Reasoning within output 40" in app.detail.text
    assert "1 unpriced records" in app.detail.text
    assert "Desktop" in app.machine_ids


def _headless_window():
    app = object.__new__(UsageWindow)
    app.tree = Tree()
    app.items = {}
    app.machine_ids = {"All computers": "all"}
    app.selected_machine = "all"
    app.computer = StringVar("All computers")
    app.machine_picker = Picker()
    app.value = Label()
    app.count = Label()
    app.notice = Label()
    app.detail = Label()
    app.status = Label()
    app.live_status = Label()
    app.metric_labels = [Label() for _ in range(3)]
    app._tool_image = lambda key: ""
    app._fit_numeric_columns = lambda: None
    app.compact = False
    app.demo = False
    app.report = None
    return app


def test_selected_machine_id_survives_rename_removal_and_duplicate_labels():
    app = _headless_window()

    def report(machines):
        return {
            "total": {"valueUsd": 1.0, "complete": True, "events": 1, "tokens": 10},
            "tools": [],
            "generatedAt": "2026-11-13T12:00:00Z",
            "machines": machines,
        }

    app.selected_machine = "laptop-b"
    app.render(
        report(
            [
                {"id": "laptop-a", "name": "Laptop", "online": True},
                {"id": "laptop-b", "name": "Laptop", "online": True},
            ]
        )
    )
    assert app.computer.get() == "Laptop (laptop-b)"
    assert app.selected_machine == "laptop-b"

    app.render(
        report(
            [
                {"id": "laptop-a", "name": "Laptop", "online": True},
                {"id": "laptop-b", "name": "Work laptop", "online": True},
            ]
        )
    )
    assert app.computer.get() == "Work laptop"
    assert app.selected_machine == "laptop-b"

    app.render(report([{"id": "laptop-a", "name": "Laptop", "online": True}]))
    assert app.computer.get() == "Previously paired computer"
    assert app.selected_machine == "laptop-b"
    assert "no longer paired" in app.notice.text


def test_drain_isolates_closed_tk_dialog_and_schedules_next_poll():
    import queue
    from concurrent.futures import Future
    from types import SimpleNamespace

    class TclError(Exception):
        pass

    class Root:
        def __init__(self):
            self.scheduled = []

        def after(self, delay, callback):
            self.scheduled.append((delay, callback))

    app = object.__new__(UsageWindow)
    app.tk = SimpleNamespace(TclError=TclError)
    app.closed = False
    app.root = Root()
    app.messages = queue.Queue()
    failed = []
    future = Future()
    future.set_result({"ready": True})

    def closed_dialog(_result):
        raise TclError("settings dialog was destroyed before callback")

    app.messages.put((future, closed_dialog, lambda exc: failed.append(exc)))
    app._drain()
    assert failed == []
    assert len(app.root.scheduled) == 1
    assert app.root.scheduled[0][0] == 80
    assert app.root.scheduled[0][1].__self__ is app


def test_desktop_cli_check_only_and_demo_use_native_path_without_browser(
    tmp_path, monkeypatch, capsys
):
    import sys
    import types
    import webbrowser

    import spend_app.native_desktop as desktop
    from spend_app import cli

    settings = make_settings(tmp_path / "cli.db")
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    fake_tk = types.ModuleType("tkinter")
    fake_tk.TkVersion = 8.6
    fake_tk.ttk = object()
    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
    monkeypatch.setattr(sys, "argv", ["burnrate", "desktop", "--check-only"])
    assert cli._main() == 0
    assert '"interface": "native"' in capsys.readouterr().out

    calls = []
    monkeypatch.setattr(
        desktop,
        "main",
        lambda settings, **kwargs: calls.append((settings, kwargs)) or 0,
    )
    monkeypatch.setattr(
        webbrowser,
        "open",
        lambda *args, **kwargs: pytest.fail("native desktop must not launch a browser"),
    )
    monkeypatch.setattr(sys, "argv", ["burnrate", "desktop", "--demo", "--smoke-test"])
    assert cli._main() == 0
    assert calls == [(settings, {"demo": True, "port": None, "smoke_test": True})]


def test_source_mutation_retries_committed_connection_with_same_id_and_rotates_on_change(
    tmp_path,
):
    from fastapi.testclient import TestClient

    from spend_app.api import create_app
    from spend_app.db import initialize
    from spend_app.native_desktop import SourceMutation

    settings = make_settings(tmp_path / "source-retry.db")
    initialize(settings.database_path)
    server = TestClient(
        create_app(settings, enable_scheduler=False), base_url="http://127.0.0.1:17331"
    )
    from spend_app.local_access import read_local_key

    server.headers["Authorization"] = "Bearer " + read_local_key(settings.database_path)

    class CommitThenLoseFirstReply:
        def __init__(self):
            self.bodies = []

        def request(self, path, body=None):
            self.bodies.append(dict(body))
            response = server.post(
                path,
                json=body,
                headers={
                    "Origin": "http://127.0.0.1:17331",
                    "X-BURNRATE-Request": "1",
                },
            )
            assert response.status_code == 200, response.text
            if len(self.bodies) == 1:
                # The server has committed and stored its idempotency receipt,
                # but the desktop process never received the successful body.
                raise DesktopError("synthetic lost response")
            return response.json()

    transport = CommitThenLoseFirstReply()
    mutation = SourceMutation(transport)
    values = {
        "source": "codex_local",
        "operation": "disable",
        "revision": 0,
        "mode": "manual",
    }
    try:
        with pytest.raises(DesktopError, match="lost response"):
            mutation.send(values)
        retry_result = mutation.send(values)
        first_id, retry_id = [body["requestId"] for body in transport.bodies]
        assert first_id == retry_id == retry_result["requestId"]

        # A changed dialog value starts a distinct mutation with a fresh ID.
        changed_result = mutation.send(
            {**values, "revision": 1, "location": "changed path"}
        )
        changed_id = transport.bodies[2]["requestId"]
        assert changed_id != first_id
        assert changed_result["requestId"] == changed_id
    finally:
        server.close()


def test_usage_only_scheduler_keeps_collection_jobs_and_omits_dashboard_jobs(
    tmp_path, monkeypatch
):
    from spend_app import collector, scheduler
    from spend_app.pricing import PricingEngine

    settings = make_settings(tmp_path / "scheduler.db")
    monkeypatch.setenv("BURNRATE_USAGE_ONLY", "1")
    monkeypatch.setenv("BURNRATE_CENTRAL_SERVER", "0")
    monkeypatch.setattr(collector, "enabled", lambda: False)
    scheduled = scheduler.create_scheduler(
        settings, PricingEngine.load(settings.pricing_path)
    )
    job_ids = (
        {job.id for job in scheduled.get_jobs()}
        if hasattr(scheduled, "get_jobs")
        else set()
    )
    assert {"local-ingest", "provider-admin"} <= job_ids
    assert not {"subscriptions", "quota-poll", "activity"} & job_ids


def test_provider_logos_resolve_all_tools_and_admin_sources():
    from spend_app import native_theme as theme
    from spend_app.provider_logos import ICONS_1X, ICONS_2X, ICONS_15X, resolve_logo_key

    assert theme.BG == "#f5f5fa"
    assert theme.SURFACE == "#ffffff"
    assert theme.ACCENT == "#4840bb"

    expected = {
        "claude-code": "claude",
        "claude_local": "claude",
        "api:anthropic_admin": "anthropic",
        "codex": "codex",
        "api:openai_admin": "openai",
        "opencode": "opencode",
        "muse": "muse",
        "grok": "grok",
        "zcode": "zcode",
        "antigravity": "antigravity",
        "cursor": "cursor",
        "traycer": "traycer",
        "openrouter": "openrouter",
        "gemini": "gemini",
        "unrecognized-source": "custom",
    }
    for source_key, logo_key in expected.items():
        assert resolve_logo_key(source_key) == logo_key
        assert logo_key in ICONS_1X
        assert logo_key in ICONS_15X
        assert logo_key in ICONS_2X
        assert theme.tool_color(source_key).startswith("#")


def test_wealthfront_bridge_hub_account_sign_in_and_spoke_sync(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from fastapi.testclient import TestClient

    import spend_app.native_desktop as desktop
    from spend_app import sync
    from spend_app.api import create_app
    from spend_app.db import UsageEvent, connect, initialize, upsert_usage_event
    from spend_app.wealthfront_window import DesktopBridge, load_ui_html

    html = load_ui_html()
    assert "Hub account" in html
    assert "submitHubAccount" in html

    demo_bridge = DesktopBridge(DemoClient(), demo=True)
    assert demo_bridge.sign_in("u", "password123")["ok"] is False

    hub_settings = make_settings(tmp_path / "vps-hub.db")
    spoke_settings = make_settings(tmp_path / "new-pc.db")
    initialize(hub_settings.database_path)
    initialize(spoke_settings.database_path)

    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    with connect(spoke_settings.database_path) as connection:
        upsert_usage_event(
            connection,
            UsageEvent(
                source="codex_local",
                tool_key="codex",
                model_key="gpt-5.6-sol",
                occurred_at=now,
                session_id=None,
                project=None,
                input_tokens=1200,
                cached_input_tokens=0,
                cache_write_tokens=0,
                cache_write_1h_tokens=0,
                output_tokens=200,
                reasoning_tokens=0,
                cost_usd=0.0,
                computed_cost_usd=0.0,
                raw_id="spoke-evt-1",
                ingested_at=now,
                is_exact=True,
            ),
        )

    setup_proof = "synthetic-native-enrollment-proof"
    with monkeypatch.context() as hub_env:
        hub_env.setenv("BURNRATE_CENTRAL_SERVER", "1")
        hub_env.setenv("BURNRATE_SETUP_TOKEN", setup_proof)
        hub_client = TestClient(create_app(hub_settings, enable_scheduler=False))
    spoke_client = TestClient(
        create_app(spoke_settings, enable_scheduler=False),
        base_url="http://127.0.0.1:17331",
    )
    monkeypatch.setenv("BURNRATE_HUB_URL", "https://vps-hub.tailnet.ts.net:8449")
    monkeypatch.setitem(
        sync._HUB_TEST_CLIENTS, "https://vps-hub.tailnet.ts.net:8449", hub_client
    )

    class LoopbackTransport:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            return spoke_client.get(url, **kwargs)

        def post(self, url, **kwargs):
            return spoke_client.post(url, **kwargs)

    monkeypatch.setattr(desktop.httpx, "Client", lambda **kwargs: LoopbackTransport())
    native_client = NativeClient(spoke_settings, port=17331)
    bridge = DesktopBridge(native_client)
    bridge._service_ready = True

    try:
        missing = bridge.sign_in("owner@example.com", "")
        assert missing["ok"] is False

        reg_res = hub_client.post(
            "/api/account/register",
            headers={"X-BURNRATE-Request": "1"},
            json={
                "username": "owner@example.com",
                "password": "correct-horse-88",
                "computerName": "MyDesktop",
                "os": "win32",
                "setupToken": setup_proof,
            },
        )
        assert reg_res.status_code == 200, reg_res.text

        bad = bridge.sign_in(
            "owner@example.com",
            "wrong-password",
            "NewLaptop",
        )
        assert bad["ok"] is False
        assert bad["code"] == "AUTH-101" and bad["message"]

        good = bridge.sign_in(
            "owner@example.com",
            "correct-horse-88",
            "NewLaptop",
        )
        assert good["ok"] is True, good
        assert good["account"]["username"] == "owner@example.com"
        assert "serverUrl" not in good["account"]
        assert good["syncStarted"] is True

        settings_view = bridge.get_settings_data()
        assert settings_view["ok"] is True
        assert settings_view["setup"]["account"]["username"] == "owner@example.com"
        assert settings_view["setup"]["spokeConfig"]["enabled"] is True
        assert settings_view["setup"]["spokeConfig"]["hubConfigured"] is True
        assert "hubUrl" not in settings_view["setup"]["spokeConfig"]

        # Sign-in starts the first sync on a background thread; the hub only has this computer's
        # event once it finishes. Wait for it, and show the sync error if it failed.
        deadline = time.monotonic() + 30
        while (sync_state := bridge.get_settings_data()["syncState"])["status"] == "syncing":
            assert time.monotonic() < deadline, "the first sync did not finish within 30 s"
            time.sleep(0.05)
        assert sync_state["status"] == "ok", sync_state

        usage_view = bridge.fetch_usage("all", "all")
        assert usage_view["ok"] is True
        assert usage_view["report"]["scope"] == "all-computers"
        assert usage_view["report"]["total"]["events"] == 1
    finally:
        sync.clear_hub_proxy_cache()
        hub_client.close()
        spoke_client.close()


def test_wealthfront_merges_multi_accounts_balances_grok_and_remaining_windows(
    tmp_path,
):
    from spend_app.wealthfront_window import DesktopBridge

    prefs = tmp_path / "native-window.json"
    bridge = DesktopBridge(DemoClient(), preferences=prefs, demo=True)

    initial = bridge.fetch_usage("today", "all")
    assert initial["ok"] is True
    providers = {row["key"]: row for row in initial["report"]["providers"]}

    # Missing providers, balances, and multi-accounts are all present
    expected_keys = {
        "claude-code",
        "claude-code-work",
        "opencode-go",
        "opencode-go-2",
        "opencode",
        "grok",
        "openrouter",
        "deepseek",
        "codex",
        "muse",
    }
    assert expected_keys <= set(providers)

    # Multi-account tags distinguish accounts cleanly
    assert providers["claude-code"]["badge"] == "Primary"
    assert providers["claude-code-work"]["badge"] == "Work"
    assert providers["opencode-go"]["badge"] == "Primary"
    assert providers["opencode-go-2"]["badge"] == "Profile 2"
    assert providers["opencode"]["badge"] == "OpenCode"

    # Remaining-usage headline picks the tightest measured window
    assert providers["claude-code"]["remaining"]["kind"] == "quota"
    assert providers["claude-code"]["remaining"]["headline"] == "39% left"
    assert providers["claude-code"]["remaining"]["sub"] == "7d"
    assert providers["claude-code"]["burn"]["hasSession"] is True
    assert providers["claude-code"]["burn"]["sessionTokens"] > 0
    assert providers["claude-code"]["burn"]["dayTokens"] > 0
    assert providers["claude-code"]["burn"]["weekTokens"] > 0

    assert providers["opencode-go"]["remaining"]["headline"] == "20% left"
    assert providers["opencode-go"]["remaining"]["sub"] == "30d"
    assert len(providers["opencode-go"]["windows"]) == 3

    # Balance providers surface live prepaid credit balances
    assert providers["openrouter"]["remaining"]["kind"] == "balance"
    assert providers["openrouter"]["fundsRemainingUsd"] == pytest.approx(23.40)
    assert providers["deepseek"]["remaining"]["kind"] == "balance"
    assert providers["deepseek"]["fundsRemainingUsd"] == pytest.approx(54.82)

    # Custom drag-and-drop ordering + window opacity preferences persist
    saved_order = bridge.save_provider_order(["deepseek", "grok", "claude-code-work"])
    assert saved_order["ok"] is True
    reordered = bridge.fetch_usage("today", "all")["report"]["providers"]
    assert [row["key"] for row in reordered[:3]] == [
        "deepseek",
        "grok",
        "claude-code-work",
    ]

    fade_res = bridge.set_auto_fade(False)
    opacity_res = bridge.set_idle_opacity(0.55)
    assert fade_res["autoFade"] is False
    assert opacity_res["idleOpacity"] == pytest.approx(0.55)

    reloaded = DesktopBridge(DemoClient(), preferences=prefs, demo=True)
    prefs_payload = reloaded.get_initial_state()
    assert prefs_payload["autoFade"] is False
    assert prefs_payload["idleOpacity"] == pytest.approx(0.55)
    assert prefs_payload["providerOrder"][:3] == [
        "deepseek",
        "grok",
        "claude-code-work",
    ]


def test_wealthfront_distinguishes_missing_and_zero_window_tokens():
    from spend_app.wealthfront_window import merge_provider_entries

    hud = {"capacity": [{"providerKey": "claude-code", "rows": [
        {"limitKey": "5h", "label": "5-hour window", "unavailable": True},
        {"limitKey": "weekly", "label": "Weekly window", "pct": 20},
    ]}]}
    today = {"tools": [{"key": "claude-code", "tokens": 800}]}
    week = {"tools": [{"key": "claude-code", "tokens": 1200}]}
    windows = {"windowTokens": {"claude-code": {
        "weekly": {"tokens": 0, "today": {"tokens": 800}},
    }}}

    row = merge_provider_entries(today, hud, windows, today, week)[0]
    assert row["burn"]["dayTokens"] == 800
    assert row["burn"]["sessionTokens"] is None
    # A reset can make the current weekly window smaller than today's total.
    assert row["burn"]["weekTokens"] == 0
    assert row["burn"]["weekBasis"] == "window"

    windows["windowTokens"]["claude-code"]["5h"] = {"tokens": 0}
    assert merge_provider_entries(today, hud, windows, today, week)[0]["burn"]["sessionTokens"] == 0

    missing = merge_provider_entries({"tools": []}, hud, {}, None, None)[0]["burn"]
    assert missing["dayTokens"] is None
    assert missing["sessionTokens"] is None
    assert missing["weekTokens"] is None

    rolling = merge_provider_entries(today, hud, {}, today, week)[0]["burn"]
    assert rolling["weekTokens"] == 1200
    assert rolling["weekBasis"] == "rolling"


def test_wealthfront_today_is_measured_zero_with_week_fallback_and_quota_note():
    from spend_app.wealthfront_window import merge_provider_entries

    reason = (
        "Antigravity is running but its quota lookup failed (RuntimeError). "
        "It may still be starting."
    )
    hud = {"capacity": [{"providerKey": "antigravity", "rows": [
        {"limitKey": "gemini-5h", "unit": "unavailable",
         "label": f"Antigravity Gemini models · Five-hour remaining — {reason}"},
        {"limitKey": "gemini-weekly", "unit": "unavailable",
         "label": f"Antigravity Gemini models · Weekly remaining — {reason}"},
    ]}]}
    today = {"period": "today", "tools": []}
    week = {"period": "week", "tools": [{
        "key": "antigravity", "name": "Antigravity", "tokens": 1200,
        "valueUsd": 3.5, "events": 4, "complete": True,
        "input": 900, "cached": 100, "writes": 0, "output": 200,
        "reasoning": None,
        "models": [{"key": "antigravity:gemini-4-neon", "name": "Gemini 4 Neon",
                    "tokens": 1200, "valueUsd": 3.5, "events": 4}],
    }]}
    row = merge_provider_entries(today, hud, {"windowTokens": {}}, today, week)[0]
    assert row["burn"]["dayTokens"] == 0
    assert row["burn"]["weekTokens"] == 1200
    assert row["models"] == []
    assert row["fallbackPeriod"] == "Last 7 days"
    assert [m["tokens"] for m in row["fallbackModels"]] == [1200]
    assert row["windows"] == []
    # Legacy stored failure labels collapse to the plain transient note.
    assert row["quotaNote"] == "Antigravity quota is temporarily unavailable."
    assert "RuntimeError" not in row["quotaNote"]
    assert row["urgency"]["level"] == "idle"


def test_wealthfront_qoder_credits_come_from_the_pack_rate_only():
    from spend_app.wealthfront_window import merge_provider_entries

    def tool(key, tokens, value):
        return {"key": key, "name": key, "tokens": tokens, "valueUsd": value,
                "events": 3, "complete": True, "input": tokens, "cached": 0,
                "writes": 0, "output": 0, "reasoning": None,
                "models": [{"key": f"{key}:m", "name": "M", "tokens": tokens,
                            "valueUsd": value, "events": 3}]}

    today = {"period": "today", "tools": []}
    week = {"period": "week", "tools": [
        tool("qoder", 0, 1412 * 20 / 1500),
        tool("copilot", 0, 2.0),
    ]}
    rows = {p["key"]: p for p in merge_provider_entries(
        today, {"capacity": []}, {}, today, week)}
    qoder = rows["qoder"]
    assert qoder["burn"]["creditMetered"] is True
    assert qoder["burn"]["dayCredits"] == 0.0
    assert qoder["burn"]["weekCredits"] == pytest.approx(1412.0)
    assert qoder["fallbackModels"][0]["credits"] == pytest.approx(1412.0)
    # A zero-token day on a token-metered tool never becomes credits.
    copilot = rows["copilot"]
    assert "creditMetered" not in copilot["burn"]
    assert "credits" not in copilot["fallbackModels"][0]

    # Token-bearing Qoder rows are priced normally, not converted.
    today_tokens = {"period": "today", "tools": [tool("qoder", 5000, 1.0)]}
    week_tokens = {"period": "week", "tools": [tool("qoder", 5000, 1.0)]}
    (token_row,) = merge_provider_entries(
        today_tokens, {"capacity": []}, {}, today_tokens, week_tokens)
    assert "creditMetered" not in token_row["burn"]
    assert "credits" not in token_row["models"][0]


def _burn_tool(key, tokens, value=1.2, events=115):
    return {"key": key, "name": key, "tokens": tokens, "valueUsd": value,
            "events": events, "complete": True, "input": tokens, "cached": 0,
            "writes": 0, "output": 0, "reasoning": None,
            "models": [{"key": f"{key}:m", "name": "M", "tokens": tokens,
                        "valueUsd": value, "events": events}]}


def test_wealthfront_day_zero_requires_today_report():
    """(a) Week fetched, today never fetched: today stays no reading."""
    from spend_app.wealthfront_window import merge_provider_entries

    week = {"period": "week", "tools": [
        {"key": "minimax", "tokens": 15576091, "events": 115, "valueUsd": 1.2,
         "models": [{"key": "minimax:minimax-m4", "tokens": 14438251, "valueUsd": 1.0}]},
        _burn_tool("qoder", 0, 1412 * 20 / 1500, events=2400),
    ]}
    rows = {p["key"]: p for p in merge_provider_entries(
        week, today_report=None, week_report=week)}
    assert rows["minimax"]["burn"]["dayTokens"] is None
    assert rows["minimax"]["burn"]["weekTokens"] == 15576091
    assert rows["qoder"]["burn"]["dayTokens"] is None
    assert "dayCredits" not in rows["qoder"]["burn"]
    assert rows["qoder"]["burn"]["weekCredits"] == pytest.approx(1412.0)

    # The quota-card path agrees (openrouter balance card, week only).
    hud = {"capacity": [{"providerKey": "openrouter", "providerName": "OpenRouter",
                         "plan": "PAYG", "isPayg": True, "fundsRemainingUsd": 23.06,
                         "rows": [{"limitKey": "balance", "label": "Balance",
                                   "unit": "usd", "used": 23.06}]}]}
    week_router = {"period": "week", "tools": [_burn_tool("openrouter", 306156474, 2.9)]}
    (row,) = merge_provider_entries(
        week_router, hud, {}, None, week_router)
    assert row["burn"]["dayTokens"] is None
    assert row["burn"]["weekTokens"] == 306156474


def test_wealthfront_week_zero_requires_week_report():
    """(b) Today fetched, week never fetched: the week stays no reading."""
    from spend_app.wealthfront_window import merge_provider_entries

    today = {"period": "today", "tools": [
        _burn_tool("minimax", 900, events=3),
        _burn_tool("qoder", 0, 1412 * 20 / 1500, events=2400),
    ]}
    rows = {p["key"]: p for p in merge_provider_entries(
        today, today_report=today, week_report=None)}
    assert rows["minimax"]["burn"]["dayTokens"] == 900
    assert rows["minimax"]["burn"]["weekTokens"] is None
    assert rows["minimax"]["burn"]["weekBasis"] is None
    assert "weekCredits" not in rows["qoder"]["burn"]
    assert rows["qoder"]["burn"]["weekTokens"] is None
    assert rows["qoder"]["burn"]["dayCredits"] == pytest.approx(1412.0)

    hud = {"capacity": [{"providerKey": "openrouter", "providerName": "OpenRouter",
                         "plan": "PAYG", "isPayg": True, "fundsRemainingUsd": 23.06,
                         "rows": [{"limitKey": "balance", "label": "Balance",
                                   "unit": "usd", "used": 23.06}]}]}
    today_router = {"period": "today", "tools": [_burn_tool("openrouter", 5000, events=3)]}
    (row,) = merge_provider_entries(today_router, hud, {}, today_router, None)
    assert row["burn"]["dayTokens"] == 5000
    assert row["burn"]["weekTokens"] is None


def test_wealthfront_measured_zero_still_counts_when_both_reports_fetched():
    """(c) Both reports fetched: absence is still a measured zero."""
    from spend_app.wealthfront_window import merge_provider_entries

    today = {"period": "today", "tools": []}
    week = {"period": "week", "tools": [_burn_tool("minimax", 15576091)]}
    (row,) = merge_provider_entries(today, today_report=today, week_report=week)
    assert row["burn"]["dayTokens"] == 0
    assert row["burn"]["weekTokens"] == 15576091
    assert row["fallbackModels"]

    today_used = {"period": "today", "tools": [_burn_tool("minimax", 900, events=3)]}
    week_empty = {"period": "week", "tools": []}
    (row,) = merge_provider_entries(today_used, today_report=today_used, week_report=week_empty)
    assert row["burn"]["dayTokens"] == 900
    assert row["burn"]["weekTokens"] == 0
    assert row["burn"]["weekBasis"] == "rolling"
    assert "fallbackModels" not in row


@pytest.mark.parametrize(("label", "expected"), [
    ("Antigravity Gemini models · Five-hour remaining", "Gemini · Five-hour"),
    ("Antigravity Gemini models · Weekly remaining", "Gemini · Weekly"),
    ("Antigravity Claude/GPT models · Five-hour remaining", "Claude / GPT · Five-hour"),
    ("Antigravity Claude/GPT models · Weekly remaining", "Claude / GPT · Weekly"),
])
def test_antigravity_window_labels_do_not_repeat_the_provider(label, expected):
    from spend_app.wealthfront_window import _clean_window_label

    assert _clean_window_label(label, "5h") == (expected, "")


def test_pin_preserves_the_independent_fade_preference(tmp_path, monkeypatch):
    from spend_app import wealthfront_window

    monkeypatch.setattr(
        wealthfront_window, "_set_window_topmost",
        lambda window, _hwnd_getter, enabled: setattr(window, "on_top", enabled),
    )
    DesktopBridge = wealthfront_window.DesktopBridge

    class Window:
        on_top = False

    prefs = tmp_path / "native-window.json"
    bridge = DesktopBridge(DemoClient(), preferences=prefs, demo=True)
    window = Window()
    bridge._attach(window, lambda: 0)
    bridge.set_idle_opacity(0.70)

    assert bridge.opacity_state()[0] is True
    assert bridge.set_topmost(True)["ok"] is True
    assert window.on_top is True
    assert bridge.opacity_state() == (True, 0.70, False)
    assert bridge.get_initial_state()["autoFade"] is True
    reloaded = DesktopBridge(DemoClient(), preferences=prefs, demo=True)
    assert reloaded.get_initial_state()["topmost"] is True
    assert reloaded.opacity_state() == (True, 0.70, False)

    bridge.set_auto_fade(False)
    assert bridge.opacity_state()[0] is False
    bridge.set_auto_fade(True)

    assert bridge.set_topmost(False)["ok"] is True
    assert window.on_top is False
    assert bridge.opacity_state()[0] is True

    class RejectedWindow:
        @property
        def on_top(self):
            return False

        @on_top.setter
        def on_top(self, value):
            raise RuntimeError("window refused pin")

    bridge._attach(RejectedWindow(), lambda: 0)
    assert bridge.set_topmost(True)["ok"] is False
    assert bridge.get_initial_state()["topmost"] is False
    assert bridge.opacity_state()[0] is True


def test_native_service_spawn_enables_quota_and_balance_polling_by_default(
    tmp_path, monkeypatch
):
    import httpx

    import spend_app.native_desktop as desktop

    monkeypatch.delenv("BURNRATE_USAGE_ONLY", raising=False)
    spawned_envs: list[dict[str, str]] = []
    probe_calls = {"count": 0}

    class ProbeTransport:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            probe_calls["count"] += 1
            if probe_calls["count"] == 1:
                raise httpx.ConnectError("not running yet")
            return Response(
                status=200,
                payload={
                    "application": "burnrate",
                    "status": "ok",
                    "pid": 4321,
                    "protocolVersion": HUB_PROTOCOL_VERSION,
                },
            )

    class DummyProc:
        def poll(self):
            return None

    def fake_popen(cmd, **kwargs):
        spawned_envs.append(dict(kwargs.get("env") or {}))
        return DummyProc()

    monkeypatch.setattr(desktop.httpx, "Client", lambda **kwargs: ProbeTransport())
    monkeypatch.setattr(desktop.subprocess, "Popen", fake_popen)

    _client(tmp_path).ensure_service()
    assert len(spawned_envs) == 1
    assert "BURNRATE_USAGE_ONLY" not in spawned_envs[0]


@pytest.mark.parametrize(
    "probe_payload",
    [
        {"application": "burnrate", "status": "ok", "pid": 4321},
        {"application": "burnrate", "status": "ok", "pid": 4321, "protocolVersion": 1},
    ],
)
def test_service_health_refuses_missing_or_older_protocol_version_without_spawning(
    tmp_path, monkeypatch, probe_payload
):
    import spend_app.native_desktop as desktop

    FakeHttpClient.instances.clear()
    FakeHttpClient.response = Response(status=200, payload=probe_payload)
    monkeypatch.setattr(desktop.httpx, "Client", FakeHttpClient)
    monkeypatch.setattr(
        desktop.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("must not spawn over an older listener"),
    )

    with pytest.raises(DesktopError) as exc_info:
        _client(tmp_path).ensure_service()
    assert exc_info.value.code == "APP-901"


def test_service_health_refuses_newer_protocol_version_without_spawning(
    tmp_path, monkeypatch
):
    import spend_app.native_desktop as desktop

    FakeHttpClient.instances.clear()
    FakeHttpClient.response = Response(
        status=200,
        payload={
            "application": "burnrate",
            "status": "ok",
            "pid": 4321,
            "protocolVersion": HUB_PROTOCOL_VERSION + 1,
        },
    )
    monkeypatch.setattr(desktop.httpx, "Client", FakeHttpClient)
    monkeypatch.setattr(
        desktop.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("must not spawn over a newer listener"),
    )

    with pytest.raises(DesktopError) as exc_info:
        _client(tmp_path).ensure_service()
    assert exc_info.value.code == "APP-902"
    assert exc_info.value.status_code == 426


def test_service_health_accepts_matching_protocol_version_mock_without_spawning(
    tmp_path, monkeypatch
):
    import spend_app.native_desktop as desktop

    FakeHttpClient.instances.clear()
    FakeHttpClient.response = Response(
        status=200,
        payload={
            "application": "burnrate",
            "status": "ok",
            "pid": 4321,
            "protocolVersion": HUB_PROTOCOL_VERSION,
        },
    )
    monkeypatch.setattr(desktop.httpx, "Client", FakeHttpClient)
    monkeypatch.setattr(
        desktop.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("matching service must be reused"),
    )

    _client(tmp_path).ensure_service()
