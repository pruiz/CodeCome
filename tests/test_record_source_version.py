from __future__ import annotations

import subprocess
from pathlib import Path

from conftest import load_tool_module


def _git(cwd: Path, *args: str) -> None:
    subprocess.check_call(
        ["git", "-C", str(cwd), *args],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _init_repo(path: Path, *, commit_message: str = "init") -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "README").write_text("x\n", encoding="utf-8")
    _git(path, "add", "README")
    _git(path, "commit", "-m", commit_message)


def test_collect_rejects_enclosing_harness_checkout(tmp_path: Path):
    module = load_tool_module("record_source_version", "tools/record-source-version.py")

    harness = tmp_path / "CodeCome"
    _init_repo(harness, commit_message="harness")
    src = harness / "src"
    src.mkdir()
    (src / "app.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")

    info = module.collect(src, harness_root=harness)

    assert info["recorded"] is False
    assert "refusing enclosing CodeCome" in info["reason"]


def test_collect_records_distinct_target_checkout(tmp_path: Path):
    module = load_tool_module("record_source_version", "tools/record-source-version.py")

    harness = tmp_path / "CodeCome"
    _init_repo(harness, commit_message="harness")
    target = tmp_path / "target-app"
    _init_repo(target, commit_message="target")
    src = harness / "src"
    src.symlink_to(target)

    info = module.collect(src, harness_root=harness)

    assert info["recorded"] is True
    assert info["subject"] == "target"
    assert Path(info["git_toplevel"]) == target.resolve()


def test_collect_unknown_when_source_outside_any_git_repo(tmp_path: Path):
    module = load_tool_module("record_source_version", "tools/record-source-version.py")

    harness = tmp_path / "CodeCome"
    harness.mkdir()
    src = tmp_path / "loose-src"
    src.mkdir()
    (src / "app.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")

    info = module.collect(src, harness_root=harness)

    assert info["recorded"] is False
    assert "not a git checkout" in info["reason"]
