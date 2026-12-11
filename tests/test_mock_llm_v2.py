# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

"""Focused local-provider and parity lifecycle regressions; no external LLMs."""
from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from conftest import ROOT
from test_mock_llm_parity import load_parity_module


@pytest.mark.parametrize("status", [429, 500])
@pytest.mark.parametrize("after", [0, 1, 2])
def test_error_injection_is_real_http_and_persistent(status, after):
    mod = load_parity_module()
    kwargs = {f"after_{status}": after}
    info = mod.start_mock_server(ROOT / "tools/mock-llm-scripts/basic.json", **kwargs)
    try:
        # Health/model discovery does not consume the injection threshold.
        with urllib.request.urlopen(f"http://127.0.0.1:{info.port}/v1/models", timeout=2) as response:
            assert response.status == 200
        for index in range(after + 3):
            request = urllib.request.Request(
                f"http://127.0.0.1:{info.port}/v1/chat/completions",
                data=json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode(),
                headers={"Content-Type": "application/json"},
            )
            if index < after:
                with urllib.request.urlopen(request, timeout=2) as response:
                    body = response.read().decode()
                    assert response.status == 200
                    assert "Hello world!" in body
                    assert body.endswith("data: [DONE]\n\n")
            else:
                with pytest.raises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request, timeout=2)
                assert caught.value.code == status
                assert "error" in json.loads(caught.value.read())
        assert info.server.RequestHandlerClass.request_count == after + 3
    finally:
        mod.stop_mock_server(info)
    assert not info.thread.is_alive()


def test_large_equal_length_outputs_must_not_establish_false_parity():
    mod = load_parity_module()
    def event(output):
        return {"type": "tool_use", "part": {"tool": "read", "state": {
            "status": "completed", "input": {"path": "x"}, "output": output}}}
    assert mod.compare_events([event("x" * 500)], [event("y" * 500)])[0] is False
    assert mod.compare_events([event("x" * 500)], [event("x" * 500)])[0] is True


def test_only_observed_permission_rejection_feedback_is_equivalent():
    mod = load_parity_module()
    def event(error):
        return {"type": "tool_use", "part": {"tool": "read", "state": {
            "status": "error", "input": {"path": "x"}, "error": error}}}
    reference = event("This non-interactive run cannot ask the user for permission, so the request was rejected. Continue without this action.")
    assert mod.compare_events([reference], [event("Auto-rejected by CodeCome configuration")])[0] is True
    assert mod.compare_events([reference], [event("Invalid arguments for tool read")])[0] is False


def test_verified_cli_and_native_tool_envelopes_preserve_results():
    mod = load_parity_module()
    cli = {"type": "tool_use", "part": {
        "id": "call_1", "partID": "volatile", "type": "tool", "tool": "shell",
        "state": {"status": "completed", "input": {"command": "echo hi"}, "title": "shell",
                  "output": "first", "metadata": {"content": [{"text": "first"}, {"text": "second"}],
                      "metadata": {"exit": 0}, "rawInput": "raw", "providerResult": {"executed": False}}}}}
    native = {"type": "tool_use", "part": {"id": "msg_1:tool:call_1", "type": "tool", "tool": "shell",
        "state": {"id": "call_1", "sessionID": "ses_1", "assistantMessageID": "msg_1", "executed": False,
                  "status": "completed", "input": {"command": "echo hi"}, "output": "first\nsecond",
                  "content": [{"text": "first"}, {"text": "second"}], "metadata": {"exit": 0}}}}
    assert mod.compare_events([cli], [native]) == (True, "")
    native["part"]["state"]["content"][1]["text"] = "different"
    assert mod.compare_events([cli], [native])[0] is False
    native["part"]["state"]["content"][1]["text"] = "second"
    native["part"]["state"]["metadata"]["exit"] = 1
    assert mod.compare_events([cli], [native])[0] is False


def test_verified_v2_cli_and_native_adapter_metadata_normalize():
    mod = load_parity_module()
    cli = [
        {"type": "step_start", "part": {"type": "step-start", "snapshot": "volatile"}},
        {"type": "text", "part": {"type": "text", "text": "Hello world!"}},
        {"type": "step_finish", "part": {"type": "step-finish", "reason": "stop", "cost": 0, "tokens": {}}},
    ]
    native = [
        {"type": "session.status", "properties": {"status": {"type": "busy"}}},
        {"type": "step_start", "part": {"agent": "test", "assistantMessageID": "msg_1", "started": 123,
                                            "model": {"providerID": "test", "id": "mockmodel", "variant": "default"}}},
        {"type": "text", "part": {"type": "text", "text": "Hello world!", "native": {}}},
        {"type": "step_finish", "part": {"assistantMessageID": "msg_1", "reason": "stop", "finish": "stop",
                                             "rawFinish": "stop", "files": [], "cost": 0, "tokens": {}}},
        {"type": "session.status", "properties": {"status": {"type": "idle"}}},
    ]
    assert mod.compare_events(cli, native) == (True, "")
    native[2]["part"]["text"] = "Different output"
    assert mod.compare_events(cli, native)[0] is False


def test_empty_lifecycle_streams_do_not_establish_parity():
    mod = load_parity_module()
    assert mod.compare_events([], [])[0] is False
    assert mod.compare_events([{"type": "server.connected"}], [{"type": "server.connected"}])[0] is False


def test_provider_counters_are_isolated():
    mod = load_parity_module()
    first = mod.start_mock_server(ROOT / "tools/mock-llm-scripts/basic.json", after_429=0)
    second = mod.start_mock_server(ROOT / "tools/mock-llm-scripts/basic.json")
    try:
        assert first.server.RequestHandlerClass is not second.server.RequestHandlerClass
        first.server.RequestHandlerClass.request_count = 4
        assert second.server.RequestHandlerClass.request_count == 0
        assert second.server.RequestHandlerClass.after_429 == -1
    finally:
        mod.stop_mock_server(first)
        mod.stop_mock_server(second)


@pytest.mark.parametrize("returncode,stdout", [(1, ""), (1, '{"type":"text"}\n'), (0, "noise\n")])
def test_reference_never_succeeds_with_nonzero_or_no_events(monkeypatch, returncode, stdout):
    mod = load_parity_module()
    calls = []
    def popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=returncode, communicate=lambda **kw: (stdout, "failure"))
    monkeypatch.setattr(mod.subprocess, "Popen", popen)
    with pytest.raises(RuntimeError):
        mod.run_reference("hi", "test/mockmodel", "test", 1)
    assert "--standalone" in calls[0][0]
    assert calls[0][1]["start_new_session"] is True


def test_reference_timeout_kills_owned_process_group(monkeypatch):
    mod = load_parity_module()
    calls = []
    responses = iter([subprocess.TimeoutExpired("opencode", 1), ('{"type":"text"}', "retrying")])
    def communicate(**kwargs):
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **kw: SimpleNamespace(pid=999, communicate=communicate))
    monkeypatch.setattr(mod.os, "killpg", lambda pid, sig: calls.append((pid, sig)))
    with pytest.raises(RuntimeError, match="timed out"):
        mod.run_reference("hi", "test/mockmodel", "test", 1)
    assert calls == [(999, mod.signal.SIGKILL)]


@pytest.mark.parametrize("ready,hang", [(False, False), (True, True), (True, False)])
def test_serve_subscribes_before_prompt_and_bounds_consumer(monkeypatch, ready, hang):
    mod = load_parity_module()
    calls = []
    stopped = threading.Event()
    class Runner:
        def start(self, **kwargs):
            return SimpleNamespace(base_url="http://local", password="password")
        def stop(self):
            calls.append("server-stop")
    class Loop:
        def __init__(self, *args, **kwargs):
            pass
        def wait_until_ready(self, timeout):
            calls.append("ready")
            if not ready:
                raise TimeoutError("SSE was not ready")
        def run(self, render, record_raw_event_fn=None):
            if hang or not ready:
                stopped.wait(2)
            else:
                render(None, "1", "recon", {"type": "text", "part": {"text": "hi"}})
            return SimpleNamespace(session_stalled=False)
        def stop(self):
            calls.append("loop-stop")
            stopped.set()
    monkeypatch.setattr(mod, "ServerRunner", Runner)
    monkeypatch.setattr(mod, "PhaseEventLoop", Loop)
    monkeypatch.setattr(mod, "create_session", lambda *args: "ses_test")
    monkeypatch.setattr(mod, "send_prompt_to_session", lambda *args: calls.append("prompt"))
    if ready and not hang:
        assert mod.run_serve("hi", "test/mockmodel", "test", .01)[0]["type"] == "text"
    else:
        with pytest.raises((RuntimeError, TimeoutError), match="ready|timed out"):
            mod.run_serve("hi", "test/mockmodel", "test", .01)
    if ready:
        assert calls.index("ready") < calls.index("prompt")
    else:
        assert "prompt" not in calls
    assert calls[-2:] == ["loop-stop", "server-stop"]
