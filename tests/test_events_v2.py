# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

"""Deterministic native fixtures from the installed OpenCode 2.5.1 OpenAPI.

No providers or real servers are used. Wire content ordinals, structured errors,
model refs, tool content and inbox acknowledgement are intentionally native.
"""
import argparse
import json
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from events.base import BaseEventLoop
from events.chat_loop import ChatEventLoop, ChatState
from events.phase_loop import PhaseEventLoop, RunResult
from events.sse_client import SseClient, SseClientError, _build_sse_request
from events.state_tracker import StateTracker
from events.v2 import V2Adapter
from codecome import runner
from codecome.transcript import Transcript

SID = "ses_native"
MID = "msg_native"
TOKENS = {"input": 12, "output": 7, "reasoning": 3, "cache": {"read": 2, "write": 0}}
MODEL = {"id": "local", "providerID": "fake", "variant": "high"}
ERROR = {"type": "ProviderRequestError", "message": "local deterministic failure", "status": 503}


def native(typ, **data):
    body = {"sessionID": SID, **data}
    event = {"id": "evt_fixture", "created": 10, "type": typ, "data": body}
    if not typ.endswith(".delta") and typ not in {"permission.asked", "form.created", "session.idle", "session.status", "session.tool.progress"}:
        event["durable"] = {"aggregateID": SID, "seq": 1, "version": 2 if typ in {"session.tool.success", "session.tool.failed"} else 1}
    return event


def connected():
    return {"id": "evt_connected", "type": "server.connected", "data": {"stream": "local"}}


def assistant(content=None):
    return {"id": MID, "type": "assistant", "time": {"created": 1, "completed": 9},
            "agent": "auditor", "model": MODEL, "content": content or [{"type": "text", "text": "authoritative"}],
            "finish": "stop", "cost": 0, "tokens": TOKENS}


class Response:
    def __init__(self, value):
        self.value = value
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def read(self):
        return json.dumps(self.value).encode()


@pytest.mark.parametrize("owner", ["info", "part", "form"])
def test_nested_owner_filter(owner):
    loop = BaseEventLoop("http://local", SID, None)
    assert not loop._belongs_to_session({"properties": {owner: {"sessionID": "ses_child"}}})
    assert loop._belongs_to_session({"properties": {owner: {"sessionID": SID}}})
    assert not loop._belongs_to_session({"type": "session.text.ended", "data": {}})
    assert not loop._belongs_to_session({"sessionID": SID, "data": {"sessionID": "ses_child"}})
    assert loop._belongs_to_session(connected())


@pytest.mark.parametrize("kind", ["text", "reasoning"])
def test_native_end_authoritative_and_snapshot_identity(kind):
    tracker = StateTracker()
    assert tracker.ingest(native(f"session.{kind}.started", assistantMessageID=MID, ordinal=0)) == []
    assert tracker.ingest(native(f"session.{kind}.delta", assistantMessageID=MID, ordinal=0, delta="lost prefix")) == []
    final = tracker.ingest(native(f"session.{kind}.ended", assistantMessageID=MID, ordinal=0, text="authoritative"))[0]
    assert final["part"]["text"] == "authoritative"
    snapshot = tracker.v2.snapshot(assistant([{"type": kind, "text": "authoritative"}]), SID)
    assert next(e for e in snapshot if e["type"] == kind)["part"]["id"] == final["part"]["id"]


def test_native_tool_identity_input_content_error():
    adapter = V2Adapter()
    adapter.adapt(native("session.tool.input.started", assistantMessageID=MID, id="call", name="read"))
    adapter.adapt(native("session.tool.called", assistantMessageID=MID, id="call", input={"path": "src/a"}, executed=False))
    result = adapter.adapt(native("session.tool.success", assistantMessageID=MID, id="call", content=[{"type": "text", "text": "result"}], executed=True))[0]
    assert result["part"]["tool"] == "read"
    assert result["part"]["state"]["input"] == {"path": "src/a"}
    assert result["part"]["state"]["output"] == "result"
    failure = adapter.adapt(native("session.tool.failed", assistantMessageID=MID, id="call", error=ERROR, executed=True))[0]
    assert failure["part"]["state"]["error"] == ERROR["message"]
    assert V2Adapter().adapt(native("session.tool.success", assistantMessageID=MID, id="call", content=[], executed=True)) == []


@pytest.mark.parametrize("outcome,reason", [("succeeded", "stop"), ("failed", "error"), ("interrupted", "interrupted")])
def test_phase_native_terminal_retry_subagent_and_no_duplicates(monkeypatch, outcome, reason):
    events = [connected(), native("session.execution.started"),
              native("session.execution.succeeded", sessionID="ses_child"),
              native("session.retry.scheduled", assistantMessageID=MID, attempt=1, at=100, error=ERROR),
              native("session.step.started", assistantMessageID=MID, agent="auditor", model=MODEL, started=1),
              native("session.text.ended", assistantMessageID=MID, ordinal=0, text="authoritative"),
              native("session.step.ended", assistantMessageID=MID, finish="stop", cost=0, tokens=TOKENS),
              native(f"session.execution.{outcome}", **({"error": ERROR} if outcome == "failed" else {"reason": "user"} if outcome == "interrupted" else {}))]
    class Client:
        def __init__(self, *args, **kwargs):
            pass
        def events(self):
            yield from events
    monkeypatch.setattr("events.phase_loop.SseClient", Client)
    loop = PhaseEventLoop("http://local", SID, None, "1", "test")
    monkeypatch.setattr(loop, "_fetch_session_messages", lambda: [assistant()])
    rendered, raw = [], []
    result = loop.run(lambda *args: rendered.append(args[-1]), raw.append)
    loop.wait_until_ready(0)
    assert result.last_finish_reason == reason
    assert result.step_finish_count == 1
    assert result.last_finish_tokens == TOKENS
    assert len([e for e in rendered if e["type"] == "text"]) == 1
    assert not any(e.get("data", {}).get("sessionID") == "ses_child" for e in raw)
    assert any(e.get("properties", {}).get("status", {}).get("type") == "retry" for e in rendered)


def test_finished_step_then_transport_failure_is_not_execution_success(monkeypatch):
    class Client:
        def __init__(self, *a, **kw): pass
        def events(self):
            yield connected()
            yield native("session.execution.started")
            yield native("session.step.ended", assistantMessageID=MID, finish="stop", cost=0, tokens=TOKENS)
            raise SseClientError("connection lost")
    monkeypatch.setattr("events.phase_loop.SseClient", Client)
    loop = PhaseEventLoop("http://local", SID, None, "1", "test")
    result = loop.run(lambda *a: None)
    assert result.last_finish_reason == "server_unreachable"
    assert result.step_finish_count == 1


def test_paginated_snapshot_and_active_map(monkeypatch):
    loop = BaseEventLoop("http://local", SID, None)
    loop._observe_turn(native("session.execution.started"))
    requests = []
    def open_url(req, timeout):
        requests.append(req.full_url)
        if "/active" in req.full_url:
            return Response({"data": {SID: {"type": "running"}}})
        if "cursor=" in req.full_url:
            return Response({"data": [{"id": "msg_idle", "type": "idle", "time": {"created": 10}, "outcome": "failed", "error": ERROR}], "cursor": {}})
        return Response({"data": [assistant()], "cursor": {"next": "opaque + cursor"}})
    monkeypatch.setattr("urllib.request.urlopen", open_url)
    events = loop._sync_session_messages()
    assert len(requests) == 2
    assert "order=asc" in requests[0]
    assert "cursor=opaque+%2B+cursor" in requests[1] and "order=" not in requests[1]
    assert events[-1]["outcome"] == "failed"
    assert loop._fetch_session_status() == "busy"
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: Response({"data": {}}))
    assert loop._fetch_session_status() == "idle"
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: Response({}))
    assert loop._fetch_session_status() is None


def test_bad_or_cyclic_snapshot_fails_not_silent(monkeypatch):
    loop = BaseEventLoop("http://local", SID, None)
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: Response({"data": [], "cursor": {"next": "same"}}))
    with pytest.raises(RuntimeError, match="cursor"):
        loop._sync_session_messages()


def test_permission_form_scoped_fail_safe(monkeypatch):
    requests = []
    monkeypatch.setattr("urllib.request.urlopen", lambda req, **kw: requests.append(req) or Response(None))
    loop = BaseEventLoop("http://local", SID, None)
    loop._handle_permission(native("permission.asked", id="per_local", action="read", resources=["src/a"]))
    loop._handle_form(native("form.created", form={"id": "frm_local", "sessionID": SID, "title": "question", "fields": {}}))
    assert requests[0].full_url.endswith(f"/api/session/{SID}/permission/per_local/reply")
    assert json.loads(requests[0].data)["decision"] == "reject"
    assert requests[1].method == "DELETE" and requests[1].full_url.endswith(f"/api/session/{SID}/form/frm_local")
    def fail(*args, **kwargs):
        raise OSError("offline")
    monkeypatch.setattr("urllib.request.urlopen", fail)
    with pytest.raises(OSError):
        loop._handle_permission(native("permission.asked", id="per_local"))


def test_reconnect_recovers_missed_blocking_requests(monkeypatch):
    loop = BaseEventLoop("http://local", SID, None)
    requests = []
    def open_url(req, **kwargs):
        requests.append(req)
        if req.method == "GET" and req.full_url.endswith("/permission"):
            return Response({"data": [{"id": "per_local", "sessionID": SID, "action": "read", "resources": ["src/a"]},
                                      {"id": "per_child", "sessionID": "ses_child", "action": "read", "resources": ["src/a"]}]})
        if req.method == "GET" and req.full_url.endswith("/form"):
            return Response({"data": [{"id": "frm_local", "sessionID": SID, "title": "question", "fields": {}}]})
        return Response(None)
    monkeypatch.setattr("urllib.request.urlopen", open_url)
    loop._sync_pending_requests()
    assert [req.method for req in requests] == ["GET", "POST", "GET", "DELETE"]
    assert not any("per_child" in req.full_url for req in requests)


def test_sse_native_parse_failure_and_request():
    assert _build_sse_request("http://local").full_url == "http://local/api/event"
    assert SseClient._parse_buffer(["data: " + json.dumps(connected())]) == connected()
    assert SseClient._parse_buffer(["data: " + json.dumps(json.dumps(connected()))]) == connected()
    with pytest.raises(SseClientError, match="stream failure"):
        SseClient._parse_buffer(["event: effect/http-api/stream/failure", "data: []"])


def test_readiness_requires_connected_and_propagates_failure():
    loop = BaseEventLoop("http://local", SID, None)
    with pytest.raises(TimeoutError):
        loop.wait_until_ready(0)
    loop._consumer_error = OSError("offline")
    with pytest.raises(RuntimeError, match="offline"):
        loop.wait_until_ready(0.1)
    loop._consumer_error = None
    loop._observe_connection(connected())
    loop.wait_until_ready(0)


def test_chat_prompt_native_selection_ack_not_idle(monkeypatch):
    loop = ChatEventLoop("http://local", SID, None)
    loop._observe_connection(connected())
    requests = []
    monkeypatch.setattr("urllib.request.urlopen", lambda req, **kw: requests.append(req) or Response({"data": {"id": "msg_inbox", "type": "user"}}))
    loop.send_prompt("hello", "auditor", "fake/local", "high")
    assert [r.full_url.rsplit("/", 1)[-1] for r in requests] == ["agent", "model", "prompt"]
    assert json.loads(requests[1].data) == {"model": MODEL}
    assert json.loads(requests[2].data) == {"text": "hello"}
    assert loop._state_queue.empty()  # Inbox acceptance is not execution success.
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: Response({}))
    with pytest.raises(ValueError, match="acknowledgement"):
        loop.send_prompt("hello")
    assert loop.get_state(0.1)[0] == ChatState.ERROR


def test_runner_waits_for_connected_before_send(monkeypatch):
    args = argparse.Namespace(phase="1", label="test", agent="auditor", finding=None, debug=False)
    transcript = MagicMock(spec=Transcript)
    transcript.path = Path("tmp/test-native.jsonl")
    monkeypatch.setattr(Transcript, "for_phase", lambda *a: transcript)
    monkeypatch.setattr(runner, "create_session", lambda *a, **k: SID)
    release = threading.Event()
    connected_seen = threading.Event()
    def consume(*args, **kwargs):
        loop = BaseEventLoop("http://local", SID, None)
        kwargs["event_loop_box"]["loop"] = loop
        loop._observe_connection(connected())
        connected_seen.set()
        assert release.wait(1)
        return RunResult(last_finish_reason="stop")
    def send(*args, **kwargs):
        assert connected_seen.is_set()
        release.set()
    monkeypatch.setattr(runner, "_consume_events", consume)
    monkeypatch.setattr(runner, "send_prompt_to_session", send)
    assert runner._run_single_attempt(args, MagicMock(), "hello", "fake/local", "high", "http://local", None, None, lambda *a: None)[0] == 0


def test_native_compatibility_status_handles_retry_and_idle():
    loop = PhaseEventLoop("http://local", SID, None, "1", "test")
    retry = native("session.status", status={"type": "retry", "attempt": 1, "message": "retrying", "next": 100})
    loop._track_session_busy(retry)
    assert loop._session_busy
    assert not loop._is_session_idle(retry)
    idle = native("session.status", status={"type": "idle"})
    assert loop._is_session_idle(idle)
    loop._track_session_busy(idle)
    assert not loop._session_busy


def test_ready_silent_inbox_is_not_completion(monkeypatch):
    loop = PhaseEventLoop("http://local", SID, None, "1", "test")
    loop._observe_connection(connected())
    assert loop._should_keep_consuming() is True
    loop._last_progress_at -= 1000
    assert loop._should_keep_consuming() is False
    assert loop._session_stalled


def test_snapshot_completed_tool_and_unfinished_text():
    adapter = V2Adapter()
    message = assistant([{"type": "tool", "id": "call", "name": "read",
                          "time": {"created": 1, "completed": 2},
                          "state": {"status": "completed", "input": {"path": "src/a"},
                                    "content": [{"type": "text", "text": "output"}]}},
                         {"type": "text", "text": "answer"}])
    events = adapter.snapshot(message, SID)
    assert next(e for e in events if e["type"] == "tool_use")["part"]["id"] == f"{MID}:tool:call"
    message["time"].pop("completed")
    assert not any(e["type"] == "text" for e in adapter.snapshot(message, SID))


def test_recovery_http_is_authoritative_for_missing_native_end(monkeypatch):
    events = [connected(), native("session.execution.started"),
              native("session.text.delta", assistantMessageID=MID, ordinal=0, delta="partial"),
              native("session.execution.succeeded")]
    class Client:
        def __init__(self, *args, **kwargs): pass
        def events(self): yield from events
    monkeypatch.setattr("events.phase_loop.SseClient", Client)
    loop = PhaseEventLoop("http://local", SID, None, "1", "test")
    monkeypatch.setattr(loop, "_fetch_session_messages", lambda: [assistant()])
    rendered = []
    result = loop.run(lambda *a: rendered.append(a[-1]))
    assert result.last_finish_reason == "stop"
    assert [e["part"]["text"] for e in rendered if e["type"] == "text"] == ["authoritative"]


def test_resume_snapshot_primes_prior_content(monkeypatch):
    loop = PhaseEventLoop("http://local", SID, None, "1", "test")
    monkeypatch.setattr(loop, "_fetch_session_messages", lambda: [assistant()])
    loop.prime_session_snapshot()
    assert ("text", f"{MID}:content:0") in loop._emitted_signatures
    assert ("step_finish", f"{MID}:step") in loop._emitted_signatures


def test_chat_native_failed_turn_then_new_turn(monkeypatch):
    events = [connected(), native("session.execution.started"),
              native("session.execution.failed", error=ERROR),
              native("session.execution.started"), native("session.execution.succeeded")]
    class Client:
        def __init__(self, *a, **kw): pass
        def events(self): yield from events
    monkeypatch.setattr("events.chat_loop.SseClient", Client)
    loop = ChatEventLoop("http://local", SID, None)
    monkeypatch.setattr(loop, "_fetch_session_messages", lambda: [assistant()])
    rendered = []
    loop._consumer_worker(lambda *a: rendered.append(a[-1]), None)
    states = [loop.get_state(0.1)[0] for _ in range(5)]
    assert states == [ChatState.BUSY, ChatState.ERROR, ChatState.BUSY, ChatState.IDLE, ChatState.STOPPED]
    assert len([e for e in rendered if e["type"] == "text"]) == 1


def idle_message(outcome="succeeded", created=20):
    result = {"id": "msg_idle_current", "type": "idle", "time": {"created": created}, "outcome": outcome}
    if outcome == "failed":
        result["error"] = ERROR
    return result


@pytest.mark.parametrize("kind", ["phase", "chat"])
@pytest.mark.parametrize("outcome", ["succeeded", "failed", "interrupted"])
def test_reconnect_terminal_snapshot_closes_current_turn(monkeypatch, kind, outcome):
    class Client:
        def __init__(self, *a, **kw): self.recover = kw["on_reconnect"]
        def events(self):
            yield connected()
            yield native("session.execution.started")
            yield native("session.step.ended", assistantMessageID=MID, finish="length", cost=0, tokens=TOKENS)
            self.recover()
            yield connected()  # All terminal events were lost during disconnection.
            if kind == "phase":
                pytest.fail("phase continued after current terminal snapshot")
    monkeypatch.setattr(f"events.{kind}_loop.SseClient", Client)
    loop = (PhaseEventLoop("http://local", SID, None, "1", "test") if kind == "phase"
            else ChatEventLoop("http://local", SID, None))
    message = assistant()
    message["finish"] = "length"
    monkeypatch.setattr(loop, "_fetch_session_messages", lambda: [message, idle_message(outcome)])
    monkeypatch.setattr(loop, "_sync_pending_requests", lambda: None)
    rendered = []
    if kind == "phase":
        result = loop.run(lambda *a: rendered.append(a[-1]))
        assert result.last_finish_reason == {"succeeded": "length", "failed": "error", "interrupted": "interrupted"}[outcome]
    else:
        loop._consumer_worker(lambda *a: rendered.append(a[-1]), None)
        states = []
        while not loop._state_queue.empty(): states.append(loop.get_state(0.1)[0])
        assert (ChatState.IDLE if outcome == "succeeded" else ChatState.ERROR) in states
        if outcome != "succeeded": assert ChatState.IDLE not in states
    if outcome == "failed":
        assert any(e.get("error") == ERROR for e in rendered)
    assert any(e.get("properties", {}).get("status", {}).get("type") == "idle" for e in rendered)


@pytest.mark.parametrize("kind", ["phase", "chat"])
@pytest.mark.parametrize("newer_assistant", [False, True])
def test_reconnect_historical_idle_does_not_close_new_active_turn(monkeypatch, kind, newer_assistant):
    class Client:
        def __init__(self, *a, **kw): self.recover = kw["on_reconnect"]
        def events(self):
            yield connected()
            started = native("session.execution.started")
            started["created"] = 30
            yield started
            self.recover()
            yield connected()
            observed.append("still-consuming")
            yield native("session.execution.failed", error=ERROR)
    observed = []
    monkeypatch.setattr(f"events.{kind}_loop.SseClient", Client)
    loop = (PhaseEventLoop("http://local", SID, None, "1", "test") if kind == "phase"
            else ChatEventLoop("http://local", SID, None))
    old = idle_message("succeeded", 5)
    messages = [old]
    if newer_assistant:
        old["time"]["created"] = 40  # Even a recent idle is not terminal if newer content follows.
        pending = assistant()
        pending["time"] = {"created": 41}
        pending.pop("finish")
        messages.append(pending)
    monkeypatch.setattr(loop, "_fetch_session_messages", lambda: messages)
    monkeypatch.setattr(loop, "_sync_pending_requests", lambda: None)
    if kind == "phase":
        assert loop.run(lambda *a: None).last_finish_reason == "error"
    else:
        loop._consumer_worker(lambda *a: None, None)
        states = []
        while not loop._state_queue.empty(): states.append(loop.get_state(0.1)[0])
        assert ChatState.IDLE not in states and ChatState.ERROR in states
    assert observed == ["still-consuming"]


@pytest.mark.parametrize("outcome", ["failed", "interrupted"])
def test_chat_compatibility_idle_recovers_failure_not_success(monkeypatch, outcome):
    class Client:
        def __init__(self, *a, **kw): pass
        def events(self):
            yield connected()
            yield native("session.execution.started")
            yield native("session.idle")
            yield native("session.idle")  # Compatibility duplicates must not erase failure.
    monkeypatch.setattr("events.chat_loop.SseClient", Client)
    loop = ChatEventLoop("http://local", SID, None)
    monkeypatch.setattr(loop, "_fetch_session_messages", lambda: [assistant(), idle_message(outcome)])
    rendered = []
    loop._consumer_worker(lambda *a: rendered.append(a[-1]), None)
    states = []
    while not loop._state_queue.empty(): states.append(loop.get_state(0.1)[0])
    assert states.count(ChatState.ERROR) == 1 and ChatState.IDLE not in states
    assert any(e["type"] == "error" for e in rendered)
    if outcome == "failed": assert any(e.get("error") == ERROR for e in rendered)


@pytest.mark.parametrize("finish", ["length", "error", "content-filter", "stop"])
def test_execution_succeeded_preserves_final_model_finish(monkeypatch, finish):
    class Client:
        def __init__(self, *a, **kw): pass
        def events(self):
            yield connected()
            yield native("session.execution.started")
            yield native("session.step.ended", assistantMessageID=MID, finish=finish, cost=0, tokens=TOKENS)
            yield native("session.execution.succeeded")
    monkeypatch.setattr("events.phase_loop.SseClient", Client)
    loop = PhaseEventLoop("http://local", SID, None, "1", "test")
    message = assistant()
    message["finish"] = finish
    monkeypatch.setattr(loop, "_fetch_session_messages", lambda: [message, idle_message()])
    assert loop.run(lambda *a: None).last_finish_reason == finish


def test_buffered_socket_timeout_reconnects_without_reusing_poisoned_reader(monkeypatch):
    import http.client
    import socket
    client_socket, server_socket = socket.socketpair()
    server_socket.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
    response = http.client.HTTPResponse(client_socket)
    response.begin()
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: response)
    monkeypatch.setattr("events.sse_client._sse_read_tick", lambda: 0.01)
    client = SseClient("http://local", reconnect=False)
    stream = client._open_stream()
    try:
        assert next(stream) is None  # A real buffered read timed out.
        server_socket.sendall(("data: " + json.dumps(connected()) + "\n\n").encode())
        with pytest.raises(SseClientError, match="reconnect required"):
            next(stream)
        assert response.isclosed()
    finally:
        stream.close()
        client_socket.close()
        server_socket.close()


def test_primed_historical_idle_cannot_close_turn_even_at_same_timestamp(monkeypatch):
    loop = BaseEventLoop("http://local", SID, None)
    old = idle_message(created=10)
    monkeypatch.setattr(loop, "_fetch_session_messages", lambda: [old])
    loop.prime_session_snapshot()
    loop._observe_turn(native("session.execution.started"))
    assert loop._sync_session_messages() == []
    assert loop._snapshot_terminal is None


def test_socket_timeout_recovery_opens_fresh_reader_and_notifies(monkeypatch):
    import http.client
    import socket
    sockets, responses = [], []
    for _ in range(2):
        read_socket, write_socket = socket.socketpair()
        sockets.extend([read_socket, write_socket])
        write_socket.sendall(("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
                              + "data: " + json.dumps(connected()) + "\n\n").encode())
        response = http.client.HTTPResponse(read_socket)
        response.begin()
        responses.append(response)
    pending = iter(responses)
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: next(pending))
    monkeypatch.setattr("events.sse_client._sse_read_tick", lambda: 0.01)
    recovered = []
    client = SseClient("http://local", on_reconnect=lambda: recovered.append(True), should_continue=lambda: True)
    monkeypatch.setattr(client, "_wait_backoff", lambda: None)
    stream = client.events()
    try:
        assert next(stream) == connected()
        assert next(stream) == connected()  # Timeout caused a fresh HTTPResponse.
        assert recovered == [True]
        assert responses[0].isclosed()
    finally:
        stream.close()
        for response in responses: response.close()
        for sock in sockets: sock.close()


def test_runner_does_not_send_when_consumer_fails(monkeypatch):
    args = argparse.Namespace(phase="1", label="test", agent="auditor", finding=None, debug=False)
    transcript = MagicMock(spec=Transcript)
    transcript.path = Path("tmp/test-native.jsonl")
    monkeypatch.setattr(Transcript, "for_phase", lambda *a: transcript)
    monkeypatch.setattr(runner, "create_session", lambda *a, **k: SID)
    def consume(*a, **k):
        raise SseClientError("offline")
    send = MagicMock()
    monkeypatch.setattr(runner, "_consume_events", consume)
    monkeypatch.setattr(runner, "send_prompt_to_session", send)
    assert runner._run_single_attempt(args, MagicMock(), "hello", None, None, "http://local", None, None, lambda *a: None)[0] == 1
    send.assert_not_called()
