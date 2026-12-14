"""Background job manager providing soft-wait handoff to avoid MCP client timeouts."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable
import uuid

from .config import DEFAULT_MCP_SOFT_WAIT_SEC, MAX_MCP_SOFT_WAIT_SEC

_MAX_RETAINED_FINISHED = 50


def default_jobs_dir() -> Path:
    """Return directory for lightweight background job state snapshots."""
    return Path.home() / ".local-cli-bridge" / "jobs"


@dataclass
class BridgeJob:
    """State of one background CLI bridge execution."""

    job_id: str
    tool: str
    engine_hint: str
    workspace: str
    task_summary: str
    started_monotonic: float
    started_at: str
    status: str = "running"
    finished_at: str = ""
    result_text: str = ""
    error: str = ""
    done_event: threading.Event = field(default_factory=threading.Event)

    def to_summary(self) -> dict[str, Any]:
        elapsed_ms = int((time.monotonic() - self.started_monotonic) * 1000)
        return {
            "job_id": self.job_id,
            "tool": self.tool,
            "engine_hint": self.engine_hint,
            "workspace": self.workspace,
            "task_summary": self.task_summary,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_ms": elapsed_ms,
            "error": self.error,
        }


class JobManager:
    """Manage thread-backed CLI runs with soft-wait handoff below host MCP deadlines."""

    def __init__(self, jobs_dir: Path | None = None) -> None:
        self._jobs_dir = jobs_dir
        self._lock = threading.Lock()
        self._jobs: dict[str, BridgeJob] = {}

    def _persist_snapshot(self, job: BridgeJob) -> None:
        if os.environ.get("BRIDGE_PERSIST_JOBS", "1").strip() == "0":
            return
        jobs_dir = self._jobs_dir or default_jobs_dir()
        try:
            jobs_dir.mkdir(parents=True, exist_ok=True)
            target = jobs_dir / f"{job.job_id}.json"
            target.write_text(
                json.dumps(job.to_summary(), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass

    def _prune_locked(self) -> None:
        finished = [
            j
            for j in self._jobs.values()
            if j.status != "running"
        ]
        if len(finished) <= _MAX_RETAINED_FINISHED:
            return
        finished.sort(key=lambda j: j.started_monotonic)
        for old in finished[: len(finished) - _MAX_RETAINED_FINISHED]:
            self._jobs.pop(old.job_id, None)

    @staticmethod
    def _format_pending_banner(job: BridgeJob) -> str:
        elapsed_s = max(0.0, time.monotonic() - job.started_monotonic)
        return (
            f"[后台任务运行中 | job_id: {job.job_id} | 工具: {job.tool} | 引擎: {job.engine_hint} | 已运行: {elapsed_s:.1f}s]\n"
            "为避免触发宿主 MCP 180 秒调用超时，任务已无缝转入后台继续执行（下游 CLI 仍在正常工作，严禁主大脑接手重做）。\n"
            f'请立即调用 `wait_bridge_job(job_id="{job.job_id}", wait_sec=120)` 继续等待并获取最终结果与协作回执。'
        )

    def submit_and_wait(
        self,
        tool: str,
        engine_hint: str,
        workspace: str,
        task_summary: str,
        fn: Callable[[], str],
        wait_sec: float | None = None,
    ) -> tuple[bool, str, BridgeJob]:
        """Run `fn` in a worker thread, wait up to `wait_sec`, or return a `job_id` banner."""
        job_id = f"job-{uuid.uuid4().hex[:10]}"
        job = BridgeJob(
            job_id=job_id,
            tool=tool,
            engine_hint=engine_hint,
            workspace=workspace,
            task_summary=(task_summary or "").strip()[:120],
            started_monotonic=time.monotonic(),
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        with self._lock:
            self._jobs[job_id] = job
            self._prune_locked()
        self._persist_snapshot(job)

        def _runner() -> None:
            try:
                out = fn()
                job.result_text = out
                job.status = "completed"
            except Exception as exc:  # noqa: BLE001
                job.error = str(exc)
                job.result_text = f"[{tool} 后台任务异常] {exc}"
                job.status = "failed"
            finally:
                job.finished_at = datetime.now(timezone.utc).isoformat()
                job.done_event.set()
                self._persist_snapshot(job)

        thread = threading.Thread(target=_runner, name=f"bridge-{job_id}", daemon=True)
        thread.start()

        resolved_wait = (
            float(DEFAULT_MCP_SOFT_WAIT_SEC)
            if wait_sec is None
            else max(0.0, min(float(MAX_MCP_SOFT_WAIT_SEC), float(wait_sec)))
        )
        if resolved_wait > 0 and job.done_event.wait(timeout=resolved_wait):
            return True, job.result_text, job

        return False, self._format_pending_banner(job), job

    def wait_for_job(self, job_id: str, wait_sec: float = DEFAULT_MCP_SOFT_WAIT_SEC) -> str:
        """Wait up to `wait_sec` (clamped <= MAX_MCP_SOFT_WAIT_SEC) for a background job."""
        cleaned = (job_id or "").strip()
        if not cleaned:
            return "[wait_bridge_job 错误] 请提供有效的 `job_id`。"

        with self._lock:
            job = self._jobs.get(cleaned)

        if job is None:
            return (
                f"[wait_bridge_job 未找到任务 `{cleaned}`]\n"
                "可能原因：MCP 服务已重启，或该任务 ID 不存在。可调用 `list_bridge_jobs()` 查看当前进程内任务。"
            )

        clamped_wait = max(0.0, min(float(MAX_MCP_SOFT_WAIT_SEC), float(wait_sec)))
        if clamped_wait > 0:
            job.done_event.wait(timeout=clamped_wait)

        if job.done_event.is_set():
            return job.result_text

        return self._format_pending_banner(job)

    def list_jobs(self) -> list[dict[str, Any]]:
        """Return running and recent background jobs sorted newest first."""
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.started_monotonic, reverse=True)
        return [j.to_summary() for j in jobs[:20]]
