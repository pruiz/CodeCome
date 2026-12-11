# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

"""Native OpenCode 2.5 event/message boundary.

Wire fields follow https://opencode.ai/docs/openapi.json. Native content has
ordinals (not part IDs); IDs below deliberately match live and HTTP snapshots.
Only finalized content is rendered. End events and snapshots are authoritative,
never reconstructed from potentially lossy volatile deltas.
"""
from __future__ import annotations

from typing import Any


def session_ids(event: dict[str, Any]) -> set[str]:
    """Extract explicit owners, not arbitrary metadata/parent session references."""
    owners: set[str] = set()
    for obj in (event, event.get("properties"), event.get("data")):
        if not isinstance(obj, dict):
            continue
        sid = obj.get("sessionID")
        if isinstance(sid, str) and sid:
            owners.add(sid)
        for key in ("info", "part", "form"):
            nested = obj.get(key)
            if isinstance(nested, dict) and isinstance(nested.get("sessionID"), str):
                owners.add(nested["sessionID"])
    return owners


class V2Adapter:
    def __init__(self) -> None:
        self.tools: dict[tuple[str, str], dict[str, Any]] = {}
        self.models: dict[str, dict[str, Any]] = {}

    @staticmethod
    def content_id(message_id: str, ordinal: int) -> str:
        return f"{message_id}:content:{ordinal}"

    @staticmethod
    def tool_state(state: dict[str, Any]) -> dict[str, Any]:
        result = dict(state)
        content = state.get("content", [])
        result["output"] = "\n".join(
            item.get("text", "") for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        )
        error = state.get("error")
        if isinstance(error, dict):
            result["error"] = error.get("message", str(error))
        return result

    def adapt(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        typ = event.get("type", "")
        data = event.get("data")
        if not isinstance(data, dict):
            return [event]  # Already-normalized internal events.
        sid = data.get("sessionID", "")
        mid = data.get("assistantMessageID", "")
        timestamp = event.get("created", 0)

        def part_event(kind: str, part: dict[str, Any]) -> dict[str, Any]:
            return {"type": kind, "timestamp": timestamp, "sessionID": sid, "part": part}

        def status(kind: str) -> dict[str, Any]:
            return {"type": "session.status", "timestamp": timestamp,
                    "properties": {"sessionID": sid, "status": {"type": kind}}}

        if typ in {"session.execution.started", "session.retry.scheduled"}:
            return [status("retry" if typ == "session.retry.scheduled" else "busy")]
        if typ.startswith("session.execution."):
            outcome = typ.rsplit(".", 1)[1]
            if outcome in {"succeeded", "failed", "interrupted"}:
                return ([{"type": "error", "timestamp": timestamp, "sessionID": sid,
                          "error": data.get("error", {"message": f"Execution {outcome}"})}]
                        if outcome != "succeeded" else [])
        if typ in {"session.step.started", "session.step.ended", "session.step.failed"}:
            if typ == "session.step.started":
                self.models[mid] = data["model"]
            part = {"id": f"{mid}:step", "messageID": mid, **data}
            if typ != "session.step.started":
                part["reason"] = data.get("finish", "error")
            result = [part_event("step_start" if typ.endswith("started") else "step_finish", part)]
            if typ.endswith("ended"):
                result.append({"type": "message.updated", "info": self.message_info(
                    {"id": mid, "model": self.models.get(mid, {}), **data}), "sessionID": sid})
            if typ.endswith("failed"):
                result.append({"type": "error", "sessionID": sid, "error": data.get("error")})
            return result
        if typ.startswith(("session.text.", "session.reasoning.")):
            if not typ.endswith(".ended"):
                return []
            kind = typ.split(".")[1]
            return [part_event(kind, {"id": self.content_id(mid, data["ordinal"]),
                                     "type": kind, "text": data["text"],
                                     "native": data.get("native", {})})]
        if typ.startswith("session.tool."):
            key = (mid, data.get("id", ""))
            tool = self.tools.setdefault(key, {"input": {}})
            if typ == "session.tool.input.started":
                tool["name"] = data["name"]
            elif typ == "session.tool.called":
                tool["input"] = data["input"]
            elif typ in {"session.tool.success", "session.tool.failed"}:
                if "name" not in tool:
                    return []  # Reconnect lost tool identity; HTTP snapshot recovers it.
                state = self.tool_state({**data, "input": tool["input"],
                                         "status": "completed" if typ.endswith("success") else "error"})
                return [part_event("tool_use", {"id": f"{mid}:tool:{data['id']}",
                        "type": "tool", "tool": tool.get("name", "tool"), "state": state})]
            return []
        if typ in {"permission.asked", "form.created", "server.connected", "session.status", "session.idle"}:
            return [{**event, "timestamp": timestamp, "properties": data}]
        return []

    @staticmethod
    def message_info(message: dict[str, Any]) -> dict[str, Any]:
        model = message.get("model", {})
        return {**message, "role": "assistant", "modelID": model.get("id", ""),
                "providerID": model.get("providerID", "")}

    def snapshot(self, message: dict[str, Any], sid: str) -> list[dict[str, Any]]:
        mid = message["id"]
        if message.get("type") == "idle":
            return [{"type": "session.execution.snapshot", "sessionID": sid,
                     "id": mid, "created": message["time"]["created"],
                     "outcome": message["outcome"], "error": message.get("error")}]
        if message.get("type") != "assistant":
            return []
        events = [{"type": "message.updated", "sessionID": sid,
                   "info": self.message_info(message)}]
        for ordinal, content in enumerate(message.get("content", [])):
            kind = content.get("type")
            if kind not in {"text", "reasoning", "tool"}:
                continue
            if kind == "tool":
                if content.get("state", {}).get("status") not in {"completed", "error"}:
                    continue
                part = {**content, "id": f"{mid}:tool:{content['id']}",
                        "tool": content["name"], "state": self.tool_state(content["state"])}
            else:
                if not message.get("time", {}).get("completed"):
                    continue
                part = {**content, "id": self.content_id(mid, ordinal)}
            events.append({"type": "tool_use" if kind == "tool" else kind,
                           "sessionID": sid, "part": part})
        if "finish" in message and not message.get("retry"):
            events.append({"type": "step_finish", "sessionID": sid,
                           "part": {"id": f"{mid}:step", "reason": message["finish"],
                                    "tokens": message.get("tokens", {}), "cost": message.get("cost", 0)}})
        return events
