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
from .stats import StatsRecorder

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
    """调用配置的只读扫描引擎（默认豆包 CLI，可在配置中替换为其他 CLI）低成本扫描全库或长文档，并将摘要写入交接单模块一。"""
    workspace = validate_workspace(workspace_dir)
    cfg = load_config(workspace)
    recorder = StatsRecorder(cfg.stats_path)
    started = time.monotonic()

    ok, result, unexpected_changes, actual_engine = invoke_scan_engine(workspace, task, model, cfg)
    duration_ms = int((time.monotonic() - started) * 1000)

    recorder.record(
        tool="scan_with_doubao",
        engine=actual_engine,
        tier="scan",
        ok=ok,
        duration_ms=duration_ms,
        fallback_count=0,
        reason="ok" if ok else "failed",
        output_chars=len(result) if ok else 0,
    )

    engine_tag = f" | 引擎: {actual_engine}" if actual_engine != "doubao" else ""

    if not ok:
        warning = ""
        if unexpected_changes:
            warning = "\n[警告：只读扫描期间工作区出现意外文件变化]\n" + "\n".join(
                f"- `{line}`" for line in unexpected_changes
            )
        return f"[scan_with_doubao 失败{engine_tag}]\n{result}{warning}"

    warning_prefix = ""
    if unexpected_changes:
        changed = ", ".join(unexpected_changes)
        warning_prefix = f"[警告：只读扫描期间检测到工作区变化: {changed}]\n\n"

    if write_handoff:
        saved_path = update_handoff_section(
            workspace,
            1,
            result,
            append=append,
            handoff_path=handoff_path,
            default_rel=cfg.handoff_path,
        )
        return f"[scan_with_doubao 成功{engine_tag} | 已写入 {saved_path} 模块一]\n\n{warning_prefix}{result}"
    return f"[scan_with_doubao 成功{engine_tag}]\n\n{warning_prefix}{result}"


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
    """显式调用腾讯 WorkBuddy CLI 执行编码、重构或报告任务，并记录到交接单模块三。"""
    workspace = validate_workspace(workspace_dir)
    cfg = load_config(workspace)
    recorder = StatsRecorder(cfg.stats_path)
    started = time.monotonic()

    ok, result, reason = invoke_workbuddy(workspace, task, model, permission_mode, cfg)
    duration_ms = int((time.monotonic() - started) * 1000)

    recorder.record(
        tool="execute_with_workbuddy",
        engine="workbuddy",
        tier="direct",
        ok=ok,
        duration_ms=duration_ms,
        fallback_count=0,
        reason=reason,
        output_chars=len(result) if ok else 0,
    )

    if not ok:
        return f"[execute_with_workbuddy 失败]\n{result}"

    if write_handoff:
        saved_path = update_handoff_section(
            workspace,
            3,
            f"**执行引擎**: WorkBuddy CLI (`codebuddy`)\n\n{result}",
            append=append,
            handoff_path=handoff_path,
            default_rel=cfg.handoff_path,
        )
        return f"[execute_with_workbuddy 成功 | 已写入 {saved_path} 模块三]\n\n{result}"
    return f"[execute_with_workbuddy 成功]\n\n{result}"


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
    """按配置接力链（默认 Qoder -> WorkBuddy -> Gemini API）执行编码任务，含脏工作区熔断保护。"""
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
    duration_ms = int((time.monotonic() - started) * 1000)

    recorder.record(
        tool="execute_with_qoder",
        engine=relay.engine,
        tier=relay.tier,
        ok=relay.ok,
        duration_ms=duration_ms,
        fallback_count=relay.fallback_count,
        reason=relay.reason,
        output_chars=relay.output_chars,
    )
    return relay.message


@mcp.tool()
def get_bridge_stats(limit: int = 100) -> str:
    """汇总近期桥接调用次数、各引擎命中分布、降级频率与平均耗时。"""
    cfg = load_config()
    summary = StatsRecorder(cfg.stats_path).summarize(limit=limit)
    return json.dumps(summary, ensure_ascii=False, indent=2)


def main() -> None:
    """Run local-cli-bridge over stdio transport."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
