"""Local dynamic credit/quota ledger with cross-process locking and cross-session reconciliation."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Iterator

from .telemetry import UsageMetrics, compute_deduction_amount

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_DEFAULT_THRESHOLDS: dict[str, tuple[float, float]] = {
    "doubao": (800.0, 200.0),
    "workbuddy": (150.0, 50.0),
    "qoder": (120.0, 40.0),
    "gemini_api": (10.0, 2.0),
}

_STATUS_LABELS: dict[str, str] = {
    "healthy": "充足",
    "low": "偏低",
    "critical": "告急",
    "exhausted": "已耗尽",
    "untracked": "未登记",
}

_MAX_APPLIED_EVENT_IDS = 500
_MAX_SESSIONS_TRACKED = 200
_MAX_CALIBRATION_HISTORY = 10
DEFAULT_EXHAUSTED_COOLDOWN_MINUTES = 30


def default_quota_path() -> Path:
    """Return default JSON quota ledger path under user home."""
    return Path.home() / ".local-cli-bridge" / "quotas.json"


def account_pool_for_engine(engine: str) -> str:
    """Map engine names sharing one billing account into a single pool key."""
    cleaned = (engine or "").strip()
    if cleaned == "doubao_code":
        return "doubao"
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


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextmanager
def _quota_file_lock(quota_path: Path, timeout_sec: float = 5.0) -> Iterator[None]:
    """Acquire an advisory cross-process lock on a sibling `.lock` file."""
    lock_path = quota_path.with_suffix(quota_path.suffix + ".lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
    except OSError:
        yield
        return

    locked = False
    try:
        fd = handle.fileno()
        if os.name == "nt":
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()

        deadline = time.monotonic() + max(0.1, timeout_sec)
        while True:
            try:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)

        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            handle.close()
        except OSError:
            pass


def _compute_status(entry: dict[str, Any] | None) -> str:
    if not isinstance(entry, dict) or entry.get("remaining") is None:
        return "untracked"
    remaining = float(entry["remaining"])
    if entry.get("temporarily_exhausted"):
        exhausted_until = _parse_iso_ts(entry.get("exhausted_until"))
        if exhausted_until is None or remaining <= 0 or datetime.now(timezone.utc) >= exhausted_until:
            if exhausted_until is None or remaining <= 0:
                return "exhausted"
            # Cooldown expired while balance remains > 0; fall through to balance health check.
        else:
            return "exhausted"
    if remaining <= 0:
        return "exhausted"
    critical = float(entry.get("critical_threshold", 0.0) or 0.0)
    low = float(entry.get("low_threshold", 0.0) or 0.0)
    if critical > 0 and remaining <= critical:
        return "critical"
    if low > 0 and remaining <= low:
        return "low"
    return "healthy"


def _update_learned_rates(
    entry: dict[str, Any],
    amount: float,
    usage_sample: dict[str, Any] | None,
) -> None:
    """Update EMA-based credit burn rates from officially reported invocations."""
    if not isinstance(usage_sample, dict) or amount <= 0:
        return

    rates = dict(entry.get("learned_rates") or {}) if isinstance(entry.get("learned_rates"), dict) else {}
    sample_count = int(rates.get("sample_count", 0) or 0)

    duration_ms = usage_sample.get("duration_ms")
    if isinstance(duration_ms, (int, float)) and duration_ms >= 3000:
        obs_per_min = amount / (float(duration_ms) / 60000.0)
        prev_per_min = rates.get("credits_per_minute")
        if isinstance(prev_per_min, (int, float)) and prev_per_min > 0:
            rates["credits_per_minute"] = round(0.7 * float(prev_per_min) + 0.3 * obs_per_min, 4)
        else:
            rates["credits_per_minute"] = round(obs_per_min, 4)

    total_tokens = usage_sample.get("total_tokens")
    if isinstance(total_tokens, (int, float)) and total_tokens >= 500:
        obs_per_1k = amount / (float(total_tokens) / 1000.0)
        prev_per_1k = rates.get("credits_per_1k_tokens")
        if isinstance(prev_per_1k, (int, float)) and prev_per_1k > 0:
            rates["credits_per_1k_tokens"] = round(0.7 * float(prev_per_1k) + 0.3 * obs_per_1k, 6)
        else:
            rates["credits_per_1k_tokens"] = round(obs_per_1k, 6)

    tool_calls = usage_sample.get("tool_calls_count")
    if isinstance(tool_calls, (int, float)) and tool_calls > 0:
        obs_per_tool = amount / float(tool_calls)
        prev_per_tool = rates.get("credits_per_tool_call")
        if isinstance(prev_per_tool, (int, float)) and prev_per_tool > 0:
            rates["credits_per_tool_call"] = round(0.7 * float(prev_per_tool) + 0.3 * obs_per_tool, 6)
        else:
            rates["credits_per_tool_call"] = round(obs_per_tool, 6)

    rates["sample_count"] = sample_count + 1
    rates["updated_at"] = datetime.now(timezone.utc).isoformat()
    entry["learned_rates"] = rates


def _apply_deduction_to_entry(
    entry: dict[str, Any],
    amount: float,
    source: str,
    event_id: str = "",
    session_id: str = "",
    usage_sample: dict[str, Any] | None = None,
) -> bool:
    """Mutate a single pool entry with idempotency, session tracking, and rate learning."""
    applied_ids = entry.get("applied_event_ids")
    if not isinstance(applied_ids, list):
        applied_ids = []
        entry["applied_event_ids"] = applied_ids

    cleaned_eid = (event_id or "").strip()
    if cleaned_eid and cleaned_eid in applied_ids:
        return False

    prev_remaining = float(entry["remaining"])
    deduct_val = round(float(amount), 4)
    new_remaining = round(max(0.0, prev_remaining - deduct_val), 4)
    prev_spent = float(entry.get("spent_since_calibration", 0.0) or 0.0)
    prev_calls = int(entry.get("calls_count_since_calibration", 0) or 0)

    entry["remaining"] = new_remaining
    entry["spent_since_calibration"] = round(prev_spent + deduct_val, 4)
    entry["calls_count_since_calibration"] = prev_calls + 1
    entry["last_deduct_source"] = source
    entry["updated_at"] = datetime.now(timezone.utc).isoformat()
    if new_remaining <= 0:
        entry["temporarily_exhausted"] = True
    else:
        entry["temporarily_exhausted"] = False
        entry["exhausted_until"] = None
        entry["exhausted_reason"] = ""

    by_source = entry.get("deducted_by_source")
    if not isinstance(by_source, dict):
        by_source = {}
        entry["deducted_by_source"] = by_source
    by_source[source] = round(float(by_source.get(source, 0.0) or 0.0) + deduct_val, 4)

    cleaned_sid = (session_id or "").strip()
    if cleaned_sid:
        sessions = entry.get("sessions_since_calibration")
        if not isinstance(sessions, list):
            sessions = []
            entry["sessions_since_calibration"] = sessions
        if cleaned_sid not in sessions:
            sessions.append(cleaned_sid)
            if len(sessions) > _MAX_SESSIONS_TRACKED:
                del sessions[: len(sessions) - _MAX_SESSIONS_TRACKED]

    if cleaned_eid:
        applied_ids.append(cleaned_eid)
        if len(applied_ids) > _MAX_APPLIED_EVENT_IDS:
            del applied_ids[: len(applied_ids) - _MAX_APPLIED_EVENT_IDS]

    if source == "reported" and usage_sample:
        _update_learned_rates(entry, deduct_val, usage_sample)

    return True


class QuotaLedger:
    """Persistent local credit/quota ledger supporting calibration, deduction, and reconciliation."""

    def __init__(self, quota_path: Path | None = None) -> None:
        self.quota_path = quota_path or default_quota_path()

    def _load(self) -> dict[str, Any]:
        if not self.quota_path.is_file():
            return {"pools": {}}
        try:
            data = json.loads(self.quota_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"pools": {}}
        if not isinstance(data, dict) or not isinstance(data.get("pools"), dict):
            return {"pools": {}}
        return data

    def _save(self, data: dict[str, Any]) -> None:
        try:
            _atomic_write_json(self.quota_path, data)
        except OSError:
            pass

    def calibrate(
        self,
        engine: str,
        remaining: float,
        low_threshold: float | None = None,
        critical_threshold: float | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Set or recalibrate remaining credits and thresholds for an account pool."""
        pool = account_pool_for_engine(engine)
        if not pool:
            raise ValueError("engine 不能为空")

        with _quota_file_lock(self.quota_path):
            data = self._load()
            pools = data["pools"]
            existing = pools.get(pool) if isinstance(pools.get(pool), dict) else {}

            default_low, default_crit = _DEFAULT_THRESHOLDS.get(pool, (100.0, 25.0))
            resolved_low = (
                float(low_threshold)
                if low_threshold is not None
                else float(existing.get("low_threshold", default_low))
            )
            resolved_crit = (
                float(critical_threshold)
                if critical_threshold is not None
                else float(existing.get("critical_threshold", default_crit))
            )
            resolved_note = note.strip() if note else str(existing.get("note", ""))
            now_iso = datetime.now(timezone.utc).isoformat()
            actual_val = round(max(0.0, float(remaining)), 4)

            previous_expected: float | None = None
            drift: float | None = None
            if existing.get("remaining") is not None:
                previous_expected = round(float(existing["remaining"]), 4)
                drift = round(actual_val - previous_expected, 4)

            history = existing.get("calibration_history")
            if not isinstance(history, list):
                history = []
            else:
                history = list(history)
            history.append(
                {
                    "at": now_iso,
                    "expected_remaining": previous_expected,
                    "actual_remaining": actual_val,
                    "drift": drift,
                    "spent_recorded": round(float(existing.get("spent_since_calibration", 0.0) or 0.0), 4),
                    "note": resolved_note,
                }
            )
            if len(history) > _MAX_CALIBRATION_HISTORY:
                history = history[-_MAX_CALIBRATION_HISTORY:]

            learned_rates = (
                dict(existing["learned_rates"])
                if isinstance(existing.get("learned_rates"), dict)
                else {}
            )

            entry = {
                "remaining": actual_val,
                "calibrated_remaining": actual_val,
                "low_threshold": round(max(0.0, resolved_low), 4),
                "critical_threshold": round(max(0.0, resolved_crit), 4),
                "spent_since_calibration": 0.0,
                "calls_count_since_calibration": 0,
                "sessions_since_calibration": [],
                "deducted_by_source": {},
                "applied_event_ids": [],
                "learned_rates": learned_rates,
                "calibration_history": history,
                "temporarily_exhausted": False,
                "exhausted_until": None,
                "exhausted_reason": "",
                "calibrated_at": now_iso,
                "last_deduct_source": "calibrated",
                "note": resolved_note,
            }
            pools[pool] = entry
            self._save(data)
            return {
                **entry,
                "pool": pool,
                "status": _compute_status(entry),
                "previous_expected_remaining": previous_expected,
                "drift": drift,
            }

    def deduct(
        self,
        engine: str,
        amount: float,
        source: str = "reported",
        event_id: str = "",
        session_id: str = "",
        usage_sample: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Deduct spent credits from a tracked pool atomically and idempotently."""
        pool = account_pool_for_engine(engine)
        if not pool or amount <= 0:
            return None

        with _quota_file_lock(self.quota_path):
            data = self._load()
            pools = data["pools"]
            entry = pools.get(pool)
            if not isinstance(entry, dict) or entry.get("remaining") is None:
                return None

            changed = _apply_deduction_to_entry(
                entry,
                amount=amount,
                source=source,
                event_id=event_id,
                session_id=session_id,
                usage_sample=usage_sample,
            )
            if changed:
                pools[pool] = entry
                self._save(data)
            return {**entry, "pool": pool, "status": _compute_status(entry)}

    def mark_exhausted(
        self,
        engine: str,
        cooldown_minutes: int = DEFAULT_EXHAUSTED_COOLDOWN_MINUTES,
        reason: str = "quota_exhausted",
    ) -> dict[str, Any] | None:
        """Mark a pool as temporarily exhausted with an automatic cooldown expiry."""
        pool = account_pool_for_engine(engine)
        if not pool:
            return None

        with _quota_file_lock(self.quota_path):
            data = self._load()
            pools = data["pools"]
            entry = pools.get(pool)
            if not isinstance(entry, dict):
                default_low, default_crit = _DEFAULT_THRESHOLDS.get(pool, (100.0, 25.0))
                entry = {
                    "remaining": 0.0,
                    "low_threshold": default_low,
                    "critical_threshold": default_crit,
                    "spent_since_calibration": 0.0,
                    "note": "auto-marked on quota error",
                }
            now = datetime.now(timezone.utc)
            until = now + timedelta(minutes=max(1, int(cooldown_minutes)))
            entry["temporarily_exhausted"] = True
            entry["exhausted_at"] = now.isoformat()
            entry["exhausted_until"] = until.isoformat()
            entry["exhausted_reason"] = (reason or "quota_exhausted").strip()
            entry["updated_at"] = now.isoformat()
            pools[pool] = entry
            self._save(data)
            return {**entry, "pool": pool, "status": _compute_status(entry)}

    def clear_exhausted(self, engine: str) -> dict[str, Any] | None:
        """Explicitly clear `temporarily_exhausted` lock for a tracked account pool."""
        pool = account_pool_for_engine(engine)
        if not pool:
            return None

        with _quota_file_lock(self.quota_path):
            data = self._load()
            pools = data["pools"]
            entry = pools.get(pool)
            if not isinstance(entry, dict):
                return None
            entry["temporarily_exhausted"] = False
            entry["exhausted_until"] = None
            entry["exhausted_reason"] = ""
            entry["updated_at"] = datetime.now(timezone.utc).isoformat()
            pools[pool] = entry
            self._save(data)
            return {**entry, "pool": pool, "status": _compute_status(entry)}

    def get_learned_rates(self, engine: str) -> dict[str, Any]:
        """Return learned credit burn rates for the engine's account pool."""
        pool = account_pool_for_engine(engine)
        if not pool:
            return {}
        data = self._load()
        entry = data["pools"].get(pool)
        if isinstance(entry, dict) and isinstance(entry.get("learned_rates"), dict):
            return dict(entry["learned_rates"])
        return {}

    def get_status(self, engine: str) -> str:
        """Return pool health status: exhausted / critical / low / healthy / untracked."""
        pool = account_pool_for_engine(engine)
        data = self._load()
        entry = data["pools"].get(pool)
        return _compute_status(entry)

    def reconcile_from_stats(self, stats_path: Path | None) -> dict[str, Any]:
        """Reconcile any unapplied post-calibration invocation records from stats.jsonl into quotas.json."""
        if stats_path is None or not stats_path.is_file():
            return {"reconciled_events": 0, "by_pool": {}}

        try:
            lines = stats_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return {"reconciled_events": 0, "by_pool": {}}

        records: list[dict[str, Any]] = []
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                records.append(parsed)

        if not records:
            return {"reconciled_events": 0, "by_pool": {}}

        reconciled_events = 0
        by_pool: dict[str, float] = {}

        with _quota_file_lock(self.quota_path):
            data = self._load()
            pools = data["pools"]
            dirty = False

            for rec in records:
                raw_engine = str(rec.get("engine", "")).strip()
                pool = account_pool_for_engine(str(rec.get("pool", "")).strip() or raw_engine)
                if not pool or pool not in pools:
                    continue
                entry = pools.get(pool)
                if not isinstance(entry, dict) or entry.get("remaining") is None:
                    continue

                cal_dt = _parse_iso_ts(entry.get("calibrated_at"))
                rec_dt = _parse_iso_ts(rec.get("timestamp"))
                if cal_dt is None or rec_dt is None or rec_dt < cal_dt:
                    continue

                event_id = str(rec.get("event_id") or "").strip()
                if not event_id:
                    event_id = (
                        f"legacy:{rec.get('timestamp')}:{rec.get('tool')}:{raw_engine}:{rec.get('duration_ms', 0)}"
                    )

                applied_ids = entry.get("applied_event_ids")
                if isinstance(applied_ids, list) and event_id in applied_ids:
                    continue

                deducted_raw = rec.get("deducted_credits")
                deduct_source = str(rec.get("deduct_source") or "").strip()
                amount = 0.0
                if isinstance(deducted_raw, (int, float)) and not isinstance(deducted_raw, bool) and deducted_raw > 0:
                    amount = float(deducted_raw)
                    if not deduct_source or deduct_source == "none":
                        deduct_source = "reconciled"
                else:
                    usage = UsageMetrics.from_dict(rec.get("usage"))
                    learned = entry.get("learned_rates") if isinstance(entry.get("learned_rates"), dict) else {}
                    amount, deduct_source = compute_deduction_amount(
                        usage=usage,
                        engine=raw_engine or pool,
                        model=str(rec.get("model", "")),
                        duration_ms=int(rec.get("duration_ms", 0) or 0),
                        ok=bool(rec.get("ok")),
                        reason=str(rec.get("reason", "")),
                        learned_rates=learned,
                    )

                if amount <= 0:
                    continue

                usage_dict = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
                usage_sample = {
                    "duration_ms": int(rec.get("duration_ms", 0) or 0),
                    "total_tokens": usage_dict.get("total_tokens"),
                    "tool_calls_count": usage_dict.get("tool_calls_count"),
                }
                applied = _apply_deduction_to_entry(
                    entry,
                    amount=amount,
                    source=deduct_source,
                    event_id=event_id,
                    session_id=str(rec.get("session_id", "")),
                    usage_sample=usage_sample,
                )
                if applied:
                    dirty = True
                    reconciled_events += 1
                    by_pool[pool] = round(by_pool.get(pool, 0.0) + amount, 4)

            if dirty:
                self._save(data)

        return {"reconciled_events": reconciled_events, "by_pool": by_pool}

    def snapshot(self, stats_path: Path | None = None) -> dict[str, Any]:
        """Return full quota ledger snapshot with optional cross-session reconciliation."""
        if stats_path is not None:
            self.reconcile_from_stats(stats_path)

        data = self._load()
        pools_out: dict[str, Any] = {}
        for pool, entry in data["pools"].items():
            if not isinstance(entry, dict):
                continue
            status = _compute_status(entry)
            sessions = entry.get("sessions_since_calibration")
            applied_ids = entry.get("applied_event_ids")
            clean_entry = {k: v for k, v in entry.items() if k != "applied_event_ids"}
            pools_out[pool] = {
                **clean_entry,
                "sessions_count_since_calibration": len(sessions) if isinstance(sessions, list) else 0,
                "applied_events_count": len(applied_ids) if isinstance(applied_ids, list) else 0,
                "status": status,
                "status_label": _STATUS_LABELS.get(status, status),
            }
        return {
            "quota_path": str(self.quota_path),
            "pools": pools_out,
        }

    def format_markdown_summary(self, stats_path: Path | None = None) -> str:
        """Render a concise Markdown summary line of tracked pool balances."""
        snap = self.snapshot(stats_path=stats_path)
        pools = snap["pools"]
        if not pools:
            return ""
        items: list[str] = []
        for pool, info in pools.items():
            rem = info.get("remaining")
            label = info.get("status_label", info.get("status", ""))
            spent = float(info.get("spent_since_calibration", 0.0) or 0.0)
            sess_count = int(info.get("sessions_count_since_calibration", 0) or 0)
            if spent > 0 and sess_count > 0:
                spent_note = f", 本轮以来已记扣 {spent:g} / {sess_count} 会话"
            elif spent > 0:
                spent_note = f", 本轮以来已记扣 {spent:g}"
            else:
                spent_note = ""
            items.append(f"`{pool}`: 约 **{rem:g}**（{label}{spent_note}）")
        return "**各引擎参考余量**：" + " ｜ ".join(items)
