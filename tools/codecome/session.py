# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

"""OpenCode V2 session control-plane helpers (tested with v2.5.1)."""

from __future__ import annotations

import base64
import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

_PROMPT_MAX_RETRIES = 3
_PROMPT_BACKOFF_SCHEDULE = (5.0, 15.0, 30.0)
_SESSION_CREATE_MAX_RETRIES = 3


class OpenCodeRequestError(RuntimeError):
    """HTTP or schema failure, with explicit retry classification."""

    def __init__(self, message: str, *, retriable: bool, operation: str) -> None:
        super().__init__(message)
        self.retriable = retriable
        self.operation = operation


def _is_retriable_error(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500 or exc.code == 429
    return isinstance(exc, (urllib.error.URLError, TimeoutError, OSError, http.client.IncompleteRead))


def _get_headers(auth_token: str | None, workspace_dir: str | None) -> dict[str, str]:
    # V2 location belongs in the create body, not the V1 directory header.
    headers = {"Content-Type": "application/json"}
    if auth_token:
        encoded = base64.b64encode(f"opencode:{auth_token}".encode()).decode()
        headers["Authorization"] = f"Basic {encoded}"
    return headers


def _describe_http_error(prefix: str, exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read().decode("utf-8", errors="replace").strip()
    except Exception:
        body = ""
    return f"{prefix}: HTTP {exc.code}" + (f": {body}" if body else "")


def _request(base_url: str, path: str, auth_token: str | None,
             workspace_dir: str | None, *, payload: dict | None = None,
             timeout: float = 10.0, retries: int = 1,
             operation: str, label: str, no_content: bool = False) -> Any:
    """Retry identical serialized requests; callers provide stable item IDs."""
    body = json.dumps(payload).encode() if payload is not None else None
    for attempt in range(max(1, retries)):
        req = urllib.request.Request(
            base_url.rstrip("/") + path, data=body,
            headers=_get_headers(auth_token, workspace_dir),
            method="POST" if payload is not None else "GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if no_content:
                    if resp.status != 204:
                        raise ValueError("Expected HTTP 204 from OpenCode V2")
                    return None
                result = json.loads(resp.read().decode("utf-8"))
            if not isinstance(result, dict) or "data" not in result:
                raise ValueError("Expected OpenCode V2 JSON {data: ...} response")
            return result["data"]
        except Exception as exc:
            if _is_retriable_error(exc) and attempt < max(1, retries) - 1:
                time.sleep(_PROMPT_BACKOFF_SCHEDULE[min(attempt, 2)])
                continue
            detail = (_describe_http_error(label, exc) if isinstance(exc, urllib.error.HTTPError)
                      else f"{label}: {exc}")
            raise OpenCodeRequestError(detail, retriable=_is_retriable_error(exc),
                                       operation=operation) from exc


def _model_ref(model: str | None, variant: str | None) -> dict[str, str] | None:
    """Convert native provider/model#variant selection to V2 Model.Ref."""
    if not model:
        return None
    selection, sep, embedded_variant = model.partition("#")
    provider, slash, model_id = selection.partition("/")
    if not slash or not provider or not model_id:
        raise ValueError("OpenCode V2 model must be provider/model (optionally #variant)")
    ref = {"providerID": provider, "id": model_id}
    selected_variant = variant if variant is not None else (embedded_variant if sep else None)
    if selected_variant:
        ref["variant"] = selected_variant
    return ref


def _session_path(session_id: str) -> str:
    return "/api/session/" + urllib.parse.quote(session_id, safe="")


def send_prompt_to_session(
    base_url: str, session_id: str, prompt: str, agent: str,
    model: str | None, variant: str | None, auth_token: str | None,
    workspace_dir: str | None, *, message_id: str | None = None,
) -> None:
    """Set selection, then enqueue a prompt. Acceptance is NOT completion.

    Switching through separate V2 APIs also preserves explicit overrides on
    resumed sessions. If only a variant is selected, read the session's current
    model; with no model/variant override, leave its persisted model unchanged.
    """
    path = _session_path(session_id)
    retries = max(1, int(os.environ.get("CODECOME_PROMPT_MAX_RETRIES", str(_PROMPT_MAX_RETRIES))))
    ref = _model_ref(model, variant)
    if variant is not None and ref is None:
        info = _request(base_url, path, auth_token, workspace_dir,
                        operation="send_prompt", label="Failed to read session model")
        current = info.get("model") if isinstance(info, dict) else None
        if not isinstance(current, dict) and isinstance(info, dict):
            location = info.get("location", {})
            directory = location.get("directory") if isinstance(location, dict) else None
            query = "?" + urllib.parse.urlencode({"location[directory]": directory}) if directory else ""
            selected_agent = agent or info.get("agent")
            if selected_agent:
                agent_info = _request(base_url, "/api/agent/" + urllib.parse.quote(selected_agent, safe="") + query,
                                      auth_token, workspace_dir, operation="send_prompt",
                                      label="Failed to read agent model")
                current = agent_info.get("model") if isinstance(agent_info, dict) else None
            if not isinstance(current, dict):
                current = _request(base_url, "/api/model/default" + query, auth_token, workspace_dir,
                                   operation="send_prompt", label="Failed to read default model")
        if not isinstance(current, dict) or not current.get("providerID") or not current.get("id"):
            raise OpenCodeRequestError("Cannot apply variant without a selected session model",
                                       retriable=False, operation="send_prompt")
        ref = _model_ref(f"{current['providerID']}/{current['id']}", variant)
    if agent:
        _request(base_url, path + "/agent", auth_token, workspace_dir,
                 payload={"agent": agent}, retries=retries, no_content=True,
                 operation="send_prompt", label="Failed to switch session agent")
    if ref:
        _request(base_url, path + "/model", auth_token, workspace_dir,
                 payload={"model": ref}, retries=retries, no_content=True,
                 operation="send_prompt", label="Failed to switch session model")
    stable_id = message_id or "msg_" + uuid.uuid4().hex
    inbox = _request(base_url, path + "/prompt", auth_token, workspace_dir,
                     payload={"text": prompt, "id": stable_id}, timeout=30.0,
                     retries=retries, operation="send_prompt", label="Failed to send prompt")
    if (not isinstance(inbox, dict) or inbox.get("id") != stable_id
            or inbox.get("type") != "user" or inbox.get("sessionID") != session_id):
        raise OpenCodeRequestError("Invalid OpenCode V2 prompt inbox acknowledgement",
                                   retriable=False, operation="send_prompt")


def get_session_status(base_url: str, session_id: str, auth_token: str | None,
                       workspace_dir: str | None, timeout: float = 5.0) -> str | None:
    try:
        active = _request(base_url, "/api/session/active", auth_token, workspace_dir,
                          timeout=timeout, operation="status", label="Failed to read active sessions")
        if not isinstance(active, dict):
            return None
        if session_id not in active:
            return "idle"
        status = active[session_id]
        return "busy" if isinstance(status, dict) and status.get("type") == "running" else None
    except Exception:
        return None


def is_server_healthy(base_url: str, auth_token: str | None,
                      workspace_dir: str | None, timeout: float = 5.0) -> bool:
    req = urllib.request.Request(base_url.rstrip("/") + "/api/info",
                                 headers=_get_headers(auth_token, workspace_dir), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        return (isinstance(data, dict) and isinstance(data.get("version"), str)
                and data["version"].startswith("2.") and type(data.get("pid")) is int
                and data["pid"] > 0)
    except Exception:
        return False


def _create(base_url: str, title: str, agent: str, model: str | None,
            auth_token: str | None, workspace_dir: str | None,
            variant: str | None, permissions: list[dict] | None = None) -> str:
    payload: dict[str, Any] = {"id": "ses_" + uuid.uuid4().hex, "title": title, "agent": agent}
    ref = _model_ref(model, variant)
    if ref:
        payload["model"] = ref
    elif variant is not None:
        location_query = "?" + urllib.parse.urlencode({
            "location[directory]": str(Path(workspace_dir).resolve()) if workspace_dir else str(Path.cwd())
        })
        agent_info = _request(base_url, "/api/agent/" + urllib.parse.quote(agent, safe="") + location_query,
                              auth_token, workspace_dir, operation="create_session",
                              label="Failed to read agent model")
        default = agent_info.get("model") if isinstance(agent_info, dict) else None
        if not isinstance(default, dict):
            default = _request(base_url, "/api/model/default" + location_query,
                               auth_token, workspace_dir, operation="create_session",
                               label="Failed to read default model")
        if not isinstance(default, dict) or not default.get("providerID") or not default.get("id"):
            raise OpenCodeRequestError("Cannot apply variant without a native default model",
                                       retriable=False, operation="create_session")
        payload["model"] = _model_ref(f"{default['providerID']}/{default['id']}", variant)
    if workspace_dir:
        payload["location"] = {"directory": str(Path(workspace_dir).resolve())}
    if permissions is not None:
        payload["permissions"] = permissions
    info = _request(base_url, "/api/session", auth_token, workspace_dir,
                    payload=payload, retries=_SESSION_CREATE_MAX_RETRIES,
                    operation="create_session", label="Failed to create session")
    sid = info.get("id") if isinstance(info, dict) else None
    if not isinstance(sid, str) or not sid:
        raise OpenCodeRequestError("Server returned empty session ID", retriable=False,
                                   operation="create_session")
    return sid


def create_session(base_url: str, phase: str, agent: str, model: str | None,
                   auth_token: str | None, workspace_dir: str | None,
                   *, variant: str | None = None) -> str:
    return _create(base_url, f"CodeCome Phase {phase}", agent, model,
                   auth_token, workspace_dir, variant)


def create_chat_session(base_url: str, agent: str, model: str | None,
                        auth_token: str | None, workspace_dir: str | None,
                        *, variant: str | None = None) -> str:
    return _create(base_url, "CodeCome Chat", agent, model, auth_token, workspace_dir,
                   variant, [{"action": action, "resource": "*", "effect": "deny"}
                             for action in ("question", "plan_enter", "plan_exit")])
