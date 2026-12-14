"""Unit tests for subprocess runner, timeout process-tree cleanup, and git snapshots."""

from __future__ import annotations

from pathlib import Path
import subprocess
from unittest.mock import MagicMock

from local_cli_bridge.runner import (
    diff_git_snapshots,
    looks_like_auth_or_quota_error,
    run_cli_subprocess,
    truncate_output,
)


def test_truncate_output_keeps_head_and_tail() -> None:
    text = ("A" * 600) + ("B" * 600)
    truncated = truncate_output(text, limit=300)
    assert len(truncated) < 400
    assert truncated.startswith("AAA")
    assert truncated.endswith("BBB")
    assert "已截断中间" in truncated


def test_looks_like_auth_or_quota_error() -> None:
    assert looks_like_auth_or_quota_error("", "Error 429: Rate limit exceeded")
    assert looks_like_auth_or_quota_error("账号未登录，请先执行 login", "")
    assert not looks_like_auth_or_quota_error("SyntaxError: invalid syntax", "")
    # Large codebase stdout containing words like login/credit/quota/403 must not false-positive
    codebase_dump = (
        "class LoginController { int credit = 10; String quota = 'ok'; int code = 403; }\n" * 60
    )
    assert not looks_like_auth_or_quota_error(codebase_dump, "")
    assert not looks_like_auth_or_quota_error(codebase_dump, "执行超时（超过 240 秒）。")


def test_run_cli_subprocess_success(tmp_path: Path, monkeypatch) -> None:
    fake_proc = MagicMock()
    fake_proc.returncode = 0
    fake_proc.communicate.return_value = ("hello out", "")
    monkeypatch.setattr("local_cli_bridge.runner.subprocess.Popen", lambda *a, **kw: fake_proc)

    ok, code, out, err = run_cli_subprocess(["echo", "hi"], tmp_path, "prompt", 10)
    assert ok is True
    assert code == 0
    assert out == "hello out"
    assert err == ""


def test_run_cli_subprocess_timeout_terminates_tree_and_preserves_partial(tmp_path: Path, monkeypatch) -> None:
    fake_proc = MagicMock()
    exc = subprocess.TimeoutExpired(cmd=["cli"], timeout=5, output="partial-out", stderr="partial-err")
    fake_proc.communicate.side_effect = [exc, ("-more", "")]
    terminated = []

    monkeypatch.setattr("local_cli_bridge.runner.subprocess.Popen", lambda *a, **kw: fake_proc)
    monkeypatch.setattr(
        "local_cli_bridge.runner._terminate_process_tree",
        lambda proc: terminated.append(proc),
    )

    ok, code, out, err = run_cli_subprocess(["cli"], tmp_path, "input", 5)
    assert ok is False
    assert code == -1
    assert len(terminated) == 1
    assert "partial-out" in out
    assert "执行超时（超过 5 秒）" in err


def test_diff_git_snapshots() -> None:
    before = [" M a.py", "?? old.txt"]
    after = [" M a.py", " M b.py", "?? old.txt", "?? new.txt"]
    assert diff_git_snapshots(before, after) == [" M b.py", "?? new.txt"]
    assert diff_git_snapshots([" M a.py"], None) == []
