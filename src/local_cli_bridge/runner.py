"""Subprocess execution with process-tree timeout cleanup and Git status snapshots."""

from __future__ import annotations

import contextvars
import os
from pathlib import Path
import signal
import subprocess
import threading
import time

from .config import MAX_OUTPUT_CHARS

_ACTIVE_CANCEL_EVENT: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "bridge_cancel_event", default=None
)


def set_active_cancel_event(event: threading.Event | None) -> contextvars.Token[threading.Event | None]:
    return _ACTIVE_CANCEL_EVENT.set(event)


def reset_active_cancel_event(token: contextvars.Token[threading.Event | None]) -> None:
    _ACTIVE_CANCEL_EVENT.reset(token)


def get_active_cancel_event() -> threading.Event | None:
    return _ACTIVE_CANCEL_EVENT.get()


def is_current_task_cancelled() -> bool:
    ev = _ACTIVE_CANCEL_EVENT.get()
    return bool(ev is not None and ev.is_set())


AUTH_ERROR_PATTERNS = (
    "not logged in",
    "please login",
    "please log in",
    "please use /login",
    "401 authentication required",
    "login required",
    "authentication failed",
    "unauthenticated",
    "unauthorized",
    "invalid api key",
    "api key not valid",
    "api_key_invalid",
    "token expired",
    "session expired",
    "http 401",
    "status 401",
    "error 401",
    "http 403",
    "status 403",
    "账号未登录",
    "尚未登录",
    "请先登录",
    "请先执行 login",
    "登录已过期",
    "身份验证失败",
)

QUOTA_EXHAUSTED_PATTERNS = (
    "insufficient quota",
    "insufficient credits",
    "insufficient balance",
    "out of credits",
    "quota exceeded",
    "credit limit",
    "credits exhausted",
    "rate limit exceeded",
    "rate_limit_exceeded",
    "too many requests",
    "resource_exhausted",
    "http 429",
    "status 429",
    "error 429",
    "额度不足",
    "余额不足",
    "积分不足",
    "额度已用完",
    "配额已用尽",
    "请求过于频繁",
)

AUTH_OR_QUOTA_PATTERNS = AUTH_ERROR_PATTERNS + QUOTA_EXHAUSTED_PATTERNS


def _diagnostic_error_text(stdout: str, stderr: str) -> str:
    """Extract error-diagnostic text without scanning large codebase stdout dumps."""
    err = (stderr or "").strip()
    out = (stdout or "").strip()
    parts: list[str] = []
    if err:
        parts.append(err)
    if out:
        if not err and len(out) <= 1500:
            parts.append(out)
        elif not err:
            parts.append(out[-400:])
    return "\n".join(parts).lower()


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


def looks_like_quota_exhausted(stdout: str, stderr: str) -> bool:
    """Detect genuine quota, credit, or rate-limit exhaustion errors."""
    diag = _diagnostic_error_text(stdout, stderr)
    return bool(diag) and any(marker in diag for marker in QUOTA_EXHAUSTED_PATTERNS)


def looks_like_auth_error(stdout: str, stderr: str) -> bool:
    """Detect authentication or login failures."""
    diag = _diagnostic_error_text(stdout, stderr)
    return bool(diag) and any(marker in diag for marker in AUTH_ERROR_PATTERNS)


def looks_like_auth_or_quota_error(stdout: str, stderr: str) -> bool:
    """Detect common authentication, quota, or rate-limit errors in CLI output."""
    return looks_like_quota_exhausted(stdout, stderr) or looks_like_auth_error(stdout, stderr)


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
    cancel_event: threading.Event | None = None,
) -> tuple[bool, int, str, str]:
    """Execute a CLI command with UTF-8 pipes and process-tree timeout/cancel cleanup."""
    effective_cancel = cancel_event if cancel_event is not None else _ACTIVE_CANCEL_EVENT.get()
    if effective_cancel is not None and effective_cancel.is_set():
        return False, -3, "", "已由用户主动停止。"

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

    if effective_cancel is None:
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

    result_box: dict[str, object] = {}
    done_event = threading.Event()

    def _communicate() -> None:
        try:
            result_box["output"] = proc.communicate(input=stdin_text)
        except Exception as exc:  # noqa: BLE001
            result_box["error"] = exc
        finally:
            done_event.set()

    worker = threading.Thread(target=_communicate, name=f"cli-io-{proc.pid}", daemon=True)
    worker.start()

    deadline = time.monotonic() + timeout_sec
    step = 0.15
    while not done_event.wait(timeout=step):
        if effective_cancel.is_set():
            _terminate_process_tree(proc)
            done_event.wait(timeout=3)
            partial_out, partial_err = _collect_box_output(result_box)
            msg = f"已由用户主动停止。{partial_err.strip()}".strip()
            return False, -3, partial_out.strip(), msg
        if time.monotonic() >= deadline:
            _terminate_process_tree(proc)
            done_event.wait(timeout=3)
            partial_out, partial_err = _collect_box_output(result_box)
            msg = f"执行超时（超过 {timeout_sec} 秒）。{partial_err.strip()}".strip()
            return False, -1, partial_out.strip(), msg

    if "error" in result_box:
        raise result_box["error"]  # type: ignore[misc]
    stdout, stderr = result_box.get("output", ("", ""))  # type: ignore[misc]
    return proc.returncode == 0, proc.returncode, (stdout or "").strip(), (stderr or "").strip()


def _collect_box_output(result_box: dict[str, object]) -> tuple[str, str]:
    output = result_box.get("output")
    if isinstance(output, tuple) and len(output) == 2:
        out, err = output
        return str(out or ""), str(err or "")
    return "", ""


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
