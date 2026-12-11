# Copyright (C) 2025-2026 Pablo Ruiz García <pablo.ruiz@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later OR AGPL-3.0-or-later

"""OpenCode V2 version gate; the tested integration baseline is v2.5.1."""

from __future__ import annotations

import re
import subprocess
import sys

MINIMUM_OPENCODE_VERSION = "2.5.1"
TESTED_OPENCODE_VERSION = "2.5.1"


def check_opencode_version() -> None:
    try:
        result = subprocess.run(["opencode", "--version"], capture_output=True,
                                text=True, timeout=10.0)
    except FileNotFoundError:
        print(_fail("OpenCode is not installed or not in PATH. Install OpenCode v2.5.1."), file=sys.stderr)
        sys.exit(1)
    except (OSError, subprocess.SubprocessError) as exc:
        print(_fail(f"Failed to check OpenCode version: {exc}"), file=sys.stderr)
        sys.exit(1)
    if result.returncode != 0:
        print(_fail(f"Failed to check OpenCode version (exit code {result.returncode})."), file=sys.stderr)
        sys.exit(1)

    raw = result.stdout.strip()
    match = re.fullmatch(r"(?:opencode\s+)?v?(\d+)\.(\d+)\.(\d+)", raw, re.IGNORECASE)
    if not match:
        print(_fail(f"Unrecognized OpenCode version {raw!r}. Install stable OpenCode v2.5.1 and check opencode --version."), file=sys.stderr)
        sys.exit(1)
    actual = tuple(int(part) for part in match.groups())
    required = tuple(int(part) for part in MINIMUM_OPENCODE_VERSION.split("."))
    if actual[0] != 2 or actual < required:
        print(_fail(f"Unsupported OpenCode version {raw}: require V2 >= {MINIMUM_OPENCODE_VERSION}. "
                    "Install OpenCode v2.5.1; V1 and other major versions use incompatible APIs."), file=sys.stderr)
        sys.exit(1)
    if actual != required:
        print(f"[WARN] OpenCode {raw} is newer than the tested baseline v{TESTED_OPENCODE_VERSION}; "
              "compatibility with this minor/patch version is not verified.", file=sys.stderr)


def _fail(message: str) -> str:
    import os
    no_color = os.environ.get("NO_COLOR") is not None
    if sys.stdout.isatty() and not no_color:
        return f"\033[31m\u2718\033[0m {message}"
    return f"[FAIL] {message}"
