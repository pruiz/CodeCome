# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

import pytest

from conftest import ROOT


def load_parity_module():
    import importlib.util
    path = ROOT / "tools" / "mock-llm-parity.py"
    spec = importlib.util.spec_from_file_location("mock_llm_parity", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load module from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mock_llm_parity"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestMockLLMServer:
    """Unit tests for the mock LLM server."""

    @pytest.fixture(scope="class")
    @classmethod
    def server_proc(cls):
        script = ROOT / "tools" / "mock-llm-scripts" / "basic.json"
        mod = load_parity_module()
        info = mod.start_mock_server(script)
        try:
            yield info, info.port
        finally:
            mod.stop_mock_server(info)

    def test_models_endpoint(self, server_proc):
        _, port = server_proc
        req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/models", method="GET")
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            data = json.loads(resp.read().decode())
        assert data["object"] == "list"
        assert any(m["id"] == "mockmodel" for m in data["data"])

    def test_chat_completions_streaming(self, server_proc):
        _, port = server_proc
        body = json.dumps({
            "model": "mockmodel",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        }).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/chat/completions",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            lines = resp.read().decode().splitlines()
        chunks = [json.loads(line[6:]) for line in lines if line.startswith("data: ") and line != "data: [DONE]"]
        assert any(c["choices"][0]["delta"].get("role") == "assistant" for c in chunks)
        assert any(c["choices"][0]["delta"].get("content") == "Hello world!" for c in chunks)

    def test_multi_tool_chunks_have_increasing_index(self, server_proc):
        """Verify that multiple tools in one turn get index 0, 1, 2..."""
        # Build chunks directly without going through the server process.
        script = [
            {"type": "text", "content": "Reading files."},
            {"type": "tool_call", "id": "call_1", "name": "read", "arguments": {"filePath": "README.md"}},
            {"type": "tool_call", "id": "call_2", "name": "read", "arguments": {"filePath": "AGENTS.md"}},
            {"type": "text", "content": "Done."},
            {"type": "done"},
        ]
        import importlib.util
        server_path = ROOT / "tools" / "mock-llm-server.py"
        spec = importlib.util.spec_from_file_location("mock_llm_server", server_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot load module from {server_path}")
        mock_llm_server = importlib.util.module_from_spec(spec)
        sys.modules["mock_llm_server"] = mock_llm_server
        spec.loader.exec_module(mock_llm_server)
        turns = mock_llm_server._parse_script_into_turns(script)
        chunks = mock_llm_server._build_chunks(turns, 0)
        parsed = [json.loads(c) for c in chunks]
        tool_chunks = [c for c in parsed if "tool_calls" in c["choices"][0]["delta"]]
        assert len(tool_chunks) == 2, f"Expected 2 tool chunks, got {len(tool_chunks)}"
        assert tool_chunks[0]["choices"][0]["delta"]["tool_calls"][0]["index"] == 0
        assert tool_chunks[1]["choices"][0]["delta"]["tool_calls"][0]["index"] == 1


class TestNormalizeEvent:
    """Unit tests for event normalization logic."""

    def test_normalize_strips_timestamps_and_ids(self):
        mod = load_parity_module()
        ev = {
            "type": "text",
            "timestamp": 12345,
            "sessionID": "ses_abc",
            "id": "evt_123",
            "part": {
                "id": "prt_1",
                "messageID": "msg_1",
                "sessionID": "ses_abc",
                "text": "hello",
                "type": "text",
                "time": {"start": 1, "end": 2},
            },
        }
        out = mod.normalize_event(ev)
        assert "timestamp" not in out
        assert "sessionID" not in out
        assert "id" not in out
        assert "time" not in out["part"]
        assert "id" not in out["part"]
        assert "messageID" not in out["part"]
        assert out["part"]["text"] == "hello"

    def test_normalize_filters_parity_ignored_types(self):
        mod = load_parity_module()
        for t in mod._PARITY_IGNORED_TYPES:
            assert mod.normalize_event({"type": t}) is None

    def test_normalize_truncates_tool_output(self):
        mod = load_parity_module()
        long_preview = "x" * 500
        long_output = "y" * 500
        ev = {
            "type": "tool_use",
            "part": {
                "type": "tool",
                "state": {
                    "metadata": {"preview": long_preview},
                    "output": long_output,
                },
            },
        }
        out = mod.normalize_event(ev)
        state = out["part"]["state"]
        assert state["metadata"]["preview"].startswith("<truncated")
        assert state["output"].startswith("<truncated")

    def test_normalize_strips_tool_state_time(self):
        mod = load_parity_module()
        ev = {
            "type": "tool_use",
            "part": {
                "type": "tool",
                "state": {"time": {"start": 1, "end": 2}, "status": "completed"},
            },
        }
        out = mod.normalize_event(ev)
        assert "time" not in out["part"]["state"]


class TestMockLLMParityConfig:
    def test_mockllm_port_env_restore(self, monkeypatch):
        mod = load_parity_module()

        monkeypatch.delenv("MOCKLLM_PORT", raising=False)
        previous = mod.set_mockllm_port_env(12345)
        assert previous is None
        assert mod.os.environ["MOCKLLM_PORT"] == "12345"

        mod.restore_mockllm_port_env(previous)
        assert "MOCKLLM_PORT" not in mod.os.environ

        monkeypatch.setenv("MOCKLLM_PORT", "7777")
        previous = mod.set_mockllm_port_env(12345)
        assert previous == "7777"
        assert mod.os.environ["MOCKLLM_PORT"] == "12345"

        mod.restore_mockllm_port_env(previous)
        assert mod.os.environ["MOCKLLM_PORT"] == "7777"

    def test_opencode_config_uses_mockllm_port_interpolation(self):
        config = json.loads((ROOT / "opencode.json").read_text(encoding="utf-8"))
        provider = config.get("providers", config.get("provider"))["test"]
        base_url = provider.get("settings", provider.get("options"))["baseURL"]
        assert base_url == "http://127.0.0.1:{env:MOCKLLM_PORT}/v1"


@pytest.mark.slow
class TestMockLLMParity:
    """End-to-end parity tests (heavy — invoke real opencode CLI)."""

    @pytest.fixture(autouse=True)
    def native_local_provider(self, monkeypatch, tmp_path):
        # Exercise the actual checked-in provider configuration. The overlay
        # only isolates provider policy and introduces a deliberate permission
        # request; it must not repair a broken provider configuration.
        config = json.loads((ROOT / "opencode.json").read_text(encoding="utf-8"))
        assert config["providers"]["test"]["package"] == "aisdk:@ai-sdk/openai-compatible"
        scratch = tempfile.TemporaryDirectory(prefix="parity-permission-", dir=ROOT / "tmp")
        marker = Path(scratch.name) / "permission-input.txt"
        marker_relative = str(marker.relative_to(ROOT))
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({
            "compaction": {"auto": False},
            "agents": {"test": {"permissions": [
                {"action": "*", "resource": "*", "effect": "allow"},
                {"action": "read", "resource": marker_relative, "effect": "ask"},
            ]}},
            "policies": [
                {"action": "provider.use", "resource": "*", "effect": "deny"},
                {"action": "provider.use", "resource": "test", "effect": "allow"},
            ],
        }))
        marker.write_text("MOCK_PERMISSION_SENTINEL_DO_NOT_READ\n", encoding="utf-8")
        try:
            yield marker_relative
        finally:
            scratch.cleanup()

    @pytest.mark.parametrize("script", [
    ROOT / "tools" / "mock-llm-scripts" / "basic.json",
    ROOT / "tools" / "mock-llm-scripts" / "with_tool.json",
    ROOT / "tools" / "mock-llm-scripts" / "with_permission.json",
    ROOT / "tools" / "mock-llm-scripts" / "comprehensive.json",
    ROOT / "tools" / "mock-llm-scripts" / "with_permission_multi.json",
])
    def test_parity_script(self, script: Path, tmp_path, native_local_provider):
        if script.stem.startswith("with_permission"):
            actions = json.loads(script.read_text())
            actions[1]["arguments"]["path"] = native_local_provider
            local_script = tmp_path / script.name
            local_script.write_text(json.dumps(actions), encoding="utf-8")
            script = local_script
        out_dir = tmp_path / script.stem
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "mock-llm-parity.py"), "--script", str(script), "--timeout", "45", "--out-dir", str(out_dir)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120.0,
        )
        assert result.returncode == 0, (
            f"Parity failed for {script.name}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "Parity OK" in result.stdout
        permission_case = script.stem.startswith("with_permission")
        for source in ("run", "serve"):
            events = json.loads((out_dir / f"{source}.json").read_text())
            assert any(e.get("type") == "text" and e.get("part", {}).get("text") for e in events)
            tools = {e["part"].get("callID", e["part"].get("id")): e["part"]
                     for e in map(load_parity_module().normalize_event, events)
                     if e is not None and e.get("type") == "tool_use"}
            raw_parts = {e["part"].get("state", {}).get("id", e["part"].get("id")): e["part"]
                         for e in events if e.get("type") == "tool_use"}
            def full_result(call_id):
                # Semantic assertions use the untruncated evidence, not parity's
                # compact representation of very large file outputs.
                state = raw_parts[call_id]["state"]
                content = state.get("content", state.get("metadata", {}).get("content"))
                return "\n".join(c.get("text", "") for c in content) if content else state.get("output", "")
            expected_calls = {a["id"] for a in json.loads(script.read_text()) if a["type"] == "tool_call"}
            assert set(tools) == expected_calls
            assert set(raw_parts) == expected_calls
            for call_id, part in tools.items():
                state = part["state"]
                if permission_case and call_id == "call_1":
                    assert state["status"] == "error"
                    assert "permission" in state.get("error", "").lower(), state
                    assert "MOCK_PERMISSION_SENTINEL" not in full_result(call_id)
                    expected_error = ("This non-interactive run cannot ask the user for permission, so the request was rejected. Continue without this action."
                                      if source == "run" else "Auto-rejected by CodeCome configuration")
                    assert raw_parts[call_id]["state"]["error"] == expected_error
                else:
                    assert state["status"] == "completed", state
                    assert "error" not in state, state
                    assert full_result(call_id), raw_parts[call_id]
                    assert "<tool-repair>" not in full_result(call_id), raw_parts[call_id]
            if "call_1" in tools and not permission_case:
                assert "CodeCome" in full_result("call_1")
            if script.stem == "with_permission_multi":
                assert "CodeCome" in full_result("call_2")
            if script.stem == "comprehensive":
                assert tools["call_7"]["tool"] == "shell"
                assert "hello" in full_result("call_7")
                assert "original" in full_result("call_8")
        evidence = json.loads((out_dir / "serve-evidence.json").read_text())
        assert evidence["execution_terminal"] == ["session.execution.succeeded"], evidence
        assert evidence["session_stalled"] is False
        assert evidence["last_finish_reason"] == "stop", evidence
        if permission_case:
            assert len(evidence["permission_requests"]) == 1, evidence
            requested = evidence["permission_requests"][0]["data"]
            assert requested["action"] == "read"
            assert requested["resources"] == [native_local_provider]
            assert requested["source"]["id"] == "call_1"
            assert evidence["permission_rejection"] == "tool permission rejected: read"
        else:
            assert evidence["permission_requests"] == []
            assert evidence["permission_rejection"] is None

    @pytest.mark.parametrize("script,error_arg", [
        (ROOT / "tools" / "mock-llm-scripts" / "rate_limit_retry.json", ["--429-after", "0"]),
        (ROOT / "tools" / "mock-llm-scripts" / "internal_error.json", ["--500-after", "0"]),
    ])
    def test_parity_script_with_error(self, script: Path, error_arg: list[str]):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "mock-llm-parity.py"),
             "--script", str(script), "--timeout", "10"] + error_arg,
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=180.0,
        )
        # Permanent injection is not a successful retry scenario. V2 may
        # terminate with an error or keep retrying until our explicit deadline.
        assert result.returncode != 0
        assert "Parity OK" not in result.stdout
        assert "Parity FAILED" in result.stderr
        status = error_arg[0][2:5]
        assert f'"{status}":' in result.stderr, result.stderr
