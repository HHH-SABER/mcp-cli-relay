"""Lightweight JSONL invocation statistics and Markdown collaboration reports."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

from .config import default_stats_path
from .telemetry import UsageMetrics


def _normalize_workspace(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    try:
        return str(Path(cleaned).expanduser().resolve())
    except OSError:
        return cleaned


def _parse_iso_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _escape_md_cell(text: str) -> str:
    return (text or "").replace("|", "/").replace("\r", " ").replace("\n", " ").strip()


def _format_usage_cell(item: dict[str, Any]) -> str:
    usage = UsageMetrics.from_dict(item.get("usage"))
    parts: list[str] = []
    if usage.reported_credits is not None:
        parts.append(f"官方:{usage.reported_credits:g}")
    if usage.estimated_credits is not None:
        parts.append(f"参考:{usage.estimated_credits:g}x")
    if usage.input_tokens is not None or usage.output_tokens is not None:
        parts.append(f"{usage.input_tokens or 0}/{usage.output_tokens or 0} tok")
    elif usage.tool_calls_count is not None:
        parts.append(f"tools:{usage.tool_calls_count}")
    return " · ".join(parts) if parts else "—"


class StatsRecorder:
    """Append-only JSONL recorder, summarizer, and Markdown reporter."""

    def __init__(self, stats_path: Path | None = None) -> None:
        self.stats_path = stats_path or default_stats_path()

    def record(
        self,
        tool: str,
        engine: str,
        tier: str,
        ok: bool,
        duration_ms: int,
        fallback_count: int = 0,
        reason: str = "",
        output_chars: int = 0,
        workspace: str = "",
        model: str = "",
        task_summary: str = "",
        changed_files: list[str] | None = None,
        usage: UsageMetrics | None = None,
        fallback_trace: list[str] | None = None,
    ) -> None:
        """Append one invocation record; silently ignore filesystem errors."""
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tool": tool,
            "engine": engine,
            "tier": tier,
            "ok": bool(ok),
            "duration_ms": max(0, int(duration_ms)),
            "fallback_count": max(0, int(fallback_count)),
            "reason": reason,
            "output_chars": max(0, int(output_chars)),
            "workspace": _normalize_workspace(workspace),
            "model": model,
            "task_summary": (task_summary or "").strip()[:120],
            "changed_files": list(changed_files) if changed_files else [],
            "usage": (usage or UsageMetrics()).to_dict(),
            "fallback_trace": list(fallback_trace) if fallback_trace else [],
        }
        try:
            self.stats_path.parent.mkdir(parents=True, exist_ok=True)
            with self.stats_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _load_filtered_records(
        self,
        limit: int = 100,
        workspace: str = "",
        since_minutes: int = 0,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, int(limit))
        if not self.stats_path.is_file():
            return []

        try:
            lines = self.stats_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []

        norm_ws = _normalize_workspace(workspace)
        cutoff: datetime | None = None
        if int(since_minutes) > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=int(since_minutes))

        records: list[dict[str, Any]] = []
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue
            if norm_ws:
                rec_ws = _normalize_workspace(str(parsed.get("workspace", "")))
                if rec_ws.lower() != norm_ws.lower():
                    continue
            if cutoff is not None:
                rec_dt = _parse_iso_ts(parsed.get("timestamp"))
                if rec_dt is None or rec_dt < cutoff:
                    continue
            records.append(parsed)

        return records[-safe_limit:]

    def summarize(
        self,
        limit: int = 100,
        workspace: str = "",
        since_minutes: int = 0,
    ) -> dict[str, Any]:
        """Summarize up to the latest `limit` filtered invocation records."""
        window = self._load_filtered_records(
            limit=limit, workspace=workspace, since_minutes=since_minutes
        )
        total = len(window)
        if total == 0:
            return {
                "stats_path": str(self.stats_path),
                "total_calls": 0,
                "success_calls": 0,
                "success_rate": 0.0,
                "avg_duration_ms": 0,
                "fallback_triggered_calls": 0,
                "total_input_tokens": 0,
                "total_output_tokens": 0,
                "total_tokens": 0,
                "total_reported_credits": 0.0,
                "total_reported_cost_usd": 0.0,
                "total_estimated_credits": 0.0,
                "total_changed_files": 0,
                "by_tool": {},
                "by_engine": {},
                "by_tier": {},
                "recent": [],
            }

        success_calls = sum(1 for item in window if item.get("ok"))
        total_duration = sum(int(item.get("duration_ms", 0) or 0) for item in window)
        fallback_calls = sum(1 for item in window if int(item.get("fallback_count", 0) or 0) > 0)

        total_in = 0
        total_out = 0
        total_tok = 0
        total_rep_cred = 0.0
        total_rep_cost = 0.0
        total_est_cred = 0.0
        total_changed = 0

        for item in window:
            usage = UsageMetrics.from_dict(item.get("usage"))
            total_in += usage.input_tokens or 0
            total_out += usage.output_tokens or 0
            total_tok += usage.total_tokens or ((usage.input_tokens or 0) + (usage.output_tokens or 0))
            total_rep_cred += usage.reported_credits or 0.0
            total_rep_cost += usage.reported_cost_usd or 0.0
            total_est_cred += usage.estimated_credits or 0.0
            changed = item.get("changed_files")
            if isinstance(changed, list):
                total_changed += len(changed)

        by_tool = dict(Counter(str(item.get("tool", "unknown")) for item in window))
        by_engine = dict(Counter(str(item.get("engine", "unknown")) for item in window))
        by_tier = dict(Counter(str(item.get("tier", "unknown")) for item in window))

        return {
            "stats_path": str(self.stats_path),
            "total_calls": total,
            "success_calls": success_calls,
            "success_rate": round(success_calls / total, 4),
            "avg_duration_ms": round(total_duration / total),
            "fallback_triggered_calls": fallback_calls,
            "total_input_tokens": total_in,
            "total_output_tokens": total_out,
            "total_tokens": total_tok,
            "total_reported_credits": round(total_rep_cred, 4),
            "total_reported_cost_usd": round(total_rep_cost, 6),
            "total_estimated_credits": round(total_est_cred, 4),
            "total_changed_files": total_changed,
            "by_tool": by_tool,
            "by_engine": by_engine,
            "by_tier": by_tier,
            "recent": window[-5:],
        }

    def render_markdown_report(
        self,
        limit: int = 20,
        workspace: str = "",
        since_minutes: int = 60,
        quota_summary: str = "",
    ) -> str:
        """Render a Markdown collaboration breakdown and credit consumption report."""
        window = self._load_filtered_records(
            limit=limit, workspace=workspace, since_minutes=since_minutes
        )
        if not window:
            parts = [
                "### 协作分工与消耗战报",
                "",
                "当前筛选范围内暂无外部 CLI 调用记录。",
            ]
            if quota_summary:
                parts.extend(["", quota_summary])
            parts.extend(
                [
                    "",
                    "> 注：Antigravity 主大脑自身平台积分由宿主客户端管理，未暴露给本地桥接器，主大脑轮次请结合客户端额度查看。",
                ]
            )
            return "\n".join(parts)

        summary = self.summarize(limit=limit, workspace=workspace, since_minutes=since_minutes)
        lines = [
            "### 协作分工与消耗战报",
            "",
            "| 时间 (UTC) | 阶段 / 工具 | 实际引擎与模型 | 任务与变动 | 耗时 | 用量 / 积分 |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ]

        for item in window:
            dt = _parse_iso_ts(item.get("timestamp"))
            time_str = dt.strftime("%H:%M:%S") if dt else "—"
            tool = _escape_md_cell(str(item.get("tool", "")))
            tier = _escape_md_cell(str(item.get("tier", "")))
            stage_cell = f"{tier} · `{tool}`" if tier else f"`{tool}`"

            engine = _escape_md_cell(str(item.get("engine", "")))
            model = _escape_md_cell(str(item.get("model", "")))
            status_mark = "✓" if item.get("ok") else "✗"
            engine_cell = f"{status_mark} {engine}" + (f" (`{model}`)" if model else "")
            fb = int(item.get("fallback_count", 0) or 0)
            if fb > 0:
                engine_cell += f" (降级{fb}次)"

            task_summary = _escape_md_cell(str(item.get("task_summary", ""))) or "—"
            if len(task_summary) > 36:
                task_summary = task_summary[:36] + "..."
            changed = item.get("changed_files") or []
            changed_note = f" · 改 {len(changed)} 文件" if isinstance(changed, list) and changed else ""
            task_cell = f"{task_summary}{changed_note}"

            dur_s = int(item.get("duration_ms", 0) or 0) / 1000
            usage_cell = _format_usage_cell(item)
            lines.append(
                f"| {time_str} | {stage_cell} | {engine_cell} | {task_cell} | {dur_s:.1f}s | {usage_cell} |"
            )

        lines.extend(
            [
                "",
                (
                    f"**汇总**：共 {summary['total_calls']} 次外部调用"
                    f"（成功 {summary['success_calls']} 次，"
                    f"接力降级 {summary['fallback_triggered_calls']} 次，"
                    f"记录变动文件 {summary['total_changed_files']} 次），"
                    f"Tokens `{summary['total_input_tokens']}/{summary['total_output_tokens']}`，"
                    f"CLI 官方报告积分 `{summary['total_reported_credits']:g}`，"
                    f"参考倍率累计 `{summary['total_estimated_credits']:g}x`。"
                ),
            ]
        )
        if quota_summary:
            lines.extend(["", quota_summary])
        lines.extend(
            [
                "",
                "> 注：Antigravity 主大脑自身平台积分由宿主客户端管理，未暴露给本地桥接器，主大脑轮次请结合客户端额度查看。",
            ]
        )
        return "\n".join(lines)
