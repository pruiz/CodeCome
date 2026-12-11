#!/usr/bin/env python3
# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

"""Deterministic parity test between opencode run and opencode serve using a mock LLM.

Usage:
  python tools/mock-llm-parity.py --script tools/mock-llm-scripts/basic.json
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import importlib
import json
import os
import signal
import socketserver
import threading
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from codecome.session import create_session, send_prompt_to_session  # noqa: E402
from events.phase_loop import PhaseEventLoop  # noqa: E402
from opencode.serve import ServerRunner  # noqa: E402

DEFAULT_PROMPT = "Say hello and then stop."
DEFAULT_MODEL = "test/mockmodel"
DEFAULT_AGENT = "test"
DEFAULT_TIMEOUT_S = 30.0
MOCK_HOST = "127.0.0.1"

# Events ignored for parity (serve-only, lifecycle, or volatile config).
# V2 CLI JSON omits busy/idle execution notifications; normalization drops those
# while retaining any retry diagnostics. Deprecated V1 session.idle is ignored.
_PARITY_IGNORED_TYPES = {
    "server.connected",
    "server.heartbeat",
    "session.idle",
    "message.updated",
    "message.part.updated",
    "file.edited",
    "file.watcher.updated",
    "todo.updated",
    # Volatile opencode startup/config events that vary across builds.
    "plugin.added",
    "plugin.updated",
    "connector.updated",
    "reference.updated",
    "catalog.updated",
    "integration.updated",
}


def _step_sort_key(ev: dict[str, Any]) -> tuple[int | float, str]:
    """Return a sort key that orders events within a single step deterministically."""
    t = ev.get("type", "")
    if t == "step_start":
        return (0, "")
    if t == "text":
        return (1, ev.get("part", {}).get("text", "")[:50])
    if t == "tool_use":
        call_id = str(ev.get("part", {}).get("callID", ""))
        return (2, call_id)
    if t == "step_finish":
        return (3, "")
    # session.status and error events sort after tool_use but before step_finish
    # to keep them grouped with the step they occur in.
    if t in ("session.status", "error"):
        return (2.5, "")
    return (4, "")


def _sort_events_by_step(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group events by step (delimited by step_start) and sort within each step.
    Also deduplicate session.status events by status_type to handle
    transient status changes that don't affect parity.
    """
    # Deduplicate session.status events by (status_type, status_message).
    # Both run and serve may emit slightly different counts of busy/idle
    # events depending on timing, but the important ones (retry on error)
    # should match.
    seen_status: set[tuple] = set()
    deduped: list[dict[str, Any]] = []
    for ev in events:
        if ev.get("type") == "session.status":
            key = (ev.get("status_type"), ev.get("status_message"))
            if key in seen_status:
                continue
            seen_status.add(key)
        deduped.append(ev)
    events = deduped

    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for ev in events:
        if ev.get("type") == "step_start":
            if current:
                groups.append(current)
            current = [ev]
        else:
            current.append(ev)
    if current:
        groups.append(current)

    result: list[dict[str, Any]] = []
    for group in groups:
        result.extend(sorted(group, key=_step_sort_key))
    return result


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


class MockServerInfo:
    """Own an in-process local provider without spawning another Python tool."""

    __slots__ = ("server", "thread", "port")

    def __init__(self, server: socketserver.ThreadingTCPServer, thread: threading.Thread) -> None:
        self.server = server
        self.thread = thread
        self.port = int(server.server_address[1])


def start_mock_server(script_path: Path, host: str = MOCK_HOST, after_429: int = -1, after_500: int = -1) -> MockServerInfo:
    mock = importlib.import_module("mock-llm-server")
    script = json.loads(script_path.read_text(encoding="utf-8"))
    # Each server owns its counter and settings, even when tests run concurrently.
    handler = type("ParityMockHandler", (mock.MockLLMHandler,), {
        "script": script,
        "turns": mock._parse_script_into_turns(script),
        "request_count": 0,
        "request_lock": threading.Lock(),
        "error_counts": {},
        "after_429": after_429,
        "after_500": after_500,
    })
    server = socketserver.ThreadingTCPServer((host, 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="parity-mock", daemon=True)
    thread.start()
    return MockServerInfo(server, thread)


def stop_mock_server(info: MockServerInfo) -> None:
    info.server.shutdown()
    info.server.server_close()
    info.thread.join(timeout=5.0)
    if info.thread.is_alive():
        raise RuntimeError("Mock provider did not stop within 5s")


def set_mockllm_port_env(port: int) -> str | None:
    previous = os.environ.get("MOCKLLM_PORT")
    os.environ["MOCKLLM_PORT"] = str(port)
    return previous


def restore_mockllm_port_env(previous: str | None) -> None:
    if previous is None:
        os.environ.pop("MOCKLLM_PORT", None)
    else:
        os.environ["MOCKLLM_PORT"] = previous


def run_reference(prompt: str, model: str, agent: str, timeout: float) -> list[dict[str, Any]]:
    cmd = [
        "opencode",
        "run",
        "--standalone",
        "--format",
        "json",
        "--agent",
        agent,
        "--model",
        model,
        prompt,
    ]
    env = os.environ.copy()
    env["_CODECOME_INSIDE_HARNESS"] = "1"
    # Own the private server's process group as well as the CLI process. A
    # timed-out reference must not leave a model retry running in the background.
    proc = subprocess.Popen(
        cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env, start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        os.killpg(proc.pid, signal.SIGKILL)
        stdout, stderr = proc.communicate(timeout=5.0)
        raise RuntimeError(
            f"opencode run timed out after {timeout}s\nstdout:\n{stdout}\nstderr:\n{stderr}"
        ) from exc
    if proc.returncode != 0:
        raise RuntimeError(
            f"opencode run exited with code {proc.returncode}\nstdout:\n{stdout}\nstderr:\n{stderr}"
        )
    events: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if not events:
        raise RuntimeError(f"opencode run produced no JSON events\nstderr:\n{stderr}")
    return events


def run_serve(prompt: str, model: str, agent: str, timeout: float, *, evidence: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    runner = ServerRunner()
    info = runner.start(hostname="127.0.0.1", log_level="WARN")
    base_url = info.base_url

    collected: list[dict[str, Any]] = []

    def collect_render(console: Any, phase: str, label: str, event: dict[str, Any]) -> None:
        collected.append(event)

    try:
        # Use the production V2 boundary: create unwraps {data: Session.Info}
        # and prompt validates the inbox acknowledgement, not an assistant reply.
        session_id = create_session(
            base_url, "mock-parity", agent, model, info.password, str(ROOT),
        )

        loop = PhaseEventLoop(base_url, session_id, None, "1", "recon", auth_token=info.password, workspace_dir=str(ROOT))

        # Subscribe before sending: the native V2 stream is volatile.
        event_result_box: dict[str, Any] = {}

        raw_events: list[dict[str, Any]] = []

        def _consume() -> None:
            try:
                event_result_box["result"] = loop.run(collect_render, record_raw_event_fn=raw_events.append)
            except Exception as exc:
                event_result_box["error"] = exc

        consumer = threading.Thread(target=_consume, name=f"parity-events-{session_id}", daemon=True)
        consumer.start()

        loop.wait_until_ready(timeout=min(timeout, 10.0))
        if "error" in event_result_box:
            raise event_result_box["error"]
        send_prompt_to_session(
            base_url, session_id, prompt, agent, model, None,
            info.password, str(ROOT),
        )

        consumer.join(timeout=timeout)
        if consumer.is_alive():
            raise RuntimeError(f"opencode serve execution timed out after {timeout}s")
        if "error" in event_result_box:
            raise event_result_box["error"]
        result = event_result_box.get("result")
        if result is None or result.session_stalled:
            raise RuntimeError("opencode serve did not complete an execution")
        if not collected:
            raise RuntimeError("opencode serve produced no normalized events")
        if evidence is not None:
            evidence["permission_requests"] = [
                e for e in raw_events if e.get("type") == "permission.asked"
            ]
            # Set by production PhaseEventLoop only after the HTTP reject reply
            # succeeds; failures propagate out of run rather than claiming denial.
            evidence["permission_rejection"] = getattr(result, "last_permission_error", None)
            evidence["execution_terminal"] = [
                e["type"] for e in raw_events if e.get("type") in {
                    "session.execution.succeeded", "session.execution.failed", "session.execution.interrupted",
                }
            ]
            evidence["last_finish_reason"] = getattr(result, "last_finish_reason", None)
            evidence["session_stalled"] = result.session_stalled
    finally:
        if "loop" in locals():
            loop.stop()
        runner.stop()
        if "consumer" in locals():
            consumer.join(timeout=5.0)

    return collected


def normalize_event(ev: dict[str, Any]) -> dict[str, Any] | None:
    """Remove volatile fields and serve-only events for comparison."""
    ev_type = ev.get("type", "")
    if ev_type in _PARITY_IGNORED_TYPES:
        return None
    out = dict(ev)

    # Normalize session.error to "error" type to match run path output.
    # Run emits: {"type": "error", error: {...}}
    # Serve emits: {"type": "session.error", properties: {sessionID, error: {...}}}
    if ev_type == "session.error":
        props = out.pop("properties", {})
        out["type"] = "error"
        out["error"] = props.get("error")
        out.pop("timestamp", None)
        return out

    # Normalize adapter status notifications to a flat comparison structure.
    if ev_type == "session.status":
        props = out.pop("properties", {})
        status = props.get("status", {})
        # Native V2 CLI JSON omits execution lifecycle notifications. Keep
        # retry diagnostics, but do not require serve-only busy/idle events.
        if status.get("type") in {"busy", "idle"}:
            return None
        out["status_type"] = status.get("type")
        out["status_attempt"] = status.get("attempt")
        out["status_message"] = status.get("message")
        out["status_next"] = status.get("next")
        out.pop("timestamp", None)
        out.pop("sessionID", None)
        out.pop("id", None)
        return out

    out.pop("timestamp", None)
    out.pop("sessionID", None)
    out.pop("id", None)
    part = out.get("part")
    if isinstance(part, dict):
        part = dict(part)
        if ev_type == "tool_use":
            state = part.get("state", {})
            call_id = (state.get("id") if isinstance(state, dict) else None) or part.get("callID")
            if not call_id and "partID" in part:
                call_id = part.get("id")  # V2 CLI uses id=tool call, partID=part
            if call_id:
                part["callID"] = call_id
        part.pop("partID", None)
        part.pop("time", None)
        part.pop("id", None)
        part.pop("messageID", None)
        part.pop("sessionID", None)
        part.pop("snapshot", None)  # volatile git HEAD
        part.pop("assistantMessageID", None)
        part.pop("native", None)  # adapter-only metadata, not CLI JSON
        if ev_type == "step_start":
            # V2 native step.start includes selection/timing, while CLI JSON
            # emits a synthetic step-start part without those fields.
            part = {"type": "step-start"}
        elif ev_type == "step_finish":
            part["type"] = "step-finish"
            part.pop("finish", None)
            part.pop("rawFinish", None)
            part.pop("files", None)  # native summary; tool effects remain compared
        # Truncate large tool output/preview to avoid spurious diff noise
        if ev_type == "tool_use":
            state = part.get("state")
            if isinstance(state, dict):
                state = dict(state)
                for key in ("id", "sessionID", "assistantMessageID", "title"):
                    state.pop(key, None)
                metadata = state.get("metadata", {})
                if isinstance(metadata, dict):
                    # CLI wraps native content/metadata alongside provider details;
                    # the adapter exposes native fields directly on the state.
                    content = state.pop("content", metadata.get("content"))
                    if isinstance(content, list):
                        state["output"] = "\n".join(
                            c["text"] for c in content if isinstance(c, dict) and isinstance(c.get("text"), str)
                        )
                    executed = state.get("executed")
                    if executed is None:
                        executed = metadata.get("providerResult", {}).get("executed")
                    if executed is not None:
                        state["executed"] = executed
                    metadata = dict(metadata.get("metadata", metadata))
                    for key in ("content", "providerCall", "providerResult", "rawInput"):
                        metadata.pop(key, None)
                    if metadata:
                        state["metadata"] = metadata
                    else:
                        state.pop("metadata", None)
                if state.get("status") == "error" and state.get("output") == "":
                    state.pop("output")
                # Clients supply different feedback for the same reject decision.
                # Match only the two observed messages, never arbitrary tool errors.
                if state.get("error") in {
                    "This non-interactive run cannot ask the user for permission, so the request was rejected. Continue without this action.",
                    "Auto-rejected by CodeCome configuration",
                }:
                    state["error"] = "Permission rejected"
                for key in ("output", "error"):
                    val = state.get(key)
                    if isinstance(val, str) and len(val) > 200:
                        state[key] = f"<truncated len={len(val)} sha256={hashlib.sha256(val.encode()).hexdigest()}>"
                metadata = state.get("metadata")
                if isinstance(metadata, dict):
                    metadata = dict(metadata)
                    metadata.pop("exists", None)  # hermetic: ignore file-existence state
                    for key in ("preview", "output"):
                        val = metadata.get(key)
                        if isinstance(val, str) and len(val) > 200:
                            metadata[key] = f"<truncated len={len(val)} sha256={hashlib.sha256(val.encode()).hexdigest()}>"
                    state["metadata"] = metadata
                # Remove execution timing from tool state
                state.pop("time", None)
                part["state"] = state
        out["part"] = part
    return out


def compare_events(
    run_events: list[dict[str, Any]], serve_events: list[dict[str, Any]]
) -> tuple[bool, str]:
    run_norm = [e for e in map(normalize_event, run_events) if e is not None]
    serve_norm = [e for e in map(normalize_event, serve_events) if e is not None]
    if not run_norm or not serve_norm:
        return False, "Cannot establish parity without substantive events from both executions"

    run_sorted = _sort_events_by_step(run_norm)
    serve_sorted = _sort_events_by_step(serve_norm)

    run_lines = [json.dumps(e, sort_keys=True) for e in run_sorted]
    serve_lines = [json.dumps(e, sort_keys=True) for e in serve_sorted]

    if run_lines == serve_lines:
        return True, ""

    diff = list(
        difflib.unified_diff(
            run_lines,
            serve_lines,
            fromfile="opencode-run",
            tofile="opencode-serve",
            lineterm="",
        )
    )
    return False, "\n".join(diff)


_TESTED_OPENCODE_VERSION = (2, 5, 1)


def _get_opencode_version() -> tuple[int, int, int] | None:
    try:
        result = subprocess.run(
            ["opencode", "--version"],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        if result.returncode != 0:
            return None
        version_str = result.stdout.strip()
        parts = version_str.lstrip("v").split(".")
        return tuple(int(p) for p in parts[:3])
    except Exception:
        return None


def _warn_if_affected_version() -> None:
    version = _get_opencode_version()
    if version is None:
        return
    if version != _TESTED_OPENCODE_VERSION:
        print(
            f"WARNING: mock parity is tested with OpenCode 2.5.1, not {'.'.join(map(str, version))}.",
            file=sys.stderr,
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic parity test between opencode run and opencode serve"
    )
    parser.add_argument(
        "--script",
        type=Path,
        default=ROOT / "tools" / "mock-llm-scripts" / "basic.json",
    )
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--agent", default=DEFAULT_AGENT)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    parser.add_argument("--429-after", type=int, default=-1, help="Make mock server return 429 after this many requests (-1 = disabled)")
    parser.add_argument("--500-after", type=int, default=-1, help="Make mock server return 500 after this many requests (-1 = disabled)")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=ROOT / "tmp" / "mock-llm-parity",
    )
    args = parser.parse_args()

    _warn_if_affected_version()

    out_dir = args.out_dir
    # Pre-clean stale output files from previous runs to ensure hermetic tests.
    if out_dir.exists():
        for f in out_dir.iterdir():
            if f.is_file():
                f.unlink()
    out_dir.mkdir(parents=True, exist_ok=True)

    _write_json(
        out_dir / "meta.json",
        {
            "script": str(args.script),
            "prompt": args.prompt,
            "model": args.model,
            "agent": args.agent,
            "timeout": args.timeout,
        },
    )

    mock_info: MockServerInfo | None = None
    previous_mockllm_port = os.environ.get("MOCKLLM_PORT")

    try:
        # --- Start mock server and expose its port to opencode config ------
        mock_info = start_mock_server(args.script, after_429=args.__dict__.get("429_after", -1), after_500=args.__dict__.get("500_after", -1))
        previous_mockllm_port = set_mockllm_port_env(mock_info.port)

        # Pre-clean stale files from previous runs to ensure hermetic tests.
        for f in ROOT.glob("tmp/parity-*.txt"):
            f.unlink(missing_ok=True)

        run_events = run_reference(args.prompt, args.model, args.agent, args.timeout)

        # Clean up files created by run_reference to ensure serve starts with a clean workspace.
        # This prevents 'exists' metadata in write tool from reflecting leftover state.
        for f in ROOT.glob("tmp/parity-*.txt"):
            f.unlink(missing_ok=True)

        # Injection thresholds are per execution, not shared across reference
        # and serve. Reset the provider rather than comparing different histories.
        stop_mock_server(mock_info)
        mock_info = None
        mock_info = start_mock_server(
            args.script, after_429=args.__dict__.get("429_after", -1),
            after_500=args.__dict__.get("500_after", -1),
        )
        set_mockllm_port_env(mock_info.port)
        serve_evidence: dict[str, Any] = {}
        serve_events = run_serve(args.prompt, args.model, args.agent, args.timeout, evidence=serve_evidence)
        _write_json(out_dir / "serve-evidence.json", serve_evidence)
    except Exception as exc:
        diagnostic = str(exc)
        if mock_info is not None:
            handler = mock_info.server.RequestHandlerClass
            stats = {"requests": handler.request_count, "http_errors": handler.error_counts}
            _write_json(out_dir / "provider.json", stats)
            diagnostic += f"\nLocal mock provider: {json.dumps(stats, sort_keys=True)}"
        (out_dir / "error.txt").write_text(diagnostic + "\n", encoding="utf-8")
        print(f"Parity FAILED: {diagnostic}", file=sys.stderr)
        return 1
    finally:
        # --- Restore process state ----------------------------------------
        if mock_info is not None:
            stop_mock_server(mock_info)
        restore_mockllm_port_env(previous_mockllm_port)

    _write_json(out_dir / "run.json", run_events)
    _write_json(out_dir / "serve.json", serve_events)

    ok, diff = compare_events(run_events, serve_events)
    if ok:
        print("Parity OK")
        return 0

    print("Parity FAILED", file=sys.stderr)
    diff_path = out_dir / "diff.txt"
    diff_path.write_text(diff, encoding="utf-8")
    print(f"Diff written to {diff_path}", file=sys.stderr)
    print(diff, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
