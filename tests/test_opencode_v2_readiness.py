# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from conftest import load_tool_module


@pytest.mark.parametrize("data", [None, "<!doctype html>", [], {"healthy": True},
                                  {"version": "1.14.50", "pid": 1},
                                  {"version": "3.0.0", "pid": 1},
                                  {"version": "2.5.1", "pid": True},
                                  {"version": "2.5.1", "pid": 0}])
def test_readiness_rejects_non_v2_identity(data):
    serve = load_tool_module("serve_readiness_test", "tools/opencode/serve.py")
    assert not serve._is_v2_server_info(data)


def test_readiness_accepts_actual_v2_identity():
    serve = load_tool_module("serve_readiness_test", "tools/opencode/serve.py")
    assert serve._is_v2_server_info({"version": "2.5.1", "pid": 123,
                                   "urls": ["http://127.0.0.1:4096"], "paths": {"tmp": "tmp"}})


def test_start_probes_v2_endpoint(monkeypatch, tmp_path):
    serve = load_tool_module("serve_readiness_test", "tools/opencode/serve.py")
    monkeypatch.setattr(serve, "_build_log_path", lambda: tmp_path / "serve.log")
    fetch = MagicMock(return_value={"version": "2.5.1", "pid": 123})
    monkeypatch.setattr(serve, "_try_fetch_json", fetch)
    monkeypatch.setattr(serve.ServerRunner, "_start_exit_monitor", lambda *args: None)
    proc = MagicMock(pid=123)
    proc.poll.return_value = None
    popen = MagicMock(return_value=proc)
    monkeypatch.setattr(serve.subprocess, "Popen", popen)
    monkeypatch.setenv("OPENCODE_PASSWORD", "inherited-password-must-not-win")
    info = serve.ServerRunner().start(port=4096, cwd=tmp_path)
    env = popen.call_args.kwargs["env"]
    assert env["OPENCODE_PASSWORD"] == info.password
    assert env["OPENCODE_SERVER_PASSWORD"] == info.password
    assert info.pid == 123
    assert fetch.call_args.args[0] == "http://127.0.0.1:4096/api/info"
    assert fetch.call_args.kwargs["auth_token"] == info.password


def test_failed_readiness_has_actionable_error(monkeypatch, tmp_path):
    serve = load_tool_module("serve_readiness_test", "tools/opencode/serve.py")
    monkeypatch.setattr(serve, "_build_log_path", lambda: tmp_path / "serve.log")
    monkeypatch.setattr(serve, "_HEALTH_TIMEOUT_S", 0)
    proc = MagicMock()
    proc.poll.return_value = None
    monkeypatch.setattr(serve.subprocess, "Popen", MagicMock(return_value=proc))
    monkeypatch.setattr(serve.ServerRunner, "_kill", lambda *args: None)
    with pytest.raises(serve.ServerRunnerError, match="Readiness probe .*api/info.*valid OpenCode V2"):
        serve.ServerRunner().start(port=4096, cwd=tmp_path)


def test_interrupted_start_cleans_up_owned_child(monkeypatch, tmp_path):
    serve = load_tool_module("serve_readiness_test", "tools/opencode/serve.py")
    monkeypatch.setattr(serve, "_build_log_path", lambda: tmp_path / "serve.log")
    proc = MagicMock(pid=123)
    proc.poll.return_value = None
    monkeypatch.setattr(serve.subprocess, "Popen", MagicMock(return_value=proc))
    monkeypatch.setattr(serve, "_try_fetch_json", MagicMock(side_effect=KeyboardInterrupt))
    kill = MagicMock()
    monkeypatch.setattr(serve.ServerRunner, "_kill", kill)
    runner = serve.ServerRunner()
    with pytest.raises(KeyboardInterrupt):
        runner.start(port=4096, cwd=tmp_path)
    kill.assert_called_once_with(proc)
    assert runner.info is None


def test_cleanup_signals_owned_group_after_parent_exit(monkeypatch):
    serve = load_tool_module("serve_readiness_test", "tools/opencode/serve.py")
    proc = MagicMock(pid=123)
    proc.poll.return_value = 1
    killpg = MagicMock()
    monkeypatch.setattr(serve.os, "killpg", killpg)
    serve.ServerRunner._kill(proc)
    assert killpg.call_args_list[0].args == (123, serve.signal.SIGTERM)
    assert killpg.call_args_list[-1].args == (123, serve.signal.SIGKILL)
    proc.wait.assert_called_once()
