# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

"""
Multi-turn chat event loop: consumes SSE, signals idle/ready, and sends
new prompts on demand.  Designed for the interactive --chat mode.

Usage:
    loop = ChatEventLoop(base_url, session_id, console, auth_token=..., workspace_dir=...)
    loop.start_consumer(render_fn)
    loop.send_prompt("Hello")
    # ... wait for idle signal ...
    loop.send_prompt("Follow-up")
    loop.stop()
"""

from __future__ import annotations

import json
import queue
import threading
import urllib.error
import urllib.request
from typing import Any, Callable

from events.base import BaseEventLoop
from events.sse_client import SseClient, SseClientError
from events.emitters import emit_event


class ChatState:
    """Signals emitted by the chat consumer thread to the TUI."""

    IDLE = "idle"
    BUSY = "busy"
    ERROR = "error"
    STOPPED = "stopped"


class ChatEventLoop(BaseEventLoop):
    """Multi-turn event loop for interactive chat mode.

    Runs the SSE consumer in a background thread.  When the session
    reaches idle, it signals the TUI via a queue so the input can be
    re-enabled.  The TUI calls send_prompt() to submit new messages.
    """

    def __init__(
        self,
        base_url: str,
        session_id: str,
        console: Any,
        *,
        auth_token: str | None = None,
        workspace_dir: str | None = None,
        debug: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(base_url, session_id, console,
                         auth_token=auth_token, workspace_dir=workspace_dir)
        self.debug = debug

        # Coordination with TUI
        self._state_queue: queue.Queue[tuple[str, Any | None]] = queue.Queue()
        self._consumer_thread: threading.Thread | None = None
        self._pending_recovery_sync = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start_consumer(self, render_fn: Callable[[Any, str, str, dict[str, Any]], None]) -> None:
        """Start the SSE consumer in a background daemon thread."""
        self._consumer_thread = threading.Thread(
            target=self._consumer_worker,
            args=(render_fn, None),
            name="codecome-chat-consumer",
            daemon=True,
        )
        self._consumer_thread.start()

    def set_raw_event_recorder(self, recorder: Callable[[dict[str, Any]], None] | None) -> None:
        """Install an optional raw-event recorder for transcript/debug capture."""
        self._raw_event_recorder = recorder

    def send_prompt(
        self,
        text: str,
        agent: str | None = None,
        model: str | None = None,
        variant: str | None = None,
    ) -> None:
        """POST a new user prompt to the active session."""
        if self.debug:
            self.debug(f"send_prompt: posting prompt len={len(text)}")
        self.wait_until_ready()
        if self._consumer_thread is not None and not self._consumer_thread.is_alive():
            raise RuntimeError("Chat SSE consumer is no longer running")
        selections: list[tuple[str, dict[str, Any]]] = []
        if agent:
            selections.append(("agent", {"agent": agent}))
        if model:
            if "/" not in model:
                raise ValueError("OpenCode V2 model must be provider/model")
            provider_id, model_id = model.split("/", 1)
            ref = {"providerID": provider_id, "id": model_id}
            if variant:
                ref["variant"] = variant
            selections.append(("model", {"model": ref}))
        selections.append(("prompt", {"text": text}))
        self.mark_prompt_pending()
        try:
            for endpoint, payload in selections:
                url = f"{self.base_url}/api/session/{self.session_id}/{endpoint}"
                req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                             headers=self._get_headers(), method="POST")
                with urllib.request.urlopen(req, timeout=30.0) as resp:
                    body = resp.read()
                if endpoint == "prompt":
                    ack = json.loads(body)
                    if not isinstance(ack, dict) or not isinstance(ack.get("data"), dict):
                        raise ValueError("Invalid V2 prompt acknowledgement")
            if self.debug:
                self.debug("send_prompt: inbox acknowledged (execution still pending)")
        except Exception as exc:
            self._state_queue.put((ChatState.ERROR, str(exc)))
            raise

    def get_state(self, timeout: float | None = None) -> tuple[str, Any | None]:
        """Block until the consumer signals a state change."""
        return self._state_queue.get(timeout=timeout)

    def stop(self) -> None:
        """Signal the consumer thread to exit and wait for it."""
        super().stop()
        if self._consumer_thread is not None and self._consumer_thread.is_alive():
            self._consumer_thread.join(timeout=5.0)
        self._state_queue.put((ChatState.STOPPED, None))

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _consumer_worker(
        self,
        render_fn: Callable[[Any, str, str, dict[str, Any]], None],
        record_raw_event_fn: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        """Background thread: consume SSE, render events, signal idle."""
        if self.debug:
            self.debug("_consumer_worker: starting SSE client")
        self._client = SseClient(
            self.base_url,
            auth_token=self.auth_token,
            workspace_dir=self.workspace_dir,
            reconnect=True,
            max_reconnects=10,
            on_reconnect=self._trigger_recovery_sync,
        )

        try:
            event_count = 0
            if self.debug:
                self.debug("_consumer_worker: entering event loop")
            for event in self._client.events():
                if self._stopped:
                    if self.debug:
                        self.debug("_consumer_worker: stopped flag set, breaking")
                    break

                self._observe_connection(event)
                if not self._belongs_to_session(event):
                    continue

                self._observe_turn(event)
                recorder = record_raw_event_fn or getattr(self, "_raw_event_recorder", None)
                if recorder is not None:
                    recorder(event)

                event_count += 1
                if self.debug and (event_count <= 5 or event_count % 20 == 0):
                    self.debug(f"_consumer_worker: event #{event_count} type={event.get('type')}")

                if self._should_skip_message_updated(event):
                    if self.debug:
                        self.debug("_consumer_worker: suppressing duplicate message.updated")
                    continue

                if event.get("type") == "permission.asked":
                    self._handle_permission(event)
                    continue

                if event.get("type") == "form.created":
                    self._handle_form(event)
                    continue

                if self._pending_recovery_sync:
                    self._sync_pending_requests()
                    self._pending_recovery_sync = False
                    for synced_event in self._sync_session_messages():
                        self._emit_finalized_event(render_fn, synced_event)
                    if self._snapshot_terminal is not None:
                        self._signal_terminal(render_fn, self._snapshot_terminal["outcome"],
                                              self._snapshot_terminal.get("error"))
                        continue

                if self._is_session_idle(event):
                    if self.debug:
                        self.debug("_consumer_worker: session idle detected")
                    for synced_event in self._sync_session_messages():
                        self._emit_finalized_event(render_fn, synced_event)
                    if event.get("type", "").startswith("session.execution."):
                        outcome = event["type"].rsplit(".", 1)[1]
                        error = event.get("data", {}).get("error")
                    elif self._snapshot_terminal is not None:
                        outcome = self._snapshot_terminal["outcome"]
                        error = self._snapshot_terminal.get("error")
                    else:
                        outcome, error = "succeeded", None
                    self._signal_terminal(render_fn, outcome, error)
                    continue

                if self._is_session_busy(event):
                    self._state_queue.put((ChatState.BUSY, None))

                finalized_events = self._tracker.ingest(event)
                for fe in finalized_events:
                    self._emit_finalized_event(render_fn, fe)

        except SseClientError as exc:
            self._consumer_error = exc
            msg = f"SSE connection lost: {exc}"
            if self.debug:
                self.debug(f"_consumer_worker: SseClientError: {exc}")
            self._state_queue.put((ChatState.ERROR, msg))
            self._emit_event(render_fn, {"type": "error", "sessionID": self.session_id,
                                         "error": {"type": "SseClientError", "message": msg}})
        except Exception as exc:
            self._consumer_error = exc
            msg = f"Chat consumer error: {exc}"
            if self.debug:
                import traceback
                self.debug(f"_consumer_worker: unexpected exception: {traceback.format_exc()}")
            self._state_queue.put((ChatState.ERROR, msg))
            self._emit_event(render_fn, {"type": "error", "sessionID": self.session_id,
                                         "error": {"type": "ChatConsumerError", "message": msg}})
        else:
            if self.debug:
                self.debug("_consumer_worker: event loop ended normally")
        finally:
            if self.debug:
                self.debug("_consumer_worker: exiting")
            if not self._stopped:
                self._state_queue.put((ChatState.STOPPED, None))

    @staticmethod
    def _is_session_busy(event: dict[str, Any]) -> bool:
        event_type = event.get("type", "")
        if event_type in {"session.execution.started", "session.retry.scheduled"}:
            return True
        if event_type == "session.status":
            status = event.get("data", event.get("properties", {})).get("status", {})
            return status.get("type") in {"busy", "retry"}
        return False

    def _signal_terminal(self, render_fn: Callable, outcome: str, error: Any = None) -> None:
        if self._turn_terminal_signaled:
            return
        self._turn_terminal_signaled = True
        if self._snapshot_terminal is not None:
            self._historical_idle_ids.add(self._snapshot_terminal["id"])
        if outcome != "succeeded":
            error = error or {"type": "ExecutionInterrupted", "message": "Execution interrupted"}
            self._emit_event(render_fn, {"type": "error", "sessionID": self.session_id, "error": error})
        self._emit_event(render_fn, {"type": "session.status", "properties": {
            "sessionID": self.session_id, "status": {"type": "idle"}}})
        self._state_queue.put((ChatState.IDLE if outcome == "succeeded" else ChatState.ERROR, error))

    def _emit_finalized_event(
        self,
        render_fn: Callable[[Any, str, str, dict[str, Any]], None],
        event: dict[str, Any],
    ) -> None:
        if event.get("type") == "session.execution.snapshot":
            return
        sig = self._event_signature(event)
        if sig[1] and sig in self._emitted_signatures:
            return
        self._emitted_signatures.add(sig)
        self._emit_event(render_fn, event)

    def _emit_event(self, render_fn: Callable[[Any, str, str, dict[str, Any]], None], event: dict[str, Any]) -> None:
        """Emit a single event through the render pipeline."""
        emit_event(render_fn, self.console, "Chat", "Interactive Chat", event)

    def _trigger_recovery_sync(self) -> None:
        """Called by SseClient after reconnection."""
        self._pending_recovery_sync = True
