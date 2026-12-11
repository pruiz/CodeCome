# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

from __future__ import annotations

import json
from io import BytesIO
from unittest.mock import MagicMock
from urllib.error import HTTPError

import pytest
from conftest import load_tool_module


@pytest.fixture
def session(monkeypatch):
    module = load_tool_module("codecome_session", "tools/codecome/session.py")
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    return module


def response(data=None, status=200, raw=None):
    resp = MagicMock()
    resp.status = status
    resp.__enter__.return_value = resp
    resp.read.return_value = raw if raw is not None else json.dumps(data).encode()
    return resp


def install(monkeypatch, session, replies):
    mock = MagicMock(side_effect=replies)
    monkeypatch.setattr(session.urllib.request, "urlopen", mock)
    return mock


def payloads(mock):
    return [json.loads(call.args[0].data) if call.args[0].data else None for call in mock.call_args_list]


def test_headers_use_auth_not_v1_location(session):
    import base64
    headers = session._get_headers("secret", "/workspace")
    assert headers == {"Content-Type": "application/json", "Authorization": "Basic " + base64.b64encode(b"opencode:secret").decode()}


@pytest.mark.parametrize("model,variant,expected", [
    (None, None, None), ("openai/gpt-5", None, {"providerID": "openai", "id": "gpt-5"}),
    ("openai/gpt-5#high", None, {"providerID": "openai", "id": "gpt-5", "variant": "high"}),
    ("openai/gpt-5#high", "low", {"providerID": "openai", "id": "gpt-5", "variant": "low"}),
])
def test_create_verified_payload(session, monkeypatch, model, variant, expected):
    mock = install(monkeypatch, session, [response({"data": {"id": "ses_test"}})])
    assert session.create_session("http://localhost/", "1", "build", model, None, "/workspace", variant=variant) == "ses_test"
    req = mock.call_args.args[0]
    assert req.full_url == "http://localhost/api/session"
    body = payloads(mock)[0]
    assert body["title"] == "CodeCome Phase 1"
    assert body["agent"] == "build"
    assert body["location"] == {"directory": "/workspace"}
    assert body["id"].startswith("ses_")
    assert body.get("model") == expected


def test_creation_variant_only_uses_native_agent_model(session, monkeypatch):
    mock = install(monkeypatch, session, [response({"data": {"model": {"providerID": "p", "id": "m"}}}), response({"data": {"id": "ses_test"}})])
    session.create_session("http://localhost", "1", "build", None, None, "/workspace", variant="high")
    assert mock.call_args_list[0].args[0].full_url.startswith("http://localhost/api/agent/build?location")
    assert payloads(mock)[1]["model"] == {"providerID": "p", "id": "m", "variant": "high"}


def test_chat_permissions_are_v2_rules(session, monkeypatch):
    mock = install(monkeypatch, session, [response({"data": {"id": "ses_chat"}})])
    session.create_chat_session("http://localhost", "build", "p/m", None, None, variant="high")
    body = payloads(mock)[0]
    assert body["permissions"] == [{"action": action, "resource": "*", "effect": "deny"} for action in ("question", "plan_enter", "plan_exit")]
    assert "permission" not in body
    assert body["model"]["variant"] == "high"


@pytest.mark.parametrize("data", [{"id": "ses_v1"}, {"data": {}}, {"data": []}, {"data": {"id": None}}, {"data": {"id": 123}}])
def test_creation_rejects_bad_wrapper_or_id(session, monkeypatch, data):
    install(monkeypatch, session, [response(data)])
    with pytest.raises(session.OpenCodeRequestError) as error:
        session.create_session("http://localhost", "1", "build", None, None, None)
    assert not error.value.retriable


def test_creation_timeout_retries_with_same_id(session, monkeypatch):
    mock = install(monkeypatch, session, [TimeoutError("timeout"), response({"data": {"id": "ses_test"}})])
    session.create_session("http://localhost", "1", "build", None, None, None)
    assert payloads(mock)[0] == payloads(mock)[1]


def test_prompt_resumed_selection_and_ack_only(session, monkeypatch):
    mock = install(monkeypatch, session, [response(status=204), response(status=204), response({"data": {"id": "msg_test", "sessionID": "ses_test", "type": "user"}})])
    assert session.send_prompt_to_session("http://localhost", "ses_test", "hello", "build", "p/m", "high", None, None, message_id="msg_test") is None
    assert [call.args[0].full_url for call in mock.call_args_list] == ["http://localhost/api/session/ses_test/" + part for part in ("agent", "model", "prompt")]
    assert payloads(mock) == [{"agent": "build"}, {"model": {"providerID": "p", "id": "m", "variant": "high"}}, {"text": "hello", "id": "msg_test"}]


def test_resume_variant_only_reads_persisted_model(session, monkeypatch):
    mock = install(monkeypatch, session, [response({"data": {"model": {"providerID": "p", "id": "m", "variant": "low"}}}), response(status=204), response(status=204), response({"data": {"id": "msg_test", "sessionID": "ses_test", "type": "user"}})])
    session.send_prompt_to_session("http://localhost", "ses_test", "hello", "build", None, "high", None, None, message_id="msg_test")
    assert payloads(mock)[2] == {"model": {"providerID": "p", "id": "m", "variant": "high"}}


def test_resume_without_override_preserves_model(session, monkeypatch):
    mock = install(monkeypatch, session, [response(status=204), response({"data": {"id": "msg_test", "sessionID": "ses_test", "type": "user"}})])
    session.send_prompt_to_session("http://localhost", "ses_test", "hello", "build", None, None, None, None, message_id="msg_test")
    assert not any(call.args[0].full_url.endswith("/model") for call in mock.call_args_list)


def test_prompt_timeout_uses_same_message_id(session, monkeypatch):
    mock = install(monkeypatch, session, [response(status=204), TimeoutError("timeout"), response({"data": {"id": "msg_test", "sessionID": "ses_test", "type": "user"}})])
    session.send_prompt_to_session("http://localhost", "ses_test", "hello", "build", None, None, None, None, message_id="msg_test")
    assert payloads(mock)[1] == payloads(mock)[2]


@pytest.mark.parametrize("code,retriable,count", [(400, False, 1), (401, False, 1), (409, False, 1), (429, True, 3), (500, True, 3)])
def test_http_failure_classification(session, monkeypatch, code, retriable, count):
    mock = install(monkeypatch, session, [HTTPError("url", code, "failure", {}, BytesIO(b"bad")) for _ in range(count)])
    with pytest.raises(session.OpenCodeRequestError, match=f"HTTP {code}") as error:
        session.send_prompt_to_session("http://localhost", "ses_test", "hello", "", None, None, None, None)
    assert error.value.retriable is retriable
    assert error.value.operation == "send_prompt"
    assert mock.call_count == count


@pytest.mark.parametrize("raw", [b"<html>fallback</html>", b"", b'{"data":{}}', b'{"data":{"id":"msg_other","type":"user"}}'])
def test_bad_prompt_ack_is_not_success(session, monkeypatch, raw):
    install(monkeypatch, session, [response(raw=raw)])
    with pytest.raises(session.OpenCodeRequestError) as error:
        session.send_prompt_to_session("http://localhost", "ses_test", "hello", "", None, None, None, None)
    assert not error.value.retriable


@pytest.mark.parametrize("data,expected", [({"data": {"ses_test": {"type": "running"}}}, "busy"), ({"data": {}}, "idle"), ({}, None), ({"data": []}, None), ({"data": {"ses_test": {"type": "busy"}}}, None)])
def test_status_active_wrapper(session, monkeypatch, data, expected):
    mock = install(monkeypatch, session, [response(data)])
    assert session.get_session_status("http://localhost", "ses_test", None, None) == expected
    assert mock.call_args.args[0].full_url.endswith("/api/session/active")


@pytest.mark.parametrize("data,expected", [({"version": "2.5.1", "pid": 12}, True), ({"version": "1.14.50", "pid": 12}, False), ({"version": "3.0.0", "pid": 12}, False), ({"version": "garbage", "pid": 12}, False), ({"healthy": True}, False), ({"version": "", "pid": 12}, False), ({"version": "2.5.1", "pid": True}, False), ({"version": "2.5.1", "pid": 0}, False)])
def test_health_identity(session, monkeypatch, data, expected):
    mock = install(monkeypatch, session, [response(data)])
    assert session.is_server_healthy("http://localhost", None, None) is expected
    assert mock.call_args.args[0].full_url.endswith("/api/info")


def test_best_effort_queries_reject_html_and_connection_error(session, monkeypatch):
    install(monkeypatch, session, [response(raw=b"<html>"), OSError("offline")])
    assert session.get_session_status("http://localhost", "ses_test", None, None) is None
    assert not session.is_server_healthy("http://localhost", None, None)


def test_resume_variant_with_implicit_native_default(session, monkeypatch):
    mock = install(monkeypatch, session, [response({"data": {"agent": "build", "location": {"directory": "/workspace"}}}), response({"data": {}}), response({"data": {"providerID": "p", "id": "m"}}), response(status=204), response(status=204), response({"data": {"id": "msg_test", "sessionID": "ses_test", "type": "user"}})])
    session.send_prompt_to_session("http://localhost", "ses_test", "hello", "build", None, "high", None, None, message_id="msg_test")
    assert payloads(mock)[4] == {"model": {"providerID": "p", "id": "m", "variant": "high"}}


def test_switch_error_prevents_prompt(session, monkeypatch):
    mock = install(monkeypatch, session, [response(status=200)])
    with pytest.raises(session.OpenCodeRequestError, match="Expected HTTP 204"):
        session.send_prompt_to_session("http://localhost", "ses_test", "hello", "build", "p/m", None, None, None)
    assert mock.call_count == 1


def test_truncated_creation_response_retries_identical_id(session, monkeypatch):
    from http.client import IncompleteRead
    truncated = response()
    truncated.read.side_effect = IncompleteRead(b'{"data":', 100)
    mock = install(monkeypatch, session, [truncated, response({"data": {"id": "ses_test"}})])
    assert session.create_session("http://localhost", "1", "build", None, None, None) == "ses_test"
    assert payloads(mock)[0] == payloads(mock)[1]


def test_truncated_prompt_ack_retries_identical_id(session, monkeypatch):
    from http.client import IncompleteRead
    truncated = response()
    truncated.read.side_effect = IncompleteRead(b'{"data":', 100)
    mock = install(monkeypatch, session, [truncated, response({"data": {"id": "msg_test", "sessionID": "ses_test", "type": "user"}})])
    session.send_prompt_to_session("http://localhost", "ses_test", "hello", "", None, None, None, None, message_id="msg_test")
    assert payloads(mock)[0] == payloads(mock)[1]


def test_creation_exhausted_timeout(session, monkeypatch):
    mock = install(monkeypatch, session, [TimeoutError("timeout")] * 3)
    with pytest.raises(session.OpenCodeRequestError) as error:
        session.create_session("http://localhost", "1", "build", None, None, None)
    assert error.value.retriable
    assert error.value.operation == "create_session"
    assert mock.call_count == 3


def test_bare_model_is_actionable(session):
    with pytest.raises(ValueError, match="provider/model"):
        session._model_ref("gpt-5", None)
