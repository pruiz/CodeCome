# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

"""Contract smoke tests against a real V2 process and a loopback-only fake model.

No real provider is selected. Server state/config/data live in pytest's workspace.
Run explicitly with: pytest -q tests/test_opencode_v2_live.py --basetemp=tmp/pytest-v2-live
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import time
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from opencode.serve import ServerRunner


class LocalModel(BaseHTTPRequestHandler):
    requests: list[dict] = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        assert self.path == "/v1/chat/completions"
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(payload)
        assert payload["model"] == "mockmodel"
        if getattr(self.server, "block_requests", False):
            self.server.request_started.set()
            self.server.release_request.wait(timeout=10)
            return
        if getattr(self.server, "fail_requests", False):
            body = json.dumps({"error": {"type": "invalid_request_error",
                                        "message": "Deterministic local provider failure"}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for delta, finish in [({"role": "assistant"}, None),
                              ({"content": "Verified local V2 response."}, None), ({}, "stop")]:
            chunk = {"id": "mock-v2", "object": "chat.completion.chunk", "created": 1,
                     "model": "mockmodel", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


@pytest.fixture
def v2_server(monkeypatch, tmp_path):
    if not shutil.which("opencode"):
        pytest.skip("Live contract tests require OpenCode V2 in PATH")
    version = subprocess.check_output(["opencode", "--version"], text=True).strip()
    if "2." not in version:
        pytest.skip(f"Live contract tests require V2, found {version}")
    for key in list(os.environ):
        if key.startswith("OPENCODE_") or key.lower() in {
            "http_proxy", "https_proxy", "all_proxy", "no_proxy"
        }:
            monkeypatch.delenv(key, raising=False)
    # Verify the installed binary's project-disable flag actually excludes ancestors.
    (tmp_path / "opencode.json").write_text(json.dumps({"username": "ancestor-must-not-load"}))
    monkeypatch.setenv("OPENCODE_CONFIG_PROJECT_DISABLE", "1")
    monkeypatch.setenv("OPENCODE_DISABLE_PROJECT_CONFIG", "1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1")
    provider = ThreadingHTTPServer(("127.0.0.1", 0), LocalModel)
    provider.requests = []
    # Defense in depth: HTTP clients honoring proxy variables cannot egress remotely.
    # Local HTTP control/provider calls bypass proxies explicitly or via NO_PROXY.
    for key in ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"]:
        monkeypatch.setenv(key, f"http://127.0.0.1:{provider.server_port}")
    thread = threading.Thread(target=provider.serve_forever, daemon=True)
    thread.start()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = {
        "plugins": [], "update": "disable", "share": "disabled", "snapshots": False,
        "compaction": {"auto": False},
        "policies": [{"action": "provider.use", "resource": "*", "effect": "deny"},
                     {"action": "provider.use", "resource": "test", "effect": "allow"},
                     *[{"action": action, "resource": "*", "effect": "deny"}
                       for action in ["plugin.use", "mcp.use", "skill.use", "websearch.use",
                                      "tool.use", "integration.connect"]],
                     {"action": "integration.use", "resource": "*", "effect": "deny"},
                     {"action": "integration.use", "resource": "test", "effect": "allow"}],
        "providers": {"test": {"package": "aisdk:@ai-sdk/openai-compatible",
                              "settings": {"baseURL": f"http://127.0.0.1:{provider.server_port}/v1",
                                           "apiKey": "local-test-only"},
                              "models": {"mockmodel": {"limit": {"context": 200000, "output": 4096}}}}},
        "agents": {"test": {"mode": "primary", "model": "test/mockmodel",
                            "system": "Use the local deterministic test model only."}},
    }
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps(config))
    monkeypatch.setenv("MOCKLLM_PORT", str(provider.server_port))
    monkeypatch.setenv("OPENCODE_DB", str(tmp_path / "opencode.db"))
    for key, name in [("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"),
                      ("XDG_CACHE_HOME", "cache"), ("XDG_STATE_HOME", "state")]:
        monkeypatch.setenv(key, str(tmp_path / name))
    runner = ServerRunner()
    try:
        info = runner.start(cwd=workspace, log_level="WARN")
        yield info, workspace, provider
    finally:
        if hasattr(provider, "release_request"):
            provider.release_request.set()
        runner.stop()
        provider.shutdown()
        provider.server_close()
        thread.join(timeout=5)


def request(info, path, body=None):
    headers = {"Authorization": "Basic " + base64.b64encode(
        ("opencode:" + info.password).encode()).decode()}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(info.base_url + path, data=data, headers=headers)
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20) as response:
        body = response.read()
        return json.loads(body) if body else None


def collect_native_execution(info, session_id, text):
    """Subscribe first, then submit; verify real native wire events, not fabricated mocks."""
    headers = {"Authorization": "Basic " + base64.b64encode(
        ("opencode:" + info.password).encode()).decode(), "Accept": "text/event-stream"}
    req = urllib.request.Request(info.base_url + "/api/event", headers=headers)
    deadline = time.monotonic() + 20
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=2) as stream:
        initial = stream.readline().decode().strip()
        assert initial.startswith("data: ")
        assert json.loads(initial[6:])["type"] == "server.connected"
        accepted = request(info, f"/api/session/{session_id}/prompt", {"text": text})
        events = []
        for line in stream:
            assert time.monotonic() < deadline, "Native execution exceeded overall deadline"
            line = line.decode().strip()
            if not line.startswith("data: "):
                continue
            event = json.loads(line[6:])
            if event.get("data", {}).get("sessionID") != session_id:
                continue
            events.append(event)
            if event["type"] in {"session.execution.succeeded", "session.execution.failed",
                                 "session.execution.interrupted"}:
                return accepted, events
    raise AssertionError("Native execution stream closed before a terminal event")


@pytest.mark.slow
def test_actual_v2_server_contract_and_prompt(v2_server):
    info, workspace, provider = v2_server
    identity = request(info, "/api/info")
    assert identity["version"].startswith("2.")
    entries = request(info, "/api/config")
    assert "ancestor-must-not-load" not in json.dumps(entries), entries
    assert "opencode-websearch" not in json.dumps(entries), entries
    schema = request(info, "/openapi.json")
    assert "/api/session/{sessionID}/prompt" in schema["paths"]
    # The actual 2.5.1 Model.Ref is an object, not the website's newer string contract.
    assert "providerID" in schema["components"]["schemas"]["Model.Ref"]["properties"]
    created = request(info, "/api/session", {
        "title": "CodeCome isolated V2 contract test", "agent": "test",
        "model": {"providerID": "test", "id": "mockmodel"},
        "location": {"directory": str(workspace)},
    })["data"]
    sid = created["id"]
    assert created["location"]["directory"] == str(workspace)
    assert created["model"]["providerID"] == "test"
    assert created["model"]["id"] == "mockmodel"
    accepted, native = collect_native_execution(info, sid, "Reply once.")
    assert accepted["data"]["type"] == "user"
    assert native[-1]["type"] == "session.execution.succeeded"
    assert any(e["type"] == "session.step.ended" and e["data"]["finish"] == "stop" for e in native)
    assert any(e["type"] == "session.text.ended" and e["data"]["text"] ==
               "Verified local V2 response." for e in native)
    # V2's wait endpoint is a blocking completion contract, not an inbox acknowledgement.
    completed = request(info, f"/api/experimental/session/{sid}/wait", {})
    messages = request(info, f"/api/session/{sid}/message?order=asc")
    assistant = [m for m in messages["data"] if m["type"] == "assistant"]
    assert assistant, json.dumps({"completed": completed, "messages": messages,
                                  "provider_request_count": len(provider.requests)}, indent=2)
    assert any(c.get("text") == "Verified local V2 response."
               for m in assistant for c in m["content"] if c["type"] == "text")
    assert assistant[-1]["finish"] == "stop"
    assert provider.requests and all(r["model"] == "mockmodel" for r in provider.requests)
    assert sid not in request(info, "/api/session/active")["data"]
    assert request(info, f"/api/session/{sid}")["data"]["outcome"] == "succeeded"


@pytest.mark.slow
def test_actual_v2_execution_failure_is_not_prompt_success(v2_server):
    info, workspace, provider = v2_server
    provider.fail_requests = True
    sid = request(info, "/api/session", {
        "title": "CodeCome isolated failure test", "agent": "test",
        "model": {"providerID": "test", "id": "mockmodel"},
        "location": {"directory": str(workspace)},
    })["data"]["id"]
    accepted, native = collect_native_execution(info, sid, "Fail deterministically.")
    assert accepted["data"]["type"] == "user"
    assert native[-1]["type"] == "session.execution.failed"
    request(info, f"/api/experimental/session/{sid}/wait", {})
    session = request(info, f"/api/session/{sid}")["data"]
    assert session["outcome"] == "failed"
    messages = request(info, f"/api/session/{sid}/message?order=asc")["data"]
    assert any(m["type"] == "idle" and m["outcome"] == "failed" for m in messages)
    assert "Deterministic local provider failure" in json.dumps(messages), messages
    assert provider.requests and all(r["model"] == "mockmodel" for r in provider.requests)


@pytest.mark.slow
def test_actual_v2_interrupt_is_not_success(v2_server):
    info, workspace, provider = v2_server
    provider.block_requests = True
    provider.request_started = threading.Event()
    provider.release_request = threading.Event()
    sid = request(info, "/api/session", {
        "title": "CodeCome isolated interruption test", "agent": "test",
        "model": {"providerID": "test", "id": "mockmodel"},
        "location": {"directory": str(workspace)},
    })["data"]["id"]
    interrupted = {}

    def cancel_when_started():
        try:
            assert provider.request_started.wait(timeout=10), "Local model request never started"
            assert sid in request(info, "/api/session/active")["data"]
            interrupted["reply"] = request(info, f"/api/session/{sid}/interrupt", {})
        except Exception as exc:
            interrupted["error"] = exc
        finally:
            provider.release_request.set()

    cancel = threading.Thread(target=cancel_when_started, daemon=True)
    cancel.start()
    try:
        accepted, native = collect_native_execution(info, sid, "Wait for cancellation.")
    finally:
        provider.release_request.set()
        cancel.join(timeout=12)
    assert not cancel.is_alive()
    assert "error" not in interrupted, interrupted
    assert accepted["data"]["type"] == "user"
    assert native[-1]["type"] == "session.execution.interrupted"
    assert interrupted["reply"]["interrupted"] is True
    request(info, f"/api/experimental/session/{sid}/wait", {})
    assert request(info, f"/api/session/{sid}")["data"]["outcome"] == "interrupted"
    assert sid not in request(info, "/api/session/active")["data"]
