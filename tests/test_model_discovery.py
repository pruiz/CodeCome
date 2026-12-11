# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

import json
import sys
from unittest.mock import MagicMock

import pytest
from conftest import ROOT, load_tool_module


@pytest.fixture
def config(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    module = load_tool_module("codecome_config_v2", "tools/codecome/config.py")
    monkeypatch.setattr(module, "_read_codecome_yml_agent", lambda _: (None, None))
    monkeypatch.setattr(module, "_existing_service_url", lambda: "http://127.0.0.1:12345")
    for env in ("CODECOME_MODEL", "CODECOME_MODEL_VARIANT", "OPENCODE_ARGS"):
        monkeypatch.delenv(env, raising=False)
    return module


def result(data):
    return MagicMock(returncode=0, stdout=json.dumps({"data": data}))


@pytest.mark.parametrize("stdout,exit_code,expected", [("http://127.0.0.1:12345\n", 0, "http://127.0.0.1:12345"), ("stopped\n", 0, None), ("", 0, None), ("http://127.0.0.1:12345", 1, None), ("bad", 0, None), ("http://localhost extra", 0, None)])
def test_existing_service_status_contract(config, monkeypatch, stdout, exit_code, expected):
    module = load_tool_module("codecome_config_service_status", "tools/codecome/config.py")
    run = MagicMock(return_value=MagicMock(returncode=exit_code, stdout=stdout))
    monkeypatch.setattr(module.subprocess, "run", run)
    assert module._existing_service_url() == expected
    assert run.call_args.args[0] == ["opencode", "service", "status"]


def test_absent_service_does_not_launch(config, monkeypatch):
    monkeypatch.setattr(config, "_existing_service_url", lambda: None)
    run = MagicMock(side_effect=AssertionError("API would autostart"))
    monkeypatch.setattr(config.subprocess, "run", run)
    assert config._discover_opencode_default_model("build") is None
    assert config._read_opencode_api("/api/model/default") is None
    run.assert_not_called()


@pytest.mark.parametrize("flag", [["--server", "http://private:1234"], ["--server=http://private:1234"]])
def test_explicit_server_context_and_auth_inheritance(config, monkeypatch, flag):
    monkeypatch.setattr(config, "_existing_service_url", MagicMock(side_effect=AssertionError("wrong server fallback")))
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "local-test-only")
    run = MagicMock(return_value=result({"providerID": "p", "id": "m"}))
    monkeypatch.setattr(config.subprocess, "run", run)
    assert config._probe_effective_model(tuple(["opencode", "run"] + flag)) == "p/m"
    assert run.call_args.args[0][-2:] == ["--server", "http://private:1234"]
    assert "env" not in run.call_args.kwargs  # Preserve CLI's verified password environment.
    assert config.resolve_model_and_variant("build", flag)[0] == "p/m"


def test_explicit_server_failure_never_falls_back(config, monkeypatch):
    existing = MagicMock(side_effect=AssertionError("wrong fallback"))
    monkeypatch.setattr(config, "_existing_service_url", existing)
    run = MagicMock(return_value=MagicMock(returncode=1, stdout=""))
    monkeypatch.setattr(config.subprocess, "run", run)
    assert config._probe_effective_model(("opencode", "run", "--server", "http://unavailable")) is None
    assert run.call_count == 1
    existing.assert_not_called()


def test_standalone_discovery_defers_to_private_server(config, monkeypatch):
    run = MagicMock(side_effect=AssertionError("must not start service"))
    monkeypatch.setattr(config.subprocess, "run", run)
    assert config._probe_effective_model(("opencode", "run", "--standalone")) is None
    assert config.resolve_model_and_variant("build", ["--standalone"])[:2] == (None, None)
    run.assert_not_called()


@pytest.mark.parametrize("source,tokens,env,expected_source", [("native", [], {}, "opencode default model"), ("cli", ["--model=p/m#high"], {}, "OPENCODE_ARGS"), ("env", [], {"CODECOME_MODEL": "p/m#high"}, "env CODECOME_MODEL")])
def test_embedded_variant_normalization_and_provenance(config, monkeypatch, source, tokens, env, expected_source):
    monkeypatch.setattr(config, "_discover_opencode_default_model", lambda *a, **k: "p/m#high")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert config.resolve_model_and_variant("build", tokens) == ("p/m", "high", expected_source, expected_source)
    monkeypatch.setenv("CODECOME_MODEL_VARIANT", "low")
    assert config.resolve_model_and_variant("build", tokens) == ("p/m", "low", expected_source, "env CODECOME_MODEL_VARIANT")


def test_banner_normalizes_discovered_variant(config, monkeypatch):
    monkeypatch.setattr(config, "_probe_effective_model", lambda _: "p/m#high")
    assert config.resolve_runtime_model_for_banner(None, None, "(unknown)", "(unknown)", ["opencode", "run"]) == ("p/m", "high", "opencode default model", "opencode default model")
    assert config.resolve_runtime_model_for_banner(None, "low", "(unknown)", "env CODECOME_MODEL_VARIANT", ["opencode", "run"])[1:] == ("low", "opencode default model", "env CODECOME_MODEL_VARIANT")


def test_public_default_api_no_private_db_or_llm(config, monkeypatch):
    run = MagicMock(return_value=result({"providerID": "p", "id": "m"}))
    monkeypatch.setattr(config.subprocess, "run", run)
    assert config._discover_opencode_default_model() == "p/m"
    command = run.call_args.args[0]
    assert command[:3] == ["opencode", "api", "get"]
    assert command[3].startswith("/api/model/default?location%5Bdirectory%5D=")
    assert run.call_args.kwargs["cwd"] == ROOT


def test_native_default_variant_is_preserved(config, monkeypatch):
    run = MagicMock(return_value=result({"providerID": "p", "id": "m", "variant": "high"}))
    monkeypatch.setattr(config.subprocess, "run", run)
    assert config._discover_opencode_default_model() == "p/m#high"
    assert config.resolve_model_and_variant("build", []) == ("p/m", "high", "opencode default model", "opencode default model")


def test_native_agent_model_before_default(config, monkeypatch):
    run = MagicMock(return_value=result({"model": {"providerID": "p", "id": "m", "variant": "high"}}))
    monkeypatch.setattr(config.subprocess, "run", run)
    assert config._discover_opencode_default_model("custom agent") == "p/m#high"
    assert "/api/agent/custom%20agent?" in run.call_args.args[0][3]
    assert run.call_count == 1


def test_agent_without_model_falls_back(config, monkeypatch):
    run = MagicMock(side_effect=[result({}), result({"providerID": "p", "id": "m"})])
    monkeypatch.setattr(config.subprocess, "run", run)
    assert config._discover_opencode_default_model("build") == "p/m"
    assert run.call_count == 2


@pytest.mark.parametrize("reply", [MagicMock(returncode=1, stdout="bad"), MagicMock(returncode=0, stdout="<html>"), MagicMock(returncode=0, stdout='{"model":"p/m"}'), result(None), result({"id": "bare"})])
def test_discovery_errors_are_unknown(config, monkeypatch, reply):
    monkeypatch.setattr(config.subprocess, "run", lambda *a, **k: reply)
    assert config._discover_opencode_default_model() is None


def test_discovery_timeout(config, monkeypatch):
    monkeypatch.setattr(config.subprocess, "run", MagicMock(side_effect=config.subprocess.TimeoutExpired("opencode", 1)))
    assert config._discover_opencode_default_model() is None


def test_native_env_precedence_preserved(config, monkeypatch):
    monkeypatch.setenv("CODECOME_MODEL", "env/model")
    monkeypatch.setenv("CODECOME_MODEL_VARIANT", "high")
    monkeypatch.setattr(config, "_read_codecome_yml_agent", lambda _: ("yaml/model", "low"))
    discover = MagicMock(return_value="default/model")
    monkeypatch.setattr(config, "_discover_opencode_default_model", discover)
    assert config.resolve_model_and_variant("build", ["--model", "cli/model", "--variant=max"]) == ("cli/model", "max", "OPENCODE_ARGS", "OPENCODE_ARGS")
    assert config.resolve_model_and_variant("build", []) == ("env/model", "high", "env CODECOME_MODEL", "env CODECOME_MODEL_VARIANT")
    discover.assert_not_called()


def test_disable_discovery_and_thinking_semantics(config, monkeypatch):
    monkeypatch.setattr(config, "_discover_opencode_default_model", MagicMock(side_effect=AssertionError("unexpected")))
    assert config.resolve_model_and_variant("build", [], discover_default=False)[:2] == (None, None)
    assert config.resolve_thinking_decision("anthropic/claude", []) == (False, "provider-default")
    monkeypatch.setenv("CODECOME_THINKING", "1")
    assert config.resolve_thinking_decision("anthropic/claude", []) == (True, "env")


def test_legacy_banner_probe_never_runs_llm(config, monkeypatch):
    run = MagicMock(return_value=result({"providerID": "p", "id": "m"}))
    monkeypatch.setattr(config.subprocess, "run", run)
    assert config._probe_effective_model(("opencode", "run", "--agent", "build")) == "p/m"
    assert all(call.args[0][:3] == ["opencode", "api", "get"] for call in run.call_args_list)
