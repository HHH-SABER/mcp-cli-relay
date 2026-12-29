"""Command line interface for Gemini CLI setup, desktop bundle packing, and plan applying."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .gemini_integration import (
    build_desktop_handoff_bundle,
    build_execution_prompt_from_plan,
    copy_to_clipboard,
    import_desktop_plan_to_handoff,
    read_from_clipboard,
    sync_gemini_cli_config,
)


def _configure_stdio() -> None:
    """Force UTF-8 stdio to avoid Windows GBK console UnicodeEncodeError."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def cmd_setup_gemini(args: argparse.Namespace) -> int:
    result = sync_gemini_cli_config(
        python_exe=args.python,
        gemini_dir=Path(args.gemini_dir).expanduser() if args.gemini_dir else None,
        server_name=args.server_name,
        use_uvx=args.uvx,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        mode = "预演（dry-run，未写入）" if result["dry_run"] else "已写入"
        print(f"[setup-gemini] {mode}")
        print(f"  Gemini 目录:   {result['gemini_dir']}")
        print(f"  settings.json: {result['settings_path']}")
        print(f"  GEMINI.md:     {result['rules_path']}")
        print(f"  MCP 服务名:    {result['server_name']}")
        entry = result["server_entry"]
        print(f"  启动命令:      {entry['command']} {' '.join(entry['args'])}")
    return 0


def cmd_pack_desktop(args: argparse.Namespace) -> int:
    result = build_desktop_handoff_bundle(
        workspace=Path(args.workspace),
        files=list(args.files) if args.files else None,
        task=args.task,
        max_files=args.max_files,
        max_chars_per_file=args.max_chars,
        handoff_path=args.handoff_path,
    )
    bundle = result["bundle"]
    wrote_out = False
    if args.out:
        Path(args.out).expanduser().write_text(bundle, encoding="utf-8")
        wrote_out = True
    if args.copy:
        copy_to_clipboard(bundle)
    if not args.quiet or (not args.copy and not args.out):
        print(bundle)
    summary = (
        f"[pack-desktop] 工作区: {result['workspace']} | "
        f"核心文件 {len(result['included_files'])} 个 | 总字符数 {result['chars']} | "
        f"HANDOFF.md: {'已找到' if result['handoff_found'] else '未找到'}"
    )
    if result["skipped_files"]:
        summary += f" | 跳过 {len(result['skipped_files'])} 个: {', '.join(result['skipped_files'])}"
    if args.copy:
        summary += " | 已复制到剪贴板"
    if wrote_out:
        summary += f" | 已写入 {args.out}"
    # bundle 打印到 stdout 时摘要走 stderr，避免污染管道输出
    print(summary, file=sys.stderr if (not args.quiet and not wrote_out) else sys.stdout)
    return 0


def cmd_apply_plan(args: argparse.Namespace) -> int:
    if not args.file and not args.from_clipboard:
        print("[apply-plan] 错误：必须提供 --file 或 --from-clipboard 之一", file=sys.stderr)
        return 2
    if args.from_clipboard:
        try:
            plan_text = read_from_clipboard()
        except RuntimeError as exc:
            print(f"[apply-plan] 错误：读取剪贴板失败: {exc}", file=sys.stderr)
            return 1
    else:
        plan_file = Path(args.file).expanduser()
        if not plan_file.is_file():
            print(f"[apply-plan] 错误：计划文件不存在: {plan_file}", file=sys.stderr)
            return 1
        plan_text = plan_file.read_text(encoding="utf-8", errors="replace")

    try:
        target = import_desktop_plan_to_handoff(
            workspace=Path(args.workspace),
            plan_text=plan_text,
            append=args.append,
            handoff_path=args.handoff_path,
        )
    except ValueError as exc:
        print(f"[apply-plan] 错误：{exc}", file=sys.stderr)
        return 1
    mode = "追加" if args.append else "覆盖"
    print(f"[apply-plan] 已将桌面端规划{mode}写入模块二: {target}")
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    # 延迟导入，避免无谓导入开销，并便于测试 monkeypatch server.*
    from . import server as bridge_server

    ws = Path(args.workspace)
    result = bridge_server.scan_with_doubao(
        workspace_dir=str(ws),
        task=args.task,
        model=args.model,
        write_handoff=not args.no_handoff,
        handoff_path=args.handoff_path,
        wait_sec=args.timeout,
    )
    print(result)
    if (
        "[scan_with_doubao 失败" in result
        or "[mcp-cli-relay 已暂停]" in result
        or "[mcp-cli-relay 已关闭]" in result
    ):
        return 1
    if args.copy_desktop:
        bundle = build_desktop_handoff_bundle(
            workspace=ws, task=args.task, handoff_path=args.handoff_path
        )
        copy_to_clipboard(bundle["bundle"])
        print("[scan] 已顺便将上下文打包复制到剪贴板，可直接切到 Gemini 桌面端粘贴（Ctrl+V）。")
    return 0


def cmd_run_plan(args: argparse.Namespace) -> int:
    # 延迟导入，避免无谓导入开销，并便于测试 monkeypatch server.*
    from . import server as bridge_server

    ws = Path(args.workspace)
    try:
        prompt = build_execution_prompt_from_plan(
            ws,
            slice_label=args.slice_label,
            extra_instruction=args.note,
            handoff_path=args.handoff_path,
        )
    except ValueError as exc:
        print(f"[run-plan] 错误：{exc}", file=sys.stderr)
        return 1

    if args.dry_run:
        print(f"[run-plan] 目标引擎: {args.engine}")
        print("--- 施工提示词 ---")
        print(prompt)
        return 0

    if args.engine == "workbuddy":
        result = bridge_server.execute_with_workbuddy(
            workspace_dir=str(ws),
            task=prompt,
            write_handoff=not args.no_handoff,
            handoff_path=args.handoff_path,
            wait_sec=args.timeout,
        )
    elif args.engine == "doubao":
        result = bridge_server.execute_with_doubao(
            workspace_dir=str(ws),
            task=prompt,
            write_handoff=not args.no_handoff,
            handoff_path=args.handoff_path,
            wait_sec=args.timeout,
        )
    else:  # auto / qoder
        result = bridge_server.execute_with_qoder(
            workspace_dir=str(ws),
            task=prompt,
            write_handoff=not args.no_handoff,
            handoff_path=args.handoff_path,
            allow_dirty_fallback=args.allow_dirty_fallback,
            workload=args.workload,
            difficulty=args.difficulty,
            preferred_engine="qoder" if args.engine == "qoder" else "",
            wait_sec=args.timeout,
        )
    print(result)
    if (
        "[mcp-cli-relay 已暂停]" in result
        or "[mcp-cli-relay 已关闭]" in result
        or " 失败]" in result
    ):
        return 1
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    # 延迟导入，避免无谓导入开销，并便于测试 monkeypatch server.*
    from . import config as bridge_config, server as bridge_server

    ws = Path(args.workspace)
    result = bridge_server.get_bridge_stats(
        workspace_dir=str(ws),
        since_minutes=args.since_minutes,
        format="json" if args.json else "markdown",
    )
    cfg = bridge_config.load_config(ws)
    if args.json:
        try:
            payload = json.loads(result)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            payload["paused"] = cfg.paused
            payload["auto_hook_enabled"] = cfg.auto_hook_enabled
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(result)
    else:
        print(result)
        paused_state = "已暂停" if cfg.paused else "运行中"
        hook_state = "开启" if cfg.auto_hook_enabled else "关闭"
        print(f"当前开关状态：多模型接力总开关={paused_state} | 首轮自动协作提醒={hook_state}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-cli-bridge-cli",
        description="Gemini CLI 配置同步与桌面端旁路协作包工具",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_setup = subparsers.add_parser("setup-gemini", help="幂等写入 ~/.gemini/settings.json 与 GEMINI.md")
    p_setup.add_argument("--python", default="", help="Python 解释器路径（默认使用当前解释器）")
    p_setup.add_argument("--gemini-dir", default="", help="Gemini 配置目录（默认 ~/.gemini）")
    p_setup.add_argument("--server-name", default="relay", help="mcpServers 中的服务名（默认 relay）")
    p_setup.add_argument("--uvx", action="store_true", help="使用 uvx 启动而非本地 python -m")
    p_setup.add_argument("--dry-run", action="store_true", help="仅预览，不写入文件")
    p_setup.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    p_setup.set_defaults(func=cmd_setup_gemini)

    p_pack = subparsers.add_parser("pack-desktop", help="打包 HANDOFF.md 与核心源码片段供 Gemini 桌面端规划")
    p_pack.add_argument("--workspace", default=".", help="工作区目录（默认当前目录）")
    p_pack.add_argument("--task", default="", help="目标任务描述")
    p_pack.add_argument("--files", nargs="*", default=None, help="核心源码文件列表（缺省从 HANDOFF.md 提取）")
    p_pack.add_argument("--max-files", type=int, default=3, help="最多纳入的核心文件数（默认 3）")
    p_pack.add_argument("--max-chars", type=int, default=12000, help="单文件最大字符数（默认 12000）")
    p_pack.add_argument("--handoff-path", default="", help="HANDOFF 文件相对路径（默认 HANDOFF.md）")
    p_pack.add_argument("--copy", action="store_true", help="打包结果复制到剪贴板")
    p_pack.add_argument("--out", default="", help="打包结果写入的文件路径")
    p_pack.add_argument("--quiet", action="store_true", help="不向标准输出打印 bundle 正文")
    p_pack.set_defaults(func=cmd_pack_desktop)

    p_apply = subparsers.add_parser("apply-plan", help="将桌面端规划写入 HANDOFF.md 模块二")
    p_apply.add_argument("--workspace", default=".", help="工作区目录（默认当前目录）")
    p_apply.add_argument("--file", default="", help="规划文本文件路径（UTF-8）")
    p_apply.add_argument("--from-clipboard", action="store_true", help="从剪贴板读取规划文本")
    p_apply.add_argument("--append", action="store_true", help="追加而非覆盖模块二")
    p_apply.add_argument("--handoff-path", default="", help="HANDOFF 文件相对路径（默认 HANDOFF.md）")
    p_apply.set_defaults(func=cmd_apply_plan)

    p_scan = subparsers.add_parser("scan", help="调用豆包摸底任务并写入 HANDOFF.md 模块一")
    p_scan.add_argument("--workspace", default=".", help="工作区目录（默认当前目录）")
    p_scan.add_argument("--task", required=True, help="摸底任务描述")
    p_scan.add_argument("--model", default="", help="豆包模型名（默认使用配置）")
    p_scan.add_argument("--no-handoff", action="store_true", help="不写入 HANDOFF.md")
    p_scan.add_argument("--handoff-path", default="", help="HANDOFF 文件相对路径（默认 HANDOFF.md）")
    p_scan.add_argument("--timeout", type=float, default=600.0, help="等待超时秒数（默认 600）")
    p_scan.add_argument("--copy-desktop", action="store_true", help="摸底成功后顺便打包上下文并复制到剪贴板")
    p_scan.set_defaults(func=cmd_scan)

    p_run = subparsers.add_parser("run-plan", help="依据 HANDOFF.md 模块二规划执行施工切片")
    p_run.add_argument("--workspace", default=".", help="工作区目录（默认当前目录）")
    p_run.add_argument("--engine", choices=["auto", "workbuddy", "doubao", "qoder"], default="auto", help="执行引擎（默认 auto）")
    p_run.add_argument("--workload", choices=["auto", "small", "large"], default="auto", help="工作量档位（默认 auto）")
    p_run.add_argument("--difficulty", choices=["normal", "hard"], default="normal", help="难度档位（默认 normal）")
    p_run.add_argument("--slice", dest="slice_label", default="", help="仅执行指定切片名称")
    p_run.add_argument("--note", default="", help="补充要求")
    p_run.add_argument("--allow-dirty-fallback", action="store_true", help="允许工作区脏时的降级回退")
    p_run.add_argument("--no-handoff", action="store_true", help="不写入 HANDOFF.md")
    p_run.add_argument("--handoff-path", default="", help="HANDOFF 文件相对路径（默认 HANDOFF.md）")
    p_run.add_argument("--timeout", type=float, default=600.0, help="等待超时秒数（默认 600）")
    p_run.add_argument("--dry-run", action="store_true", help="仅打印目标引擎与施工提示词，不执行")
    p_run.set_defaults(func=cmd_run_plan)

    p_status = subparsers.add_parser("status", help="查看桥接战报与开关状态")
    p_status.add_argument("--workspace", default=".", help="工作区目录（默认当前目录）")
    p_status.add_argument("--since-minutes", type=int, default=60, help="统计时间窗（分钟，默认 60）")
    p_status.add_argument("--json", action="store_true", help="以 JSON 格式输出战报")
    p_status.set_defaults(func=cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
