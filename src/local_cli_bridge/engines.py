"""CLI engine adapters, health probing, context injection, and relay orchestration."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import urllib.error
import urllib.request

from . import __version__
from .config import (
    BridgeConfig,
    CustomEngineConfig,
    is_api_key_configured,
    resolve_cli,
)
from .handoff import (
    extract_candidate_files_from_handoff,
    resolve_handoff_path,
    update_handoff_section,
)
from .runner import (
    diff_git_snapshots,
    get_git_status_snapshot,
    looks_like_auth_or_quota_error,
    run_cli_subprocess,
    truncate_output,
)

_TOKEN_REDACT_PATTERN = re.compile(
    r"(?i)(token|secret|key|bearer|cookie|session)([\"'=:\s]+)([^\s\"',;]{6,})"
)
_MAX_SINGLE_CONTEXT_CHARS = 4000
_MAX_TOTAL_CONTEXT_CHARS = 16000


def validate_workspace(workspace_dir: str) -> Path:
    """Validate and resolve workspace directory path."""
    path = Path(workspace_dir).expanduser().resolve()
    if not path.is_dir():
        raise ValueError(f"工作区目录不存在: {workspace_dir}")
    return path


def _sanitize_probe_text(text: str, limit: int = 200) -> str:
    """Redact potential token values and truncate probe output."""
    redacted = _TOKEN_REDACT_PATTERN.sub(r"\1\2***", (text or "").strip())
    single_line = " | ".join(line.strip() for line in redacted.splitlines() if line.strip())
    if len(single_line) <= limit:
        return single_line
    return f"{single_line[:limit]}..."


def _run_probe_cmd(exe: str, args: list[str], timeout_sec: int) -> dict[str, object]:
    """Run a lightweight read-only CLI probe command."""
    ok, code, stdout, stderr = run_cli_subprocess(
        [exe, *args],
        cwd=Path(exe).resolve().parent,
        stdin_text="",
        timeout_sec=timeout_sec,
    )
    summary = _sanitize_probe_text(stdout or stderr)
    return {
        "ok": ok,
        "exit_code": code,
        "summary": summary,
    }


def probe_cli_health(cfg: BridgeConfig, deep: bool = False) -> dict[str, object]:
    """Inspect CLI availability, config status, and optional deep version/auth probes."""
    doubao_path = resolve_cli(["doubao"])
    qoder_path = resolve_cli(["qoderclicn", "qodercn", "qodercli", "qoder"])
    workbuddy_path = resolve_cli(["codebuddy", "cbc"])

    clis: dict[str, dict[str, object]] = {
        "doubao": {"available": bool(doubao_path), "path": doubao_path},
        "qoder": {"available": bool(qoder_path), "path": qoder_path},
        "workbuddy": {"available": bool(workbuddy_path), "path": workbuddy_path},
    }

    if deep:
        if doubao_path:
            clis["doubao"]["version"] = _run_probe_cmd(
                doubao_path, ["--version"], cfg.health_probe_timeout_sec
            )
            clis["doubao"]["auth_status"] = _run_probe_cmd(
                doubao_path, ["auth", "status"], cfg.health_probe_timeout_sec
            )
        if qoder_path:
            clis["qoder"]["version"] = _run_probe_cmd(
                qoder_path, ["--version"], cfg.health_probe_timeout_sec
            )
        if workbuddy_path:
            clis["workbuddy"]["version"] = _run_probe_cmd(
                workbuddy_path, ["--version"], cfg.health_probe_timeout_sec
            )

    custom_status: dict[str, dict[str, object]] = {}
    for name, spec in cfg.custom_engines.items():
        resolved = resolve_cli(list(spec.executables))
        custom_status[name] = {
            "available": bool(resolved),
            "path": resolved,
            "model": spec.model,
        }

    return {
        "server": "local-cli-bridge",
        "version": __version__,
        "config_source": cfg.config_source,
        "clis": clis,
        "custom_engines": custom_status,
        "gemini_api_key_configured": is_api_key_configured(cfg.gemini_api_key),
        "scan_engine": cfg.scan_engine,
        "relay_chain": list(cfg.relay_chain),
        "models": {
            "doubao_model": cfg.doubao_model,
            "qoder_model": cfg.qoder_model,
            "workbuddy_model": cfg.workbuddy_model,
            "workbuddy_permission_mode": cfg.workbuddy_permission_mode,
            "gemini_fallback_model": cfg.gemini_fallback_model,
        },
    }


def _build_scan_prompt(task: str) -> str:
    """Build the shared read-only codebase/document scan prompt."""
    return (
        "你是代码库与长文档前端初筛助手（只读检索，不要修改任何代码或文件）。\n"
        "请基于当前工作区完成以下初筛任务，并严格输出：\n"
        "1. 精确文件路径与关键行号（如 `path/to/file.py:12-48`）；\n"
        "2. 300 字以内的核心逻辑摘要与结构结论。\n\n"
        f"任务描述：\n{task.strip()}"
    )


def invoke_doubao(
    workspace: Path,
    task: str,
    model: str,
    cfg: BridgeConfig,
) -> tuple[bool, str, list[str]]:
    """Run Doubao CLI in headless scan mode and monitor unexpected workspace changes."""
    exe = resolve_cli(["doubao"])
    if not exe:
        return (
            False,
            "未找到 `doubao` CLI，请确认已全局安装 `@bytedance/doubao-cli` 且在 PATH 中。",
            [],
        )

    selected_model = model.strip() or cfg.doubao_model
    prompt = _build_scan_prompt(task)

    cmd = [exe, "-C", str(workspace), "-p", "-", "--permission-mode", "ask_risky"]
    if selected_model:
        cmd.extend(["--model", selected_model])

    git_before = get_git_status_snapshot(workspace)
    ok, code, stdout, stderr = run_cli_subprocess(cmd, workspace, prompt, cfg.doubao_timeout_sec)
    git_after = get_git_status_snapshot(workspace)
    unexpected_changes = diff_git_snapshots(git_before, git_after)

    if not ok:
        detail = stderr or stdout or f"退出码 {code}"
        return (
            False,
            f"豆包 CLI 执行失败（退出码 {code}）: {truncate_output(detail, 4000)}",
            unexpected_changes,
        )
    return True, truncate_output(stdout or stderr), unexpected_changes


def invoke_scan_engine(
    workspace: Path,
    task: str,
    model: str,
    cfg: BridgeConfig,
) -> tuple[bool, str, list[str], str]:
    """Dispatch read-only scan to the configured scan engine (`doubao` or custom engine)."""
    engine_name = cfg.scan_engine.strip() or "doubao"
    if engine_name == "doubao":
        ok, result, unexpected = invoke_doubao(workspace, task, model, cfg)
        return ok, result, unexpected, "doubao"

    if engine_name in cfg.custom_engines:
        prompt = _build_scan_prompt(task)
        git_before = get_git_status_snapshot(workspace)
        ok, result, _reason = invoke_custom_engine(engine_name, workspace, prompt, model, cfg)
        git_after = get_git_status_snapshot(workspace)
        unexpected = diff_git_snapshots(git_before, git_after)
        return ok, result, unexpected, engine_name

    return (
        False,
        f"未定义的扫描引擎 `{engine_name}`，请使用 `doubao` 或在 `custom_engines` 中声明。",
        [],
        engine_name,
    )


def invoke_qoder(
    workspace: Path,
    task: str,
    model: str,
    cfg: BridgeConfig,
) -> tuple[bool, str, str]:
    """Run Qoder CLI in non-interactive mode. Returns (ok, output_or_err, reason_tag)."""
    exe = resolve_cli(["qoderclicn", "qodercn", "qodercli", "qoder"])
    if not exe:
        return False, "未检测到 `qoderclicn` / `qodercn` / `qodercli` / `qoder` 可执行文件", "missing_cli"

    selected_model = model.strip() or cfg.qoder_model
    cmd = [
        exe,
        "-p",
        "-w",
        str(workspace),
        "--permission-mode",
        "accept_edits",
        "--no-session-persistence",
    ]
    if selected_model:
        cmd.extend(["-m", selected_model])

    ok, code, stdout, stderr = run_cli_subprocess(cmd, workspace, task.strip(), cfg.coding_cli_timeout_sec)
    if not ok:
        detail = stderr or stdout or f"退出码 {code}"
        reason = "auth_or_quota" if looks_like_auth_or_quota_error(stdout, stderr) else f"exit_{code}"
        return False, f"Qoder CLI 失败（{detail}）", reason

    output = stdout or stderr
    if not output:
        return False, "Qoder CLI 返回空输出", "empty_output"
    return True, truncate_output(output), "ok"


def invoke_workbuddy(
    workspace: Path,
    task: str,
    model: str,
    permission_mode: str,
    cfg: BridgeConfig,
) -> tuple[bool, str, str]:
    """Run WorkBuddy (codebuddy/cbc) CLI in non-interactive mode."""
    exe = resolve_cli(["codebuddy", "cbc"])
    if not exe:
        return False, "未检测到 `codebuddy` / `cbc` 可执行文件", "missing_cli"

    selected_model = model.strip() or cfg.workbuddy_model
    selected_perm = permission_mode.strip() or cfg.workbuddy_permission_mode

    cmd = [exe, "-p", "-y", "--permission-mode", selected_perm]
    if cfg.workbuddy_no_session_persistence:
        cmd.append("--no-session-persistence")
    if selected_model:
        cmd.extend(["--model", selected_model])

    ok, code, stdout, stderr = run_cli_subprocess(cmd, workspace, task.strip(), cfg.coding_cli_timeout_sec)
    if not ok:
        detail = stderr or stdout or f"退出码 {code}"
        reason = "auth_or_quota" if looks_like_auth_or_quota_error(stdout, stderr) else f"exit_{code}"
        return False, f"WorkBuddy CLI 失败（{detail}）", reason

    output = stdout or stderr
    if not output:
        return False, "WorkBuddy CLI 返回空输出", "empty_output"
    return True, truncate_output(output), "ok"


def _expand_custom_args(spec: CustomEngineConfig, workspace: Path, selected_model: str) -> list[str]:
    """Expand `{workspace}` and `{model}` placeholders in custom engine args."""
    expanded: list[str] = []
    skip_next = False
    args_list = list(spec.args)

    for idx, token in enumerate(args_list):
        if skip_next:
            skip_next = False
            continue
        if token in {"-m", "--model"} and idx + 1 < len(args_list) and args_list[idx + 1] == "{model}":
            if not selected_model:
                skip_next = True
                continue
        if token == "{model}" and not selected_model:
            continue
        expanded.append(
            token.replace("{workspace}", str(workspace)).replace("{model}", selected_model)
        )
    return expanded


def invoke_custom_engine(
    name: str,
    workspace: Path,
    task: str,
    model: str,
    cfg: BridgeConfig,
) -> tuple[bool, str, str]:
    """Invoke a user-defined CLI engine configured under `custom_engines`."""
    spec = cfg.custom_engines.get(name)
    if spec is None:
        return False, f"未定义自定义引擎: {name}", "unknown_engine"

    exe = resolve_cli(list(spec.executables))
    if not exe:
        return False, f"未检测到自定义引擎 `{name}` 可执行文件: {', '.join(spec.executables)}", "missing_cli"

    selected_model = model.strip() or spec.model
    cmd = [exe, *_expand_custom_args(spec, workspace, selected_model)]
    ok, code, stdout, stderr = run_cli_subprocess(cmd, workspace, task.strip(), spec.timeout_sec)
    if not ok:
        detail = stderr or stdout or f"退出码 {code}"
        reason = "auth_or_quota" if looks_like_auth_or_quota_error(stdout, stderr) else f"exit_{code}"
        return False, f"自定义引擎 `{name}` 失败（{detail}）", reason

    output = stdout or stderr
    if not output:
        return False, f"自定义引擎 `{name}` 返回空输出", "empty_output"
    return True, truncate_output(output), "ok"


def _collect_source_context(
    workspace: Path,
    context_files: list[str] | None,
    handoff_path: str,
    default_handoff_rel: str,
) -> str:
    """Collect bounded UTF-8 source snippets from explicit or HANDOFF-referenced files."""
    workspace_resolved = workspace.resolve()
    candidate_paths: list[Path] = []

    if context_files:
        seen: set[Path] = set()
        for raw in context_files:
            cleaned = str(raw).strip()
            if not cleaned:
                continue
            p = Path(cleaned).expanduser()
            resolved = p.resolve() if p.is_absolute() else (workspace_resolved / p).resolve()
            try:
                resolved.relative_to(workspace_resolved)
            except ValueError:
                continue
            if resolved.is_file() and resolved not in seen:
                seen.add(resolved)
                candidate_paths.append(resolved)
    else:
        candidate_paths = extract_candidate_files_from_handoff(
            workspace_resolved,
            max_files=3,
            handoff_path=handoff_path,
            default_rel=default_handoff_rel,
        )

    if not candidate_paths:
        return ""

    blocks: list[str] = []
    remaining = _MAX_TOTAL_CONTEXT_CHARS
    for path in candidate_paths:
        if remaining <= 0:
            break
        try:
            rel_path = path.relative_to(workspace_resolved).as_posix()
            raw_text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        cap = min(_MAX_SINGLE_CONTEXT_CHARS, remaining)
        snippet = raw_text[:cap]
        if len(raw_text) > cap:
            snippet += "\n... [文件内容已截断] ..."
        blocks.append(f"### `{rel_path}`\n```\n{snippet}\n```")
        remaining -= len(snippet)

    return "\n\n".join(blocks)


def invoke_gemini_fallback(
    workspace: Path,
    task: str,
    cfg: BridgeConfig,
    context_files: list[str] | None = None,
    handoff_path: str = "",
) -> tuple[bool, str]:
    """Fallback to Gemini REST API via stdlib urllib with HANDOFF and source context."""
    api_key = cfg.gemini_api_key.strip()
    if not is_api_key_configured(api_key):
        return False, "GEMINI_API_KEY 未配置或仍为占位文本，无法启用 API 兜底。"

    model_name = cfg.gemini_fallback_model.strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"

    handoff_context = ""
    try:
        handoff_file = resolve_handoff_path(
            workspace, handoff_path=handoff_path, default_rel=cfg.handoff_path
        )
        if handoff_file.is_file():
            handoff_context = handoff_file.read_text(encoding="utf-8", errors="replace")[:6000]
    except ValueError:
        handoff_context = ""

    source_context = _collect_source_context(
        workspace,
        context_files=context_files,
        handoff_path=handoff_path,
        default_handoff_rel=cfg.handoff_path,
    )

    prompt = (
        "当前本地编码 CLI 均已触发降级，你作为 API 兜底引擎，请根据以下任务要求"
        "输出精确的代码修改方案（统一 diff 补丁或完整目标文件内容）及自测命令，供主大脑核查落盘。\n\n"
        f"工作区路径: {workspace}\n\n"
        f"任务说明:\n{task.strip()}\n"
    )
    if handoff_context:
        prompt += f"\n当前交接单上下文:\n{handoff_context}\n"
    if source_context:
        prompt += f"\n核心源码上下文:\n{source_context}\n"

    payload = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2},
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=cfg.gemini_api_timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        candidates = data.get("candidates") or []
        parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
        text = "\n".join(p.get("text", "") for p in parts if p.get("text")).strip()
        if not text:
            return False, f"Gemini API 返回内容为空: {truncate_output(raw, 2000)}"
        return True, truncate_output(text)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        return False, f"Gemini API HTTP {exc.code}: {truncate_output(err_body, 2000)}"
    except Exception as exc:  # noqa: BLE001
        return False, f"Gemini API 请求异常: {exc}"


@dataclass(frozen=True)
class RelayResult:
    """Structured result from executing a configurable relay chain."""

    ok: bool
    message: str
    engine: str
    tier: str
    fallback_count: int
    reason: str
    output_chars: int


def _engine_display_name(engine_key: str, cfg: BridgeConfig) -> str:
    if engine_key == "qoder":
        return "Qoder CLI"
    if engine_key == "workbuddy":
        return "WorkBuddy CLI"
    if engine_key == "gemini_api":
        return f"Gemini API ({cfg.gemini_fallback_model})"
    return f"Custom CLI ({engine_key})"


def run_relay_execution(
    workspace: Path,
    task: str,
    cfg: BridgeConfig,
    primary_model: str = "",
    write_handoff: bool = True,
    append: bool = False,
    handoff_path: str = "",
    context_files: list[str] | None = None,
    allow_dirty_fallback: bool = False,
) -> RelayResult:
    """Execute tasks across the configured relay chain with dirty-workspace protection."""
    fallback_notes: list[str] = []
    chain = list(cfg.relay_chain)

    for idx, engine_key in enumerate(chain):
        tier_label = f"Tier {idx + 1}"
        display_name = _engine_display_name(engine_key, cfg)
        is_first = idx == 0

        if engine_key == "gemini_api":
            ok, out = invoke_gemini_fallback(
                workspace,
                task,
                cfg,
                context_files=context_files,
                handoff_path=handoff_path,
            )
            if ok:
                trace = "\n".join(f"- {n}" for n in fallback_notes)
                header = f"[实际执行层级: {tier_label} - {display_name}，请主大脑核查补丁并落盘]"
                if write_handoff:
                    handoff_body = f"**执行引擎**: {tier_label} - {display_name}\n\n"
                    if trace:
                        handoff_body += f"{trace}\n\n"
                    handoff_body += out
                    saved_path = update_handoff_section(
                        workspace,
                        3,
                        handoff_body,
                        append=append,
                        handoff_path=handoff_path,
                        default_rel=cfg.handoff_path,
                    )
                    header += f" | 已写入 {saved_path} 模块三"
                msg = f"{header}\n{trace}\n\n{out}" if trace else f"{header}\n\n{out}"
                return RelayResult(
                    ok=True,
                    message=msg,
                    engine=engine_key,
                    tier=tier_label,
                    fallback_count=idx,
                    reason="ok",
                    output_chars=len(out),
                )
            fallback_notes.append(f"{tier_label} ({display_name}) 失败原因: {out}")
            continue

        git_before = get_git_status_snapshot(workspace)
        model_arg = primary_model if is_first else ""

        if engine_key == "qoder":
            ok, out, reason = invoke_qoder(workspace, task, model_arg, cfg)
        elif engine_key == "workbuddy":
            ok, out, reason = invoke_workbuddy(workspace, task, model_arg, "", cfg)
        elif engine_key in cfg.custom_engines:
            ok, out, reason = invoke_custom_engine(engine_key, workspace, task, model_arg, cfg)
        else:
            ok, out, reason = False, f"接力链包含未知引擎 `{engine_key}`", "unknown_engine"

        if ok:
            trace = "\n".join(f"- {n}" for n in fallback_notes)
            suffix = " 自动接力" if idx > 0 else ""
            header = f"[实际执行层级: {tier_label} - {display_name}{suffix}]"
            if write_handoff:
                handoff_body = f"**执行引擎**: {tier_label} - {display_name}{suffix}\n\n"
                if trace:
                    handoff_body += f"{trace}\n\n"
                handoff_body += out
                saved_path = update_handoff_section(
                    workspace,
                    3,
                    handoff_body,
                    append=append,
                    handoff_path=handoff_path,
                    default_rel=cfg.handoff_path,
                )
                header += f" | 已写入 {saved_path} 模块三"
            msg = f"{header}\n{trace}\n\n{out}" if trace else f"{header}\n\n{out}"
            return RelayResult(
                ok=True,
                message=msg,
                engine=engine_key,
                tier=tier_label,
                fallback_count=idx,
                reason="ok",
                output_chars=len(out),
            )

        git_after = get_git_status_snapshot(workspace)
        dirty_diff = diff_git_snapshots(git_before, git_after)
        fallback_notes.append(f"{tier_label} ({display_name}) 降级原因: {out}")

        if dirty_diff and reason not in ("missing_cli", "auth_or_quota") and not allow_dirty_fallback:
            trace = "\n".join(f"- {n}" for n in fallback_notes)
            dirty_list = "\n".join(f"  - `{line}`" for line in dirty_diff)
            msg = (
                f"[自动接力已熔断：检测到 {tier_label} ({display_name}) 失败前已修改工作区文件]\n"
                f"为避免下一级引擎在半成品改动上叠加冲突，已停止继续自动接力（如需强制接力可传 `allow_dirty_fallback=True`）。\n\n"
                f"失败摘要:\n{trace}\n\n"
                f"新增/变化的工作区文件:\n{dirty_list}"
            )
            return RelayResult(
                ok=False,
                message=msg,
                engine=engine_key,
                tier=tier_label,
                fallback_count=idx,
                reason="dirty_workspace_abort",
                output_chars=0,
            )

    full_trace = "\n".join(f"- {n}" for n in fallback_notes)
    return RelayResult(
        ok=False,
        message=f"[execute_with_qoder 接力链均失败]\n{full_trace}",
        engine="none",
        tier="none",
        fallback_count=len(chain),
        reason="all_failed",
        output_chars=0,
    )
