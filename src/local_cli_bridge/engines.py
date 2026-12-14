"""CLI engine adapters, health probing, context injection, and relay orchestration."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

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
from .quota import QuotaLedger
from .runner import (
    diff_git_snapshots,
    get_git_status_snapshot,
    looks_like_auth_error,
    looks_like_quota_exhausted,
    run_cli_subprocess,
    truncate_output,
)
from .stats import current_session_id
from .telemetry import (
    UsageMetrics,
    compute_deduction_amount,
    enrich_estimated_credits,
    format_receipt_banner,
    parse_cli_json_output,
    parse_gemini_usage,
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


def _probe_doubao_models(exe: str, cfg: BridgeConfig) -> dict[str, object]:
    """Probe available Doubao models via `doubao model list --json`."""
    ok, code, stdout, stderr = run_cli_subprocess(
        [exe, "model", "list", "--json"],
        cwd=Path(exe).resolve().parent,
        stdin_text="",
        timeout_sec=cfg.health_probe_timeout_sec,
    )
    if not ok:
        return {"ok": False, "exit_code": code, "available_models_count": 0}
    raw = stdout or stderr
    model_ids: set[str] = set()
    for line in reversed(raw.splitlines()):
        cleaned = line.strip()
        if not (cleaned.startswith("{") and cleaned.endswith("}")):
            continue
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            continue
        result = parsed.get("result")
        if isinstance(result, dict) and isinstance(result.get("models"), list):
            for entry in result["models"]:
                if isinstance(entry, dict) and entry.get("id"):
                    model_ids.add(str(entry["id"]).strip())
            break
    return {
        "ok": bool(model_ids),
        "available_models_count": len(model_ids),
        "configured_scan_model_available": cfg.doubao_model in model_ids if model_ids else None,
        "configured_code_model_available": cfg.doubao_code_model in model_ids if model_ids else None,
    }


def _probe_qoder_models(exe: str, cfg: BridgeConfig) -> dict[str, object]:
    """Probe available Qoder models via `qoderclicn --list-models`."""
    ok, code, stdout, stderr = run_cli_subprocess(
        [exe, "--list-models"],
        cwd=Path(exe).resolve().parent,
        stdin_text="",
        timeout_sec=cfg.health_probe_timeout_sec,
    )
    if not ok:
        return {"ok": False, "exit_code": code, "available_models_count": 0}
    lines = [
        line.strip()
        for line in (stdout or stderr).splitlines()
        if line.strip() and line.strip().upper() != "MODEL"
    ]
    return {
        "ok": bool(lines),
        "available_models_count": len(lines),
        "configured_model_available": cfg.qoder_model in lines if lines else None,
    }


def probe_cli_health(cfg: BridgeConfig, deep: bool = False) -> dict[str, object]:
    """Inspect CLI availability, quota ledger, config status, and optional deep probes."""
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
            clis["doubao"]["models_probe"] = _probe_doubao_models(doubao_path, cfg)
        if qoder_path:
            clis["qoder"]["version"] = _run_probe_cmd(
                qoder_path, ["--version"], cfg.health_probe_timeout_sec
            )
            clis["qoder"]["models_probe"] = _probe_qoder_models(qoder_path, cfg)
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
        "quota_ledger": QuotaLedger(cfg.quota_path).snapshot(),
        "models": {
            "doubao_model": cfg.doubao_model,
            "doubao_scan_effort": cfg.doubao_scan_effort,
            "doubao_code_model": cfg.doubao_code_model,
            "doubao_code_effort": cfg.doubao_code_effort,
            "doubao_code_permission_mode": cfg.doubao_code_permission_mode,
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
        "严禁遍历 `build/`、`.dart_tool/`、`node_modules/`、`.git/`、`target/`、`dist/`、`__pycache__/` 等构建与缓存目录；"
        "优先定向定位核心文件，控制扫描范围避免超时。\n"
        "请基于当前工作区完成以下初筛任务，并严格输出：\n"
        "1. 精确文件路径与关键行号（如 `path/to/file.py:12-48`）；\n"
        "2. 300 字以内的核心逻辑摘要与结构结论。\n\n"
        f"任务描述：\n{task.strip()}"
    )


def _classify_failure_reason(code: int, stdout: str, stderr: str) -> str:
    """Classify non-zero CLI exit; timeouts never fall through to quota-exhaustion detection."""
    if code == -1:
        return "timeout"
    if looks_like_quota_exhausted(stdout, stderr):
        return "quota_exhausted"
    if looks_like_auth_error(stdout, stderr):
        return "auth_error"
    return f"exit_{code}"


@dataclass(frozen=True)
class EngineInvocationResult:
    """Normalized execution result from any scan, CLI, or API engine."""

    ok: bool
    output: str
    reason: str
    engine: str = ""
    model: str = ""
    usage: UsageMetrics = field(default_factory=UsageMetrics)
    changed_files: list[str] = field(default_factory=list)
    duration_ms: int = 0


def _finalize_cli_output(
    raw_output: str,
    engine: str,
    model: str,
    cfg: BridgeConfig,
    parse_json: bool = True,
) -> tuple[str, UsageMetrics]:
    """Parse JSON stdout if enabled, apply credit multiplier, and truncate text."""
    if parse_json:
        text, usage = parse_cli_json_output(raw_output)
    else:
        text, usage = raw_output, UsageMetrics()
    enriched = enrich_estimated_credits(usage, engine, model, cfg.credit_multipliers)
    return truncate_output(text), enriched


def _parse_partial_usage(
    raw_output: str,
    engine: str,
    model: str,
    cfg: BridgeConfig,
) -> UsageMetrics:
    """Best-effort usage extraction from partial CLI stdout on failed or timed-out runs."""
    if not (raw_output or "").strip() or not cfg.json_output_mode:
        return UsageMetrics()
    _, usage = parse_cli_json_output(raw_output)
    return enrich_estimated_credits(usage, engine, model, cfg.credit_multipliers)


def invoke_doubao(
    workspace: Path,
    task: str,
    model: str,
    cfg: BridgeConfig,
) -> EngineInvocationResult:
    """Run Doubao CLI in headless scan mode and monitor unexpected workspace changes."""
    started = time.monotonic()
    selected_model = model.strip() or cfg.doubao_model
    exe = resolve_cli(["doubao"])
    if not exe:
        return EngineInvocationResult(
            ok=False,
            output="未找到 `doubao` CLI，请确认已全局安装 `@bytedance/doubao-cli` 且在 PATH 中。",
            reason="missing_cli",
            engine="doubao",
            model=selected_model,
        )

    prompt = _build_scan_prompt(task)
    cmd = [exe, "-C", str(workspace), "-p", "-", "--permission-mode", "ask_risky"]
    if cfg.doubao_scan_effort:
        cmd.extend(["--effort", cfg.doubao_scan_effort])
    if cfg.json_output_mode:
        cmd.extend(["--output-format", "json"])
    if selected_model:
        cmd.extend(["--model", selected_model])

    git_before = get_git_status_snapshot(workspace)
    ok, code, stdout, stderr = run_cli_subprocess(cmd, workspace, prompt, cfg.doubao_timeout_sec)
    git_after = get_git_status_snapshot(workspace)
    unexpected_changes = diff_git_snapshots(git_before, git_after)
    duration_ms = int((time.monotonic() - started) * 1000)

    if not ok:
        detail = stderr or stdout or f"退出码 {code}"
        partial_usage = _parse_partial_usage(stdout, "doubao", selected_model, cfg)
        return EngineInvocationResult(
            ok=False,
            output=f"豆包 CLI 执行失败（退出码 {code}）: {truncate_output(detail, 4000)}",
            reason=_classify_failure_reason(code, stdout, stderr),
            engine="doubao",
            model=selected_model,
            usage=partial_usage,
            changed_files=unexpected_changes,
            duration_ms=duration_ms,
        )

    raw_output = stdout or stderr
    final_text, usage = _finalize_cli_output(
        raw_output, "doubao", selected_model, cfg, parse_json=cfg.json_output_mode
    )
    return EngineInvocationResult(
        ok=True,
        output=final_text,
        reason="ok",
        engine="doubao",
        model=selected_model,
        usage=usage,
        changed_files=unexpected_changes,
        duration_ms=duration_ms,
    )


def invoke_doubao_code(
    workspace: Path,
    task: str,
    model: str,
    effort: str,
    cfg: BridgeConfig,
) -> EngineInvocationResult:
    """Run Doubao CLI in coding mode (`--permission-mode always_allow`, default `--effort max`)."""
    started = time.monotonic()
    selected_model = model.strip() or cfg.doubao_code_model
    selected_effort = effort.strip() or cfg.doubao_code_effort
    exe = resolve_cli(["doubao"])
    if not exe:
        return EngineInvocationResult(
            ok=False,
            output="未找到 `doubao` CLI，请确认已全局安装 `@bytedance/doubao-cli` 且在 PATH 中。",
            reason="missing_cli",
            engine="doubao_code",
            model=selected_model,
        )

    cmd = [
        exe,
        "-C",
        str(workspace),
        "-p",
        "-",
        "--permission-mode",
        cfg.doubao_code_permission_mode,
    ]
    if selected_effort:
        cmd.extend(["--effort", selected_effort])
    if cfg.json_output_mode:
        cmd.extend(["--output-format", "json"])
    if selected_model:
        cmd.extend(["--model", selected_model])

    ok, code, stdout, stderr = run_cli_subprocess(
        cmd, workspace, task.strip(), cfg.coding_cli_timeout_sec
    )
    duration_ms = int((time.monotonic() - started) * 1000)

    if not ok:
        detail = stderr or stdout or f"退出码 {code}"
        reason = _classify_failure_reason(code, stdout, stderr)
        partial_usage = _parse_partial_usage(stdout, "doubao_code", selected_model, cfg)
        return EngineInvocationResult(
            ok=False,
            output=f"Doubao Code CLI 失败（{detail}）",
            reason=reason,
            engine="doubao_code",
            model=selected_model,
            usage=partial_usage,
            duration_ms=duration_ms,
        )

    raw_output = stdout or stderr
    if not raw_output:
        return EngineInvocationResult(
            ok=False,
            output="Doubao Code CLI 返回空输出",
            reason="empty_output",
            engine="doubao_code",
            model=selected_model,
            duration_ms=duration_ms,
        )

    final_text, usage = _finalize_cli_output(
        raw_output, "doubao_code", selected_model, cfg, parse_json=cfg.json_output_mode
    )
    return EngineInvocationResult(
        ok=True,
        output=final_text,
        reason="ok",
        engine="doubao_code",
        model=selected_model,
        usage=usage,
        duration_ms=duration_ms,
    )


def invoke_scan_engine(
    workspace: Path,
    task: str,
    model: str,
    cfg: BridgeConfig,
) -> EngineInvocationResult:
    """Dispatch read-only scan to the configured scan engine (`doubao` or custom engine)."""
    engine_name = cfg.scan_engine.strip() or "doubao"
    if engine_name == "doubao":
        return invoke_doubao(workspace, task, model, cfg)

    if engine_name in cfg.custom_engines:
        prompt = _build_scan_prompt(task)
        git_before = get_git_status_snapshot(workspace)
        res = invoke_custom_engine(engine_name, workspace, prompt, model, cfg)
        git_after = get_git_status_snapshot(workspace)
        unexpected = diff_git_snapshots(git_before, git_after)
        return EngineInvocationResult(
            ok=res.ok,
            output=res.output,
            reason=res.reason,
            engine=engine_name,
            model=res.model,
            usage=res.usage,
            changed_files=unexpected,
            duration_ms=res.duration_ms,
        )

    return EngineInvocationResult(
        ok=False,
        output=f"未定义的扫描引擎 `{engine_name}`，请使用 `doubao` 或在 `custom_engines` 中声明。",
        reason="unknown_engine",
        engine=engine_name,
    )


def invoke_qoder(
    workspace: Path,
    task: str,
    model: str,
    cfg: BridgeConfig,
) -> EngineInvocationResult:
    """Run Qoder CLI in non-interactive mode."""
    started = time.monotonic()
    selected_model = model.strip() or cfg.qoder_model
    exe = resolve_cli(["qoderclicn", "qodercn", "qodercli", "qoder"])
    if not exe:
        return EngineInvocationResult(
            ok=False,
            output="未检测到 `qoderclicn` / `qodercn` / `qodercli` / `qoder` 可执行文件",
            reason="missing_cli",
            engine="qoder",
            model=selected_model,
        )

    cmd = [
        exe,
        "-p",
        "-w",
        str(workspace),
        "--permission-mode",
        "accept_edits",
        "--no-session-persistence",
    ]
    if cfg.json_output_mode:
        cmd.extend(["-o", "json"])
    if selected_model:
        cmd.extend(["-m", selected_model])

    ok, code, stdout, stderr = run_cli_subprocess(cmd, workspace, task.strip(), cfg.coding_cli_timeout_sec)
    duration_ms = int((time.monotonic() - started) * 1000)

    if not ok:
        detail = stderr or stdout or f"退出码 {code}"
        reason = _classify_failure_reason(code, stdout, stderr)
        partial_usage = _parse_partial_usage(stdout, "qoder", selected_model, cfg)
        return EngineInvocationResult(
            ok=False,
            output=f"Qoder CLI 失败（{detail}）",
            reason=reason,
            engine="qoder",
            model=selected_model,
            usage=partial_usage,
            duration_ms=duration_ms,
        )

    raw_output = stdout or stderr
    if not raw_output:
        return EngineInvocationResult(
            ok=False,
            output="Qoder CLI 返回空输出",
            reason="empty_output",
            engine="qoder",
            model=selected_model,
            duration_ms=duration_ms,
        )

    final_text, usage = _finalize_cli_output(
        raw_output, "qoder", selected_model, cfg, parse_json=cfg.json_output_mode
    )
    return EngineInvocationResult(
        ok=True,
        output=final_text,
        reason="ok",
        engine="qoder",
        model=selected_model,
        usage=usage,
        duration_ms=duration_ms,
    )


def invoke_workbuddy(
    workspace: Path,
    task: str,
    model: str,
    permission_mode: str,
    cfg: BridgeConfig,
) -> EngineInvocationResult:
    """Run WorkBuddy (codebuddy/cbc) CLI in non-interactive mode."""
    started = time.monotonic()
    selected_model = model.strip() or cfg.workbuddy_model
    exe = resolve_cli(["codebuddy", "cbc"])
    if not exe:
        return EngineInvocationResult(
            ok=False,
            output="未检测到 `codebuddy` / `cbc` 可执行文件",
            reason="missing_cli",
            engine="workbuddy",
            model=selected_model,
        )

    selected_perm = permission_mode.strip() or cfg.workbuddy_permission_mode
    cmd = [exe, "-p", "-y", "--permission-mode", selected_perm]
    if cfg.json_output_mode:
        cmd.extend(["--output-format", "json"])
    if cfg.workbuddy_no_session_persistence:
        cmd.append("--no-session-persistence")
    if selected_model:
        cmd.extend(["--model", selected_model])

    ok, code, stdout, stderr = run_cli_subprocess(cmd, workspace, task.strip(), cfg.coding_cli_timeout_sec)
    duration_ms = int((time.monotonic() - started) * 1000)

    if not ok:
        detail = stderr or stdout or f"退出码 {code}"
        reason = _classify_failure_reason(code, stdout, stderr)
        partial_usage = _parse_partial_usage(stdout, "workbuddy", selected_model, cfg)
        return EngineInvocationResult(
            ok=False,
            output=f"WorkBuddy CLI 失败（{detail}）",
            reason=reason,
            engine="workbuddy",
            model=selected_model,
            usage=partial_usage,
            duration_ms=duration_ms,
        )

    raw_output = stdout or stderr
    if not raw_output:
        return EngineInvocationResult(
            ok=False,
            output="WorkBuddy CLI 返回空输出",
            reason="empty_output",
            engine="workbuddy",
            model=selected_model,
            duration_ms=duration_ms,
        )

    final_text, usage = _finalize_cli_output(
        raw_output, "workbuddy", selected_model, cfg, parse_json=cfg.json_output_mode
    )
    return EngineInvocationResult(
        ok=True,
        output=final_text,
        reason="ok",
        engine="workbuddy",
        model=selected_model,
        usage=usage,
        duration_ms=duration_ms,
    )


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
) -> EngineInvocationResult:
    """Invoke a user-defined CLI engine configured under `custom_engines`."""
    started = time.monotonic()
    spec = cfg.custom_engines.get(name)
    if spec is None:
        return EngineInvocationResult(
            ok=False, output=f"未定义自定义引擎: {name}", reason="unknown_engine", engine=name
        )

    selected_model = model.strip() or spec.model
    exe = resolve_cli(list(spec.executables))
    if not exe:
        return EngineInvocationResult(
            ok=False,
            output=f"未检测到自定义引擎 `{name}` 可执行文件: {', '.join(spec.executables)}",
            reason="missing_cli",
            engine=name,
            model=selected_model,
        )

    cmd = [exe, *_expand_custom_args(spec, workspace, selected_model)]
    ok, code, stdout, stderr = run_cli_subprocess(cmd, workspace, task.strip(), spec.timeout_sec)
    duration_ms = int((time.monotonic() - started) * 1000)

    if not ok:
        detail = stderr or stdout or f"退出码 {code}"
        reason = _classify_failure_reason(code, stdout, stderr)
        partial_usage = _parse_partial_usage(stdout, name, selected_model, cfg)
        return EngineInvocationResult(
            ok=False,
            output=f"自定义引擎 `{name}` 失败（{detail}）",
            reason=reason,
            engine=name,
            model=selected_model,
            usage=partial_usage,
            duration_ms=duration_ms,
        )

    raw_output = stdout or stderr
    if not raw_output:
        return EngineInvocationResult(
            ok=False,
            output=f"自定义引擎 `{name}` 返回空输出",
            reason="empty_output",
            engine=name,
            model=selected_model,
            duration_ms=duration_ms,
        )

    final_text, usage = _finalize_cli_output(raw_output, name, selected_model, cfg, parse_json=True)
    return EngineInvocationResult(
        ok=True,
        output=final_text,
        reason="ok",
        engine=name,
        model=selected_model,
        usage=usage,
        duration_ms=duration_ms,
    )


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
) -> EngineInvocationResult:
    """Fallback to Gemini REST API via stdlib urllib with HANDOFF and source context."""
    started = time.monotonic()
    model_name = cfg.gemini_fallback_model.strip()
    api_key = cfg.gemini_api_key.strip()
    if not is_api_key_configured(api_key):
        return EngineInvocationResult(
            ok=False,
            output="GEMINI_API_KEY 未配置或仍为占位文本，无法启用 API 兜底。",
            reason="missing_api_key",
            engine="gemini_api",
            model=model_name,
        )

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
        duration_ms = int((time.monotonic() - started) * 1000)
        data = json.loads(raw)
        candidates = data.get("candidates") or []
        parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
        text = "\n".join(p.get("text", "") for p in parts if p.get("text")).strip()
        if not text:
            return EngineInvocationResult(
                ok=False,
                output=f"Gemini API 返回内容为空: {truncate_output(raw, 2000)}",
                reason="empty_output",
                engine="gemini_api",
                model=model_name,
                duration_ms=duration_ms,
            )
        usage = enrich_estimated_credits(
            parse_gemini_usage(data), "gemini_api", model_name, cfg.credit_multipliers
        )
        return EngineInvocationResult(
            ok=True,
            output=truncate_output(text),
            reason="ok",
            engine="gemini_api",
            model=model_name,
            usage=usage,
            duration_ms=duration_ms,
        )
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        return EngineInvocationResult(
            ok=False,
            output=f"Gemini API HTTP {exc.code}: {truncate_output(err_body, 2000)}",
            reason=f"http_{exc.code}",
            engine="gemini_api",
            model=model_name,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    except Exception as exc:  # noqa: BLE001
        return EngineInvocationResult(
            ok=False,
            output=f"Gemini API 请求异常: {exc}",
            reason="request_error",
            engine="gemini_api",
            model=model_name,
            duration_ms=int((time.monotonic() - started) * 1000),
        )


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
    model: str = ""
    duration_ms: int = 0
    usage: UsageMetrics = field(default_factory=UsageMetrics)
    changed_files: list[str] = field(default_factory=list)
    fallback_trace: list[str] = field(default_factory=list)
    deducted_credits: float = 0.0
    deduct_source: str = "none"
    event_id: str = ""
    attempts: list[dict[str, Any]] = field(default_factory=list)


def _engine_display_name(engine_key: str, cfg: BridgeConfig) -> str:
    if engine_key == "doubao_code":
        return f"Doubao Code CLI ({cfg.doubao_code_effort})"
    if engine_key == "qoder":
        return "Qoder CLI"
    if engine_key == "workbuddy":
        return "WorkBuddy CLI"
    if engine_key == "gemini_api":
        return f"Gemini API ({cfg.gemini_fallback_model})"
    return f"Custom CLI ({engine_key})"


def _deduct_ledger_for_result(
    ledger: QuotaLedger,
    engine: str,
    res: EngineInvocationResult,
    event_id: str = "",
    session_id: str = "",
) -> tuple[float, str]:
    """Deduct spent credits from the quota ledger for succeeded, failed, or timed-out calls."""
    if not res.ok and res.reason in ("quota_exhausted", "auth_or_quota"):
        ledger.mark_exhausted(engine, reason=res.reason)
        return 0.0, "none"
    if not res.ok and res.reason == "auth_error":
        return 0.0, "none"

    learned = ledger.get_learned_rates(engine)
    amount, source = compute_deduction_amount(
        usage=res.usage,
        engine=engine,
        model=res.model,
        duration_ms=res.duration_ms,
        ok=res.ok,
        reason=res.reason,
        learned_rates=learned,
    )
    if amount <= 0:
        return 0.0, "none"

    usage_sample = {
        "duration_ms": res.duration_ms,
        "total_tokens": res.usage.total_tokens,
        "tool_calls_count": res.usage.tool_calls_count,
    }
    ledger.deduct(
        engine,
        amount,
        source=source,
        event_id=event_id,
        session_id=session_id,
        usage_sample=usage_sample,
    )
    return amount, source


def select_smart_relay_chain(
    cfg: BridgeConfig,
    ledger: QuotaLedger,
    workload: str = "auto",
    difficulty: str = "normal",
    preferred_engine: str = "",
) -> tuple[list[str], str]:
    """Choose and reorder relay engines based on workload, difficulty, and quota health."""
    configured = list(cfg.relay_chain)
    wl = (workload or "auto").strip().lower()
    diff = (difficulty or "normal").strip().lower()
    pref = (preferred_engine or "").strip()

    def _merge_baseline(priority_core: list[str]) -> list[str]:
        extras = [e for e in configured if e not in priority_core and e != "gemini_api"]
        tail = ["gemini_api"] if ("gemini_api" in configured or "gemini_api" in priority_core) else []
        return [*priority_core, *extras, *tail]

    if pref:
        baseline = [pref, *[e for e in configured if e != pref]]
        base_reason = f"显式指定优先引擎 `{pref}`"
    elif diff == "hard":
        baseline = _merge_baseline(["qoder", "doubao_code", "workbuddy"])
        base_reason = "高难度任务优先启用精锐 Qoder"
    elif wl == "large":
        baseline = _merge_baseline(["doubao_code", "workbuddy", "qoder"])
        base_reason = "大工程量任务优先使用豆包主力池"
    elif wl in ("small", "medium"):
        baseline = _merge_baseline(["workbuddy", "doubao_code", "qoder"])
        base_reason = "中小工作量优先使用高响应 WorkBuddy"
    else:
        baseline = list(configured)
        base_reason = ""

    non_api = [e for e in baseline if e != "gemini_api"]
    api_tail = [e for e in baseline if e == "gemini_api"]

    healthy_bucket: list[str] = []
    low_bucket: list[str] = []
    critical_bucket: list[str] = []
    demoted_notes: list[str] = []

    for engine in non_api:
        status = ledger.get_status(engine)
        if status in ("critical", "exhausted"):
            critical_bucket.append(engine)
            demoted_notes.append(f"`{engine}` 处于 {status}")
        elif status == "low":
            if diff == "hard" and engine == "qoder":
                healthy_bucket.append(engine)
            else:
                low_bucket.append(engine)
                demoted_notes.append(f"`{engine}` 余额偏低")
        else:
            healthy_bucket.append(engine)

    final_chain = [*healthy_bucket, *low_bucket, *critical_bucket, *api_tail]
    reasons: list[str] = []
    if base_reason:
        reasons.append(base_reason)
    if final_chain != baseline and demoted_notes:
        reasons.append("因 " + "、".join(demoted_notes) + "，已动态调整顺位")
    return final_chain, "；".join(reasons)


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
    workload: str = "auto",
    difficulty: str = "normal",
    preferred_engine: str = "",
) -> RelayResult:
    """Execute tasks across a smart quota-aware relay chain with dirty-workspace protection."""
    relay_started = time.monotonic()
    ledger = QuotaLedger(cfg.quota_path)
    ledger.reconcile_from_stats(cfg.stats_path)
    chain, routing_reason = select_smart_relay_chain(
        cfg,
        ledger,
        workload=workload,
        difficulty=difficulty,
        preferred_engine=preferred_engine,
    )
    fallback_notes: list[str] = []
    attempts: list[dict[str, Any]] = []
    sid = current_session_id()
    routing_banner = f"[智能路由: {routing_reason} | 顺位: {' -> '.join(chain)}]" if routing_reason else ""

    for idx, engine_key in enumerate(chain):
        tier_label = f"Tier {idx + 1}"
        display_name = _engine_display_name(engine_key, cfg)
        is_first = idx == 0
        attempt_event_id = uuid.uuid4().hex[:16]

        if engine_key == "gemini_api":
            res = invoke_gemini_fallback(
                workspace,
                task,
                cfg,
                context_files=context_files,
                handoff_path=handoff_path,
            )
            deducted, deduct_source = _deduct_ledger_for_result(
                ledger, engine_key, res, event_id=attempt_event_id, session_id=sid
            )
            if res.ok:
                trace = "\n".join(f"- {n}" for n in fallback_notes)
                receipt = format_receipt_banner(
                    f"{tier_label} {display_name}",
                    "",
                    res.duration_ms,
                    res.usage,
                    changed_files=[],
                    fallback_count=idx,
                )
                header = f"[实际执行层级: {tier_label} - {display_name}，请主大脑核查补丁并落盘]"
                if write_handoff:
                    handoff_body = f"{receipt}\n\n**执行引擎**: {tier_label} - {display_name}\n\n"
                    if trace:
                        handoff_body += f"{trace}\n\n"
                    handoff_body += res.output
                    saved_path = update_handoff_section(
                        workspace,
                        3,
                        handoff_body,
                        append=append,
                        handoff_path=handoff_path,
                        default_rel=cfg.handoff_path,
                    )
                    header += f" | 已写入 {saved_path} 模块三"
                msg_parts = [p for p in (receipt, routing_banner, header, trace) if p]
                msg = "\n".join(msg_parts) + f"\n\n{res.output}"
                return RelayResult(
                    ok=True,
                    message=msg,
                    engine=engine_key,
                    tier=tier_label,
                    fallback_count=idx,
                    reason="ok",
                    output_chars=len(res.output),
                    model=res.model,
                    duration_ms=res.duration_ms,
                    usage=res.usage,
                    changed_files=[],
                    fallback_trace=list(fallback_notes),
                    deducted_credits=deducted,
                    deduct_source=deduct_source,
                    event_id=attempt_event_id,
                    attempts=attempts,
                )
            attempts.append(
                {
                    "event_id": attempt_event_id,
                    "engine": engine_key,
                    "tier": tier_label,
                    "ok": False,
                    "duration_ms": res.duration_ms,
                    "reason": res.reason,
                    "model": res.model,
                    "usage": res.usage,
                    "changed_files": [],
                    "deducted_credits": deducted,
                    "deduct_source": deduct_source,
                    "fallback_count": idx,
                }
            )
            fallback_notes.append(f"{tier_label} ({display_name}) 失败原因: {res.output}")
            continue

        git_before = get_git_status_snapshot(workspace)
        model_arg = primary_model if is_first else ""

        if engine_key == "doubao_code":
            res = invoke_doubao_code(workspace, task, model_arg, "", cfg)
        elif engine_key == "qoder":
            res = invoke_qoder(workspace, task, model_arg, cfg)
        elif engine_key == "workbuddy":
            res = invoke_workbuddy(workspace, task, model_arg, "", cfg)
        elif engine_key in cfg.custom_engines:
            res = invoke_custom_engine(engine_key, workspace, task, model_arg, cfg)
        else:
            res = EngineInvocationResult(
                ok=False,
                output=f"接力链包含未知引擎 `{engine_key}`",
                reason="unknown_engine",
                engine=engine_key,
            )

        deducted, deduct_source = _deduct_ledger_for_result(
            ledger, engine_key, res, event_id=attempt_event_id, session_id=sid
        )
        git_after = get_git_status_snapshot(workspace)
        git_diff = diff_git_snapshots(git_before, git_after)

        if res.ok:
            trace = "\n".join(f"- {n}" for n in fallback_notes)
            suffix = " 自动接力" if idx > 0 else ""
            receipt = format_receipt_banner(
                f"{tier_label} {display_name}{suffix}",
                res.model,
                res.duration_ms,
                res.usage,
                changed_files=git_diff,
                fallback_count=idx,
            )
            header = f"[实际执行层级: {tier_label} - {display_name}{suffix}]"
            if write_handoff:
                handoff_body = f"{receipt}\n\n**执行引擎**: {tier_label} - {display_name}{suffix}\n\n"
                if trace:
                    handoff_body += f"{trace}\n\n"
                handoff_body += res.output
                saved_path = update_handoff_section(
                    workspace,
                    3,
                    handoff_body,
                    append=append,
                    handoff_path=handoff_path,
                    default_rel=cfg.handoff_path,
                )
                header += f" | 已写入 {saved_path} 模块三"
            msg_parts = [p for p in (receipt, routing_banner, header, trace) if p]
            msg = "\n".join(msg_parts) + f"\n\n{res.output}"
            return RelayResult(
                ok=True,
                message=msg,
                engine=engine_key,
                tier=tier_label,
                fallback_count=idx,
                reason="ok",
                output_chars=len(res.output),
                model=res.model,
                duration_ms=res.duration_ms,
                usage=res.usage,
                changed_files=git_diff,
                fallback_trace=list(fallback_notes),
                deducted_credits=deducted,
                deduct_source=deduct_source,
                event_id=attempt_event_id,
                attempts=attempts,
            )

        fallback_notes.append(f"{tier_label} ({display_name}) 降级原因: {res.output}")

        if (
            git_diff
            and res.reason not in ("missing_cli", "auth_or_quota", "auth_error", "quota_exhausted")
            and not allow_dirty_fallback
        ):
            trace = "\n".join(f"- {n}" for n in fallback_notes)
            dirty_list = "\n".join(f"  - `{line}`" for line in git_diff)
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
                model=res.model,
                duration_ms=int((time.monotonic() - relay_started) * 1000),
                usage=res.usage,
                changed_files=git_diff,
                fallback_trace=list(fallback_notes),
                deducted_credits=deducted,
                deduct_source=deduct_source,
                event_id=attempt_event_id,
                attempts=attempts,
            )

        attempts.append(
            {
                "event_id": attempt_event_id,
                "engine": engine_key,
                "tier": tier_label,
                "ok": False,
                "duration_ms": res.duration_ms,
                "reason": res.reason,
                "model": res.model,
                "usage": res.usage,
                "changed_files": git_diff,
                "deducted_credits": deducted,
                "deduct_source": deduct_source,
                "fallback_count": idx,
            }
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
        duration_ms=int((time.monotonic() - relay_started) * 1000),
        fallback_trace=list(fallback_notes),
        attempts=attempts,
    )
