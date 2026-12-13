"""Local dynamic credit/quota ledger with atomic JSON persistence."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any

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


def default_quota_path() -> Path:
    """Return default JSON quota ledger path under user home."""
    return Path.home() / ".local-cli-bridge" / "quotas.json"


def account_pool_for_engine(engine: str) -> str:
    """Map engine names sharing one billing account into a single pool key."""
    cleaned = (engine or "").strip()
    if cleaned == "doubao_code":
        return "doubao"
    return cleaned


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


def _compute_status(entry: dict[str, Any] | None) -> str:
    if not isinstance(entry, dict) or entry.get("remaining") is None:
        return "untracked"
    if entry.get("temporarily_exhausted"):
        return "exhausted"
    remaining = float(entry["remaining"])
    if remaining <= 0:
        return "exhausted"
    critical = float(entry.get("critical_threshold", 0.0) or 0.0)
    low = float(entry.get("low_threshold", 0.0) or 0.0)
    if critical > 0 and remaining <= critical:
        return "critical"
    if low > 0 and remaining <= low:
        return "low"
    return "healthy"


class QuotaLedger:
    """Persistent local credit/quota ledger supporting calibration and deduction."""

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

        entry = {
            "remaining": round(max(0.0, float(remaining)), 4),
            "low_threshold": round(max(0.0, resolved_low), 4),
            "critical_threshold": round(max(0.0, resolved_crit), 4),
            "spent_since_calibration": 0.0,
            "temporarily_exhausted": False,
            "calibrated_at": datetime.now(timezone.utc).isoformat(),
            "last_deduct_source": "calibrated",
            "note": note.strip() if note else str(existing.get("note", "")),
        }
        pools[pool] = entry
        self._save(data)
        return {**entry, "pool": pool, "status": _compute_status(entry)}

    def deduct(self, engine: str, amount: float, source: str = "reported") -> dict[str, Any] | None:
        """Deduct spent credits from a tracked pool; returns updated entry or None."""
        pool = account_pool_for_engine(engine)
        if not pool or amount <= 0:
            return None

        data = self._load()
        pools = data["pools"]
        entry = pools.get(pool)
        if not isinstance(entry, dict) or entry.get("remaining") is None:
            return None

        prev_remaining = float(entry["remaining"])
        new_remaining = round(max(0.0, prev_remaining - float(amount)), 4)
        prev_spent = float(entry.get("spent_since_calibration", 0.0) or 0.0)

        entry["remaining"] = new_remaining
        entry["spent_since_calibration"] = round(prev_spent + float(amount), 4)
        entry["last_deduct_source"] = source
        entry["updated_at"] = datetime.now(timezone.utc).isoformat()
        if new_remaining <= 0:
            entry["temporarily_exhausted"] = True
        pools[pool] = entry
        self._save(data)
        return {**entry, "pool": pool, "status": _compute_status(entry)}

    def mark_exhausted(self, engine: str) -> dict[str, Any] | None:
        """Mark a pool as temporarily exhausted after an auth/quota error."""
        pool = account_pool_for_engine(engine)
        if not pool:
            return None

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
                "note": "auto-marked on auth/quota error",
            }
        entry["temporarily_exhausted"] = True
        entry["updated_at"] = datetime.now(timezone.utc).isoformat()
        pools[pool] = entry
        self._save(data)
        return {**entry, "pool": pool, "status": _compute_status(entry)}

    def get_status(self, engine: str) -> str:
        """Return pool health status: exhausted / critical / low / healthy / untracked."""
        pool = account_pool_for_engine(engine)
        data = self._load()
        entry = data["pools"].get(pool)
        return _compute_status(entry)

    def snapshot(self) -> dict[str, Any]:
        """Return full quota ledger snapshot with computed status labels."""
        data = self._load()
        pools_out: dict[str, Any] = {}
        for pool, entry in data["pools"].items():
            if not isinstance(entry, dict):
                continue
            status = _compute_status(entry)
            pools_out[pool] = {
                **entry,
                "status": status,
                "status_label": _STATUS_LABELS.get(status, status),
            }
        return {
            "quota_path": str(self.quota_path),
            "pools": pools_out,
        }

    def format_markdown_summary(self) -> str:
        """Render a concise Markdown summary line of tracked pool balances."""
        snap = self.snapshot()
        pools = snap["pools"]
        if not pools:
            return ""
        items: list[str] = []
        for pool, info in pools.items():
            rem = info.get("remaining")
            label = info.get("status_label", info.get("status", ""))
            spent = float(info.get("spent_since_calibration", 0.0) or 0.0)
            spent_note = f", 本轮以来已记扣 {spent:g}" if spent > 0 else ""
            items.append(f"`{pool}`: 约 **{rem:g}**（{label}{spent_note}）")
        return "**各引擎参考余量**：" + " ｜ ".join(items)
