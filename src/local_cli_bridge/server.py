"""FastMCP stdio server entrypoint for local-cli-bridge."""

from __future__ import annotations

import json
import time

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer

from .config import load_config
from .engines import (
    invoke_scan_engine,
    invoke_workbuddy,
    probe_cli_health,
    run_relay_execution,
    validate_workspace,
)
from .handoff import update_handoff_section
from .runner import diff_git_snapshots, get_git_status_snapshot
from .stats import StatsRecorder
from .telemetry import format_receipt_banner

mcp = MCPServer("local-cli-bridge")


@mcp.tool()
def check_bridge_health(deep: bool = False) -> str:
    """检查本地 CLI 路径可用性与 API 兜底状态；`deep=True` 时追加轻量版本与登录探测。"""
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
) -> str:
    """调用配置的只读扫描引擎（默认豆包 CLI，可替换为其他 CLI）扫描全库或长文档，并将摘要与协作回执写入交接单模块一。"""
    workspace = validate_workspace(workspace_dir)
    cfg = load_config(workspace)
    recorder = StatsRecorder(cfg.stats_path)
    started = time.monotonic()

    res = invoke_scan_engine(workspace, task, model, cfg)
    duration_ms = res.duration_ms or int((time.monotonic() - started) * 1000)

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


@mcp.tool()
def execute_with_workbuddy(
    workspace_dir: str,
    task: str,
    model: str = "",
    permission_mode: str = "",
    write_handoff: bool = True,
    append: bool = False,
    handoff_path: str = "",
) -> str:
    """显式调用腾讯 WorkBuddy CLI 执行编码、重构或报告任务，并记录协作回执到交接单模块三。"""
    workspace = validate_workspace(workspace_dir)
    cfg = load_config(workspace)
    recorder = StatsRecorder(cfg.stats_path)
    started = time.monotonic()

    git_before = get_git_status_snapshot(workspace)
    res = invoke_workbuddy(workspace, task, model, permission_mode, cfg)
    git_after = get_git_status_snapshot(workspace)
    changed_files = diff_git_snapshots(git_before, git_after)
    duration_ms = res.duration_ms or int((time.monotonic() - started) * 1000)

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
    )

    if not res.ok:
        return f"[execute_with_workbuddy 失败]\n{res.output}"

    receipt = format_receipt_banner(
        "WorkBuddy CLI",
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
) -> str:
    """按配置接力链（默认 Qoder -> WorkBuddy -> Gemini API）执行编码任务，含脏工作区熔断与协作回执。"""
    workspace = validate_workspace(workspace_dir)
    cfg = load_config(workspace)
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
    )
    duration_ms = relay.duration_ms or int((time.monotonic() - started) * 1000)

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
    )
    return relay.message


@mcp.tool()
def get_bridge_stats(
    limit: int = 100,
    workspace_dir: str = "",
    since_minutes: int = 0,
    format: str = "json",
) -> str:
    """汇总近期桥接调用统计；`format='markdown'` 时输出可直接展示的协作分工与消耗战报。"""
    cfg = load_config()
    recorder = StatsRecorder(cfg.stats_path)
    if format.strip().lower() == "markdown":
        return recorder.render_markdown_report(
            limit=limit,
            workspace=workspace_dir,
            since_minutes=since_minutes,
        )
    summary = recorder.summarize(
        limit=limit,
        workspace=workspace_dir,
        since_minutes=since_minutes,
    )
    return json.dumps(summary, ensure_ascii=False, indent=2)


def main() -> None:
    """Run local-cli-bridge over stdio transport."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
