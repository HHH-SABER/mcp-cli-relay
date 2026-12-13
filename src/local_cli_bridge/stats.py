"""Lightweight JSONL invocation statistics, cross-session aggregation, and Markdown reports."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from typing import Any
import uuid

from .config import default_stats_path
from .quota import account_pool_for_engine
from .telemetry import UsageMetrics

_PROCESS_SESSION_ID = f"s-{os.getpid()}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"


def current_session_id() -> str:
    """Return explicit BRIDGE_SESSION_ID or a stable per-process MCP session identifier."""
    return os.environ.get("BRIDGE_SESSION_ID", "").strip() or _PROCESS_SESSION_ID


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


def _resolve_item_deducted(item: dict[str, Any]) -> float:
    raw = item.get("deducted_credits")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    usage = UsageMetrics.from_dict(item.get("usage"))
    if usage.reported_credits is not None and usage.reported_credits > 0:
        return float(usage.reported_credits)
    if item.get("ok") and usage.estimated_credits is not None and usage.estimated_credits > 0:
        return float(usage.estimated_credits)
    return 0.0


def _format_usage_cell(item: dict[str, Any]) -> str:
    usage = UsageMetrics.from_dict(item.get("usage"))
    parts: list[str] = []
    deduct_source = str(item.get("deduct_source") or "").strip()
    deducted = _resolve_item_deducted(item)

    if usage.reported_credits is not None:
        parts.append(f"官方:{usage.reported_credits:g}")
    elif deduct_source == "timeout_estimated" and deducted > 0:
        parts.append(f"超时估扣:{deducted:g}")
    elif deduct_source == "token_estimated" and deducted > 0:
        parts.append(f"Token估扣:{deducted:g}")
    elif deduct_source == "manual" and deducted > 0:
        parts.append(f"手动记扣:{deducted:g}")

    if usage.estimated_credits is not None:
        parts.append(f"参考:{usage.estimated_credits:g}x")
    if usage.input_tokens is not None or usage.output_tokens is not None:
        parts.append(f"{usage.input_tokens or 0}/{usage.output_tokens or 0} tok")
    elif usage.tool_calls_count is not None:
        parts.append(f"tools:{usage.tool_calls_count}")
    return " · ".join(parts) if parts else "—"


class StatsRecorder:
    """Append-only JSONL recorder, cross-session summarizer, and Markdown reporter."""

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
        event_id: str = "",
        session_id: str = "",
        deducted_credits: float = 0.0,
        deduct_source: str = "none",
        is_relay_attempt: bool = False,
    ) -> str:
        """Append one invocation record and return its event_id; ignore filesystem errors."""
        resolved_event_id = (event_id or "").strip() or uuid.uuid4().hex[:16]
        resolved_session_id = (session_id or "").strip() or current_session_id()
        resolved_pool = account_pool_for_engine(engine)

        entry = {
            "event_id": resolved_event_id,
            "session_id": resolved_session_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tool": tool,
            "engine": engine,
            "pool": resolved_pool,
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
            "deducted_credits": round(max(0.0, float(deducted_credits or 0.0)), 4),
            "deduct_source": (deduct_source or "none").strip(),
            "is_relay_attempt": bool(is_relay_attempt),
            "fallback_trace": list(fallback_trace) if fallback_trace else [],
        }
        try:
            self.stats_path.parent.mkdir(parents=True, exist_ok=True)
            with self.stats_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass
        return resolved_event_id

    def _load_filtered_records(
        self,
        limit: int = 100,
        workspace: str = "",
        since_minutes: int = 0,
        since_ts: datetime | None = None,
    ) -> list[dict[str, Any]]:
        if not self.stats_path.is_file():
            return []

        try:
            lines = self.stats_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []

        norm_ws = _normalize_workspace(workspace)
        cutoff: datetime | None = since_ts
        if int(since_minutes) > 0:
            min_cutoff = datetime.now(timezone.utc) - timedelta(minutes=int(since_minutes))
            cutoff = max(cutoff, min_cutoff) if cutoff is not None else min_cutoff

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

        if int(limit) > 0:
            return records[-int(limit) :]
        return records

    def summarize(
        self,
        limit: int = 100,
        workspace: str = "",
        since_minutes: int = 0,
        since_ts: datetime | None = None,
    ) -> dict[str, Any]:
        """Summarize up to the latest `limit` filtered invocation records across sessions."""
        window = self._load_filtered_records(
            limit=limit, workspace=workspace, since_minutes=since_minutes, since_ts=since_ts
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
                "total_deducted_credits": 0.0,
                "total_changed_files": 0,
                "sessions_count": 0,
                "by_tool": {},
                "by_engine": {},
                "by_tier": {},
                "by_session": {},
                "by_pool": {},
                "by_workspace": {},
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
        total_deducted = 0.0
        total_changed = 0

        by_session_acc: dict[str, dict[str, Any]] = {}
        by_pool_acc: dict[str, dict[str, Any]] = {}
        by_ws_acc: dict[str, dict[str, Any]] = {}

        for item in window:
            usage = UsageMetrics.from_dict(item.get("usage"))
            total_in += usage.input_tokens or 0
            total_out += usage.output_tokens or 0
            total_tok += usage.total_tokens or ((usage.input_tokens or 0) + (usage.output_tokens or 0))
            total_rep_cred += usage.reported_credits or 0.0
            total_rep_cost += usage.reported_cost_usd or 0.0
            total_est_cred += usage.estimated_credits or 0.0
            deducted = _resolve_item_deducted(item)
            total_deducted += deducted

            changed = item.get("changed_files")
            if isinstance(changed, list):
                total_changed += len(changed)

            sid = str(item.get("session_id") or "legacy").strip() or "legacy"
            ws = str(item.get("workspace") or "").strip() or "(unspecified)"
            engine = str(item.get("engine") or "unknown").strip() or "unknown"
            pool = account_pool_for_engine(str(item.get("pool") or engine))
            is_ok = bool(item.get("ok"))

            sess_entry = by_session_acc.setdefault(
                sid,
                {"calls": 0, "ok_calls": 0, "deducted_credits": 0.0, "workspaces": set(), "engines": set()},
            )
            sess_entry["calls"] += 1
            if is_ok:
                sess_entry["ok_calls"] += 1
            sess_entry["deducted_credits"] = round(sess_entry["deducted_credits"] + deducted, 4)
            sess_entry["workspaces"].add(ws)
            sess_entry["engines"].add(engine)

            pool_entry = by_pool_acc.setdefault(
                pool,
                {
                    "calls": 0,
                    "ok_calls": 0,
                    "failed_calls": 0,
                    "deducted_credits": 0.0,
                    "reported_credits": 0.0,
                    "estimated_credits": 0.0,
                    "_sessions": set(),
                },
            )
            pool_entry["calls"] += 1
            if is_ok:
                pool_entry["ok_calls"] += 1
            else:
                pool_entry["failed_calls"] += 1
            pool_entry["deducted_credits"] = round(pool_entry["deducted_credits"] + deducted, 4)
            pool_entry["reported_credits"] = round(
                pool_entry["reported_credits"] + (usage.reported_credits or 0.0), 4
            )
            pool_entry["estimated_credits"] = round(
                pool_entry["estimated_credits"] + (usage.estimated_credits or 0.0), 4
            )
            pool_entry["_sessions"].add(sid)

            ws_entry = by_ws_acc.setdefault(ws, {"calls": 0, "deducted_credits": 0.0})
            ws_entry["calls"] += 1
            ws_entry["deducted_credits"] = round(ws_entry["deducted_credits"] + deducted, 4)

        by_session = {
            sid: {
                "calls": info["calls"],
                "ok_calls": info["ok_calls"],
                "deducted_credits": info["deducted_credits"],
                "workspaces": sorted(info["workspaces"]),
                "engines": sorted(info["engines"]),
            }
            for sid, info in by_session_acc.items()
        }
        by_pool = {
            pool: {
                "calls": info["calls"],
                "ok_calls": info["ok_calls"],
                "failed_calls": info["failed_calls"],
                "deducted_credits": info["deducted_credits"],
                "reported_credits": info["reported_credits"],
                "estimated_credits": info["estimated_credits"],
                "sessions_count": len(info["_sessions"]),
            }
            for pool, info in by_pool_acc.items()
        }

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
            "total_deducted_credits": round(total_deducted, 4),
            "total_changed_files": total_changed,
            "sessions_count": len(by_session),
            "by_tool": by_tool,
            "by_engine": by_engine,
            "by_tier": by_tier,
            "by_session": by_session,
            "by_pool": by_pool,
            "by_workspace": by_ws_acc,
            "recent": window[-5:],
        }

    def summarize_since_calibration(self, pools_snapshot: dict[str, Any]) -> dict[str, Any]:
        """Aggregate all sessions and workspaces per pool since each pool's calibrated_at."""
        if not pools_snapshot:
            return {"sessions_count": 0, "total_calls": 0, "total_deducted_credits": 0.0, "pools": {}}

        all_records = self._load_filtered_records(limit=0)
        cal_times: dict[str, datetime] = {}
        per_pool: dict[str, dict[str, Any]] = {}
        all_sessions: set[str] = set()

        for pool, info in pools_snapshot.items():
            if not isinstance(info, dict):
                continue
            cal_dt = _parse_iso_ts(info.get("calibrated_at"))
            if cal_dt is not None:
                cal_times[pool] = cal_dt
            per_pool[pool] = {
                "calls": 0,
                "failed_calls": 0,
                "deducted_credits": 0.0,
                "sessions": set(),
                "workspaces": set(),
            }

        for rec in all_records:
            pool = account_pool_for_engine(str(rec.get("pool") or rec.get("engine") or ""))
            if pool not in cal_times:
                continue
            rec_dt = _parse_iso_ts(rec.get("timestamp"))
            if rec_dt is None or rec_dt < cal_times[pool]:
                continue

            deducted = _resolve_item_deducted(rec)
            sid = str(rec.get("session_id") or "legacy").strip() or "legacy"
            ws = str(rec.get("workspace") or "").strip() or "(unspecified)"

            bucket = per_pool[pool]
            bucket["calls"] += 1
            if not rec.get("ok"):
                bucket["failed_calls"] += 1
            bucket["deducted_credits"] = round(bucket["deducted_credits"] + deducted, 4)
            bucket["sessions"].add(sid)
            bucket["workspaces"].add(ws)
            all_sessions.add(sid)

        total_calls = sum(b["calls"] for b in per_pool.values())
        total_deducted = round(sum(b["deducted_credits"] for b in per_pool.values()), 4)
        pools_out = {
            pool: {
                "calls": b["calls"],
                "failed_calls": b["failed_calls"],
                "deducted_credits": b["deducted_credits"],
                "sessions_count": len(b["sessions"]),
                "workspaces_count": len(b["workspaces"]),
            }
            for pool, b in per_pool.items()
        }
        return {
            "sessions_count": len(all_sessions),
            "total_calls": total_calls,
            "total_deducted_credits": total_deducted,
            "pools": pools_out,
        }

    def render_markdown_report(
        self,
        limit: int = 20,
        workspace: str = "",
        since_minutes: int = 60,
        since_ts: datetime | None = None,
        quota_summary: str = "",
        cross_session_summary: str = "",
    ) -> str:
        """Render a Markdown collaboration breakdown and cross-session credit report."""
        window = self._load_filtered_records(
            limit=limit, workspace=workspace, since_minutes=since_minutes, since_ts=since_ts
        )
        if not window:
            parts = [
                "### 协作分工与消耗战报",
                "",
                "当前筛选范围内暂无外部 CLI 调用记录。",
            ]
            if cross_session_summary:
                parts.extend(["", cross_session_summary])
            if quota_summary:
                parts.extend(["", quota_summary])
            parts.extend(
                [
                    "",
                    "> 注：Antigravity 主大脑自身平台积分由宿主客户端管理，未暴露给本地桥接器，主大脑轮次请结合客户端额度查看。",
                ]
            )
            return "\n".join(parts)

        summary = self.summarize(
            limit=limit, workspace=workspace, since_minutes=since_minutes, since_ts=since_ts
        )
        lines = [
            "### 协作分工与消耗战报",
            "",
            "| 时间 (UTC) | 会话 | 阶段 / 工具 | 实际引擎与模型 | 任务与变动 | 耗时 | 用量 / 积分 |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ]

        for item in window:
            dt = _parse_iso_ts(item.get("timestamp"))
            time_str = dt.strftime("%H:%M:%S") if dt else "—"
            sid = _escape_md_cell(str(item.get("session_id") or "legacy"))
            sid_short = sid[:10] if len(sid) > 10 else sid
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
            if len(task_summary) > 32:
                task_summary = task_summary[:32] + "..."
            changed = item.get("changed_files") or []
            changed_note = f" · 改 {len(changed)} 文件" if isinstance(changed, list) and changed else ""
            task_cell = f"{task_summary}{changed_note}"

            dur_s = int(item.get("duration_ms", 0) or 0) / 1000
            usage_cell = _format_usage_cell(item)
            lines.append(
                f"| {time_str} | `{sid_short}` | {stage_cell} | {engine_cell} | {task_cell} | {dur_s:.1f}s | {usage_cell} |"
            )

        lines.extend(
            [
                "",
                (
                    f"**汇总**：覆盖 {summary['sessions_count']} 个会话，共 {summary['total_calls']} 次外部调用"
                    f"（成功 {summary['success_calls']} 次，"
                    f"接力降级 {summary['fallback_triggered_calls']} 次，"
                    f"记录变动文件 {summary['total_changed_files']} 次），"
                    f"Tokens `{summary['total_input_tokens']}/{summary['total_output_tokens']}`，"
                    f"CLI 官方报告积分 `{summary['total_reported_credits']:g}`，"
                    f"实际入账记扣 `{summary['total_deducted_credits']:g}`，"
                    f"参考倍率累计 `{summary['total_estimated_credits']:g}x`。"
                ),
            ]
        )
        if cross_session_summary:
            lines.extend(["", cross_session_summary])
        if quota_summary:
            lines.extend(["", quota_summary])
        lines.extend(
            [
                "",
                "> 注：Antigravity 主大脑自身平台积分由宿主客户端管理，未暴露给本地桥接器，主大脑轮次请结合客户端额度查看。",
            ]
        )
        return "\n".join(lines)
