"""Connection units: fake persistence, filesystem, vault, HTTP and collectors only."""
import asyncio
import copy
import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from spend_app import connections as c
from spend_app.connection_api import payload, trusted
from spend_app.connection_paths import Inspector, LocationError, identity, normalize
from spend_app.connection_secrets import Vault, test_provider as probe_provider
from spend_app.providers import REGISTRY


class MemoryStore:
    def __init__(self):
        self.raw = json.dumps(c.empty_state())
        self.fail = False

    def read(self):
        return c.decode(self.raw)

    @contextmanager
    def transaction(self):
        from spend_app import profile_store

        state = self.read()
        initial_bindings = copy.deepcopy(state["bindings"])
        yield state
        if self.fail:
            raise OSError("storage failed")
        persisted = profile_store.sync_bindings_view(state, initial_bindings)
        self.raw = profile_store.encode(persisted)


class FakeInspector:
    def __init__(self):
        self.calls = []
        self.usable = False
        self.fail = False

    def normalize(self, raw, meta):
        if self.fail or not raw:
            raise LocationError("Missing location")
        return raw

    def inspect(self, source, path, meta):
        self.calls.append((source, path))
        return {"state": "readable", "usableSample": self.usable, "detail": "Readable sample"}


class FakeVault:
    def __init__(self):
        self.values = {}
        self.enabled = True
        self.fail_delete = False

    def available(self):
        return self.enabled

    def put(self, secret, ref=None):
        ref = ref or "burnrate-" + uuid4().hex
        self.values[ref] = secret
        return ref

    def get(self, ref):
        return self.values[ref]

    def delete(self, ref):
        if self.fail_delete:
            raise OSError()
        self.values.pop(ref, None)


@pytest.fixture
def service(monkeypatch):
    for name in ("OPENAI_ADMIN_KEY", "ANTHROPIC_ADMIN_KEY", "CURSOR_API_KEY", "CURSOR_IMPORT_PATH", "OPENROUTER_MANAGEMENT_KEY", "DEEPSEEK_BALANCE_KEY"):
        monkeypatch.delenv(name, raising=False)
    settings = SimpleNamespace(database_path=Path("C:/fake/burnrate.db"), openai_admin_key=None, anthropic_admin_key=None)
    return c.Service(settings, MemoryStore(), FakeInspector(), FakeVault(), Mock())


def body(source="codex_local", revision=0, operation="connect", **kwargs):
    return {"source": source, "revision": revision, "operation": operation, "location": "C:/fake/sessions", "requestId": str(uuid4()), **kwargs}


def test_save_reconstruct_disable_and_reconnect(service):
    first = service.mutate(body())
    assert first["connection"]["state"] == "awaiting_ingest"
    reconstructed = c.Service(service.settings, service.store, service.inspector, service.vault, service.probe)
    assert reconstructed.store.read()["bindings"]["codex_local"]["location"] == "C:/fake/sessions"
    reconstructed.mutate(body(revision=1, operation="disable"))
    assert not c.eligible(REGISTRY.get("codex_local"), service.store.read())
    service.discover()
    assert not c.eligible(REGISTRY.get("codex_local"), service.store.read())
    reconstructed.mutate(body(revision=2, operation="reconnect"))
    assert c.eligible(REGISTRY.get("codex_local"), service.store.read())


def test_retry_idempotency_and_conflicts(service):
    request = body()
    result = service.mutate(request)
    assert service.mutate(request) == result
    assert len(service.inspector.calls) == 1
    with pytest.raises(c.Conflict):
        service.mutate({**request, "location": "C:/other"})
    with pytest.raises(c.Conflict):
        service.mutate(body())


def test_failed_replacement_preserves_binding(service):
    service.mutate(body())
    before = service.store.raw
    service.inspector.fail = True
    with pytest.raises(LocationError):
        service.mutate(body(revision=1, location="C:/missing"))
    assert service.store.raw == before


def test_old_completion_and_empty_unpriced_states(service):
    service.mutate(body())
    service.completion("codex_local", 1, {"status": "partial", "eventsSeen": 2})
    assert service.store.read()["bindings"]["codex_local"]["state"] == "receiving_usage"
    service.mutate(body(revision=1, location="C:/fake/new"))
    service.completion("codex_local", 1, {"status": "success", "eventsSeen": 5})
    record = service.store.read()["bindings"]["codex_local"]
    assert record["lastImport"] is None
    assert record["state"] == "awaiting_ingest"
    service.completion("codex_local", 2, {"status": "success", "eventsSeen": 0})
    assert service.store.read()["bindings"]["codex_local"]["state"] == "waiting_activity"


def test_discovery_bounded_catalog_ambiguity_and_no_secret_reads(service):
    service.mutate(body(location="C:/different"))
    service.vault.get = Mock(side_effect=AssertionError("secret read"))
    result = service.discover()
    codex = next(row for row in result["connections"] if row["source"] == "codex_local")
    assert len(codex["candidates"]) == 2
    assert all(row["kind"] != "api" for row in result["connections"])
    assert len(result["connections"]) == 10
    service.probe.assert_not_called()
    service.inspector.fail = True
    assert all(candidate["state"] == "needs_attention" for row in service.discover()["connections"] for candidate in row["candidates"])


def test_external_credentials_are_not_returned_or_modified(service, monkeypatch):
    monkeypatch.setenv("OPENAI_ADMIN_KEY", "external-secret")
    status = service.list()
    assert "external-secret" not in json.dumps(status)
    assert next(row for row in status["connections"] if row["source"] == "openai_admin")["externallyManaged"]
    with pytest.raises(c.Conflict):
        service.mutate(body("openai_admin", secret="other"))
    assert service.vault.values == {}


def test_api_reference_and_cleanup_and_no_auto_borrowing(service):
    request = body("openai_admin", location="", mode="api", secret="test-key")
    result = service.mutate(request)
    assert "test-key" not in service.store.raw
    assert "credentialRef" not in json.dumps(result)
    service.probe.assert_called_once_with("openai_admin", "test-key")
    assert service.mutate(request) == result
    service.mutate(body("openai_admin", revision=1, operation="disable"))
    assert not service.vault.values
    for source in ("claude_oauth_usage", "zai_quota_endpoint"):
        with pytest.raises(LocationError):
            service.mutate(body(source))


def test_vault_unavailable_and_failed_commit_cleanup(service):
    service.vault.enabled = False
    with pytest.raises(LocationError):
        service.mutate(body("openai_admin", secret="key"))
    service.mutate(body())  # local setup remains usable
    service.vault.enabled = True
    service.store.fail = True
    with pytest.raises(OSError):
        service.mutate(body("openai_admin", secret="key"))
    assert not service.vault.values
    assert "openai_admin" not in service.store.read()["bindings"]


def test_dispatch_root_change_disable_and_unrelated_source(service, monkeypatch):
    monkeypatch.setattr(c, "Service", lambda settings: service)
    monkeypatch.setattr(Path, "is_dir", lambda path: True)
    codex = REGISTRY.get("codex_local")
    service.mutate(body(location="C:/fake/B"))
    _, binding, kwargs = c.managed_job(service.settings, object(), codex)
    assert str(kwargs["session_glob"]).replace("\\", "/") == "C:/fake/B/**/*.jsonl"
    service.mutate(body(revision=1, operation="disable"))
    assert c.managed_job(service.settings, object(), codex)[2] is None
    assert c.managed_job(service.settings, object(), REGISTRY.get("claude_local"))[2] is not None


def test_experimental_gate_legacy_and_managed(service):
    default_on = REGISTRY.get("grok_local")
    assert c.eligible(default_on, service.store.read())
    spec = REGISTRY.get("deepseek")
    assert not c.eligible(spec, service.store.read())
    with service.store.transaction() as state:
        state["legacy"].append(spec.key)
    assert c.eligible(spec, service.store.read())
    service.mutate(body(spec.key, operation="disable"))
    assert not c.eligible(spec, service.store.read())
    assert c.eligible(default_on, service.store.read())
    assert not c.eligible(spec, service.store.read())


@pytest.mark.parametrize("path", ["https://host/data", r"\\host\data", r"\\?\C:\data", "C:/fakepath/file.jsonl", "C:/data/*.jsonl", "$(whoami)", "C:/file:stream", "relative", "C:/a\x00b"])
def test_invalid_paths_without_filesystem_access(path):
    with patch.object(Path, "resolve", side_effect=AssertionError("filesystem")):
        with pytest.raises(LocationError):
            normalize(path, REGISTRY.get("codex_local").connection)


@pytest.mark.skipif(os.name != "nt", reason="Windows path semantics")
def test_home_normalization_unicode_spaces_and_identity():
    with patch.object(Path, "resolve", lambda self, **kw: self), patch.object(Path, "is_dir", return_value=True), patch.object(Path, "is_file", return_value=False):
        path = normalize("C:/Users/名前 With Space/.codex", REGISTRY.get("codex_local").connection)
        assert path.replace("\\", "/").endswith("/.codex")
        assert identity("C:/Users/NAME") == identity("c:/users/name")


@pytest.mark.skipif(os.name != "nt", reason="Windows path semantics")
def test_permission_failure_is_friendly():
    with patch.object(Path, "resolve", side_effect=PermissionError("private path")):
        with pytest.raises(LocationError, match="Permission denied"):
            normalize("C:/fake/sessions", REGISTRY.get("codex_local").connection)


def request(origin="http://127.0.0.1:3060", host="127.0.0.1:3060", data=b"{}", **headers):
    async def stream():
        yield data
    return SimpleNamespace(headers={"host": host, "origin": origin, "content-type": "application/json", "x-burnrate-request": "1", **headers}, url=SimpleNamespace(scheme="http"), stream=stream)


def test_cross_origin_and_payload_guards():
    assert trusted(request())
    assert not trusted(request(origin="http://evil.test"))
    assert not trusted(request(host="evil.test", origin="http://evil.test"))
    assert not trusted(request(origin="http://127.0.0.1:3060/path"))
    with pytest.raises(PermissionError):
        asyncio.run(payload(request(**{"x-burnrate-request": "0"})))
    with pytest.raises(LocationError):
        asyncio.run(payload(request(data=b" " * 16385)))
    assert asyncio.run(payload(request())) == {}


@pytest.mark.parametrize("status,reason", [(401, "Key rejected"), (403, "Key rejected"), (429, "rate limited"), (500, "unavailable")])
def test_provider_test_single_request_redacted(status, reason, monkeypatch):
    response = Mock(status_code=status)
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    client = Mock()
    client.stream.return_value = response
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("spend_app.connection_secrets.httpx.Client", Mock(return_value=client))
    with pytest.raises(LocationError, match=reason):
        probe_provider("openai_admin", "test-secret")
    assert client.stream.call_count == 1
    assert client.stream.call_args.args[1] == "https://api.openai.com/v1/organization/usage/completions"


def test_production_store_transaction_uses_versioned_json_without_database():
    db = Mock()
    db.execute.return_value.fetchone.return_value = None
    @contextmanager
    def fake_connect(path):
        yield db
    with patch.object(c, "connect", fake_connect):
        store = c.Store("fake")
        with store.transaction() as state:
            state["bindings"]["codex_local"] = {"revision": 1, "enabled": True}
        calls = db.execute.call_args_list
        assert calls[0].args == ("BEGIN IMMEDIATE",)
        serialized = calls[-1].args[1][1]
        assert c.decode(serialized)["bindings"]["codex_local"]["revision"] == 1


@pytest.mark.parametrize("source,data,usable", [
    ("codex_local", b'{"type":"event_msg","payload":{"type":"token_count"}}\n', True),
    ("codex_local", b'{"type":"session_meta"}\n', False),
    ("claude_local", b'{"type":"assistant","message":[]}\n', False),
    ("claude_local", b'{"type":"assistant","message":{"usage":{"input_tokens":2}}}\n', True),
    ("grok_local", b'{"msg":"started","sid":"x"}\n', False),
])
def test_metadata_sample_never_returns_content(source, data, usable, monkeypatch):
    import io
    from spend_app import connection_paths as paths
    monkeypatch.setattr(paths, "source_files", lambda *args, **kwargs: iter([Path("C:/fake/sample.jsonl")]))
    monkeypatch.setattr(Path, "is_dir", lambda path: False)
    monkeypatch.setattr(Path, "open", lambda *args, **kwargs: io.BytesIO(data))
    result = Inspector().inspect(source, "C:/fake", REGISTRY.get(source).connection)
    assert result["usableSample"] is usable
    assert set(result) == {"state", "usableSample", "detail", "patterns"}


def test_malformed_metadata_is_not_verified(monkeypatch):
    import io
    from spend_app import connection_paths as paths
    monkeypatch.setattr(paths, "source_files", lambda *args, **kwargs: iter([Path("C:/fake/sample.jsonl")]))
    monkeypatch.setattr(Path, "open", lambda *args, **kwargs: io.BytesIO(b'{"secret":"not a transcript"}\n'))
    with pytest.raises(LocationError, match="not a supported"):
        Inspector().inspect("codex_local", "C:/fake", REGISTRY.get("codex_local").connection)


@pytest.mark.skipif(os.name != "nt", reason="Windows path semantics")
def test_schema_validation_uses_readonly_metadata_query(monkeypatch):
    from spend_app import connection_paths as paths
    meta = REGISTRY.get("opencode_local").connection
    monkeypatch.setattr(paths, "source_files", lambda *args, **kwargs: iter([Path("C:/fake/source.db")]))
    db = Mock()
    db.__enter__ = Mock(return_value=db)
    db.__exit__ = Mock(return_value=False)
    valid = True
    def execute(sql, *args):
        if "table_info" in sql:
            return [(i, name) for i, name in enumerate(meta.columns)] if valid and '"session"' in sql else []
        return Mock(fetchone=lambda: None)
    db.execute.side_effect = execute
    connector = Mock(return_value=db)
    monkeypatch.setattr(paths.sqlite3, "connect", connector)
    assert Inspector().inspect("opencode_local", "C:/fake", meta)["usableSample"] is False
    assert "mode=ro" in connector.call_args.args[0]
    assert "query_only" in db.execute.call_args_list[0].args[0]
    valid = False
    with pytest.raises(LocationError, match="incompatible"):
        Inspector().inspect("opencode_local", "C:/fake", meta)


def test_discovery_walk_is_bounded_and_skips_links(monkeypatch):
    from spend_app import connection_paths as paths
    monkeypatch.setattr(paths, "confined", lambda path, root=None: Path(path))
    monkeypatch.setattr(Path, "is_file", lambda path: False)
    link = SimpleNamespace(is_symlink=lambda: True)
    class Entries:
        def __enter__(self):
            return iter([link] * 257)
        def __exit__(self, *args):
            pass
    scanner = Mock(return_value=Entries())
    monkeypatch.setattr(paths.os, "scandir", scanner)
    with pytest.raises(LocationError, match="limit reached"):
        list(paths.source_files("C:/fake", "**/*.jsonl", budget=256))
    assert scanner.call_count == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows path semantics")
def test_source_walk_retries_a_windows_path_at_the_max_path_limit(monkeypatch, tmp_path):
    from spend_app import connection_paths as paths

    root = tmp_path / "projects"
    store = root / "demo" / "sdk-agent-store" / "store"
    store.mkdir(parents=True)
    (store / "index.db").write_bytes(b"")
    deep = store / "agents" / ("a" * 40)
    deep.mkdir(parents=True)
    monkeypatch.setattr(paths, "confined", lambda path, root=None: Path(path))
    real_scandir = os.scandir
    calls = []

    def scanner(path):
        text = os.fspath(path)
        calls.append(text)
        if text.endswith("a" * 40) and not text.startswith("\\\\?\\"):
            error = FileNotFoundError(3, "The system cannot find the path specified", text)
            error.winerror = 3
            raise error
        return real_scandir(path)

    monkeypatch.setattr(paths.os, "scandir", scanner)
    found = list(paths.source_files(root, "**/sdk-agent-store/*/index.db"))
    assert [path.name for path in found] == ["index.db"]
    assert any(call.startswith("\\\\?\\") and call.endswith("a" * 40) for call in calls)


def test_source_walk_reads_a_file_past_the_windows_max_path(tmp_path):
    if os.name != "nt":
        return
    from spend_app import connection_paths as paths
    from spend_app.adapters.local_common import open_text_read_only

    root = tmp_path / "projects"
    root.mkdir()
    folder = root
    while len(str(folder / "agent.jsonl")) < 270:
        folder = folder / ("p" * 40)
    os.makedirs(paths._extended_path(folder))
    file_path = folder / "agent.jsonl"
    fd = os.open(paths._extended_path(file_path), os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        os.write(fd, b'{"type":"usage"}\n')
    finally:
        os.close(fd)

    found = list(paths.source_files(root, "**/*.jsonl"))
    assert [path.name for path in found] == ["agent.jsonl"]
    assert len(str(found[0])) >= 270
    with open_text_read_only(found[0]) as handle:
        assert "usage" in handle.read()
    assert paths.file_signature(found[0])[0] > 0


def test_cache_scope_and_reconnect_keep_event_identity(monkeypatch, tmp_path):
    from spend_app.connection_paths import approved, cache_identity
    from spend_app.adapters.opencode_local import progress_for_location
    from spend_app.db import connect, initialize, write_opencode_progress
    monkeypatch.setattr(Path, "resolve", lambda self, **kwargs: self)
    with approved("C:/B", 1):
        first = cache_identity("C:/one.db", "C:/B/log.jsonl")
        other = cache_identity("C:/two.db", "C:/B/log.jsonl")
    with approved("C:/B", 2):
        assert first != cache_identity("C:/one.db", "C:/B/log.jsonl")
    assert first != other
    dest = tmp_path / "history.db"
    initialize(dest)
    with connect(dest) as db:
        write_opencode_progress(db, session_id="scopeB:session", provider_id="old-provider",
                                input_tokens=5, cached_input_tokens=0, cache_write_tokens=0,
                                output_tokens=2, reasoning_tokens=None, cost_usd=None,
                                model_id="model", observed_at="2026-09-07T00:00:00Z")
        latest, logical = progress_for_location(db, "scopeB", "session")
        assert latest["input_tokens"] == 5
        assert logical == {}
        assert progress_for_location(db, "scopeC", "session") == (None, {})


def test_managed_activity_never_calls_default_profile(service, monkeypatch):
    from spend_app import quotas
    service.mutate(body())
    monkeypatch.setattr(c, "Store", lambda path: service.store)
    for name in ("_traycer_activity", "_grok_active_sessions", "_zcode_active_sessions", "_antigravity_active_sessions", "_claude_active_sessions"):
        monkeypatch.setattr(quotas, name, lambda: {})
    reader = Mock(side_effect=AssertionError("wrong default profile"))
    monkeypatch.setattr(quotas, "_codex_active_sessions", reader)
    assert quotas.default_activity_collector(service.settings.database_path)["codexSessions"] == []
    reader.assert_not_called()


def test_actual_execute_supplies_binding_path_and_records_revision(service, monkeypatch):
    from spend_app.connection_paths import APPROVED_ROOT
    monkeypatch.setattr(c, "Service", lambda settings: service)
    monkeypatch.setattr(Path, "is_dir", lambda path: True)
    service.mutate(body(location="C:/fake/B"))
    captured = []
    def ingest(**kwargs):
        captured.append((kwargs, APPROVED_ROOT.get()))
        return {"status": "partial", "eventsSeen": 3}
    result = c.execute(service.settings, "prices", REGISTRY.get("codex_local"), ingest)
    assert result["eventsSeen"] == 3
    assert captured[0][1] == "C:/fake/B"
    assert captured[0][0]["database_path"] == service.settings.database_path
    assert service.store.read()["bindings"]["codex_local"]["importRevision"] == 1
    assert APPROVED_ROOT.get() is None


def test_late_validation_cannot_replace_newer_revision(service):
    original = service.inspector.inspect
    def intervening_change(*args):
        with service.store.transaction() as state:
            state["bindings"]["codex_local"] = {"revision": 1, "enabled": True, "location": "C:/newer"}
        return original(*args)
    service.inspector.inspect = intervening_change
    with pytest.raises(c.Conflict):
        service.mutate(body())
    assert service.store.read()["bindings"]["codex_local"]["location"] == "C:/newer"


def test_recheck_failure_exposes_attention_without_replacing_location(service):
    service.mutate(body())
    service.inspector.fail = True
    with pytest.raises(LocationError):
        service.mutate(body(revision=1, operation="recheck"))
    record = service.store.read()["bindings"]["codex_local"]
    assert record["state"] == "needs_attention"
    assert record["location"] == "C:/fake/sessions"


def test_vault_cleanup_journal_retries_only_owned_orphans(service):
    service.mutate(body("openai_admin", mode="api", secret="first"))
    first = next(iter(service.vault.values))
    service.vault.fail_delete = True
    service.mutate(body("openai_admin", revision=1, mode="api", secret="second"))
    assert first in service.store.read()["cleanup"]
    current = service.store.read()["bindings"]["openai_admin"]["credentialRef"]
    service.vault.fail_delete = False
    service.cleanup()
    assert first not in service.vault.values
    assert service.vault.values[current] == "second"


def test_saved_organization_key_is_collected_with_its_renewed_reference(service, monkeypatch):
    from datetime import UTC, datetime

    monkeypatch.setattr(c, "Service", lambda settings: service)
    spec = REGISTRY.get("openai_admin")
    window = {"start": datetime(2026, 11, 14, tzinfo=UTC), "end": datetime(2026, 11, 15, tzinfo=UTC)}

    def job(settings=service.settings):
        return c.managed_job(settings, object(), spec, window)[2]

    service.mutate(body("openai_admin", location="", mode="api", secret="first-key"))
    first = job()
    assert first["admin_key"] == "first-key"
    assert first["credential_ref"] == service.store.read()["bindings"]["openai_admin"]["credentialRef"]
    # Saving a key, even the same one, renews the reference the collector is given.
    for revision, secret in ((1, "first-key"), (2, "second-key")):
        service.mutate(body("openai_admin", revision=revision, location="", mode="api", secret=secret))
        renewed = job()
        assert renewed["admin_key"] == secret
        assert renewed["credential_ref"] not in (None, first["credential_ref"])
        first = renewed
    # A key from the environment has no saved reference to name.
    monkeypatch.setenv("OPENAI_ADMIN_KEY", "external-key")
    external = job(SimpleNamespace(**{**vars(service.settings), "openai_admin_key": "external-key"}))
    assert external["admin_key"] == "external-key"
    assert "credential_ref" not in external


def test_authentication_is_required_for_discovery_and_status():
    from spend_app.connection_api import access_allowed
    for path in ("/api/connections", "/api/connections/discover", "/api/connections/verify"):
        req = SimpleNamespace(url=SimpleNamespace(path=path), headers={})
        assert not access_allowed(req, "configured-token")
        req.headers["authorization"] = "Bearer wrong"
        assert not access_allowed(req, "configured-token")
        req.headers["authorization"] = "Bearer configured-token"
        assert access_allowed(req, "configured-token")


def test_opencode_replay_event_ids_do_not_include_binding_revision():
    from datetime import UTC, datetime
    from spend_app.adapters.opencode_local import SessionSnapshot, plan_rows
    from spend_app.connection_paths import approved
    snapshot = SessionSnapshot("session", "provider", "model", None, 10, 2, 0, 3, None, None, datetime(2026, 9, 7, tzinfo=UTC))
    with approved("C:/A", 1):
        rows_a, progress, _ = plan_rows([snapshot], {})
    with approved("C:/B", 9):
        rows_b, _, _ = plan_rows([snapshot], {})
        replay, _, _ = plan_rows([snapshot], progress)
    assert rows_a[0].raw_id == rows_b[0].raw_id
    assert replay == []


def test_moved_opencode_session_uses_accounted_delta_not_second_baseline():
    from dataclasses import replace
    from datetime import UTC, datetime
    from spend_app.adapters import opencode_local as adapter
    first = adapter.SessionSnapshot("session", "provider", "model", None, 10, 2, 0, 3, None, None, datetime(2026, 9, 7, tzinfo=UTC))
    _, progress, _ = adapter.plan_rows([first], {})
    accounted = progress["session\x1fprovider"]
    rows, _, _ = adapter.plan_rows([replace(first, provider_id="different", input_tokens=15)],
                                   {"session\x1fdifferent": accounted})
    assert len(rows) == 1
    assert rows[0].input_tokens == 5


def test_secure_storage_on_macos_and_linux_uses_only_the_named_os_store(monkeypatch):
    import sys
    from spend_app import connection_secrets

    for platform, module in (("darwin", "keyring.backends.macOS"), ("linux", "keyring.backends.SecretService")):
        fake = Mock()
        backend_type = Mock(return_value=fake)
        backend_type.priority = 5
        monkeypatch.setitem(sys.modules, module, SimpleNamespace(Keyring=backend_type))
        monkeypatch.setattr(connection_secrets, "os", SimpleNamespace(name="posix", path=os.path))
        monkeypatch.setattr(connection_secrets, "sys", SimpleNamespace(platform=platform))
        assert Vault("/fake/app.db").backend() is fake
        # A store that is not running is refused; there is no plaintext fallback.
        backend_type.priority = 0
        with pytest.raises(LocationError, match="unavailable"):
            Vault("/fake/app.db").backend()


@pytest.mark.skipif(os.name != "nt", reason="Windows path semantics")
def test_secure_storage_uses_only_explicit_windows_backend(monkeypatch):
    import sys
    fake = Mock()
    backend_type = Mock(return_value=fake)
    monkeypatch.setitem(sys.modules, "keyring.backends.Windows", SimpleNamespace(WinVaultKeyring=backend_type))
    vault = Vault("C:/fake/app.db")
    assert vault.backend() is fake
    backend_type.assert_called_once_with()
    fake.get_password.return_value = "test-key"
    ref = vault.put("test-key", "burnrate-unit")
    assert ref == "burnrate-unit"
    assert "test-key" not in vault.service
    fake.set_password.assert_called_once_with(vault.service, ref, "test-key")


def test_link_escape_is_rejected_without_reading_target(monkeypatch):
    from spend_app.connection_paths import confined
    monkeypatch.setattr(Path, "resolve", lambda path, **kwargs: Path("C:/outside") if path.name == "escape" else path)
    monkeypatch.setattr(Path, "is_file", lambda path: False)
    with pytest.raises(LocationError, match="outside"):
        confined("C:/approved/escape", "C:/approved")


def test_managed_import_errors_do_not_publish_paths_or_keys():
    from spend_app.adapters.common import public_error
    from spend_app.connection_paths import approved
    with approved("C:/private", 2):
        result = public_error(OSError("C:/private/path contains plain-secret"))
    assert "private" not in result
    assert "plain-secret" not in result


@pytest.mark.parametrize("source,expected", [("openai_admin", 2), ("anthropic_admin", 2), ("openrouter", 1), ("deepseek", 1)])
def test_explicit_provider_tests_use_only_bounded_fixed_reads(source, expected, monkeypatch):
    response = Mock(status_code=200)
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    client = Mock()
    client.stream.return_value = response
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    constructor = Mock(return_value=client)
    monkeypatch.setattr("spend_app.connection_secrets.httpx.Client", constructor)
    probe_provider(source, "key")
    assert client.stream.call_count == expected
    assert constructor.call_args.kwargs == {"timeout": 10, "trust_env": False, "follow_redirects": False}
    assert all("key" not in call.args[1] for call in client.stream.call_args_list)
    response.read.assert_not_called()


def test_recheck_does_not_reenable_disabled_binding(service):
    service.mutate(body())
    service.mutate(body(revision=1, operation="disable"))
    service.mutate(body(revision=2, operation="recheck"))
    record = service.store.read()["bindings"]["codex_local"]
    assert record["enabled"] is False
    assert record["state"] == "disabled"


def test_missing_metadata_database_is_not_created():
    with patch.object(Path, "stat", side_effect=FileNotFoundError()), patch.object(c.sqlite3, "connect") as open_db:
        assert c.Store("C:/fake/new.db").read() == c.empty_state()
        open_db.assert_not_called()


def test_uninitialized_database_has_no_managed_bindings():
    db = Mock()
    db.execute.return_value.fetchone.return_value = None
    with patch.object(Path, "stat", return_value=object()), patch.object(c.sqlite3, "connect", return_value=db):
        assert c.Store("C:/fake/new.db").read() == c.empty_state()
    db.execute.assert_called_once_with("SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_meta'")
    db.close.assert_called_once_with()


def test_unreadable_metadata_does_not_fall_back_to_default_collection():
    with patch.object(Path, "stat", side_effect=PermissionError()), patch.object(c.sqlite3, "connect") as open_db:
        with pytest.raises(PermissionError):
            c.Store("C:/fake/existing.db").read()
        open_db.assert_not_called()


def test_execute_releases_database_lock_during_ingest_while_holding_source_lock(service, monkeypatch):
    import threading
    monkeypatch.setattr(c, "Service", lambda settings: service)
    monkeypatch.setattr(Path, "is_dir", lambda path: True)
    service.mutate(body(location="C:/fake/B"))
    db_lock_free_on_other_thread = []
    same_source_busy_on_other_thread = []
    diff_source_free_on_other_thread = []

    def ingest(**kwargs):
        def probe():
            db_lock = c.lock_for(service.settings.database_path)
            same_lock = c.source_lock_for(service.settings.database_path, "codex_local")
            other_lock = c.source_lock_for(service.settings.database_path, "claude_local")
            acquired_db = db_lock.acquire(blocking=False)
            if acquired_db:
                db_lock.release()
            acquired_same = same_lock.acquire(blocking=False)
            if acquired_same:
                same_lock.release()
            acquired_other = other_lock.acquire(blocking=False)
            if acquired_other:
                other_lock.release()
            db_lock_free_on_other_thread.append(acquired_db)
            same_source_busy_on_other_thread.append(not acquired_same)
            diff_source_free_on_other_thread.append(acquired_other)

        worker = threading.Thread(target=probe)
        worker.start()
        worker.join(timeout=2)
        return {"status": "success", "eventsSeen": 1}

    result = c.execute(service.settings, "prices", REGISTRY.get("codex_local"), ingest)
    assert result["status"] == "success"
    assert db_lock_free_on_other_thread == [True]
    assert same_source_busy_on_other_thread == [True]
    assert diff_source_free_on_other_thread == [True]


def test_promote_priced_unpriced_events_skips_full_scan_when_distinct_models_unpriced():
    from spend_app.adapters.common import promote_priced_unpriced_events

    queries = []

    class FakeConnection:
        def execute(self, sql, params=()):
            queries.append((sql, tuple(params)))
            if "SELECT DISTINCT model_key" in sql:
                return SimpleNamespace(fetchall=lambda: [("openrouter/deepseek/deepseek-v4.1-flash",)])
            raise AssertionError(f"Unexpected full table scan: {sql}")

    fake_pricing = SimpleNamespace(_index={"openai/gpt-5.4": [object()]})
    assert promote_priced_unpriced_events(FakeConnection(), fake_pricing) == 0
    assert len(queries) == 1 and "SELECT DISTINCT model_key" in queries[0][0]


@pytest.mark.skipif(os.name != "nt", reason="Windows path semantics")
def test_is_junction_fails_closed_and_retries_extended_path(monkeypatch):
    import stat
    from spend_app import connection_paths as paths

    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

    monkeypatch.setattr(paths.os, "lstat", Mock(side_effect=FileNotFoundError("missing")))
    assert paths.is_junction("C:/fake/missing") is False

    for err in (
        PermissionError("denied"),
        OSError(13, "denied"),
        ValueError("invalid"),
    ):
        monkeypatch.setattr(paths.os, "lstat", Mock(side_effect=err))
        assert paths.is_junction("C:/fake/unreadable") is True

    # Missing st_file_attributes fails closed.
    monkeypatch.setattr(paths.os, "lstat", Mock(return_value=SimpleNamespace()))
    assert paths.is_junction("C:/fake/no-attrs") is True

    # Clean vs reparse attribute bit.
    monkeypatch.setattr(paths.os, "lstat", Mock(return_value=SimpleNamespace(st_file_attributes=0)))
    assert paths.is_junction("C:/fake/clean") is False
    monkeypatch.setattr(paths.os, "lstat", Mock(return_value=SimpleNamespace(st_file_attributes=reparse)))
    assert paths.is_junction("C:/fake/junction") is True

    # Long-path WinError 3 triggers extended-path retry.
    def make_win3(target):
        exc = FileNotFoundError(3, "path too long", target)
        exc.winerror = 3
        return exc

    long_target = "C:/fake/" + ("x" * 260)
    seen_calls = []

    def retry_clean(target):
        seen_calls.append(target)
        if not target.startswith("\\\\?\\"):
            raise make_win3(target)
        return SimpleNamespace(st_file_attributes=0)

    monkeypatch.setattr(paths.os, "lstat", retry_clean)
    assert paths.is_junction(long_target) is False
    assert any(call.startswith("\\\\?\\") for call in seen_calls)

    def retry_reparse(target):
        if not target.startswith("\\\\?\\"):
            raise make_win3(target)
        return SimpleNamespace(st_file_attributes=reparse)

    monkeypatch.setattr(paths.os, "lstat", retry_reparse)
    assert paths.is_junction(long_target) is True

    def retry_missing(target):
        if not target.startswith("\\\\?\\"):
            raise make_win3(target)
        raise FileNotFoundError("still missing")

    monkeypatch.setattr(paths.os, "lstat", retry_missing)
    assert paths.is_junction(long_target) is False

    def retry_permission_error(target):
        if not target.startswith("\\\\?\\"):
            raise make_win3(target)
        raise PermissionError("denied")

    monkeypatch.setattr(paths.os, "lstat", retry_permission_error)
    assert paths.is_junction(long_target) is True


@pytest.mark.skipif(os.name != "nt", reason="Windows path semantics")
def test_is_name_surrogate_distinguishes_cloud_and_fails_closed(monkeypatch):
    import stat
    from spend_app import connection_paths as paths

    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

    monkeypatch.setattr(paths.os, "lstat", Mock(side_effect=FileNotFoundError("missing")))
    assert paths.is_name_surrogate("C:/fake/missing") is False

    for err in (
        PermissionError("denied"),
        OSError(13, "denied"),
        ValueError("invalid"),
    ):
        monkeypatch.setattr(paths.os, "lstat", Mock(side_effect=err))
        assert paths.is_name_surrogate("C:/fake/unreadable") is True

    monkeypatch.setattr(paths.os, "lstat", Mock(return_value=SimpleNamespace()))
    assert paths.is_name_surrogate("C:/fake/no-attrs") is True

    monkeypatch.setattr(paths.os, "lstat", Mock(return_value=SimpleNamespace(st_file_attributes=0)))
    assert paths.is_name_surrogate("C:/fake/clean") is False

    # Reparse point missing st_reparse_tag fails closed.
    monkeypatch.setattr(paths.os, "lstat", Mock(return_value=SimpleNamespace(st_file_attributes=reparse)))
    assert paths.is_name_surrogate("C:/fake/no-tag") is True

    # Cloud placeholder (0x9000001A) is NOT a name surrogate.
    monkeypatch.setattr(
        paths.os,
        "lstat",
        Mock(return_value=SimpleNamespace(st_file_attributes=reparse, st_reparse_tag=0x9000001A)),
    )
    assert paths.is_name_surrogate("C:/fake/cloud") is False

    # Junction (0xA0000003) and symlink (0xA000000C) ARE name surrogates.
    for tag in (0xA0000003, 0xA000000C):
        monkeypatch.setattr(
            paths.os,
            "lstat",
            Mock(return_value=SimpleNamespace(st_file_attributes=reparse, st_reparse_tag=tag)),
        )
        assert paths.is_name_surrogate("C:/fake/surrogate") is True


@pytest.mark.skipif(os.name != "nt", reason="The lstat-based junction check runs only on Windows; POSIX scans classify entries from the directory listing")
def test_source_files_treats_lstat_permission_error_entries_as_links(monkeypatch, tmp_path):
    from spend_app import connection_paths as paths

    root = tmp_path / "root"
    root.mkdir()
    (root / "ok.jsonl").write_text("{}\n", encoding="utf-8")
    ok_dir = root / "ok_dir"
    ok_dir.mkdir()
    (ok_dir / "nested.jsonl").write_text("{}\n", encoding="utf-8")
    blocked_file = root / "blocked.jsonl"
    blocked_file.write_text("{}\n", encoding="utf-8")
    blocked_dir = root / "blocked_dir"
    blocked_dir.mkdir()
    (blocked_dir / "secret.jsonl").write_text("{}\n", encoding="utf-8")

    real_lstat = os.lstat
    real_scandir = os.scandir
    scandir_calls = []

    def guarded_lstat(target):
        text = os.path.normcase(os.fspath(target))
        if text in {os.path.normcase(str(blocked_file)), os.path.normcase(str(blocked_dir))}:
            raise PermissionError("denied")
        return real_lstat(target)

    def tracked_scandir(target):
        scandir_calls.append(os.path.normcase(os.fspath(target)))
        return real_scandir(target)

    monkeypatch.setattr(paths.os, "lstat", guarded_lstat)
    monkeypatch.setattr(paths.os, "scandir", tracked_scandir)

    found = sorted(p.name for p in paths.source_files(root, "**/*.jsonl"))
    assert found == ["nested.jsonl", "ok.jsonl"]
    assert os.path.normcase(str(blocked_dir)) not in scandir_calls


@pytest.mark.skipif(os.name != "nt", reason="Windows path semantics")
def test_transcript_patterns_treats_lstat_permission_error_on_subroots_as_links(monkeypatch, tmp_path):
    from spend_app import connection_paths as paths

    root = tmp_path / "custom"
    sessions = root / "sessions"
    projects = root / "projects"
    sessions.mkdir(parents=True)
    projects.mkdir(parents=True)

    assert paths.transcript_patterns("codex_local", root) == [
        "sessions/**/*.jsonl", "archived_sessions/**/*.jsonl", "sessions/**/*.jsonl.zst", "archived_sessions/**/*.jsonl.zst"
    ]
    assert paths.transcript_patterns("claude_local", root) == ["projects/**/*.jsonl", "transcripts/**/*.jsonl"]

    real_lstat = os.lstat

    def blocked_subroots(target):
        text = os.path.normcase(os.fspath(target))
        if text in {os.path.normcase(str(sessions)), os.path.normcase(str(projects))}:
            raise PermissionError("denied")
        return real_lstat(target)

    monkeypatch.setattr(paths.os, "lstat", blocked_subroots)
    assert paths.transcript_patterns("codex_local", root) == ["**/*.jsonl", "**/*.jsonl.zst"]
    assert paths.transcript_patterns("claude_local", root) == ["**/*.jsonl"]
