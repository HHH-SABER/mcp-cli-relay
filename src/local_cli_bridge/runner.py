"""Subprocess execution with process-tree timeout cleanup and Git status snapshots."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess

from .config import MAX_OUTPUT_CHARS

AUTH_OR_QUOTA_PATTERNS = (
    "not logged in",
    "login",
    "authenticate",
    "unauthorized",
    "invalid api key",
    "quota",
    "insufficient",
    "credit",
    "rate limit",
    "exceeded",
    "expired",
    "401",
    "403",
    "429",
    "未登录",
    "登录",
    "额度不足",
    "余额不足",
    "已过期",
)


def truncate_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Truncate overly long output while keeping head and tail context."""
    cleaned = (text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    notice_reserve = 72
    if limit <= notice_reserve + 20:
        return cleaned[:limit]
    available = limit - notice_reserve
    head_len = int(available * 0.65)
    tail_len = available - head_len
    omitted = max(0, len(cleaned) - head_len - tail_len)
    tail_part = cleaned[-tail_len:] if tail_len > 0 else ""
    return (
        f"{cleaned[:head_len]}\n\n"
        f"... [输出过长，已截断中间 {omitted} 个字符以控制上下文消耗] ...\n\n"
        f"{tail_part}"
    )


def build_subprocess_env() -> dict[str, str]:
    """Build subprocess environment with UTF-8 encoding enforced."""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def looks_like_auth_or_quota_error(stdout: str, stderr: str) -> bool:
    """Detect common authentication, quota, or rate-limit errors in CLI output."""
    combined = f"{stdout}\n{stderr}".lower()
    return any(marker in combined for marker in AUTH_OR_QUOTA_PATTERNS)


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a timed-out process and all child processes across Windows and POSIX."""
    if proc.poll() is not None:
        return

    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        return

    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass

    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass


def run_cli_subprocess(
    cmd: list[str],
    cwd: Path,
    stdin_text: str | None,
    timeout_sec: int,
) -> tuple[bool, int, str, str]:
    """Execute a CLI command with UTF-8 pipes and process-tree timeout cleanup."""
    popen_kwargs: dict[str, object] = {
        "cwd": str(cwd),
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": build_subprocess_env(),
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]
    except OSError as exc:
        return False, -2, "", f"启动进程失败: {exc}"

    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=timeout_sec)
        return proc.returncode == 0, proc.returncode, (stdout or "").strip(), (stderr or "").strip()
    except subprocess.TimeoutExpired as exc:
        _terminate_process_tree(proc)
        try:
            rem_out, rem_err = proc.communicate(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            rem_out, rem_err = "", ""
        partial_out = ((exc.stdout or "") if isinstance(exc.stdout, str) else "") + (rem_out or "")
        partial_err = ((exc.stderr or "") if isinstance(exc.stderr, str) else "") + (rem_err or "")
        msg = f"执行超时（超过 {timeout_sec} 秒）。{partial_err.strip()}".strip()
        return False, -1, partial_out.strip(), msg


def get_git_status_snapshot(workspace: Path) -> list[str] | None:
    """Capture sorted `git status --porcelain` lines, or None if not a git repo."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if proc.returncode != 0:
        return None
    lines = [line.rstrip() for line in (proc.stdout or "").splitlines() if line.strip()]
    return sorted(lines)


def diff_git_snapshots(before: list[str] | None, after: list[str] | None) -> list[str]:
    """Return new or changed git status entries between two snapshots."""
    if after is None:
        return []
    if before is None:
        return list(after)
    before_set = set(before)
    return [line for line in after if line not in before_set]
