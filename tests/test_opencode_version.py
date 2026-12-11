# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

from unittest.mock import MagicMock

import pytest
from conftest import load_tool_module


@pytest.fixture
def version():
    return load_tool_module("codecome_version", "tools/codecome/version.py")


@pytest.mark.parametrize("raw", ["opencode v2.5.1\n", "2.5.1", "v2.5.1"])
def test_tested_baseline(version, monkeypatch, raw, capsys):
    monkeypatch.setattr(version.subprocess, "run", lambda *a, **k: MagicMock(returncode=0, stdout=raw))
    version.check_opencode_version()
    assert not capsys.readouterr().err
    assert version.MINIMUM_OPENCODE_VERSION == "2.5.1"


@pytest.mark.parametrize("raw", ["", "garbage", "opencode", "2", "2.5", "2.5.1junk", "2.5.1-beta", "opencode v1.14.50", "2.5.0", "2.4.99", "3.0.0", "0.0.0"])
def test_reject_unsupported_or_malformed(version, monkeypatch, raw, capsys):
    monkeypatch.setattr(version.subprocess, "run", lambda *a, **k: MagicMock(returncode=0, stdout=raw))
    with pytest.raises(SystemExit) as error:
        version.check_opencode_version()
    assert error.value.code == 1
    assert "v2.5.1" in capsys.readouterr().err


@pytest.mark.parametrize("raw", ["2.5.2", "2.6.0", "2.10.0"])
def test_newer_v2_warns_not_claims_tested(version, monkeypatch, raw, capsys):
    monkeypatch.setattr(version.subprocess, "run", lambda *a, **k: MagicMock(returncode=0, stdout=raw))
    version.check_opencode_version()
    assert "not verified" in capsys.readouterr().err


@pytest.mark.parametrize("failure", [FileNotFoundError(), TimeoutError("timeout")])
def test_command_failure(version, monkeypatch, failure, capsys):
    monkeypatch.setattr(version.subprocess, "run", MagicMock(side_effect=failure))
    with pytest.raises(SystemExit):
        version.check_opencode_version()
    assert "[FAIL]" in capsys.readouterr().err


def test_nonzero_exit(version, monkeypatch, capsys):
    monkeypatch.setattr(version.subprocess, "run", lambda *a, **k: MagicMock(returncode=1, stdout=""))
    with pytest.raises(SystemExit):
        version.check_opencode_version()
    assert "exit code 1" in capsys.readouterr().err
