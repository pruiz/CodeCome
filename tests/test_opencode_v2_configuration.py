# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

from __future__ import annotations

import json

from conftest import ROOT


def test_v1_forwarder_is_not_configured_or_auto_discovered():
    config = json.loads((ROOT / "opencode.json").read_text())
    configured = config.get("plugins", []) + config.get("plugin", [])
    assert not any("status-forwarder" in entry for entry in configured)
    assert "opencode-websearch@0.7.1" in configured
    assert config["providers"]["test"]["package"] == "aisdk:@ai-sdk/openai-compatible"
    assert config["providers"]["test"]["settings"]["baseURL"] == "http://127.0.0.1:{env:MOCKLLM_PORT}/v1"
    assert not (ROOT / ".opencode/plugins/status-forwarder.ts").exists()
    # Preserve historical user code without loading unsupported V1 hooks.
    assert (ROOT / ".project/legacy/status-forwarder.ts").is_file()
