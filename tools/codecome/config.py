# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

"""
CodeCome configuration resolution: env, codecome.yml, prompt, model, variant, thinking,
color/output mode, and render settings.

This module is intentionally transversal (it reads from many configuration
sources) but must NOT contain execution logic (server start/stop, session
creation, prompt submission, phase loops, retry/resume).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[2]

import _colors as C  # noqa: E402  — tools/ is on sys.path at runtime

from common.env import truthy_env  # noqa: E402


# ---------------------------------------------------------------------------
# Color / output mode
# ---------------------------------------------------------------------------

def resolve_color_mode(flag: str) -> str:
    if flag != "auto":
        return flag
    if truthy_env("CLICOLOR_FORCE"):
        return "always"
    if os.environ.get("NO_COLOR") is not None or os.environ.get("TERM") == "dumb":
        return "never"
    return "auto"


# ---------------------------------------------------------------------------
# Prompt loading
# ---------------------------------------------------------------------------

_PHASE_NAMES = {
    "1": "reconnaissance",
    "2": "hypothesis_generation",
    "3": "counter_analysis",
    "4": "validation",
    "5": "exploit_development",
    "6": "reporting",
}


def load_prompt(prompt_file: Path, finding: str | None, phase: str | None = None) -> str:
    prompt = prompt_file.read_text(encoding="utf-8")
    if finding is not None:
        placeholder = "FINDING_PATH_OR_ID"
        if placeholder not in prompt:
            raise ValueError(f"Prompt placeholder {placeholder!r} not found in {prompt_file}")
        prompt = prompt.replace(placeholder, finding)

    extra_sections: list[tuple[str, str]] = []

    # Source 1: codecome.yml  audit.extra_prompts.<phase_name>
    if phase is not None:
        phase_name = _PHASE_NAMES.get(str(phase))
        if phase_name:
            try:
                import yaml  # type: ignore

                config_path = ROOT / "codecome.yml"
                if config_path.exists():
                    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
                    ep = cfg.get("audit", {}).get("extra_prompts", {})
                    yml_extra = ep.get(phase_name, "").strip() if isinstance(ep, dict) else ""
                    if yml_extra:
                        extra_sections.append(("From codecome.yml", yml_extra))
            except Exception:
                pass

    # Source 2: PROMPT_EXTRA_FILE env var
    extra_file = os.environ.get("PROMPT_EXTRA_FILE", "").strip()
    if extra_file:
        extra_path = Path(extra_file)
        if not extra_path.is_absolute():
            extra_path = ROOT / extra_path
        if extra_path.is_file():
            file_text = extra_path.read_text(encoding="utf-8").strip()
            if file_text:
                extra_sections.append((f"From {extra_file}", file_text))

    # Source 3: PROMPT_EXTRA env var
    extra_inline = os.environ.get("PROMPT_EXTRA", "").strip()
    if extra_inline:
        extra_sections.append(("Additional instructions", extra_inline))

    if extra_sections:
        prompt += "\n\n## Additional instructions\n"
        for heading, body in extra_sections:
            prompt += f"\n### {heading}\n\n{body}\n"

    return prompt


# ---------------------------------------------------------------------------
# Model resolution
# ---------------------------------------------------------------------------

_MODEL_FLAG_NAMES = ("--model", "-m")
_VARIANT_FLAG_NAMES = ("--variant",)
_MODEL_BEARING_KEYS = ("modelID", "providerID", "model")
_DISCOVERY_TIMEOUT_S = float(os.environ.get("CODECOME_MODEL_DISCOVERY_TIMEOUT", "1.0"))
_MODEL_PROBE_TIMEOUT_S = float(os.environ.get("CODECOME_MODEL_PROBE_TIMEOUT", "20.0"))


def _extract_flag_value(tokens: list[str], flag_names: tuple[str, ...]) -> Optional[str]:
    for i, tok in enumerate(tokens):
        for flag in flag_names:
            if tok == flag and i + 1 < len(tokens):
                return tokens[i + 1]
            prefix = flag + "="
            if tok.startswith(prefix):
                return tok[len(prefix):]
    return None


def _scan_event_for_model(payload: Any) -> Optional[str]:
    """Recursively walk an event payload looking for a model identity."""
    if isinstance(payload, dict):
        pid = payload.get("providerID")
        model_field = payload.get("model")
        mid = payload.get("modelID") or (model_field if isinstance(model_field, str) else None)
        if isinstance(model_field, dict):
            inner_pid = model_field.get("providerID")
            inner_id = model_field.get("id") or model_field.get("modelID")
            if inner_pid and inner_id:
                return f"{inner_pid}/{inner_id}"
            if inner_id:
                return str(inner_id)
        if pid and mid and isinstance(mid, str):
            return f"{pid}/{mid}"
        if isinstance(mid, str) and mid:
            return mid

        for v in payload.values():
            found = _scan_event_for_model(v)
            if found:
                return found
        return None
    if isinstance(payload, list):
        for item in payload:
            found = _scan_event_for_model(item)
            if found:
                return found
    return None


def _existing_service_url() -> Optional[str]:
    """V2.5.1 status prints a URL or 'stopped'; unlike api, it never starts service."""
    from urllib.parse import urlsplit

    try:
        result = subprocess.run(["opencode", "service", "status"], cwd=ROOT,
                                capture_output=True, text=True, timeout=_DISCOVERY_TIMEOUT_S)
        url = result.stdout.strip()
        parsed = urlsplit(url)
        if (result.returncode == 0 and parsed.scheme in {"http", "https"}
                and parsed.netloc and not any(char.isspace() for char in url)):
            return url
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


def _read_opencode_api(path: str, *, server: str | None = None) -> Any:
    """Read metadata only from an existing/explicit server, inheriting CLI auth env."""
    server = server if server is not None else _existing_service_url()
    if not server:
        return None
    try:
        result = subprocess.run(
            ["opencode", "api", "get", path, "--server", server], cwd=ROOT,
            capture_output=True, text=True, timeout=_DISCOVERY_TIMEOUT_S,
        )
        if result.returncode != 0:
            return None
        response = json.loads(result.stdout)
        return response.get("data") if isinstance(response, dict) else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _discover_opencode_default_model(agent_name: str | None = None, *, server: str | None = None) -> Optional[str]:
    """Resolve native agent/default selection using public V2 metadata, not SQL."""
    from urllib.parse import quote, urlencode

    server = server if server is not None else _existing_service_url()
    if not server:
        return None
    location = "?" + urlencode({"location[directory]": str(ROOT)})
    if agent_name:
        agent = _read_opencode_api("/api/agent/" + quote(agent_name, safe="") + location, server=server)
        ref = agent.get("model") if isinstance(agent, dict) else None
        if isinstance(ref, dict) and ref.get("providerID") and ref.get("id"):
            return f"{ref['providerID']}/{ref['id']}" + (f"#{ref['variant']}" if ref.get("variant") else "")
    model = _read_opencode_api("/api/model/default" + location, server=server)
    if isinstance(model, dict) and model.get("providerID") and model.get("id"):
        return f"{model['providerID']}/{model['id']}" + (f"#{model['variant']}" if model.get("variant") else "")
    return None


def _extract_model_from_export(export_text: str) -> Optional[str]:
    try:
        payload = json.loads(export_text)
    except json.JSONDecodeError:
        return None
    if isinstance(payload, dict):
        found = _scan_event_for_model(payload)
        if found:
            return found
    return None


def _strip_probe_unsafe_flags(command: list[str]) -> list[str]:
    stripped: list[str] = []
    skip_next = False
    value_flags = {"--session", "-s", "--title", "--attach", "--port", "-p"}
    standalone_flags = {"--continue", "-c", "--fork", "--share"}

    for token in command:
        if skip_next:
            skip_next = False
            continue
        name = token.split("=", 1)[0]
        if name in standalone_flags:
            continue
        if name in value_flags:
            if "=" not in token:
                skip_next = True
            continue
        stripped.append(token)

    return stripped


def _probe_effective_model(probe_key: tuple[str, ...]) -> Optional[str]:
    """Legacy banner hook, now read-only V2 metadata (no throwaway LLM calls)."""
    tokens = list(probe_key)
    if "--standalone" in tokens:
        return None  # The future private server must resolve its own selection.
    agent = _extract_flag_value(tokens, ("--agent",))
    server = _extract_flag_value(tokens, ("--server",))
    return _discover_opencode_default_model(agent, server=server)


def _read_codecome_yml_agent(agent_name: str) -> tuple[Optional[str], Optional[str]]:
    config_path = ROOT / "codecome.yml"
    if not config_path.exists():
        return None, None
    try:
        import yaml  # type: ignore
    except ImportError:
        return None, None
    try:
        with config_path.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except Exception:
        return None, None
    if not isinstance(data, dict):
        return None, None
    agents = data.get("agents")
    if not isinstance(agents, dict):
        return None, None
    entry = agents.get(agent_name)
    if not isinstance(entry, dict):
        return None, None
    model = entry.get("model")
    variant = entry.get("variant")
    return (str(model) if model else None, str(variant) if variant else None)


def resolve_model_and_variant(
    agent_name: str,
    opencode_args_tokens: list[str],
    *,
    discover_default: bool = True,
) -> tuple[Optional[str], Optional[str], str, str]:
    model_from_args = _extract_flag_value(opencode_args_tokens, _MODEL_FLAG_NAMES)
    variant_from_args = _extract_flag_value(opencode_args_tokens, _VARIANT_FLAG_NAMES)

    env_model = (os.environ.get("CODECOME_MODEL") or "").strip() or None
    env_variant = (os.environ.get("CODECOME_MODEL_VARIANT") or "").strip() or None

    yaml_model, yaml_variant = _read_codecome_yml_agent(agent_name)

    if model_from_args:
        model, model_source = model_from_args, "OPENCODE_ARGS"
    elif env_model:
        model, model_source = env_model, "env CODECOME_MODEL"
    elif yaml_model:
        model, model_source = yaml_model, "codecome.yml"
    else:
        server = _extract_flag_value(opencode_args_tokens, ("--server",))
        discovered = (_discover_opencode_default_model(agent_name, server=server)
                      if discover_default and "--standalone" not in opencode_args_tokens else None)
        if discovered:
            model, model_source = discovered, "opencode default model"
        else:
            model, model_source = None, "(unknown)"

    if variant_from_args:
        variant, variant_source = variant_from_args, "OPENCODE_ARGS"
    elif env_variant:
        variant, variant_source = env_variant, "env CODECOME_MODEL_VARIANT"
    elif yaml_variant:
        variant, variant_source = yaml_variant, "codecome.yml"
    else:
        variant, variant_source = None, "(unknown)"

    if model and "#" in model:
        model, embedded_variant = model.split("#", 1)
        if variant is None and embedded_variant:
            variant, variant_source = embedded_variant, model_source
    return model, variant, model_source, variant_source


def resolve_runtime_model_for_banner(
    args_model: Optional[str],
    args_variant: Optional[str],
    model_source: str,
    variant_source: str,
    probe_command: list[str],
) -> tuple[Optional[str], Optional[str], str, str]:
    """Refresh unpinned selection from read-only native V2 metadata.

    Env/YAML/CLI-pinned values remain authoritative. The legacy probe_command
    supplies agent/server selection; inherited CLI auth is preserved. No prompt,
    session, or server process is started for discovery.
    """
    if model_source in {"OPENCODE_ARGS", "env CODECOME_MODEL", "codecome.yml"}:
        return args_model, args_variant, model_source, variant_source

    probe_command_clean = _strip_probe_unsafe_flags(probe_command)
    probed = _probe_effective_model(tuple(probe_command_clean))
    if probed:
        model, _, embedded_variant = probed.partition("#")
        if args_variant is None and embedded_variant:
            return model, embedded_variant, "opencode default model", "opencode default model"
        return model, args_variant, "opencode default model", variant_source

    return args_model, args_variant, model_source, variant_source


# ---------------------------------------------------------------------------
# Thinking mode resolution
# ---------------------------------------------------------------------------

def _thinking_default_for_provider(provider_id: Optional[str]) -> bool:
    if not provider_id:
        return True
    pid = provider_id.lower()
    if pid.startswith("anthropic"):
        return False
    return True


def resolve_thinking_decision(
    model: Optional[str],
    extra_args: list[str],
) -> tuple[bool, str]:
    if "--thinking" in extra_args:
        return True, "user-args"

    raw = os.environ.get("CODECOME_THINKING")
    if raw is not None:
        if raw.strip() in ("0", "false", "False", "no", ""):
            return False, "env"
        return True, "env"

    provider_id = None
    if model and "/" in model:
        provider_id = model.split("/", 1)[0]
    enabled = _thinking_default_for_provider(provider_id)
    return enabled, "provider-default"


# ---------------------------------------------------------------------------
# Unified runtime config resolution
# ---------------------------------------------------------------------------

from dataclasses import dataclass


@dataclass(frozen=True)
class RuntimeConfig:
    """Resolved runtime configuration shared by phase and chat modes."""
    model: Optional[str]
    variant: Optional[str]
    model_source: str
    variant_source: str
    thinking_on: bool
    thinking_source: str


def resolve_runtime_config(agent: str) -> RuntimeConfig:
    """Resolve model, variant, and thinking from agent + env in one call.

    Both phase and chat paths should call this instead of separately
    calling resolve_model_and_variant + resolve_thinking_decision.
    """
    import shlex

    extra_args = shlex.split(os.environ.get("OPENCODE_ARGS", ""))
    model, variant, model_source, variant_source = resolve_model_and_variant(
        agent, extra_args
    )
    thinking_on, thinking_source = resolve_thinking_decision(model, extra_args)
    return RuntimeConfig(
        model=model,
        variant=variant,
        model_source=model_source,
        variant_source=variant_source,
        thinking_on=thinking_on,
        thinking_source=thinking_source,
    )


# ---------------------------------------------------------------------------
# Model resolution display (--show-model)
# ---------------------------------------------------------------------------

def show_model_table(agent_name: str) -> int:
    """Print the model-resolution table for an agent and exit."""
    import shlex

    extra_args = shlex.split(os.environ.get("OPENCODE_ARGS", ""))

    args_model = _extract_flag_value(extra_args, _MODEL_FLAG_NAMES)
    args_variant = _extract_flag_value(extra_args, _VARIANT_FLAG_NAMES)
    env_model = (os.environ.get("CODECOME_MODEL") or "").strip() or None
    env_variant = (os.environ.get("CODECOME_MODEL_VARIANT") or "").strip() or None
    yaml_model, yaml_variant = _read_codecome_yml_agent(agent_name)
    discovered = (_discover_opencode_default_model(agent_name, server=_extract_flag_value(extra_args, ("--server",)))
                  if "--standalone" not in extra_args else None)

    model, variant, model_source, variant_source = resolve_model_and_variant(
        agent_name, extra_args
    )

    def fmt(v: Optional[str]) -> str:
        return v if v else "(not set)"

    print(C.header(f"Model resolution for agent {agent_name}:"))
    print()
    print(f"  {C.DIM}OPENCODE_ARGS{C.RESET}                 model={fmt(args_model)}  variant={fmt(args_variant)}")
    print(f"  {C.DIM}env CODECOME_MODEL{C.RESET}            model={fmt(env_model)}")
    print(f"  {C.DIM}env CODECOME_MODEL_VARIANT{C.RESET}    variant={fmt(env_variant)}")
    print(f"  {C.DIM}codecome.yml{C.RESET}                  model={fmt(yaml_model)}  variant={fmt(yaml_variant)}")
    print(f"  {C.DIM}opencode default model{C.RESET}      model={fmt(discovered)}")
    print(f"  {C.DIM}runtime probe{C.RESET}                 not run by show-model")
    print()
    effective_model = model or "(unknown)"
    effective_variant = variant or "(unknown)"
    thinking_on, thinking_source = resolve_thinking_decision(model, extra_args)
    print(f"  {C.BOLD}effective{C.RESET}                     "
          f"model={effective_model}  variant={effective_variant}  "
          f"thinking={'on' if thinking_on else 'off'}")
    print(f"  {C.DIM}sources{C.RESET}                       "
          f"model: {model_source}  variant: {variant_source}  "
          f"thinking: {thinking_source}")
    return 0
