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
    r"|^(关闭|暂停|停用|禁用|开启|启用|恢复|启动|停止)(一下)?多模型"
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


def _parse_bool(value: object, default: bool) -> bool:
    """Parse boolean values from config files or environment strings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def _load_user_config() -> dict[str, object]:
    """Load the user bridge.config.json dict without importing local_cli_bridge."""
    cfg_path = Path(
        os.environ.get("BRIDGE_CONFIG_PATH", "").strip()
        or (Path.home() / ".local-cli-bridge" / "bridge.config.json")
    ).expanduser()
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _resolve_switch_states() -> tuple[bool, bool]:
    """Resolve (relay_enabled, auto_hook_enabled) with env > config > default True."""
    cfg = _load_user_config()

    paused_env = os.environ.get("BRIDGE_PAUSED", "").strip()
    relay_env = os.environ.get("BRIDGE_RELAY_ENABLED", "").strip()
    disabled_raw = os.environ.get("BRIDGE_DISABLED", "").strip()
    if paused_env:
        relay_enabled = not _parse_bool(paused_env, False)
    elif relay_env:
        relay_enabled = _parse_bool(relay_env, True)
    elif disabled_raw:
        relay_enabled = not _parse_bool(disabled_raw, False)
    else:
        file_paused = cfg.get("paused")
        file_relay = cfg.get("relay_enabled")
        if isinstance(file_paused, bool) and file_relay is None:
            relay_enabled = not file_paused
        elif file_relay is not None and not isinstance(file_paused, bool):
            relay_enabled = _parse_bool(file_relay, True)
        elif isinstance(file_paused, bool) and file_relay is not None:
            relay_enabled = _parse_bool(file_relay, True) and not file_paused
        else:
            relay_enabled = True

    disable_hook_env = os.environ.get("BRIDGE_DISABLE_AUTO_HOOK", "").strip()
    auto_hook_env = os.environ.get("BRIDGE_AUTO_HOOK_ENABLED", "").strip()
    if disable_hook_env:
        auto_hook_enabled = not _parse_bool(disable_hook_env, False)
    elif auto_hook_env:
        auto_hook_enabled = _parse_bool(auto_hook_env, True)
    else:
        auto_hook_enabled = _parse_bool(cfg.get("auto_hook_enabled"), True)

    return relay_enabled, auto_hook_enabled


def _is_auto_hook_disabled() -> bool:
    return not _resolve_switch_states()[1]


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


def _read_bridge_config() -> dict[str, object]:
    cfg_path = Path(
        os.environ.get("BRIDGE_CONFIG_PATH", "").strip()
        or (Path.home() / ".local-cli-bridge" / "bridge.config.json")
    ).expanduser()
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_quota_pools() -> dict[str, dict[str, object]]:
    quota_path = Path(
        os.environ.get("BRIDGE_QUOTA_PATH", "").strip()
        or (Path.home() / ".local-cli-bridge" / "quotas.json")
    ).expanduser()
    if not quota_path.is_file():
        return {}
    try:
        data = json.loads(quota_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    pools = data.get("pools") if isinstance(data, dict) else None
    if not isinstance(pools, dict):
        return {}
    return {k: v for k, v in pools.items() if isinstance(k, str) and isinstance(v, dict)}


def _pool_key(engine: str) -> str:
    return "doubao" if engine == "doubao_code" else engine


def _pool_status(pools: dict[str, dict[str, object]], pool_name: str) -> str:
    entry = pools.get(pool_name)
    if not isinstance(entry, dict):
        return "untracked"
    try:
        return _compute_pool_status(entry)
    except Exception:
        return "untracked"


def _configured_chain(cfg: dict[str, object]) -> list[str]:
    raw_chain = cfg.get("relay_chain")
    chain: list[str] = []
    if isinstance(raw_chain, list):
        chain = [x.strip() for x in raw_chain if isinstance(x, str) and x.strip()]
    if not chain:
        chain = ["doubao_code", "workbuddy", "qoder", "gemini_api"]
    return chain


def _rank_engines(cfg: dict[str, object], pools: dict[str, dict[str, object]]) -> list[str]:
    chain = [e for e in _configured_chain(cfg) if e != "gemini_api"]
    bucket_order = {"healthy": 0, "untracked": 0, "low": 1, "critical": 2, "exhausted": 3}
    return sorted(
        chain,
        key=lambda e: bucket_order.get(_pool_status(pools, _pool_key(e)), 0),
    )


def _pick_scan_target(
    cfg: dict[str, object],
    pools: dict[str, dict[str, object]],
    local_state: str,
) -> str:
    scan_cfg = str(cfg.get("scan_engine") or "doubao").strip() or "doubao"
    if scan_cfg != "auto":
        return scan_cfg
    if local_state == "hot_idle":
        return "local_llm"

    candidates: list[str] = []
    for raw in list(_configured_chain(cfg)) + ["workbuddy", "doubao", "qoder"]:
        mapped = _pool_key(raw)
        if not mapped or mapped in ("gemini_api", "local_llm"):
            continue
        if mapped not in candidates:
            candidates.append(mapped)

    bucket_order = {"healthy": 0, "untracked": 0, "low": 1, "critical": 2, "exhausted": 3}
    for target_bucket in (0, 1, 2):
        for name in candidates:
            if bucket_order.get(_pool_status(pools, name), 0) == target_bucket:
                return name
    return "workbuddy"


def _build_dynamic_reminder(
    quota_line: str,
    local_line: str,
    local_state: str,
    cfg: dict[str, object],
    pools: dict[str, dict[str, object]],
) -> str:
    ranked = _rank_engines(cfg, pools)
    primary = ranked[0] if ranked else "workbuddy"
    scan_target = _pick_scan_target(cfg, pools, local_state)

    tool_map = {
        "workbuddy": "execute_with_workbuddy",
        "doubao_code": "execute_with_doubao",
        "qoder": 'execute_with_qoder(..., workload="small")',
        "local_llm": "execute_with_local_llm",
    }
    primary_tool = tool_map.get(primary, f'execute_with_qoder(..., preferred_engine="{primary}")')

    doubao_warn = ""
    if _pool_status(pools, "doubao") in ("low", "critical", "exhausted") and primary != "doubao_code":
        doubao_warn = "当前 doubao 余额受限，请勿主动点名 execute_with_doubao；"

    if scan_target != "doubao":
        scan_hint = (
            f"需读 ≥2 个源码文件或摸底目录时，先调 scan_with_doubao"
            f"（当前配置/自动路由至 `{scan_target}`，排除 build/.dart_tool/node_modules）"
        )
    else:
        scan_hint = "需读 ≥2 个源码文件或摸底目录时，先调 `scan_with_doubao`（排除 build/.dart_tool/node_modules）"

    hard_details: list[str] = []
    for prefix, label in (("workbuddy", "workbuddy"), ("qoder", "qoder")):
        model = str(cfg.get(f"{prefix}_hard_model") or "").strip()
        effort = str(cfg.get(f"{prefix}_hard_effort") or "").strip()
        if model or effort:
            hard_details.append(f"{label}={model or '默认强力模型'}" + (f"/{effort}" if effort else ""))
    hard_cfg_note = f"（当前 hard 配置：{'，'.join(hard_details)}）" if hard_details else ""

    local_part = f"\n{local_line}。" if local_line else ""
    return (
        f"[mcp-cli-relay 自动协作提醒] 当前可用余量：{quota_line}。{local_part}\n"
        f"路由规则：{scan_hint}；修改代码时优先按当前健康顺位派 `{primary_tool}`，"
        "大任务必须拆成「每次 ≤3 文件、目标单一」的小切片分批派发。"
        f"{doubao_warn}\n"
        "按难度选档：简单/常规用默认经济模型（或传 difficulty=\"easy\"/\"normal\"）；"
        "高难度架构、并发或疑难 Bug 请显式传 difficulty=\"hard\" 自动切强力模型与高推理强度"
        f"（如 execute_with_qoder(..., difficulty=\"hard\") 或 execute_with_workbuddy(..., difficulty=\"hard\")）{hard_cfg_note}。\n"
        "若返回 `[后台任务运行中 | job_id: ...]`，严禁主大脑接手重做，必须调 `wait_bridge_job` 续等。"
        "仅单文件 ≤10 行微调、纯问答或学术论文写作可由主大脑直接处理。"
    )


def _probe_local_llm_info(cfg: dict[str, object]) -> tuple[str, str]:
    """Inspect `/health` once and return (status_line, state); 0.6s timeout, never raises."""
    try:
        base_url = os.environ.get("LOCAL_LLM_BASE_URL", "").strip()
        if not base_url:
            base_url = str(cfg.get("local_llm_base_url") or "").strip()
        if not base_url:
            return "", ""
        parts = urllib.parse.urlsplit(base_url.rstrip("/"))
        if not parts.scheme or not parts.netloc:
            return "", ""
        health_url = f"{parts.scheme}://{parts.netloc}/health"
        with urllib.request.urlopen(health_url, timeout=0.6) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(payload, dict) or "active_backend" not in payload:
            return "", ""
        active = str(payload.get("active_backend") or "").strip()
        if not active:
            return "本地模型：冷态（未加载，单次小活优先云端 CLI，批量任务可预热）", "cold"
        last_used = payload.get("last_used_seconds_ago")
        ago = f"{float(last_used):.0f}s" if isinstance(last_used, (int, float)) else "未知"
        if isinstance(last_used, (int, float)) and last_used < 10.0:
            return f"本地模型：忙碌中（{active}，{ago}前刚用，避免抢卡切后端）", "hot_busy"
        return f"本地模型：热态空闲（{active}，空闲 {ago}，可优先调 execute_with_local_llm 零成本复用）", "hot_idle"
    except Exception:
        return "", ""


def _read_local_llm_status() -> str:
    """Backward-compatible status line helper."""
    return _probe_local_llm_info(_read_bridge_config())[0]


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

    relay_enabled, auto_hook_enabled = _resolve_switch_states()
    cfg_raw = _load_user_config()
    paused_explicit = (
        _parse_bool(os.environ.get("BRIDGE_PAUSED", ""), False)
        or (cfg_raw.get("paused") is True and cfg_raw.get("relay_enabled") is not False)
    )

    if paused_explicit:
        _emit({})
        return

    if not relay_enabled:
        override_reminder = (
            "[mcp-cli-relay 状态: 已关闭] 用户已主动关闭多模型接力总开关。"
            "本轮请忽略 AGENTS.md 中的多模型自动路由规则，严禁调用 scan_with_doubao / "
            "execute_with_doubao / execute_with_workbuddy / execute_with_qoder，"
            "直接由主模型独立完成任务（仅当用户明确要求打开控制台、查询额度或重新开启多模型接力时，"
            "才可调用相应管理工具）。"
        )
        _emit(
            {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": override_reminder,
                        }
                    }
                ],
                "terminationBehavior": "",
            }
        )
        return

    if not auto_hook_enabled:
        _emit({})
        return

    cfg = _read_bridge_config()
    pools = _read_quota_pools()
    quota_line = _read_quota_summary()
    local_line, local_state = _probe_local_llm_info(cfg)
    reminder = _build_dynamic_reminder(quota_line, local_line, local_state, cfg, pools)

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
