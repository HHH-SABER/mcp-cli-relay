#!/usr/bin/env python3
"""Antigravity PreInvocation lifecycle hook for automatic multi-model CLI routing."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import urllib.parse
import urllib.request

_GREETING_RE = re.compile(
    r"^(你好|您好|hi|hello|hey|谢谢|感谢|thanks|thank you|ok|okay|好的|收到|嗯|行|可以|明白了)[!！。.,，\s]*$",
    re.IGNORECASE,
)
_ACADEMIC_RE = re.compile(
    r"(论文|审稿|开题报告|文献综述|摘要润色|学位论文|期刊投稿|学术写作)"
)
_DASHBOARD_RE = re.compile(
    r"^(打开)?多模型控制台|^查看(一下)?(余额|余量)|^校准(一下)?(余额|余量)"
)

_STATUS_LABELS = {
    "healthy": "充足",
    "low": "偏低",
    "critical": "告急",
    "exhausted": "已耗尽",
}


def _configure_stdio() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        try:
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass


def _is_auto_hook_disabled() -> bool:
    if os.environ.get("BRIDGE_DISABLE_AUTO_HOOK", "").strip() == "1":
        return True
    cfg_path = Path(
        os.environ.get("BRIDGE_CONFIG_PATH", "").strip()
        or (Path.home() / ".local-cli-bridge" / "bridge.config.json")
    ).expanduser()
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("auto_hook_enabled") is False:
                return True
        except (OSError, json.JSONDecodeError):
            pass
    return False


def _parse_iso_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _compute_pool_status(entry: dict[str, object]) -> str:
    rem_raw = entry.get("remaining")
    if rem_raw is None:
        return "untracked"
    remaining = float(rem_raw)
    if entry.get("temporarily_exhausted"):
        until = _parse_iso_ts(entry.get("exhausted_until"))
        if until is None or remaining <= 0 or datetime.now(timezone.utc) < until:
            return "exhausted"
    if remaining <= 0:
        return "exhausted"
    crit = float(entry.get("critical_threshold", 0.0) or 0.0)
    low = float(entry.get("low_threshold", 0.0) or 0.0)
    if crit > 0 and remaining <= crit:
        return "critical"
    if low > 0 and remaining <= low:
        return "low"
    return "healthy"


def _read_quota_summary() -> str:
    quota_path = Path(
        os.environ.get("BRIDGE_QUOTA_PATH", "").strip()
        or (Path.home() / ".local-cli-bridge" / "quotas.json")
    ).expanduser()
    if not quota_path.is_file():
        return "未初始化（可在多模型控制台校准）"
    try:
        data = json.loads(quota_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "读取失败"
    pools = data.get("pools") if isinstance(data, dict) else None
    if not isinstance(pools, dict) or not pools:
        return "未登记账户池"

    parts: list[str] = []
    for pool_name, entry in pools.items():
        if not isinstance(entry, dict) or entry.get("remaining") is None:
            continue
        rem = float(entry["remaining"])
        status = _compute_pool_status(entry)
        label = _STATUS_LABELS.get(status, status)
        parts.append(f"{pool_name}:{rem:g}({label})")
    return " | ".join(parts) if parts else "未登记账户池"


def _read_local_llm_status() -> str:
    """Optionally inspect a configured local LLM gateway `/health` endpoint without delaying startup."""
    base_url = os.environ.get("LOCAL_LLM_BASE_URL", "").strip()
    if not base_url:
        cfg_path = Path(
            os.environ.get("BRIDGE_CONFIG_PATH", "").strip()
            or (Path.home() / ".local-cli-bridge" / "bridge.config.json")
        ).expanduser()
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    base_url = str(data.get("local_llm_base_url") or "").strip()
            except (OSError, json.JSONDecodeError):
                pass
    if not base_url:
        return ""
    parts = urllib.parse.urlsplit(base_url.rstrip("/"))
    if not parts.scheme or not parts.netloc:
        return ""
    health_url = f"{parts.scheme}://{parts.netloc}/health"
    try:
        with urllib.request.urlopen(health_url, timeout=0.6) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(payload, dict) or "active_backend" not in payload:
            return ""
        active = str(payload.get("active_backend") or "").strip()
        if not active:
            return "本地模型：冷态（未加载，单次小活优先云端 CLI，批量任务可预热）"
        last_used = payload.get("last_used_seconds_ago")
        ago = f"{float(last_used):.0f}s" if isinstance(last_used, (int, float)) else "未知"
        if isinstance(last_used, (int, float)) and last_used < 10.0:
            return f"本地模型：忙碌中（{active}，{ago}前刚用，避免抢卡切后端）"
        return f"本地模型：热态空闲（{active}，空闲 {ago}，可优先调 execute_with_local_llm 零成本复用）"
    except Exception:
        return ""


def _emit(obj: dict[str, object]) -> None:
    raw_bytes = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.buffer.write(raw_bytes)
        sys.stdout.buffer.flush()
    else:
        sys.stdout.write(raw_bytes.decode("utf-8"))
        sys.stdout.flush()


def main() -> None:
    _configure_stdio()
    try:
        if hasattr(sys.stdin, "buffer"):
            raw = sys.stdin.buffer.read().decode("utf-8-sig", errors="replace")
        else:
            raw = sys.stdin.read().lstrip("\ufeff")
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        _emit({})
        return

    if not isinstance(payload, dict):
        _emit({})
        return

    if _is_auto_hook_disabled():
        _emit({})
        return

    if int(payload.get("invocationNum", -1)) != 0:
        _emit({})
        return

    last_input = str(payload.get("lastUserInput") or "").strip()
    if not last_input:
        _emit({})
        return
    if _GREETING_RE.match(last_input):
        _emit({})
        return
    if _ACADEMIC_RE.search(last_input):
        _emit({})
        return
    if _DASHBOARD_RE.match(last_input):
        _emit({})
        return

    quota_line = _read_quota_summary()
    local_line = _read_local_llm_status()
    local_part = f"\n{local_line}。" if local_line else ""
    reminder = (
        f"[mcp-cli-relay 自动协作提醒] 当前可用余量：{quota_line}。{local_part}\n"
        "路由规则：需读 ≥2 个源码文件或摸底目录时，先调 `scan_with_doubao`"
        "（排除 build/.dart_tool/node_modules）；修改 1~3 个文件或 ≥10 行代码逻辑时，"
        "默认派 `execute_with_workbuddy`（中小活）或 `execute_with_doubao`（大活/批量），"
        "大任务必须拆成「每次 ≤3 文件」的小切片分批派发；高难度用 `execute_with_qoder(..., difficulty=\"hard\")`。\n"
        "若返回 `[后台任务运行中 | job_id: ...]`，严禁主大脑接手重做，必须调 `wait_bridge_job` 续等。"
        "仅单文件 ≤10 行微调、纯问答或学术论文写作可由主大脑直接处理。"
    )

    _emit(
        {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": reminder,
                    }
                }
            ],
            "terminationBehavior": "",
        }
    )


if __name__ == "__main__":
    main()
