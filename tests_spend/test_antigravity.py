from __future__ import annotations

import ast
import json
import os
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from spend_app import limits as limits_module
from spend_app.limits import _antigravity_limits_uncached, _antigravity_loopback_client
from spend_app.quotas import antigravity_quota_samples


def _rpc_only(monkeypatch) -> None:
    """No agy CLI candidates: the localhost RPC fallback path alone."""
    limits_module._reset_antigravity_quota_state()
    monkeypatch.setattr(limits_module, "_agy_candidates", lambda: [])


PAYLOAD = {
    "response": {
        "groups": [
            {
                "displayName": "Gemini Models",
                "buckets": [
                    {
                        "bucketId": "gemini-weekly",
                        "displayName": "Weekly Limit Remaining",
                        "remainingFraction": 0.88,
                        "resetTime": "2026-09-09T17:30:10Z",
                    },
                    {
                        "bucketId": "gemini-5h",
                        "displayName": "Five Hour Limit Remaining",
                        "remainingFraction": 0.35,
                        "resetTime": "2026-09-02T22:30:10Z",
                    },
                ],
            },
            {
                "displayName": "Claude and GPT models",
                "buckets": [
                    {
                        "bucketId": "3p-weekly",
                        "displayName": "Weekly Limit Remaining",
                        "remainingFraction": 1,
                        "resetTime": "2026-09-09T18:55:04Z",
                    },
                    {
                        "bucketId": "3p-5h",
                        "displayName": "Five Hour Limit Remaining",
                        "remainingFraction": 1,
                        "resetTime": "2026-09-02T23:55:04Z",
                    },
                ],
            },
        ]
    }
}


def _mock_loopback_client(monkeypatch, framed: bytes, check_post) -> None:
    def fake_client(**client_kwargs):
        assert client_kwargs["verify"] is False
        assert client_kwargs["trust_env"] is False
        assert client_kwargs["follow_redirects"] is False

        class FakeClient:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, *, content, headers, **kwargs):
                check_post(url, content=content, headers=headers, **kwargs)
                request = httpx.Request("POST", url)
                return httpx.Response(200, request=request, content=framed)

        return FakeClient()

    monkeypatch.setattr("spend_app.limits.httpx.Client", fake_client)


def test_antigravity_local_rpc_reads_grouped_quota_without_exposing_token(
    tmp_path: Path, monkeypatch
) -> None:
    log = tmp_path / "Antigravity" / "logs" / "main.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        "Spawning: language_server.exe --csrf_token fixture-local-secret\n"
        "Local: https://127.0.0.1:64566/\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("spend_app.limits.app_support_dir", lambda: tmp_path)
    encoded = json.dumps(PAYLOAD).encode()
    framed = b"\x00" + struct.pack(">I", len(encoded)) + encoded

    def check_post(url, *, content, headers, **kwargs):
        assert url.endswith("/RetrieveUserQuotaSummary")
        assert content == b"\x00\x00\x00\x00\x02{}"
        assert headers["x-codeium-csrf-token"] == "fixture-local-secret"

    _mock_loopback_client(monkeypatch, framed, check_post)

    def unexpected_process_lookup():
        raise AssertionError("process command line is only for a startup that omitted the token")

    monkeypatch.setattr("spend_app.limits._antigravity_process_csrf_tokens", unexpected_process_lookup)
    _rpc_only(monkeypatch)
    result = _antigravity_limits_uncached()
    assert result["status"] == "exact"
    assert result["key"] == "antigravity"
    assert {row["key"] for row in result["windows"]} == {
        "gemini-weekly",
        "gemini-5h",
        "3p-weekly",
        "3p-5h",
    }
    assert "fixture-local-secret" not in json.dumps(result)


def test_antigravity_uses_the_live_process_token_when_the_current_startup_omits_it(
    tmp_path: Path, monkeypatch
) -> None:
    log = tmp_path / "Antigravity" / "logs" / "main.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        "Starting app (v2.11.0)\n"
        "Spawning: language_server.exe --csrf_token stale-log-secret\n"
        "Local: https://127.0.0.1:1111/\n"
        "Starting app (v2.19.1)\n"
        "Local: https://127.0.0.1:62491/\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("spend_app.limits.app_support_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "spend_app.limits._antigravity_process_csrf_tokens",
        lambda: ["live-process-secret"],
    )
    encoded = json.dumps(PAYLOAD).encode()
    framed = b"\x00" + struct.pack(">I", len(encoded)) + encoded

    def check_post(url, *, content, headers, **kwargs):
        assert url.endswith("/RetrieveUserQuotaSummary")
        assert "127.0.0.1:62491/" in url
        assert headers["x-codeium-csrf-token"] == "live-process-secret"

    _mock_loopback_client(monkeypatch, framed, check_post)
    _rpc_only(monkeypatch)
    result = _antigravity_limits_uncached()
    assert result["status"] == "exact"
    assert "live-process-secret" not in json.dumps(result)
    assert "stale-log-secret" not in json.dumps(result)


def test_antigravity_without_capable_cli_says_update_with_no_class_name(monkeypatch) -> None:
    def unavailable(*_args, **_kwargs):
        raise RuntimeError("Antigravity local quota endpoint is unavailable")

    _rpc_only(monkeypatch)
    monkeypatch.setattr("spend_app.limits._antigravity_rpc_json", unavailable)
    result = _antigravity_limits_uncached()
    assert result["status"] == "unavailable"
    assert result["windows"] == []
    assert result["detail"] == "Update the Antigravity CLI (agy) to see quota here."
    assert "RuntimeError" not in result["detail"]


def test_antigravity_rpc_transient_failure_is_temporarily_unavailable(monkeypatch) -> None:
    def timed_out(*_args, **_kwargs):
        raise httpx.ReadTimeout("synthetic timeout")

    _rpc_only(monkeypatch)
    monkeypatch.setattr("spend_app.limits._antigravity_rpc_json", timed_out)
    result = _antigravity_limits_uncached()
    # No capable CLI at all: the update note governs, whatever RPC did.
    assert result["status"] == "unavailable"
    assert result["detail"] == "Update the Antigravity CLI (agy) to see quota here."
    assert "ReadTimeout" not in result["detail"]


def test_antigravity_rpc_other_failure_never_names_the_exception(monkeypatch) -> None:
    def malformed(*_args, **_kwargs):
        raise RuntimeError("Antigravity quota response was malformed")

    _rpc_only(monkeypatch)
    monkeypatch.setattr("spend_app.limits._antigravity_rpc_json", malformed)
    result = _antigravity_limits_uncached()
    assert result["status"] == "unavailable"
    assert result["detail"] == "Update the Antigravity CLI (agy) to see quota here."
    assert "RuntimeError" not in result["detail"]


def _fake_agy(tmp_path: Path, body: str, name: str = "fake_agy.py") -> tuple[str, str]:
    import sys

    script = tmp_path / name
    script.write_text(body, encoding="utf-8")
    return (sys.executable, str(script))


def _cli_only(monkeypatch, command) -> None:
    limits_module._reset_antigravity_quota_state()
    monkeypatch.setattr(limits_module, "_agy_candidates", lambda: [command])
    monkeypatch.setattr(limits_module, "app_support_dir", lambda: Path(command[-1]).parent)


def _no_rpc(monkeypatch) -> None:
    def boom(*_args, **_kwargs):
        raise RuntimeError("Antigravity local quota endpoint is unavailable")

    monkeypatch.setattr("spend_app.limits._antigravity_rpc_json", boom)


_SUCCESS_STUB = '''
import json, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("1.5.29")
elif args == ["usage", "--help"]:
    print("Usage: agy usage [flags]\\n\\nShow account quota usage", file=sys.stderr)
elif args == ["usage", "--json"]:
    payload = {
        "response": {"text": "SECRET-SENTINEL response text", "usage": {"input_tokens": 999}},
        "conversation_id": "SECRET-SENTINEL",
        "command": {"data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 0.771, "reset_time": "2026-12-12T21:51:31Z"},
                {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 0.987, "reset_time": "2026-12-11T16:37:33Z"},
                {"id": "unknown-bucket", "remaining_fraction": 0.5},
            ]},
            {"name": "Claude and GPT models", "buckets": [
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1},
                {"id": "3p-5h", "window": "5h", "remaining_fraction": 1},
            ]},
            {"name": "Mystery group", "buckets": [{"id": "mystery", "remaining_fraction": 0.25}]},
        ]}},
    }
    print(json.dumps(payload))
else:
    print("unexpected args", args, file=sys.stderr); sys.exit(2)
'''


def test_antigravity_cli_success_maps_windows_and_ignores_the_rest(tmp_path, monkeypatch) -> None:
    _cli_only(monkeypatch, _fake_agy(tmp_path, _SUCCESS_STUB))
    _no_rpc(monkeypatch)
    result = _antigravity_limits_uncached()
    assert result["status"] == "exact"
    by_key = {w["key"]: w for w in result["windows"]}
    assert set(by_key) == {"gemini-weekly", "gemini-5h", "3p-weekly", "3p-5h"}
    assert by_key["gemini-weekly"]["remainingPct"] == pytest.approx(77.1)
    assert by_key["gemini-weekly"]["usedPct"] == pytest.approx(22.9)
    assert by_key["gemini-weekly"]["label"] == "Gemini · Weekly"
    assert by_key["gemini-weekly"]["windowMinutes"] == 10080
    assert by_key["gemini-5h"]["label"] == "Gemini · Five-hour"
    assert by_key["gemini-5h"]["windowMinutes"] == 300
    assert by_key["gemini-5h"]["resetAt"] == "2026-12-11T16:37:33Z"
    assert by_key["3p-weekly"]["remainingPct"] == 100
    assert by_key["3p-weekly"]["resetAt"] is None
    assert "SECRET-SENTINEL" not in json.dumps(result)


def test_antigravity_cli_not_signed_in_note(tmp_path, monkeypatch) -> None:
    body = _SUCCESS_STUB.replace(
        'print(json.dumps(payload))',
        'print("Error: Please sign in to view account usage. Launch the CLI without arguments to sign in.", file=sys.stderr); sys.exit(1)',
    )
    _cli_only(monkeypatch, _fake_agy(tmp_path, body))
    _no_rpc(monkeypatch)
    result = _antigravity_limits_uncached()
    assert result["status"] == "unavailable"
    assert result["detail"] == "Sign in to the Antigravity CLI (agy) to see quota here."
    assert "Please sign in" not in result["detail"]


def test_antigravity_cli_malformed_json_is_transient(tmp_path, monkeypatch) -> None:
    body = _SUCCESS_STUB.replace("print(json.dumps(payload))", 'print("not json at all")')
    _cli_only(monkeypatch, _fake_agy(tmp_path, body))
    _no_rpc(monkeypatch)
    result = _antigravity_limits_uncached()
    assert result["status"] == "error"
    assert result["detail"] == "Antigravity quota is temporarily unavailable."


def _pid_is_gone(pid: int) -> bool:
    """True when pid no longer runs; a zombie counts as gone."""
    if os.name == "nt":
        listing = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV"],
            capture_output=True, text=True, timeout=15, check=False,
        ).stdout
        return str(pid) not in listing
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        return True
    # The pid exists; a zombie is dead but not yet reaped.
    if sys.platform.startswith("linux"):
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            return True  # vanished between the kill(pid, 0) probe and the read
        rparen = stat_text.rfind(")")
        if rparen != -1:
            fields = stat_text[rparen + 2 :].split()
            if fields and fields[0] == "Z":
                return True
        return False
    try:
        result = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    output = result.stdout.strip()
    return not output or output.startswith("Z")


def _wait_pid_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _pid_is_gone(pid):
            return True
        time.sleep(0.1)
    return _pid_is_gone(pid)


def test_antigravity_cli_timeout_kills_the_spawned_tree(tmp_path, monkeypatch) -> None:
    pid_file = tmp_path / "child.pid"
    body = '''
import subprocess, sys, time
args = sys.argv[1:]
if args == ["--version"]:
    print("1.5.29")
elif args == ["usage", "--help"]:
    print("Show account quota usage", file=sys.stderr)
elif args == ["usage", "--json"]:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(%r, "w") as fh:
        fh.write(str(child.pid))
    time.sleep(60)
''' % str(pid_file)
    _cli_only(monkeypatch, _fake_agy(tmp_path, body))
    _no_rpc(monkeypatch)
    monkeypatch.setattr(limits_module, "ANTIGRAVITY_CLI_TIMEOUT_SECONDS", 2.0)
    result = _antigravity_limits_uncached()
    assert result["status"] == "error"
    assert result["detail"] == "Antigravity quota is temporarily unavailable."
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    try:
        assert _wait_pid_gone(child_pid), (
            f"grandchild {child_pid} survived the agy timeout kill"
        )
    finally:
        # Never leak the sleeper if the kill missed it; only its own pid.
        if not _pid_is_gone(child_pid):
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(child_pid), "/T", "/F"],
                    capture_output=True, timeout=15, check=False,
                )
            else:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except OSError:
                    pass


def test_resolve_agy_cli_picks_highest_capable_and_caches(monkeypatch) -> None:
    limits_module._reset_antigravity_quota_state()
    monkeypatch.setattr(
        limits_module, "_agy_candidates",
        lambda: [("gemini-old",), ("t3-mid",), ("t3-new",)],
    )
    responses = {
        (("gemini-old",), ("--version",)): (0, b"1.5.5\n", b"", False),
        (("gemini-old",), ("usage", "--help")): (0, b"", b"Usage of agy.exe:\n", False),
        (("t3-mid",), ("--version",)): (0, b"1.5.28\n", b"", False),
        (("t3-mid",), ("usage", "--help")): (0, b"", b"Show account quota usage\n", False),
        (("t3-new",), ("--version",)): (0, b"1.5.29\n", b"", False),
        (("t3-new",), ("usage", "--help")): (0, b"", b"Show account quota usage\n", False),
    }
    calls: list[tuple] = []

    def fake_run(command, args, *, timeout):
        calls.append((command, tuple(args)))
        return responses[(command, tuple(args))]

    monkeypatch.setattr(limits_module, "_run_agy", fake_run)
    assert limits_module._resolve_agy_cli() == ("t3-new",)
    count = len(calls)
    assert limits_module._resolve_agy_cli() == ("t3-new",)
    assert len(calls) == count


def test_antigravity_probe_floor_limits_refreshes(monkeypatch) -> None:
    import time as time_module

    limits_module._reset_antigravity_quota_state()
    probes = {"count": 0}

    def counting_probe():
        probes["count"] += 1
        return {"key": "antigravity", "status": "exact", "windows": []}

    monkeypatch.setattr(limits_module, "_antigravity_limits_probe", counting_probe)
    _antigravity_limits_uncached()
    _antigravity_limits_uncached()
    assert probes["count"] == 1
    monkeypatch.setattr(
        limits_module, "_ANTIGRAVITY_LAST_PROBE_MONO",
        time_module.monotonic() - 61,
    )
    _antigravity_limits_uncached()
    assert probes["count"] == 2


def test_antigravity_quota_samples_store_used_percent_and_real_resets() -> None:
    payload = {
        "status": "exact",
        "windows": [
            {
                "key": bucket["bucketId"],
                "usedPct": (1 - bucket["remainingFraction"]) * 100,
                "resetAt": bucket["resetTime"],
            }
            for group in PAYLOAD["response"]["groups"]
            for bucket in group["buckets"]
        ],
    }
    rows = antigravity_quota_samples(payload, source="antigravity_local_rpc")
    by_key = {row.limit_key: row for row in rows}
    assert by_key["gemini-weekly"].pct == 12
    assert by_key["gemini-5h"].pct == 65
    assert by_key["3p-weekly"].pct == 0
    assert by_key["3p-5h"].pct == 0
    assert by_key["gemini-weekly"].resets_at == "2026-09-09T17:30:10Z"
    assert all(row.source == "antigravity_local_rpc" for row in rows)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:1234",
        "https://localhost:1234",
        "https://127.0.0.2:1234",
        "https://[::1]:1234",
        "https://example.com:1234",
        "https://127.0.0.1.evil.example:1234",
    ],
)
def test_antigravity_loopback_client_rejects_non_loopback_or_plaintext_urls(url: str) -> None:
    with pytest.raises(RuntimeError):
        _antigravity_loopback_client(url)


def test_antigravity_loopback_client_configures_isolated_client(monkeypatch) -> None:
    captured: dict = {}
    sentinel = object()

    def fake_client(**kwargs):
        captured.update(kwargs)
        return sentinel

    monkeypatch.setattr("spend_app.limits.httpx.Client", fake_client)
    assert _antigravity_loopback_client("https://127.0.0.1:1234", timeout=15) is sentinel
    assert captured == {
        "verify": False,
        "timeout": 15,
        "trust_env": False,
        "follow_redirects": False,
    }


def test_verify_false_is_restricted_to_antigravity_loopback_client() -> None:
    spend_app_dir = Path(__file__).resolve().parents[1] / "spend_app"
    found: list[tuple[str, str | None, int]] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self, rel_path: str) -> None:
            self.rel_path = rel_path
            self.fn_stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.fn_stack.append(node.name)
            self.generic_visit(node)
            self.fn_stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.fn_stack.append(node.name)
            self.generic_visit(node)
            self.fn_stack.pop()

        def visit_Call(self, node: ast.Call) -> None:
            for kw in node.keywords:
                if kw.arg == "verify" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                    found.append((self.rel_path, self.fn_stack[-1] if self.fn_stack else None, node.lineno))
            self.generic_visit(node)

        def visit_Dict(self, node: ast.Dict) -> None:
            for key, val in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "verify"
                    and isinstance(val, ast.Constant)
                    and val.value is False
                ):
                    found.append((self.rel_path, self.fn_stack[-1] if self.fn_stack else None, node.lineno))
            self.generic_visit(node)

    for py_file in sorted(spend_app_dir.rglob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        if "verify" not in text:
            continue
        rel = py_file.relative_to(spend_app_dir).as_posix()
        tree = ast.parse(text, filename=str(py_file))
        Visitor(rel).visit(tree)

    assert found, "Expected verify=False in _antigravity_loopback_client"
    disallowed = [
        entry for entry in found if (entry[0], entry[1]) != ("limits.py", "_antigravity_loopback_client")
    ]
    assert not disallowed, f"Disallowed verify=False occurrences: {disallowed}"


def test_parse_trajectory_additive_cache_and_incomplete_skip() -> None:
    from datetime import UTC, datetime
    from spend_app.adapters.antigravity_local import canonical_model, parse_trajectory

    assert canonical_model("gemini-3.8-flash") == "antigravity:gemini-3.8-flash"
    payload = {
        "trajectory": {
            "cascadeId": "conversation-1",
            "steps": [
                {},
                {},
                {"metadata": {"createdAt": "2026-09-02T17:30:13Z", "completedAt": "2026-09-02T17:30:20Z"}},
            ],
            "executorMetadatas": [
                {"executionId": "execution-1", "cascadeConfig": {"plannerConfig": {"modelName": "gemini-3.8-flash-high"}}}
            ],
            "generatorMetadata": [
                {"chatModel": {"usage": {}}},
                {
                    "executionId": "execution-1",
                    "stepIndices": [2],
                    "chatModel": {
                        "responseModel": "gemini-3.8-flash",
                        "usage": {
                            "inputTokens": "4068",
                            "cacheReadTokens": "16428",
                            "outputTokens": "131",
                            "thinkingOutputTokens": "56",
                            "responseId": "response-1",
                        },
                    },
                },
                {
                    "chatModel": {
                        "responseModel": "claude-sonnet-4-6",
                        "usage": {"inputTokens": "10", "outputTokens": "2", "messageId": "m-2"},
                    }
                },
            ],
        }
    }
    rows = parse_trajectory(
        payload,
        summary={
            "lastModifiedTime": "2026-09-02T17:31:00Z",
            "workspaces": [{"workspaceFolderAbsoluteUri": "file:///C:/Dev/ExampleProject"}],
        },
    )
    assert len(rows) == 2
    first, second = rows
    assert (first.source, first.tool_key, first.model_key) == ("antigravity_local", "antigravity", "antigravity:gemini-3.8-flash-high")
    assert first.occurred_at == datetime(2026, 9, 2, 17, 30, 20, tzinfo=UTC)
    assert (first.session_id, first.project) == ("conversation-1", "ExampleProject")
    assert (first.input_tokens, first.cached_input_tokens, first.output_tokens, first.reasoning_tokens, first.cache_write_tokens) == (
        4068 + 16428, 16428, 131, 56, 0
    )
    assert (second.model_key, second.input_tokens, second.cached_input_tokens) == ("antigravity:claude-sonnet-4-6", 10, 0)


def test_gemini_38_flash_published_rate_uses_distinct_cache_price(pricing_engine) -> None:
    from datetime import UTC, datetime
    from decimal import Decimal

    cost = pricing_engine.compute(
        model_key="antigravity:gemini-3.8-flash-high",
        occurred_at=datetime(2026, 9, 2, 17, 30, tzinfo=UTC),
        input_tokens=4068 + 16428,
        cached_input_tokens=16428,
        cache_write_tokens=0,
        output_tokens=131,
    )
    assert cost == Decimal("0.00477435")


def _mock_ag_history(monkeypatch, count: int):
    from contextlib import nullcontext
    from spend_app.adapters import antigravity_local as adapter

    adapter.reset_state()
    monkeypatch.setattr(adapter, "_TRAJECTORY_SIGNATURES", {})
    monkeypatch.setattr(adapter, "_antigravity_local_connection", lambda: ("https://127.0.0.1:1234", "fixture"))
    monkeypatch.setattr(adapter.httpx, "Client", lambda **kwargs: nullcontext(object()))
    clock = [0.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    summaries = {
        str(i): {"trajectoryId": str(i), "lastModifiedTime": "2026-11-01T12:00:00Z", "stepCount": 1}
        for i in range(count)
    }
    fetched: list[str] = []

    def rpc(client, *, method, payload, **kwargs):
        if method == "GetAllCascadeTrajectories":
            return {"trajectorySummaries": summaries}
        sid = payload["cascadeId"]
        fetched.append(sid)
        return {
            "trajectory": {
                "cascadeId": sid,
                "generatorMetadata": [
                    {
                        "chatModel": {
                            "responseModel": "gemini-3.8-flash-high",
                            "usage": {
                                "inputTokens": 100,
                                "cacheReadTokens": 200,
                                "outputTokens": 10,
                                "responseId": f"response-{sid}",
                            },
                        }
                    }
                ],
            }
        }

    monkeypatch.setattr(adapter, "_rpc_json", rpc)
    return adapter, fetched, clock, rpc


def _ag_saved_history(database: Path):
    from spend_app.db import connect

    with connect(database) as connection:
        return tuple(
            connection.execute("SELECT COUNT(*), SUM(input_tokens), SUM(output_tokens) FROM usage_events").fetchone()
        )


def test_history_larger_than_one_batch_resumes_without_losing_or_duplicating_usage(
    tmp_path: Path, monkeypatch, pricing_engine
) -> None:
    adapter, fetched, _, _ = _mock_ag_history(monkeypatch, 4)
    monkeypatch.setattr(adapter, "MAX_TRAJECTORIES_PER_PASS", 3)
    database = tmp_path / "spend.db"

    first = adapter.ingest(database_path=database, pricing=pricing_engine)
    assert first["status"] == "partial"
    assert first["trajectoriesFetched"] == 3
    assert _ag_saved_history(database) == (3, 900, 30)
    second = adapter.ingest(database_path=database, pricing=pricing_engine)
    assert second["status"] == "success"
    assert second["trajectoriesFetched"] == 1
    assert fetched == ["0", "1", "2", "3"]
    assert _ag_saved_history(database) == (4, 1_200, 40)

    # Restarting drops the optimization cache, but stable response IDs keep
    # persisted requests and their cost from being counted twice.
    adapter.reset_state()
    adapter.ingest(database_path=database, pricing=pricing_engine)
    adapter.ingest(database_path=database, pricing=pricing_engine)
    assert _ag_saved_history(database) == (4, 1_200, 40)


def test_reporting_deadline_and_rpc_failure_preserve_progress_and_resume(
    tmp_path: Path, monkeypatch, pricing_engine
) -> None:
    import httpx

    # Deadline partial resume
    adapter, fetched, clock, rpc = _mock_ag_history(monkeypatch, 2)
    db_deadline = tmp_path / "deadline.db"

    def slow_rpc(*args, **kwargs):
        result = rpc(*args, **kwargs)
        if kwargs["method"] == "GetCascadeTrajectory":
            clock[0] += adapter.REPORTING_TIMEOUT_SECONDS
        return result

    monkeypatch.setattr(adapter, "_rpc_json", slow_rpc)
    assert adapter.ingest(database_path=db_deadline, pricing=pricing_engine)["status"] == "partial"
    assert _ag_saved_history(db_deadline) == (1, 300, 10)
    assert adapter.ingest(database_path=db_deadline, pricing=pricing_engine)["status"] == "success"
    assert fetched == ["0", "1"]
    assert _ag_saved_history(db_deadline) == (2, 600, 20)

    # Single-trajectory RPC timeout keeps completed histories and retries failed one
    adapter, fetched, _, rpc = _mock_ag_history(monkeypatch, 2)
    db_retry = tmp_path / "retry.db"

    def failing_rpc(*args, **kwargs):
        if kwargs["method"] == "GetCascadeTrajectory" and kwargs["payload"]["cascadeId"] == "1":
            raise httpx.ReadTimeout("synthetic timeout")
        return rpc(*args, **kwargs)

    monkeypatch.setattr(adapter, "_rpc_json", failing_rpc)
    assert adapter.ingest(database_path=db_retry, pricing=pricing_engine)["status"] == "partial"
    assert _ag_saved_history(db_retry) == (1, 300, 10)
    monkeypatch.setattr(adapter, "_rpc_json", rpc)
    assert adapter.ingest(database_path=db_retry, pricing=pricing_engine)["status"] == "success"
    assert fetched == ["0", "1"]
    assert _ag_saved_history(db_retry) == (2, 600, 20)


def test_failed_persistence_does_not_advance_history_cache(
    tmp_path: Path, monkeypatch, pricing_engine
) -> None:
    adapter, fetched, _, _ = _mock_ag_history(monkeypatch, 1)
    persist = adapter.persist_rows
    monkeypatch.setattr(
        adapter, "persist_rows", lambda **_kw: (_ for _ in ()).throw(OSError("synthetic database error"))
    )
    with pytest.raises(OSError, match="synthetic database error"):
        adapter.ingest(database_path=tmp_path / "spend.db", pricing=None)
    assert not adapter._TRAJECTORY_SIGNATURES
    monkeypatch.setattr(adapter, "persist_rows", persist)
    result = adapter.ingest(database_path=tmp_path / "spend.db", pricing=pricing_engine)
    assert result["status"] == "success"
    assert fetched == ["0", "0"]
