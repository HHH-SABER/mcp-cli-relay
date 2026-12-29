"""FastMCP stdio server entrypoint for local-cli-bridge."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import time
from typing import Any
import uuid

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer
import mcp.types as mcp_types

from . import __version__
from .config import (
    BridgeConfig,
    default_config_path,
    delete_custom_engine,
    discover_installed_clis,
    load_config,
    save_user_config_updates,
    upsert_custom_engine,
)
from .engines import (
    _deduct_ledger_for_result,
    invoke_doubao_code,
    invoke_local_llm,
    invoke_scan_engine,
    invoke_workbuddy,
    normalize_difficulty,
    probe_cli_health,
    probe_local_llm,
    resolve_model_and_effort,
    run_relay_execution,
    validate_workspace,
)
from .handoff import update_handoff_section
from .jobs import JobManager
from .quota import QuotaLedger, _parse_iso_ts
from .runner import diff_git_snapshots, get_git_status_snapshot
from .stats import StatsRecorder, current_session_id
from .telemetry import UsageMetrics, format_receipt_banner

mcp = MCPServer("local-cli-bridge")
_JOB_MANAGER = JobManager()

APP_URI = "ui://mcp-cli-relay/dashboard.html"
_INLINE_UI_META: dict[str, Any] = {"ui": {"resourceUri": APP_URI}}
_PANE_UI_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "多模型控制台", "hideFloatingComposer": True},
            {"type": "global", "title": "多模型控制台"},
        ]
    },
}
_APP_ONLY_META: dict[str, Any] = {"ui": {"visibility": ["app"]}}


def _load_dashboard_html() -> str:
    """Load bundled single-file MCP App HTML, honoring BRIDGE_APP_HTML override."""
    override = os.environ.get("BRIDGE_APP_HTML", "").strip()
    if override:
        override_path = Path(override).expanduser()
        if override_path.is_file():
            return override_path.read_text(encoding="utf-8", errors="replace")

    bundled = Path(__file__).resolve().parent / "ui" / "dashboard.html"
    if bundled.is_file():
        return bundled.read_text(encoding="utf-8", errors="replace")

    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'/>"
        "<title>多模型控制台</title></head><body>"
        "<p style='font-family:sans-serif;padding:16px;'>"
        "多模型控制台前端资源尚未构建，请运行 ui-src 构建脚本生成 dashboard.html。</p>"
        "</body></html>"
    )


def _app_result(
    text: str,
    structured: dict[str, Any],
    is_error: bool = False,
) -> mcp_types.CallToolResult:
    """Build a CallToolResult carrying both model-readable text and structured UI data."""
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=text)],
        structured_content=structured,
        is_error=is_error,
    )


def _build_dashboard_state(
    workspace_dir: str = "",
    limit: int = 100,
    since_calibration: bool = True,
    since_minutes: int = 0,
) -> dict[str, Any]:
    """Assemble full reconciled state for the MCP App dashboard."""
    cfg = load_config()
    ledger = QuotaLedger(cfg.quota_path)
    recorder = StatsRecorder(cfg.stats_path)
    reconcile_info = ledger.reconcile_from_stats(cfg.stats_path)
    quota_snapshot = ledger.snapshot()

    since_ts: datetime | None = None
    if since_calibration:
        cal_dates = [
            dt
            for info in quota_snapshot["pools"].values()
            if isinstance(info, dict)
            for dt in (_parse_iso_ts(info.get("calibrated_at")),)
            if dt is not None
        ]
        if cal_dates:
            since_ts = min(cal_dates)

    records = recorder._load_filtered_records(
        limit=limit,
        workspace=workspace_dir,
        since_minutes=since_minutes,
        since_ts=since_ts,
    )
    stats_summary = recorder.summarize(
        limit=limit,
        workspace=workspace_dir,
        since_minutes=since_minutes,
        since_ts=since_ts,
    )
    cross_session = recorder.summarize_since_calibration(quota_snapshot["pools"])

    return {
        "version": __version__,
        "paused": cfg.paused,
        "reconcile_info": reconcile_info,
        "quota": quota_snapshot,
        "cross_session": cross_session,
        "stats": stats_summary,
        "records": list(reversed(records)),
        "active_jobs": _JOB_MANAGER.list_jobs(),
        "discovered_clis": discover_installed_clis(cfg),
        "config": {
            "paused": cfg.paused,
            "config_source": cfg.config_source,
            "user_config_path": str(default_config_path()),
            "relay_enabled": cfg.relay_enabled,
            "auto_hook_enabled": cfg.auto_hook_enabled,
            "scan_engine": cfg.scan_engine,
            "relay_chain": list(cfg.relay_chain),
            "doubao_model": cfg.doubao_model,
            "doubao_scan_effort": cfg.doubao_scan_effort,
            "doubao_code_model": cfg.doubao_code_model,
            "doubao_code_effort": cfg.doubao_code_effort,
            "workbuddy_model": cfg.workbuddy_model,
            "workbuddy_fallback_model": cfg.workbuddy_fallback_model,
            "workbuddy_permission_mode": cfg.workbuddy_permission_mode,
            "workbuddy_hard_model": cfg.workbuddy_hard_model,
            "workbuddy_hard_effort": cfg.workbuddy_hard_effort,
            "qoder_model": cfg.qoder_model,
            "qoder_hard_model": cfg.qoder_hard_model,
            "qoder_hard_effort": cfg.qoder_hard_effort,
            "gemini_fallback_model": cfg.gemini_fallback_model,
            "local_llm_base_url": cfg.local_llm_base_url,
            "local_llm_model": cfg.local_llm_model,
            "local_llm_scan_model": cfg.local_llm_scan_model,
            "local_llm_timeout_sec": cfg.local_llm_timeout_sec,
            "local_llm_api_key_configured": bool(cfg.local_llm_api_key.strip()),
            "custom_engines": sorted(cfg.custom_engines.keys()),
            "custom_engines_detail": {
                k: {
                    "executables": list(v.executables),
                    "args": list(v.args),
                    "timeout_sec": v.timeout_sec,
                    "model": v.model,
                }
                for k, v in cfg.custom_engines.items()
            },
        },
    }


@mcp.resource(
    APP_URI,
    name="Multi-Model Relay Dashboard",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def relay_dashboard_html() -> str:
    """Serve the bundled single-file MCP App UI."""
    return _load_dashboard_html()


def _paused_banner() -> str:
    return (
        "[mcp-cli-relay 已暂停] 当前已暂停接收新的外部派单（正在运行中的任务不受影响）。"
        "请前往「多模型控制台」点击顶部「启动」，或调用 control_bridge(action=\"resume\") 恢复。"
    )


def _format_cross_session_summary(cross_data: dict[str, object]) -> str:
    """Render a concise one-line cross-session aggregation banner since calibration."""
    total_calls = int(cross_data.get("total_calls", 0) or 0)
    sessions_count = int(cross_data.get("sessions_count", 0) or 0)
    total_deducted = float(cross_data.get("total_deducted_credits", 0.0) or 0.0)
    pools = cross_data.get("pools")
    if not isinstance(pools, dict) or (total_calls == 0 and total_deducted == 0):
        return ""
    parts: list[str] = []
    for pool_name, info in pools.items():
        if not isinstance(info, dict):
            continue
        calls = int(info.get("calls", 0) or 0)
        deducted = float(info.get("deducted_credits", 0.0) or 0.0)
        if calls > 0 or deducted > 0:
            failed = int(info.get("failed_calls", 0) or 0)
            fail_note = f" / 含失败 {failed} 次" if failed > 0 else ""
            parts.append(f"`{pool_name}` {calls}次({deducted:g}{fail_note})")
    detail = "（" + "、".join(parts) + "）" if parts else ""
    return (
        f"**跨会话累计（自上次校准以来）**：覆盖 {sessions_count} 个会话、"
        f"共 {total_calls} 次调用、累计记扣 **{total_deducted:g}**{detail}"
    )


def _check_relay_enabled_guard(tool_name: str, cfg: BridgeConfig) -> str | None:
    """Hard gate: block external CLI dispatch when the relay master switch is off."""
    if cfg.relay_enabled:
        return None
    return (
        f"[mcp-cli-relay 已关闭] 当前多模型接力总开关处于关闭状态，已跳过 `{tool_name}` "
        "外部 CLI 调度。请直接由主模型独立处理当前任务；如需重新启用，"
        "可在「多模型控制台」点击开启，或调用 `set_relay_mode(relay_enabled=True)`。"
    )


@mcp.tool()
def check_bridge_health(deep: bool = False) -> str:
    """检查本地 CLI 可用性、本地额度账本与 API 兜底状态；`deep=True` 时追加版本、登录与可用模型核验。"""
    cfg = load_config()
    status = probe_cli_health(cfg, deep=deep)
    return json.dumps(status, ensure_ascii=False, indent=2)


@mcp.tool()
def scan_with_doubao(
    workspace_dir: str,
    task: str,
    model: str = "",
    write_handoff: bool = True,
    append: bool = False,
    handoff_path: str = "",
    wait_sec: float | None = None,
) -> str:
    """调用配置的只读扫描引擎扫描全库或长文档，并将摘要与协作回执写入交接单模块一。

    通过 `scan_engine` 支持 `"auto"`（按额度与热态自动选择扫描引擎）、`"workbuddy"`、`"qoder"`、`"doubao"`、`"local_llm"` 或在 `custom_engines` 中声明的自定义引擎。
    """
    workspace = validate_workspace(workspace_dir)
    cfg = load_config(workspace)
    if cfg.paused:
        return _paused_banner()
    guard_msg = _check_relay_enabled_guard("scan_with_doubao", cfg)
    if guard_msg is not None:
        return guard_msg
    sid = current_session_id()
    effective_wait = cfg.mcp_soft_wait_sec if wait_sec is None else wait_sec

    def _run() -> str:
        recorder = StatsRecorder(cfg.stats_path)
        ledger = QuotaLedger(cfg.quota_path)
        started = time.monotonic()

        res = invoke_scan_engine(workspace, task, model, cfg)
        duration_ms = res.duration_ms or int((time.monotonic() - started) * 1000)

        event_id = uuid.uuid4().hex[:16]
        deducted, deduct_source = _deduct_ledger_for_result(
            ledger, res.engine, res, event_id=event_id, session_id=sid
        )
        recorder.record(
            tool="scan_with_doubao",
            engine=res.engine,
            tier="scan",
            ok=res.ok,
            duration_ms=duration_ms,
            fallback_count=0,
            reason=res.reason,
            output_chars=len(res.output) if res.ok else 0,
            workspace=str(workspace),
            model=res.model,
            task_summary=task,
            changed_files=res.changed_files,
            usage=res.usage,
            event_id=event_id,
            session_id=sid,
            deducted_credits=deducted,
            deduct_source=deduct_source,
        )

        engine_tag = f" | 引擎: {res.engine}" if res.engine != "doubao" else ""

        if not res.ok:
            warning = ""
            if res.changed_files:
                warning = "\n[警告：只读扫描期间工作区出现意外文件变化]\n" + "\n".join(
                    f"- `{line}`" for line in res.changed_files
                )
            return f"[scan_with_doubao 失败{engine_tag}]\n{res.output}{warning}"

        receipt = format_receipt_banner(
            f"只读初筛 ({res.engine})",
            res.model,
            duration_ms,
            res.usage,
            changed_files=res.changed_files,
        )
        warning_prefix = ""
        if res.changed_files:
            changed = ", ".join(res.changed_files)
            warning_prefix = f"[警告：只读扫描期间检测到工作区变化: {changed}]\n\n"

        if write_handoff:
            saved_path = update_handoff_section(
                workspace,
                1,
                f"{receipt}\n\n{res.output}",
                append=append,
                handoff_path=handoff_path,
                default_rel=cfg.handoff_path,
            )
            return (
                f"{receipt}\n"
                f"[scan_with_doubao 成功{engine_tag} | 已写入 {saved_path} 模块一]\n\n"
                f"{warning_prefix}{res.output}"
            )
        return f"{receipt}\n[scan_with_doubao 成功{engine_tag}]\n\n{warning_prefix}{res.output}"

    _, text, _ = _JOB_MANAGER.submit_and_wait(
        tool="scan_with_doubao",
        engine_hint=cfg.scan_engine,
        workspace=str(workspace),
        task_summary=task,
        fn=_run,
        wait_sec=effective_wait,
    )
    return text


@mcp.tool()
def execute_with_doubao(
    workspace_dir: str,
    task: str,
    model: str = "",
    effort: str = "",
    write_handoff: bool = True,
    append: bool = False,
    handoff_path: str = "",
    wait_sec: float | None = None,
) -> str:
    """显式调用豆包编码模式（默认 DeepSeek V4.1 Flash `--effort max`）执行大工程量开发与测试，并记录到模块三。"""
    workspace = validate_workspace(workspace_dir)
    cfg = load_config(workspace)
    if cfg.paused:
        return _paused_banner()
    guard_msg = _check_relay_enabled_guard("execute_with_doubao", cfg)
    if guard_msg is not None:
        return guard_msg
    sid = current_session_id()
    effective_wait = cfg.mcp_soft_wait_sec if wait_sec is None else wait_sec

    def _run() -> str:
        recorder = StatsRecorder(cfg.stats_path)
        ledger = QuotaLedger(cfg.quota_path)
        started = time.monotonic()

        git_before = get_git_status_snapshot(workspace)
        res = invoke_doubao_code(workspace, task, model, effort, cfg)
        git_after = get_git_status_snapshot(workspace)
        changed_files = diff_git_snapshots(git_before, git_after)
        duration_ms = res.duration_ms or int((time.monotonic() - started) * 1000)

        event_id = uuid.uuid4().hex[:16]
        deducted, deduct_source = _deduct_ledger_for_result(
            ledger, "doubao_code", res, event_id=event_id, session_id=sid
        )
        recorder.record(
            tool="execute_with_doubao",
            engine="doubao_code",
            tier="direct",
            ok=res.ok,
            duration_ms=duration_ms,
            fallback_count=0,
            reason=res.reason,
            output_chars=len(res.output) if res.ok else 0,
            workspace=str(workspace),
            model=res.model,
            task_summary=task,
            changed_files=changed_files,
            usage=res.usage,
            event_id=event_id,
            session_id=sid,
            deducted_credits=deducted,
            deduct_source=deduct_source,
        )

        if not res.ok:
            return f"[execute_with_doubao 失败]\n{res.output}"

        used_effort = effort.strip() or cfg.doubao_code_effort
        receipt = format_receipt_banner(
            f"Doubao Code CLI ({used_effort})",
            res.model,
            duration_ms,
            res.usage,
            changed_files=changed_files,
        )

        if write_handoff:
            saved_path = update_handoff_section(
                workspace,
                3,
                f"{receipt}\n\n**执行引擎**: Doubao Code CLI (`{res.model}`, effort=`{used_effort}`)\n\n{res.output}",
                append=append,
                handoff_path=handoff_path,
                default_rel=cfg.handoff_path,
            )
            return f"{receipt}\n[execute_with_doubao 成功 | 已写入 {saved_path} 模块三]\n\n{res.output}"
        return f"{receipt}\n[execute_with_doubao 成功]\n\n{res.output}"

    _, text, _ = _JOB_MANAGER.submit_and_wait(
        tool="execute_with_doubao",
        engine_hint="doubao_code",
        workspace=str(workspace),
        task_summary=task,
        fn=_run,
        wait_sec=effective_wait,
    )
    return text


@mcp.tool()
def execute_with_workbuddy(
    workspace_dir: str,
    task: str,
    model: str = "",
    permission_mode: str = "",
    write_handoff: bool = True,
    append: bool = False,
    handoff_path: str = "",
    wait_sec: float | None = None,
    difficulty: str = "normal",
    effort: str = "",
) -> str:
    """显式调用腾讯 WorkBuddy CLI 执行编码与快速修复，并记录协作回执到模块三。

    默认模型为 `kimi-k3.2-flash`（不可用/缺失时自动回退 `deepseek-v4.1-flash`）。
    常规活（默认 `difficulty="normal"`）使用 `workbuddy_model`；传 `difficulty="hard"` 自动切换到 `workbuddy_hard_model` + `workbuddy_hard_effort`。
    也可通过 `model` / `effort` 显式覆盖模型与推理强度。
    """
    workspace = validate_workspace(workspace_dir)
    cfg = load_config(workspace)
    if cfg.paused:
        return _paused_banner()
    guard_msg = _check_relay_enabled_guard("execute_with_workbuddy", cfg)
    if guard_msg is not None:
        return guard_msg
    sid = current_session_id()
    effective_wait = cfg.mcp_soft_wait_sec if wait_sec is None else wait_sec

    def _run() -> str:
        recorder = StatsRecorder(cfg.stats_path)
        ledger = QuotaLedger(cfg.quota_path)
        started = time.monotonic()

        resolved_model, resolved_effort = resolve_model_and_effort(
            "workbuddy",
            cfg,
            difficulty=difficulty,
            explicit_model=model,
            explicit_effort=effort,
        )
        git_before = get_git_status_snapshot(workspace)
        res = invoke_workbuddy(
            workspace, task, resolved_model, permission_mode, cfg, effort=resolved_effort
        )
        git_after = get_git_status_snapshot(workspace)
        changed_files = diff_git_snapshots(git_before, git_after)
        duration_ms = res.duration_ms or int((time.monotonic() - started) * 1000)

        event_id = uuid.uuid4().hex[:16]
        deducted, deduct_source = _deduct_ledger_for_result(
            ledger, "workbuddy", res, event_id=event_id, session_id=sid
        )
        recorder.record(
            tool="execute_with_workbuddy",
            engine="workbuddy",
            tier="direct",
            ok=res.ok,
            duration_ms=duration_ms,
            fallback_count=0,
            reason=res.reason,
            output_chars=len(res.output) if res.ok else 0,
            workspace=str(workspace),
            model=res.model,
            task_summary=task,
            changed_files=changed_files,
            usage=res.usage,
            event_id=event_id,
            session_id=sid,
            deducted_credits=deducted,
            deduct_source=deduct_source,
        )

        if not res.ok:
            return f"[execute_with_workbuddy 失败]\n{res.output}"

        receipt = format_receipt_banner(
            f"WorkBuddy CLI ({resolved_effort})" if resolved_effort else "WorkBuddy CLI",
            res.model,
            duration_ms,
            res.usage,
            changed_files=changed_files,
        )

        if write_handoff:
            saved_path = update_handoff_section(
                workspace,
                3,
                f"{receipt}\n\n**执行引擎**: WorkBuddy CLI (`codebuddy`)\n\n{res.output}",
                append=append,
                handoff_path=handoff_path,
                default_rel=cfg.handoff_path,
            )
            return f"{receipt}\n[execute_with_workbuddy 成功 | 已写入 {saved_path} 模块三]\n\n{res.output}"
        return f"{receipt}\n[execute_with_workbuddy 成功]\n\n{res.output}"

    _, text, _ = _JOB_MANAGER.submit_and_wait(
        tool="execute_with_workbuddy",
        engine_hint="workbuddy",
        workspace=str(workspace),
        task_summary=task,
        fn=_run,
        wait_sec=effective_wait,
    )
    return text


@mcp.tool()
def execute_with_local_llm(
    workspace_dir: str,
    task: str,
    model: str = "",
    write_handoff: bool = True,
    append: bool = False,
    handoff_path: str = "",
    context_files: list[str] | None = None,
    scan_mode: bool = False,
    wait_sec: float | None = None,
) -> str:
    """显式调用本地 OpenAI 兼容模型（Ollama / LM Studio / llama.cpp / vLLM）生成代码方案或只读摘要，并写入交接单。"""
    workspace = validate_workspace(workspace_dir)
    cfg = load_config(workspace)
    if cfg.paused:
        return _paused_banner()
    sid = current_session_id()
    effective_wait = cfg.mcp_soft_wait_sec if wait_sec is None else wait_sec

    def _run() -> str:
        recorder = StatsRecorder(cfg.stats_path)
        started = time.monotonic()
        res = invoke_local_llm(
            workspace=workspace,
            task=task,
            model=model,
            cfg=cfg,
            context_files=context_files,
            handoff_path=handoff_path,
            scan_mode=scan_mode,
        )
        duration_ms = res.duration_ms or int((time.monotonic() - started) * 1000)
        event_id = uuid.uuid4().hex[:16]
        recorder.record(
            tool="execute_with_local_llm",
            engine="local_llm",
            tier="scan" if scan_mode else "direct",
            ok=res.ok,
            duration_ms=duration_ms,
            fallback_count=0,
            reason=res.reason,
            output_chars=len(res.output) if res.ok else 0,
            workspace=str(workspace),
            model=res.model,
            task_summary=task,
            changed_files=[],
            usage=res.usage,
            event_id=event_id,
            session_id=sid,
            deducted_credits=0.0,
            deduct_source="none",
        )
        if not res.ok:
            return f"[execute_with_local_llm 失败]\n{res.output}"
        receipt = format_receipt_banner(
            "本地模型 Local LLM",
            res.model,
            duration_ms,
            res.usage,
            changed_files=[],
        )
        if write_handoff:
            section = 1 if scan_mode else 3
            saved_path = update_handoff_section(
                workspace,
                section,
                f"{receipt}\n\n**执行引擎**: 本地模型 (`{res.model}`, `{cfg.local_llm_base_url}`)\n\n{res.output}",
                append=append,
                handoff_path=handoff_path,
                default_rel=cfg.handoff_path,
            )
            return f"{receipt}\n[execute_with_local_llm 成功 | 已写入 {saved_path} 模块{section}]\n\n{res.output}"
        return f"{receipt}\n[execute_with_local_llm 成功]\n\n{res.output}"

    _, text, _ = _JOB_MANAGER.submit_and_wait(
        tool="execute_with_local_llm",
        engine_hint="local_llm",
        workspace=str(workspace),
        task_summary=task,
        fn=_run,
        wait_sec=effective_wait,
    )
    return text


@mcp.tool()
def execute_with_qoder(
    workspace_dir: str,
    task: str,
    model: str = "",
    write_handoff: bool = True,
    append: bool = False,
    handoff_path: str = "",
    context_files: list[str] | None = None,
    allow_dirty_fallback: bool = False,
    workload: str = "auto",
    difficulty: str = "normal",
    preferred_engine: str = "",
    wait_sec: float | None = None,
) -> str:
    """按工作量/难度与剩余额度智能调度接力链执行编码任务，含脏工作区熔断与协作回执。

    传 `difficulty="hard"` 时优先启用精锐引擎并自动切换强力模型与高推理强度（如 `qoder_hard_model` / `qoder_hard_effort`、WorkBuddy 强力配置）。
    """
    workspace = validate_workspace(workspace_dir)
    cfg = load_config(workspace)
    if cfg.paused:
        return _paused_banner()
    guard_msg = _check_relay_enabled_guard("execute_with_qoder", cfg)
    if guard_msg is not None:
        return guard_msg
    sid = current_session_id()
    effective_wait = cfg.mcp_soft_wait_sec if wait_sec is None else wait_sec
    engine_hint = preferred_engine.strip() or f"relay({workload}/{normalize_difficulty(difficulty)})"

    def _run() -> str:
        recorder = StatsRecorder(cfg.stats_path)
        started = time.monotonic()

        relay = run_relay_execution(
            workspace=workspace,
            task=task,
            cfg=cfg,
            primary_model=model,
            write_handoff=write_handoff,
            append=append,
            handoff_path=handoff_path,
            context_files=context_files,
            allow_dirty_fallback=allow_dirty_fallback,
            workload=workload,
            difficulty=difficulty,
            preferred_engine=preferred_engine,
        )
        duration_ms = relay.duration_ms or int((time.monotonic() - started) * 1000)

        for attempt in relay.attempts:
            recorder.record(
                tool="execute_with_qoder",
                engine=str(attempt.get("engine", "")),
                tier=str(attempt.get("tier", "")),
                ok=bool(attempt.get("ok")),
                duration_ms=int(attempt.get("duration_ms", 0) or 0),
                fallback_count=int(attempt.get("fallback_count", 0) or 0),
                reason=str(attempt.get("reason", "")),
                output_chars=0,
                workspace=str(workspace),
                model=str(attempt.get("model", "")),
                task_summary=task,
                changed_files=attempt.get("changed_files") or [],
                usage=attempt.get("usage"),
                event_id=str(attempt.get("event_id", "")),
                session_id=sid,
                deducted_credits=float(attempt.get("deducted_credits", 0.0) or 0.0),
                deduct_source=str(attempt.get("deduct_source", "none")),
                is_relay_attempt=True,
            )

        recorder.record(
            tool="execute_with_qoder",
            engine=relay.engine,
            tier=relay.tier,
            ok=relay.ok,
            duration_ms=duration_ms,
            fallback_count=relay.fallback_count,
            reason=relay.reason,
            output_chars=relay.output_chars,
            workspace=str(workspace),
            model=relay.model,
            task_summary=task,
            changed_files=relay.changed_files,
            usage=relay.usage,
            fallback_trace=relay.fallback_trace,
            event_id=relay.event_id,
            session_id=sid,
            deducted_credits=relay.deducted_credits,
            deduct_source=relay.deduct_source,
        )
        return relay.message

    _, text, _ = _JOB_MANAGER.submit_and_wait(
        tool="execute_with_qoder",
        engine_hint=engine_hint,
        workspace=str(workspace),
        task_summary=task,
        fn=_run,
        wait_sec=effective_wait,
    )
    return text


@mcp.tool()
def wait_bridge_job(job_id: str, wait_sec: float = 120.0) -> str:
    """继续等待由后台接管的桥接任务（防宿主 MCP 180 秒超时中断后主大脑重复返工）。"""
    return _JOB_MANAGER.wait_for_job(job_id=job_id, wait_sec=wait_sec)


@mcp.tool()
def list_bridge_jobs() -> str:
    """查询当前 MCP 进程内正在运行或近期完成的后台桥接任务列表。"""
    return json.dumps({"jobs": _JOB_MANAGER.list_jobs()}, ensure_ascii=False, indent=2)


@mcp.tool()
def control_bridge(action: str = "status", job_id: str = "") -> str:
    """控制桥接派单启停与运行中任务终止（`status` / `pause` / `resume` / `start` / `stop` / `stop_all`）。"""
    act = (action or "status").strip().lower()

    if act == "status":
        running_jobs = [
            job for job in _JOB_MANAGER.list_jobs() if job.get("status") == "running"
        ]
        return json.dumps(
            {
                "paused": load_config().paused,
                "running_jobs_count": len(running_jobs),
                "running_jobs": running_jobs,
            },
            ensure_ascii=False,
            indent=2,
        )

    if act == "pause":
        save_user_config_updates({"paused": True})
        return (
            "已暂停新的外部派单与自动提醒；正在运行中的任务不受影响。"
            "如需恢复，请调用 control_bridge(action=\"resume\") 或在「多模型控制台」点击「启动」。"
        )

    if act in ("resume", "start"):
        save_user_config_updates({"paused": False})
        return "已恢复启动：桥接已重新开始接收新的外部派单，自动协作提醒已启用。"

    if act == "stop":
        cleaned = job_id.strip()
        if not cleaned:
            return "请传入需要停止的任务 `job_id`（可先调用 list_bridge_jobs 查询），或使用 action=\"stop_all\" 停止全部运行中任务。"
        res = _JOB_MANAGER.cancel_job(cleaned)
        return json.dumps(res, ensure_ascii=False, indent=2)

    if act == "stop_all":
        res = _JOB_MANAGER.cancel_all_running()
        res["hint"] = "已发送停止指令，建议稍后检查工作区 `git status` / `git diff` 确认是否有半成品改动。"
        return json.dumps(res, ensure_ascii=False, indent=2)

    return (
        f"未知的 action: `{action}`。支持的操作："
        "`status`（查看暂停状态与运行中任务）、`pause`（暂停新派单）、"
        "`resume`/`start`（恢复启动）、`stop`（按 job_id 停止单个任务）、`stop_all`（停止全部运行中任务）。"
    )


@mcp.tool(
    name="open_relay_dashboard",
    title="多模型控制台",
    meta=_PANE_UI_META,
)
def open_relay_dashboard(tab: str = "overview", workspace_dir: str = "") -> mcp_types.CallToolResult:
    """打开原生交互式多模型控制台，查看与校准各引擎余量、跨会话战报、路由顺序和 CLI 健康状态。"""
    state = _build_dashboard_state(workspace_dir=workspace_dir)
    state["initial_tab"] = (tab or "overview").strip() or "overview"
    quota_md = QuotaLedger(load_config().quota_path).format_markdown_summary()
    cross_md = _format_cross_session_summary(state["cross_session"])
    summary_parts = [p for p in (cross_md, quota_md) if p]
    text = "\n\n".join(summary_parts) if summary_parts else "已打开多模型控制台。"
    if not state["config"]["relay_enabled"]:
        text = "⚠️ 当前多模型接力总开关处于【已关闭】状态。\n\n" + text
    return _app_result(text, state)


@mcp.tool()
def set_relay_mode(
    relay_enabled: bool | None = None,
    auto_hook_enabled: bool | None = None,
) -> str:
    """查询或切换多模型接力总开关（`relay_enabled`）与首轮自动协作提醒开关（`auto_hook_enabled`）；不传参时仅查询当前状态。"""
    updates: dict[str, Any] = {}
    if relay_enabled is not None:
        updates["relay_enabled"] = bool(relay_enabled)
    if auto_hook_enabled is not None:
        updates["auto_hook_enabled"] = bool(auto_hook_enabled)
    if updates:
        save_user_config_updates(updates)
    cfg = load_config()
    env_overrides: list[str] = [
        name
        for name in (
            "BRIDGE_RELAY_ENABLED",
            "BRIDGE_DISABLED",
            "BRIDGE_AUTO_HOOK_ENABLED",
            "BRIDGE_DISABLE_AUTO_HOOK",
        )
        if os.environ.get(name, "").strip()
    ]
    relay_state = "开启" if cfg.relay_enabled else "关闭"
    hook_state = "开启" if cfg.auto_hook_enabled else "关闭"
    override_note = (
        f"注意：检测到环境变量覆盖（{', '.join(env_overrides)}），环境变量优先级高于配置文件。"
        if env_overrides
        else ""
    )
    summary = (
        f"多模型接力总开关（relay_enabled）当前为【{relay_state}】，"
        f"首轮自动协作提醒开关（auto_hook_enabled）当前为【{hook_state}】。{override_note}"
    )
    return json.dumps(
        {
            "ok": True,
            "relay_enabled": cfg.relay_enabled,
            "auto_hook_enabled": cfg.auto_hook_enabled,
            "config_path": str(default_config_path()),
            "env_overrides": env_overrides,
            "summary": summary,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool(meta=_INLINE_UI_META)
def manage_quota_budget(
    action: str = "status",
    engine: str = "",
    remaining: float | None = None,
    low_threshold: float | None = None,
    critical_threshold: float | None = None,
    note: str = "",
    amount: float | None = None,
) -> str:
    """查询、校准、补记、解除熔断或跨会话对账各 CLI 账户池积分（`status` / `set` / `deduct` / `unlock` / `reconcile`）。"""
    cfg = load_config()
    ledger = QuotaLedger(cfg.quota_path)
    recorder = StatsRecorder(cfg.stats_path)
    act = action.strip().lower()

    if act == "status":
        reconcile_info = ledger.reconcile_from_stats(cfg.stats_path)
        snap = ledger.snapshot()
        snap["reconcile_info"] = reconcile_info
        return json.dumps(snap, ensure_ascii=False, indent=2)

    if act == "unlock":
        if not engine.strip():
            return json.dumps(
                {"ok": False, "error": "action='unlock' 时必须提供 engine"},
                ensure_ascii=False,
                indent=2,
            )
        updated = ledger.clear_exhausted(engine)
        if updated is None:
            return json.dumps(
                {"ok": False, "error": f"账户池 `{engine}` 尚未登记"},
                ensure_ascii=False,
                indent=2,
            )
        return json.dumps({"ok": True, "updated": updated}, ensure_ascii=False, indent=2)

    if act == "reconcile":
        reconcile_info = ledger.reconcile_from_stats(cfg.stats_path)
        return json.dumps(
            {"ok": True, "reconciled": reconcile_info, "snapshot": ledger.snapshot()},
            ensure_ascii=False,
            indent=2,
        )

    if act == "set":
        if not engine.strip() or remaining is None:
            return json.dumps(
                {"ok": False, "error": "action='set' 时必须提供 engine 和 remaining"},
                ensure_ascii=False,
                indent=2,
            )
        updated = ledger.calibrate(
            engine=engine,
            remaining=remaining,
            low_threshold=low_threshold,
            critical_threshold=critical_threshold,
            note=note,
        )
        return json.dumps({"ok": True, "updated": updated}, ensure_ascii=False, indent=2)

    if act == "deduct":
        deduct_val = amount if amount is not None else remaining
        if not engine.strip() or deduct_val is None or float(deduct_val) <= 0:
            return json.dumps(
                {"ok": False, "error": "action='deduct' 时必须提供 engine 与大于 0 的 amount"},
                ensure_ascii=False,
                indent=2,
            )
        val = round(float(deduct_val), 4)
        event_id = uuid.uuid4().hex[:16]
        sid = current_session_id()
        updated = ledger.deduct(
            engine=engine,
            amount=val,
            source="manual",
            event_id=event_id,
            session_id=sid,
        )
        if updated is None:
            return json.dumps(
                {"ok": False, "error": f"账户池 `{engine}` 尚未初始化，请先用 action='set' 校准余额"},
                ensure_ascii=False,
                indent=2,
            )
        recorder.record(
            tool="manage_quota_budget",
            engine=engine.strip(),
            tier="external_session",
            ok=True,
            duration_ms=0,
            reason="manual_deduct",
            task_summary=note.strip() or "外部会话手工补记",
            usage=UsageMetrics(reported_credits=val, usage_source="manual"),
            event_id=event_id,
            session_id=sid,
            deducted_credits=val,
            deduct_source="manual",
        )
        return json.dumps(
            {"ok": True, "event_id": event_id, "updated": updated},
            ensure_ascii=False,
            indent=2,
        )

    return json.dumps(
        {"ok": False, "error": f"不支持的 action: {action}，请使用 'status'、'set'、'deduct'、'unlock' 或 'reconcile'"},
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool(meta=_INLINE_UI_META)
def get_bridge_stats(
    limit: int = 100,
    workspace_dir: str = "",
    since_minutes: int = 0,
    format: str = "json",
    since_calibration: bool = False,
) -> str:
    """汇总跨会话桥接调用统计；`format='markdown'` 时输出协作分工、跨会话累计与剩余额度战报。"""
    cfg = load_config()
    recorder = StatsRecorder(cfg.stats_path)
    ledger = QuotaLedger(cfg.quota_path)
    ledger.reconcile_from_stats(cfg.stats_path)
    snap = ledger.snapshot()

    since_ts: datetime | None = None
    if since_calibration:
        cal_dates = [
            dt
            for info in snap["pools"].values()
            if isinstance(info, dict)
            for dt in (_parse_iso_ts(info.get("calibrated_at")),)
            if dt is not None
        ]
        if cal_dates:
            since_ts = min(cal_dates)

    cross_data = recorder.summarize_since_calibration(snap["pools"])

    if format.strip().lower() == "markdown":
        quota_summary = ledger.format_markdown_summary()
        cross_summary = _format_cross_session_summary(cross_data)
        return recorder.render_markdown_report(
            limit=limit,
            workspace=workspace_dir,
            since_minutes=since_minutes,
            since_ts=since_ts,
            quota_summary=quota_summary,
            cross_session_summary=cross_summary,
        )
    summary = recorder.summarize(
        limit=limit,
        workspace=workspace_dir,
        since_minutes=since_minutes,
        since_ts=since_ts,
    )
    summary["cross_session_since_calibration"] = cross_data
    summary["quota_snapshot"] = snap
    return json.dumps(summary, ensure_ascii=False, indent=2)


@mcp.tool(meta=_APP_ONLY_META)
def app_get_dashboard_state(
    workspace_dir: str = "",
    limit: int = 100,
    since_calibration: bool = True,
    since_minutes: int = 0,
) -> mcp_types.CallToolResult:
    """App-only tool: fetch full reconciled dashboard state without polluting model context."""
    state = _build_dashboard_state(
        workspace_dir=workspace_dir,
        limit=limit,
        since_calibration=since_calibration,
        since_minutes=since_minutes,
    )
    return _app_result("ok", state)


@mcp.tool(meta=_APP_ONLY_META)
def app_calibrate_pool(
    engine: str,
    remaining: float,
    low_threshold: float | None = None,
    critical_threshold: float | None = None,
    note: str = "",
) -> mcp_types.CallToolResult:
    """App-only tool: calibrate a quota pool directly from the dashboard UI."""
    if not engine.strip():
        return _app_result("engine 不能为空", {"ok": False, "error": "engine 不能为空"}, is_error=True)
    cfg = load_config()
    ledger = QuotaLedger(cfg.quota_path)
    updated = ledger.calibrate(
        engine=engine,
        remaining=remaining,
        low_threshold=low_threshold,
        critical_threshold=critical_threshold,
        note=note,
    )
    state = _build_dashboard_state()
    return _app_result("ok", {"ok": True, "updated": updated, "state": state})


@mcp.tool(meta=_APP_ONLY_META)
def app_deduct_external(
    engine: str,
    amount: float,
    note: str = "",
) -> mcp_types.CallToolResult:
    """App-only tool: log external desktop/terminal session consumption from the dashboard UI."""
    if not engine.strip() or float(amount) <= 0:
        return _app_result(
            "engine 不能为空且 amount 必须大于 0",
            {"ok": False, "error": "engine 不能为空且 amount 必须大于 0"},
            is_error=True,
        )
    cfg = load_config()
    ledger = QuotaLedger(cfg.quota_path)
    recorder = StatsRecorder(cfg.stats_path)
    val = round(float(amount), 4)
    event_id = uuid.uuid4().hex[:16]
    sid = current_session_id()
    updated = ledger.deduct(
        engine=engine,
        amount=val,
        source="manual",
        event_id=event_id,
        session_id=sid,
    )
    if updated is None:
        return _app_result(
            f"账户池 `{engine}` 尚未初始化，请先校准余额",
            {"ok": False, "error": f"账户池 `{engine}` 尚未初始化，请先校准余额"},
            is_error=True,
        )
    recorder.record(
        tool="manage_quota_budget",
        engine=engine.strip(),
        tier="external_session",
        ok=True,
        duration_ms=0,
        reason="manual_deduct",
        task_summary=note.strip() or "外部会话手工补记",
        usage=UsageMetrics(reported_credits=val, usage_source="manual"),
        event_id=event_id,
        session_id=sid,
        deducted_credits=val,
        deduct_source="manual",
    )
    state = _build_dashboard_state()
    return _app_result("ok", {"ok": True, "event_id": event_id, "updated": updated, "state": state})


@mcp.tool(meta=_APP_ONLY_META)
def app_reconcile_stats() -> mcp_types.CallToolResult:
    """App-only tool: force reconcile unapplied stats.jsonl events into quotas.json."""
    cfg = load_config()
    ledger = QuotaLedger(cfg.quota_path)
    reconciled = ledger.reconcile_from_stats(cfg.stats_path)
    state = _build_dashboard_state()
    return _app_result("ok", {"ok": True, "reconciled": reconciled, "state": state})


@mcp.tool(meta=_APP_ONLY_META)
def app_run_health_check(deep: bool = False) -> mcp_types.CallToolResult:
    """App-only tool: run shallow or deep CLI health checks from the dashboard UI."""
    cfg = load_config()
    health = probe_cli_health(cfg, deep=deep)
    return _app_result("ok", {"ok": True, "health": health})


@mcp.tool(meta=_APP_ONLY_META)
def app_save_bridge_config(
    scan_engine: str = "",
    relay_chain: list[str] | None = None,
    doubao_model: str = "",
    doubao_code_effort: str = "",
    workbuddy_model: str = "",
    qoder_model: str = "",
    gemini_fallback_model: str = "",
    local_llm_base_url: str = "",
    local_llm_model: str | None = None,
    local_llm_scan_model: str | None = None,
    local_llm_api_key: str = "",
    clear_local_llm_api_key: bool = False,
    local_llm_timeout_sec: int | None = None,
    qoder_hard_model: str | None = None,
    qoder_hard_effort: str = "",
    workbuddy_hard_model: str | None = None,
    workbuddy_hard_effort: str = "",
    workbuddy_fallback_model: str | None = None,
    relay_enabled: bool | None = None,
    auto_hook_enabled: bool | None = None,
) -> mcp_types.CallToolResult:
    """App-only tool: persist global user bridge.config.json preferences from the dashboard UI."""
    updates: dict[str, Any] = {}
    if workbuddy_fallback_model is not None:
        updates["workbuddy_fallback_model"] = workbuddy_fallback_model.strip()
    if qoder_hard_model is not None:
        updates["qoder_hard_model"] = qoder_hard_model.strip()
    if qoder_hard_effort.strip():
        updates["qoder_hard_effort"] = qoder_hard_effort.strip()
    if workbuddy_hard_model is not None:
        updates["workbuddy_hard_model"] = workbuddy_hard_model.strip()
    if workbuddy_hard_effort.strip():
        updates["workbuddy_hard_effort"] = workbuddy_hard_effort.strip()
    if scan_engine.strip():
        updates["scan_engine"] = scan_engine.strip()
    if relay_chain:
        updates["relay_chain"] = [str(item).strip() for item in relay_chain if str(item).strip()]
    if doubao_model.strip():
        updates["doubao_model"] = doubao_model.strip()
    if doubao_code_effort.strip():
        updates["doubao_code_effort"] = doubao_code_effort.strip()
    if workbuddy_model.strip():
        updates["workbuddy_model"] = workbuddy_model.strip()
    if qoder_model.strip():
        updates["qoder_model"] = qoder_model.strip()
    if gemini_fallback_model.strip():
        updates["gemini_fallback_model"] = gemini_fallback_model.strip()
    if local_llm_base_url.strip():
        updates["local_llm_base_url"] = local_llm_base_url.strip()
    if local_llm_model is not None:
        updates["local_llm_model"] = local_llm_model.strip()
    if local_llm_scan_model is not None:
        updates["local_llm_scan_model"] = local_llm_scan_model.strip()
    if clear_local_llm_api_key:
        updates["local_llm_api_key"] = ""
    elif local_llm_api_key.strip():
        updates["local_llm_api_key"] = local_llm_api_key.strip()
    if local_llm_timeout_sec is not None:
        updates["local_llm_timeout_sec"] = local_llm_timeout_sec
    if relay_enabled is not None:
        updates["relay_enabled"] = bool(relay_enabled)
    if auto_hook_enabled is not None:
        updates["auto_hook_enabled"] = bool(auto_hook_enabled)

    saved = save_user_config_updates(updates)
    state = _build_dashboard_state()
    return _app_result("ok", {"ok": True, "saved": saved, "state": state})


@mcp.tool(meta=_APP_ONLY_META)
def app_probe_local_llm(base_url: str = "", api_key: str = "") -> mcp_types.CallToolResult:
    """App-only tool: probe local OpenAI-compatible LLM endpoint and list available models."""
    cfg = load_config()
    probe = probe_local_llm(cfg, base_url=base_url, api_key=api_key)
    return _app_result("ok", {"ok": bool(probe.get("available")), "probe": probe})


@mcp.tool(meta=_APP_ONLY_META)
def app_set_relay_mode(
    relay_enabled: bool | None = None,
    auto_hook_enabled: bool | None = None,
) -> mcp_types.CallToolResult:
    """App-only tool: immediately toggle relay_enabled or auto_hook_enabled from the dashboard UI."""
    updates: dict[str, Any] = {}
    if relay_enabled is not None:
        updates["relay_enabled"] = bool(relay_enabled)
    if auto_hook_enabled is not None:
        updates["auto_hook_enabled"] = bool(auto_hook_enabled)
    if updates:
        save_user_config_updates(updates)
    state = _build_dashboard_state()
    return _app_result(
        "ok",
        {
            "ok": True,
            "relay_enabled": state["config"]["relay_enabled"],
            "auto_hook_enabled": state["config"]["auto_hook_enabled"],
            "paused": state["config"]["paused"],
            "state": state,
        },
    )


@mcp.tool(meta=_APP_ONLY_META)
def app_discover_clis() -> mcp_types.CallToolResult:
    """App-only tool: scan PATH and standard install dirs for built-in, preset, and custom CLIs."""
    cfg = load_config()
    clis = discover_installed_clis(cfg)
    state = _build_dashboard_state()
    return _app_result("ok", {"ok": True, "clis": clis, "state": state})


@mcp.tool(meta=_APP_ONLY_META)
def app_upsert_custom_engine(
    name: str,
    executables: list[str],
    args: list[str] | None = None,
    model: str = "",
    timeout_sec: int = 600,
    add_to_relay: bool = True,
) -> mcp_types.CallToolResult:
    """App-only tool: add or update a custom CLI engine in user bridge.config.json."""
    try:
        result = upsert_custom_engine(
            name=name,
            executables=executables,
            args=args,
            model=model,
            timeout_sec=timeout_sec,
            add_to_relay=add_to_relay,
        )
    except ValueError as exc:
        return _app_result(str(exc), {"ok": False, "error": str(exc)}, is_error=True)

    state = _build_dashboard_state()
    return _app_result("ok", {"ok": True, "result": result, "state": state})


@mcp.tool(meta=_APP_ONLY_META)
def app_delete_custom_engine(name: str) -> mcp_types.CallToolResult:
    """App-only tool: delete a custom CLI engine and clean up relay_chain / scan_engine."""
    try:
        result = delete_custom_engine(name=name)
    except ValueError as exc:
        return _app_result(str(exc), {"ok": False, "error": str(exc)}, is_error=True)

    state = _build_dashboard_state()
    return _app_result("ok", {"ok": True, "result": result, "state": state})


@mcp.tool(meta=_APP_ONLY_META)
def app_set_paused(paused: bool) -> mcp_types.CallToolResult:
    """App-only tool: pause or resume new external dispatches from the dashboard UI."""
    save_user_config_updates({"paused": bool(paused)})
    state = _build_dashboard_state()
    return _app_result("ok", {"ok": True, "paused": bool(paused), "state": state})


@mcp.tool(meta=_APP_ONLY_META)
def app_cancel_jobs(job_id: str = "") -> mcp_types.CallToolResult:
    """App-only tool: cancel one running job or all running jobs from the dashboard UI."""
    if job_id.strip():
        res = _JOB_MANAGER.cancel_job(job_id)
    else:
        res = _JOB_MANAGER.cancel_all_running()
    state = _build_dashboard_state()
    return _app_result("ok", {"ok": bool(res.get("ok")), "result": res, "state": state})


@mcp.tool(meta=_APP_ONLY_META)
def app_unlock_pool(engine: str) -> mcp_types.CallToolResult:
    """App-only tool: clear temporarily_exhausted lock for an account pool from the dashboard UI."""
    if not engine.strip():
        return _app_result("engine 不能为空", {"ok": False, "error": "engine 不能为空"}, is_error=True)
    cfg = load_config()
    ledger = QuotaLedger(cfg.quota_path)
    updated = ledger.clear_exhausted(engine)
    if updated is None:
        return _app_result(
            f"账户池 `{engine}` 尚未登记",
            {"ok": False, "error": f"账户池 `{engine}` 尚未登记"},
            is_error=True,
        )
    state = _build_dashboard_state()
    return _app_result("ok", {"ok": True, "updated": updated, "state": state})


def main() -> None:
    """Run local-cli-bridge over stdio transport."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
