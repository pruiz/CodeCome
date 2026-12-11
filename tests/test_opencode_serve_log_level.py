# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from conftest import load_tool_module


@pytest.mark.parametrize(
    ("log_level", "expected"),
    [(None, "warn"), ("WARN", "warn"), ("DEBUG", "debug"), ("INFO", "info"),
     ("ERROR", "error"), ("WaRnInG", "warning"), ("warn", "warn")],
)
def test_server_normalizes_log_level(monkeypatch, tmp_path, log_level, expected):
    serve = load_tool_module("opencode_serve_log_level_test", "tools/opencode/serve.py")
    log_path = tmp_path / "serve.log"
    monkeypatch.setattr(serve, "_build_log_path", lambda: log_path)
    monkeypatch.setattr(serve, "_try_fetch_json", lambda *args, **kwargs: {"version": "2.5.1", "pid": 123})
    monkeypatch.setattr(serve.ServerRunner, "_start_exit_monitor", lambda *args: None)
    proc = MagicMock()
    proc.poll.return_value = None
    proc.pid = 123
    popen = MagicMock(return_value=proc)
    monkeypatch.setattr(serve.subprocess, "Popen", popen)

    runner = serve.ServerRunner()
    kwargs = {} if log_level is None else {"log_level": log_level}
    try:
        runner.start(port=4096, cwd=tmp_path, **kwargs)
        cmd = popen.call_args.args[0]
        assert cmd[cmd.index("--log-level") + 1] == expected
        assert cmd[:2] == ["opencode", "serve"]
        popen.assert_called_once()
    finally:
        popen.call_args.kwargs["stdout"].close()
