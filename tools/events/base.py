# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

"""
BaseEventLoop — shared SSE/session/dedup/permission logic.

Both PhaseEventLoop and ChatEventLoop inherit from this class.
"""

from __future__ import annotations

import json
import time
import threading
import urllib.parse
import urllib.error
import urllib.request
from typing import Any

from events.sse_client import SseClient
from events.state_tracker import StateTracker
from events.v2 import session_ids


class BaseEventLoop:
    """Shared mechanics for SSE consumption loops.

    Owns: session filtering, permission auto-reject, session message
    sync, idle detection, deduplication, and common HTTP headers.
    """

    def __init__(
        self,
        base_url: str,
        session_id: str,
        console: Any,
        *,
        auth_token: str | None = None,
        workspace_dir: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.session_id = session_id
        self.console = console
        self.auth_token = auth_token
        self.workspace_dir = workspace_dir

        self._tracker = StateTracker()
        self._client: SseClient | None = None
        self._stopped = False
        self._seen_message_ids: set[str] = set()
        self._emitted_signatures: set[tuple[str, str]] = set()
        self._last_message_sync_at = 0.0
        self._ready = threading.Event()
        self._consumer_error: Exception | None = None
        self._turn_started_at: float | None = None
        self._historical_idle_ids: set[str] = set()
        self._snapshot_terminal: dict[str, Any] | None = None
        self._turn_terminal_signaled = False

    def mark_prompt_pending(self) -> None:
        """Establish the current turn even when its started event is lost."""
        self._turn_started_at = time.time() * 1000
        self._snapshot_terminal = None
        self._turn_terminal_signaled = False

    def _observe_turn(self, event: dict[str, Any]) -> None:
        if event.get("type") == "session.execution.started":
            self._turn_started_at = event.get("created", time.time() * 1000)
            self._snapshot_terminal = None
            self._turn_terminal_signaled = False

    @staticmethod
    def _outcome_reason(outcome: str, finish: str | None) -> str | None:
        if outcome == "succeeded":
            return finish or "stop"
        return {"failed": "error", "interrupted": "interrupted"}.get(outcome, finish)

    def wait_until_ready(self, timeout: float = 30.0) -> None:
        """Wait for server.connected, never merely a started consumer thread."""
        deadline = time.monotonic() + max(timeout, 0.0)
        while not self._ready.wait(min(0.05, max(deadline - time.monotonic(), 0.0))):
            if self._consumer_error is not None:
                raise RuntimeError(f"SSE consumer failed: {self._consumer_error}") from self._consumer_error
            if self._stopped or time.monotonic() >= deadline:
                raise TimeoutError("SSE connection was not ready before prompt submission")
        if self._consumer_error is not None:
            raise RuntimeError(f"SSE consumer failed: {self._consumer_error}") from self._consumer_error

    def _observe_connection(self, event: dict[str, Any]) -> None:
        if event.get("type") == "server.connected":
            self._ready.set()

    # ------------------------------------------------------------------
    # Session filtering & idle detection
    # ------------------------------------------------------------------

    def _belongs_to_session(self, event: dict[str, Any]) -> bool:
        owners = session_ids(event)
        if owners:
            return owners == {self.session_id}
        return event.get("type") in {"server.connected", "server.heartbeat"}

    @staticmethod
    def _is_session_idle(event: dict[str, Any]) -> bool:
        event_type = event.get("type", "")
        if event_type in {"session.execution.succeeded", "session.execution.failed", "session.execution.interrupted"}:
            return True
        if event_type == "session.idle":
            return True
        if event_type == "session.status":
            status = event.get("data", event.get("properties", {})).get("status", {})
            return status.get("type") == "idle"
        return False

    # ------------------------------------------------------------------
    # HTTP headers
    # ------------------------------------------------------------------

    def _get_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.auth_token:
            import base64
            encoded = base64.b64encode(f"opencode:{self.auth_token}".encode("utf-8")).decode("utf-8")
            headers["Authorization"] = f"Basic {encoded}"
        if self.workspace_dir:
            headers["x-opencode-directory"] = self.workspace_dir
        return headers

    # ------------------------------------------------------------------
    # Permission auto-reject
    # ------------------------------------------------------------------

    def _handle_permission(self, event: dict[str, Any]) -> None:
        props = event.get("data", event.get("properties", {}))
        perm_id = props.get("id")
        if not perm_id:
            raise ValueError("permission.asked is missing its request ID")
        url = f"{self.base_url}/api/session/{urllib.parse.quote(self.session_id, safe='')}/permission/{urllib.parse.quote(perm_id, safe='')}/reply"
        data = json.dumps({
            "decision": "reject",
            "message": "Auto-rejected by CodeCome configuration",
        }).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers=self._get_headers(), method="POST",
        )
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            resp.read()

    def _handle_form(self, event: dict[str, Any]) -> None:
        """Unattended audit/chat must not invent answers to blocking questions."""
        form = event.get("data", event.get("properties", {})).get("form", {})
        form_id = form.get("id")
        if not form_id:
            raise ValueError("form.created is missing its form ID")
        url = (f"{self.base_url}/api/session/{urllib.parse.quote(self.session_id, safe='')}"
               f"/form/{urllib.parse.quote(form_id, safe='')}")
        req = urllib.request.Request(url, headers=self._get_headers(), method="DELETE")
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            resp.read()

    def _sync_pending_requests(self) -> None:
        """Recover blocking requests missed by the volatile event stream."""
        for endpoint in ("permission", "form"):
            if self._stopped:
                raise RuntimeError("Event consumer stopped during pending-request recovery")
            url = (f"{self.base_url}/api/session/{urllib.parse.quote(self.session_id, safe='')}"
                   f"/{endpoint}")
            req = urllib.request.Request(url, headers=self._get_headers(), method="GET")
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                page = json.loads(resp.read().decode("utf-8"))
            if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                raise ValueError(f"Invalid V2 pending {endpoint} response")
            for item in page["data"]:
                event = {"type": "permission.asked" if endpoint == "permission" else "form.created",
                         "data": item if endpoint == "permission" else {"form": item}}
                if not self._belongs_to_session(event):
                    continue
                if endpoint == "permission":
                    self._handle_permission(event)
                else:
                    self._handle_form(event)

    def _extract_permission_error(self, event: dict[str, Any]) -> str | None:
        props = event.get("data", event.get("properties", {}))
        tool = props.get("action", props.get("tool", "tool"))
        return f"tool permission rejected: {tool}"

    # ------------------------------------------------------------------
    # Session message sync (catch-up after reconnect / before idle)
    # ------------------------------------------------------------------

    def prime_session_snapshot(self) -> None:
        """Remember previous turns before resuming; never render them as new output."""
        messages = self._fetch_session_messages()
        self._historical_idle_ids.update(item["id"] for item in messages
                                         if isinstance(item, dict) and item.get("type") == "idle")
        for event in self._messages_to_events(messages):
            sig = self._event_signature(event)
            if sig[1]:
                self._emitted_signatures.add(sig)

    def _sync_session_messages(self) -> list[dict[str, Any]]:
        self._last_message_sync_at = time.time()
        messages = self._fetch_session_messages()
        if not messages:
            return []
        return self._messages_to_events(messages)

    def _fetch_session_messages(self) -> list[Any]:
        messages: list[Any] = []
        cursor: str | None = None
        seen: set[str] = set()
        deadline = time.monotonic() + 30.0
        try:
            for _ in range(1000):
                if self._stopped or time.monotonic() >= deadline:
                    raise TimeoutError("V2 snapshot reconciliation timed out or stopped")
                query = {"cursor": cursor} if cursor else {"order": "asc"}
                url = (f"{self.base_url}/api/session/{urllib.parse.quote(self.session_id, safe='')}/message?"
                       + urllib.parse.urlencode(query))
                req = urllib.request.Request(url, headers=self._get_headers(), method="GET")
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    page = json.loads(resp.read().decode("utf-8"))
                if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                    raise ValueError("Invalid V2 message page")
                messages.extend(page["data"])
                cursor = page.get("cursor", {}).get("next")
                if not cursor:
                    return messages
                if not isinstance(cursor, str) or cursor in seen:
                    raise ValueError("Repeated/invalid V2 message cursor")
                seen.add(cursor)
            raise ValueError("V2 message pagination exceeded safety limit")
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"Could not reconcile session messages: {exc}") from exc

    def _fetch_session_status(self, timeout: float = 2.0) -> str | None:
        """Best-effort lookup of this session's current opencode status.

        OpenCode V2's /api/session/active returns only running sessions; if
        this session is absent from the response map, treat that as idle.
        """
        try:
            req = urllib.request.Request(
                f"{self.base_url}/api/session/active",
                headers=self._get_headers(),
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None

        if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
            return None
        status = data["data"].get(self.session_id)
        if status is None:
            return "idle"
        if isinstance(status, dict):
            status_type = status.get("type")
            return "busy" if status_type == "running" else None
        if isinstance(status, str):
            return status
        return None

    def _messages_to_events(self, messages: list[Any]) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        self._snapshot_terminal = None
        # Only the last message can close the current execution. An old idle
        # followed by a newer assistant/user message cannot close that turn.
        latest = messages[-1] if messages else None

        for item in messages:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "idle":
                created = item.get("time", {}).get("created")
                if (item is latest and self._turn_started_at is not None
                        and isinstance(created, (int, float)) and created >= self._turn_started_at
                        and item.get("id") not in self._historical_idle_ids):
                    terminal = self._tracker.v2.snapshot(item, self.session_id)[0]
                    self._snapshot_terminal = terminal
                    events.append(terminal)
                continue
            if item.get("type") == "assistant":
                events.extend(self._tracker.v2.snapshot(item, self.session_id))
                continue
            info = item.get("info")
            parts = item.get("parts")
            if not isinstance(info, dict) or not isinstance(parts, list):
                continue
            if info.get("role") != "assistant":
                continue
            if info.get("sessionID") != self.session_id:
                continue

            message_id = info.get("id")
            if isinstance(message_id, str) and message_id:
                tokens = info.get("tokens", {})
                has_input = bool(tokens.get("input", 0)) if isinstance(tokens, dict) else False
                stream_key = f"{message_id}:tok={1 if has_input else 0}"
                if stream_key not in self._seen_message_ids:
                    self._seen_message_ids.add(stream_key)
                    events.append({
                        "type": "message.updated",
                        "timestamp": int(time.time() * 1000),
                        "sessionID": self.session_id,
                        "info": info,
                    })

            for part in parts:
                if not isinstance(part, dict):
                    continue
                part_id = part.get("id")
                if isinstance(part_id, str) and self._tracker.has_seen(part_id):
                    continue
                synthesized = {
                    "type": "message.part.updated",
                    "timestamp": int(time.time() * 1000),
                    "properties": {
                        "sessionID": self.session_id,
                        "part": part,
                    },
                }
                events.extend(self._tracker.ingest(synthesized))

        return events

    @staticmethod
    def _event_signature(event: dict[str, Any]) -> tuple[str, str]:
        typ = event.get("type", "")
        if typ == "message.updated":
            info = event.get("info", event.get("properties", {}).get("info", {}))
            return typ, json.dumps(info, sort_keys=True)
        return typ, event.get("part", {}).get("id", "")

    def _should_skip_message_updated(self, event: dict[str, Any]) -> bool:
        """Track live assistant message updates and suppress duplicate token states."""
        if event.get("type") != "message.updated":
            return False
        info = event.get("properties", {}).get("info", {})
        if not isinstance(info, dict):
            return False
        msg_id = info.get("id")
        if not isinstance(msg_id, str) or not msg_id:
            return False

        tokens = info.get("tokens", {})
        has_input = bool(tokens.get("input", 0)) if isinstance(tokens, dict) else False
        stream_key = f"{msg_id}:tok={1 if has_input else 0}"
        if stream_key in self._seen_message_ids:
            return True

        self._seen_message_ids.add(stream_key)
        return False

    # ------------------------------------------------------------------
    # Stop
    # ------------------------------------------------------------------

    def stop(self) -> None:
        self._stopped = True
        if self._client is not None:
            self._client.stop()
