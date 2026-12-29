"""Gemini CLI integration: rules sync, desktop handoff bundle, plan import, clipboard helpers."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

from .handoff import (
    _atomic_write_text,
    extract_candidate_files_from_handoff,
    resolve_handoff_path,
    update_handoff_section,
)

GEMINI_RULES_START = "<!-- MCP_CLI_RELAY_RULES_START -->"
GEMINI_RULES_END = "<!-- MCP_CLI_RELAY_RULES_END -->"

_HANDOFF_MAX_CHARS = 16000
_CLIPBOARD_TIMEOUT_SEC = 15


def default_gemini_dir() -> Path:
    """Return the default Gemini CLI config directory (~/.gemini)."""
    return Path.home() / ".gemini"


def render_gemini_rules_markdown() -> str:
    """Return Chinese Markdown routing rules for quota-saving multi-model collaboration in Gemini CLI."""
    return """
## MCP CLI Relay 多模型省额度路由规则

1. **一读（摸底）**：需要读取 ≥2 个源码文件或摸底目录时，优先调用 `scan_with_doubao`（自动排除 `build/`、`.dart_tool/`、`node_modules/`），由其生成精简摘要并写入 `HANDOFF.md` 模块一；主大脑不要逐个通读源码。
2. **二划（规划）**：主大脑只读 `HANDOFF.md` 与模块一列出的 1~3 个核心文件完成规划，规划结果写入 `HANDOFF.md` 模块二（架构设计 + 原子切片清单）。
3. **三施工（切片）**：单次切片严格 ≤3 个文件。中小活默认 `execute_with_workbuddy`；大活/批量改动用 `execute_with_doubao` 或 `execute_with_qoder(..., workload="large")`；高难度单点用 `execute_with_qoder(..., difficulty="hard")`。
4. **防超时续等**：工具返回 `[后台任务运行中 | job_id: ...]` 时，严禁主大脑自己重做该任务，必须立即调用 `wait_bridge_job(job_id="...", wait_sec=120)` 续等，直到拿到最终结果。
5. **特例**：单文件 ≤10 行的微调与纯问答可直接完成，不必走多模型切分；学术论文写作与审阅禁用多模型切分。
6. **终端纯文本管理**（Gemini CLI 无图形面板时使用）：查/改额度用 `manage_quota_budget`；开关/暂停/查询多模型状态用 `control_bridge(action="pause"/"resume"/"status", auto_hook_enabled=...)`；体检用 `check_bridge_health`；查看/输出战报用 `get_bridge_stats(workspace_dir=..., since_minutes=60, format="markdown")`。
7. **过程播报与结项战报**：凡是调用过外部桥接工具（scan/execute/wait），最终回复必须附带战报（来自 `get_bridge_stats`），并注明"主大脑自身配额消耗以客户端为准"。
""".strip()


def sync_gemini_cli_config(
    python_exe: str | None = None,
    gemini_dir: Path | None = None,
    server_name: str = "relay",
    use_uvx: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently merge relay MCP server entry into settings.json and rules into GEMINI.md."""
    target_dir = (gemini_dir or default_gemini_dir()).expanduser()
    settings_path = target_dir / "settings.json"
    rules_path = target_dir / "GEMINI.md"
    resolved_python = (python_exe or "").strip() or sys.executable

    if use_uvx:
        server_entry: dict[str, Any] = {
            "command": "uvx",
            "args": ["--from", "git+https://github.com/HHH-SABER/mcp-cli-relay.git", "local-cli-bridge"],
        }
    else:
        server_entry = {"command": resolved_python, "args": ["-m", "local_cli_bridge"]}

    # --- settings.json: idempotent merge, never clobber a broken user file ---
    if settings_path.is_file():
        raw_text = settings_path.read_text(encoding="utf-8")
        try:
            settings = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"settings.json 不是合法 JSON，拒绝覆盖，请先手工修复: {settings_path}") from exc
        if not isinstance(settings, dict):
            raise ValueError(f"settings.json 顶层结构不是 dict，拒绝覆盖: {settings_path}")
        if "mcpServers" in settings and not isinstance(settings["mcpServers"], dict):
            raise ValueError(f"settings.json 的 mcpServers 不是 dict，拒绝覆盖: {settings_path}")
    else:
        settings = {}
    settings.setdefault("mcpServers", {})[server_name] = server_entry
    settings_text = json.dumps(settings, ensure_ascii=False, indent=2) + "\n"

    # --- GEMINI.md: idempotent anchor-block update, keep user custom content ---
    block = f"{GEMINI_RULES_START}\n{render_gemini_rules_markdown().strip()}\n{GEMINI_RULES_END}"
    if rules_path.is_file():
        existing = rules_path.read_text(encoding="utf-8", errors="replace")
        if GEMINI_RULES_START in existing and GEMINI_RULES_END in existing:
            anchor_pattern = re.compile(
                f"{re.escape(GEMINI_RULES_START)}.*?{re.escape(GEMINI_RULES_END)}",
                re.DOTALL,
            )
            new_rules = anchor_pattern.sub(lambda _m: block, existing, count=1)
        else:
            new_rules = existing.rstrip() + "\n\n" + block + "\n"
    else:
        new_rules = block + "\n"

    if not dry_run:
        _atomic_write_text(settings_path, settings_text)
        _atomic_write_text(rules_path, new_rules)

    return {
        "ok": True,
        "dry_run": dry_run,
        "gemini_dir": str(target_dir),
        "settings_path": str(settings_path),
        "rules_path": str(rules_path),
        "server_name": server_name,
        "server_entry": server_entry,
        "settings_preview": settings,
        "rules_preview": new_rules,
    }


def _git_status_summary(ws: Path) -> str:
    """Return short git status text; degrade gracefully for non-git workspaces."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(ws), "status", "--short"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "（非 Git 仓库或无法读取 git status）"
    if proc.returncode != 0:
        return "（非 Git 仓库或无法读取 git status）"
    changed = proc.stdout.strip()
    if not changed:
        return "（工作区干净）"
    return changed


def build_desktop_handoff_bundle(
    workspace: Path,
    files: list[str] | None = None,
    task: str = "",
    max_files: int = 3,
    max_chars_per_file: int = 12000,
    handoff_path: str = "",
    default_rel: str = "HANDOFF.md",
) -> dict[str, Any]:
    """Build a structured Markdown bundle for Gemini desktop-side architecture planning."""
    ws = Path(workspace).expanduser().resolve()
    if not ws.is_dir():
        raise ValueError(f"工作区目录不存在或不是目录: {workspace}")

    handoff_file = resolve_handoff_path(ws, handoff_path=handoff_path, default_rel=default_rel)
    handoff_found = handoff_file.is_file()
    handoff_text = ""
    if handoff_found:
        handoff_text = handoff_file.read_text(encoding="utf-8", errors="replace")
        if len(handoff_text) > _HANDOFF_MAX_CHARS:
            handoff_text = handoff_text[:_HANDOFF_MAX_CHARS] + "\n...（HANDOFF.md 已截断，仅保留前 16000 字符）..."

    git_status = _git_status_summary(ws)

    included_files: list[Path] = []
    skipped_files: list[str] = []
    seen: set[Path] = set()

    if files:
        # 显式传入 files 时逐个校验合法性：越界直接抛错，不存在的记入 skipped_files。
        # 合法文件在 max_files 上限内纳入（自动提取同样遵守该上限），超出上限的记入 skipped_files。
        for raw in files:
            raw_stripped = raw.strip()
            if not raw_stripped:
                continue
            cand = Path(raw_stripped)
            resolved = cand.resolve() if cand.is_absolute() else (ws / cand).resolve()
            try:
                resolved.relative_to(ws)
            except ValueError as exc:
                raise ValueError(f"文件路径超出工作区范围: {raw_stripped}") from exc
            if not resolved.is_file():
                skipped_files.append(raw_stripped)
                continue
            if resolved in seen:
                continue
            if max_files > 0 and len(included_files) >= max_files:
                skipped_files.append(f"{raw_stripped}（超出 max_files={max_files} 上限）")
                continue
            seen.add(resolved)
            included_files.append(resolved)
    else:
        included_files = extract_candidate_files_from_handoff(
            ws, max_files=max_files, handoff_path=handoff_path, default_rel=default_rel
        )

    core_snippets: list[str] = []
    for path in included_files:
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            skipped_files.append(f"{path}（读取失败: {exc}）")
            continue
        marker = ""
        if len(content) > max_chars_per_file:
            content = content[:max_chars_per_file]
            marker = "\n...（已截断，仅保留前 {} 字符）...".format(max_chars_per_file)
        rel_display = path.relative_to(ws).as_posix()
        core_snippets.append(
            f"### 核心文件: `{rel_display}`\n\n```text\n{content}{marker}\n```\n"
        )

    bundle_text = (
        "# Gemini 桌面端旁路架构协作包\n\n"
        f"## 目标任务\n\n{task.strip() or '（未提供任务描述，请依据 HANDOFF.md 推断）'}\n\n"
        f"## 工作区信息\n\n- 工作区: `{ws}`\n- Git 状态:\n\n```text\n{git_status}\n```\n\n"
        f"## HANDOFF.md 内容\n\n{handoff_text.strip() or '（未找到 HANDOFF.md 或内容为空）'}\n\n"
    )
    if core_snippets:
        bundle_text += "## 核心源码片段\n\n" + "\n".join(core_snippets)
    else:
        bundle_text += "## 核心源码片段\n\n（未提取到核心文件）\n"
    bundle_text += (
        "\n## 输出格式要求\n\n"
        "请输出可直接回写到 `HANDOFF.md` 模块二的内容：\n\n"
        "1. 架构设计（修改边界与思路）；\n"
        "2. 每次 ≤3 文件的原子切片清单（按施工顺序排列）；\n"
        "3. 验收命令（可直接执行的测试/构建命令）；\n"
        "4. 风险提示（可能破坏的既有行为与回滚建议）。\n"
    )

    return {
        "workspace": str(ws),
        "included_files": [str(p) for p in included_files],
        "skipped_files": skipped_files,
        "handoff_found": handoff_found,
        "chars": len(bundle_text),
        "bundle": bundle_text,
    }


def import_desktop_plan_to_handoff(
    workspace: Path,
    plan_text: str,
    append: bool = False,
    handoff_path: str = "",
    default_rel: str = "HANDOFF.md",
) -> Path:
    """Write the desktop-side plan into HANDOFF.md module 2 atomically."""
    ws = Path(workspace).expanduser().resolve()
    if not ws.is_dir():
        raise ValueError(f"工作区目录不存在或不是目录: {workspace}")
    if not plan_text.strip():
        raise ValueError("plan_text 为空，拒绝写入 HANDOFF.md 模块二")
    return update_handoff_section(
        ws,
        2,
        plan_text.strip(),
        append=append,
        handoff_path=handoff_path,
        default_rel=default_rel,
    )


def read_handoff_section(
    workspace: Path,
    module_index: int,
    handoff_path: str = "",
    default_rel: str = "HANDOFF.md",
) -> str:
    """Read one module's content between BRIDGE_MODULE_{n}_START/END markers."""
    if module_index not in (1, 2, 3):
        raise ValueError(f"module_index 必须是 1/2/3，收到: {module_index}")
    ws = Path(workspace).expanduser().resolve()
    handoff_file = resolve_handoff_path(ws, handoff_path=handoff_path, default_rel=default_rel)
    if not handoff_file.is_file():
        return ""
    text = handoff_file.read_text(encoding="utf-8", errors="replace")
    pattern = re.compile(
        f"<!-- BRIDGE_MODULE_{module_index}_START -->(.*?)<!-- BRIDGE_MODULE_{module_index}_END -->",
        re.DOTALL,
    )
    match = pattern.search(text)
    if not match:
        return ""
    body = match.group(1)
    # 剥离首行 _更新时间: ..._ 元信息
    lines = body.strip().splitlines()
    if lines and lines[0].lstrip().startswith("_更新时间:"):
        lines = lines[1:]
    body = "\n".join(lines).strip()
    if not body or body.startswith("（待 "):
        return ""
    return body


def build_execution_prompt_from_plan(
    workspace: Path,
    slice_label: str = "",
    extra_instruction: str = "",
    handoff_path: str = "",
    default_rel: str = "HANDOFF.md",
) -> str:
    """Build a structured execution prompt from the plan stored in HANDOFF.md module 2."""
    plan_body = read_handoff_section(
        workspace, 2, handoff_path=handoff_path, default_rel=default_rel
    )
    if not plan_body:
        raise ValueError("HANDOFF.md 模块二尚无可执行规划，请先用 apply-plan 写入桌面端方案。")

    label = slice_label.strip()
    if label:
        scope_line = f"严格只执行下方规划中的【{label}】，不要改动该切片范围之外的文件。"
    else:
        scope_line = "请严格按下方规划执行，单次改动请控制在 ≤3 个文件内。"

    prompt = scope_line + "\n\n## 模块二规划内容\n" + plan_body
    extra = extra_instruction.strip()
    if extra:
        prompt += "\n\n## 补充要求\n" + extra
    prompt += "\n\n完成后请列出变动文件清单，并给出自测或验证命令与输出。"
    return prompt


def copy_to_clipboard(text: str) -> None:
    """Copy text to the system clipboard across Windows/macOS/Linux."""
    if not text:
        raise ValueError("copy_to_clipboard 需要非空文本")
    if os.name == "nt":
        cmd = (
            "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
            "Set-Clipboard -Value ([Console]::In.ReadToEnd())"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=_CLIPBOARD_TIMEOUT_SEC,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Windows 剪贴板写入失败: {proc.stderr.decode('utf-8', errors='replace').strip()}")
        return
    if sys.platform == "darwin":
        proc = subprocess.run(
            ["pbcopy"], input=text.encode("utf-8"), capture_output=True, timeout=_CLIPBOARD_TIMEOUT_SEC
        )
        if proc.returncode != 0:
            raise RuntimeError("macOS 剪贴板写入失败（pbcopy）")
        return
    for candidate in ("wl-copy", "xclip", "xsel"):
        if not _which(candidate):
            continue
        if candidate == "wl-copy":
            cmd: list[str] = ["wl-copy"]
        elif candidate == "xclip":
            cmd = ["xclip", "-selection", "clipboard"]
        else:
            cmd = ["xsel", "--clipboard", "--input"]
        proc = subprocess.run(
            cmd, input=text.encode("utf-8"), capture_output=True, timeout=_CLIPBOARD_TIMEOUT_SEC
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Linux 剪贴板写入失败（{candidate}）")
        return
    raise RuntimeError("Linux 剪贴板不可用：请安装 wl-copy / xclip / xsel 之一")


def read_from_clipboard() -> str:
    """Read text from the system clipboard across Windows/macOS/Linux."""
    if os.name == "nt":
        cmd = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Get-Clipboard -Raw"
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_CLIPBOARD_TIMEOUT_SEC,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Windows 剪贴板读取失败: {proc.stderr.strip()}")
        return proc.stdout
    if sys.platform == "darwin":
        proc = subprocess.run(["pbpaste"], capture_output=True, timeout=_CLIPBOARD_TIMEOUT_SEC)
        if proc.returncode != 0:
            raise RuntimeError("macOS 剪贴板读取失败（pbpaste）")
        return proc.stdout.decode("utf-8", errors="replace")
    for candidate in ("wl-paste", "xclip", "xsel"):
        if not _which(candidate):
            continue
        if candidate == "wl-paste":
            cmd: list[str] = ["wl-paste", "--no-newline"]
        elif candidate == "xclip":
            cmd = ["xclip", "-selection", "clipboard", "-o"]
        else:
            cmd = ["xsel", "--clipboard", "--output"]
        proc = subprocess.run(cmd, capture_output=True, timeout=_CLIPBOARD_TIMEOUT_SEC)
        if proc.returncode != 0:
            raise RuntimeError(f"Linux 剪贴板读取失败（{candidate}）")
        return proc.stdout.decode("utf-8", errors="replace")
    raise RuntimeError("Linux 剪贴板不可用：请安装 wl-paste / xclip / xsel 之一")


def _which(exe: str) -> str | None:
    return shutil.which(exe)
