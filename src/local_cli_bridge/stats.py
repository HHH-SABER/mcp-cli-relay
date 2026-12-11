"""Lightweight JSONL invocation statistics for local-cli-bridge."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from .config import default_stats_path


class StatsRecorder:
    """Append-only JSONL recorder and summarizer for bridge invocations."""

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
        }
        try:
            self.stats_path.parent.mkdir(parents=True, exist_ok=True)
            with self.stats_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def summarize(self, limit: int = 100) -> dict[str, Any]:
        """Summarize up to the latest `limit` invocation records."""
        safe_limit = max(1, int(limit))
        if not self.stats_path.is_file():
            return {
                "stats_path": str(self.stats_path),
                "total_calls": 0,
                "success_calls": 0,
                "success_rate": 0.0,
                "avg_duration_ms": 0,
                "fallback_triggered_calls": 0,
                "by_tool": {},
                "by_engine": {},
                "by_tier": {},
                "recent": [],
            }

        records: list[dict[str, Any]] = []
        try:
            lines = self.stats_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    records.append(parsed)
            except json.JSONDecodeError:
                continue

        window = records[-safe_limit:]
        total = len(window)
        if total == 0:
            return {
                "stats_path": str(self.stats_path),
                "total_calls": 0,
                "success_calls": 0,
                "success_rate": 0.0,
                "avg_duration_ms": 0,
                "fallback_triggered_calls": 0,
                "by_tool": {},
                "by_engine": {},
                "by_tier": {},
                "recent": [],
            }

        success_calls = sum(1 for item in window if item.get("ok"))
        total_duration = sum(int(item.get("duration_ms", 0) or 0) for item in window)
        fallback_calls = sum(1 for item in window if int(item.get("fallback_count", 0) or 0) > 0)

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
            "by_tool": by_tool,
            "by_engine": by_engine,
            "by_tier": by_tier,
            "recent": window[-5:],
        }
