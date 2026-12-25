"""CLI engine adapters, health probing, context injection, and relay orchestration."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import __version__
from .config import (
    DEFAULT_LOCAL_LLM_BASE_URL,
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
    is_current_task_cancelled,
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
        "paused": cfg.paused,
        "clis": clis,
        "custom_engines": custom_status,
        "local_llm": probe_local_llm(cfg),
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
            "qoder_hard_model": cfg.qoder_hard_model,
            "qoder_hard_effort": cfg.qoder_hard_effort,
            "workbuddy_hard_model": cfg.workbuddy_hard_model,
            "workbuddy_hard_effort": cfg.workbuddy_hard_effort,
            "workbuddy_model": cfg.workbuddy_model,
            "workbuddy_fallback_model": cfg.workbuddy_fallback_model,
            "workbuddy_permission_mode": cfg.workbuddy_permission_mode,
            "local_llm_base_url": _normalize_openai_base_url(cfg.local_llm_base_url),
            "local_llm_model": cfg.local_llm_model,
            "local_llm_scan_model": cfg.local_llm_scan_model,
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


def normalize_difficulty(difficulty: str = "normal") -> str:
    """Normalize difficulty alias into easy / normal / hard."""
    raw = (difficulty or "normal").strip().lower()
    if raw in ("easy", "light", "simple", "low"):
        return "easy"
    if raw in ("hard", "complex", "heavy", "high"):
        return "hard"
    return "normal"


def resolve_model_and_effort(
    engine_key: str,
    cfg: BridgeConfig,
    difficulty: str = "normal",
    explicit_model: str = "",
    explicit_effort: str = "",
) -> tuple[str, str]:
    """Resolve effective (model, reasoning_effort) for an engine based on task difficulty."""
    diff = normalize_difficulty(difficulty)
    model_override = (explicit_model or "").strip()
    effort_override = (explicit_effort or "").strip()

    if engine_key == "workbuddy":
        if diff == "hard":
            return (
                model_override or cfg.workbuddy_hard_model or cfg.workbuddy_model,
                effort_override or cfg.workbuddy_hard_effort,
            )
        if diff == "easy":
            return (
                model_override or cfg.workbuddy_model,
                effort_override or "low",
            )
        return (model_override or cfg.workbuddy_model, effort_override)

    if engine_key == "qoder":
        if diff == "hard":
            return (
                model_override or cfg.qoder_hard_model or cfg.qoder_model,
                effort_override or cfg.qoder_hard_effort,
            )
        if diff == "easy":
            return (
                model_override or cfg.qoder_model,
                effort_override or "low",
            )
        return (model_override or cfg.qoder_model, effort_override)

    if engine_key in ("doubao_code", "doubao"):
        base_model = cfg.doubao_code_model if engine_key == "doubao_code" else cfg.doubao_model
        if diff == "hard":
            return (model_override or base_model, effort_override or cfg.doubao_code_effort)
        if diff == "easy":
            return (model_override or base_model, effort_override or "low")
        base_effort = cfg.doubao_code_effort if engine_key == "doubao_code" else cfg.doubao_scan_effort
        return (model_override or base_model, effort_override or base_effort)

    return (model_override, effort_override)


def _classify_failure_reason(code: int, stdout: str, stderr: str) -> str:
    """Classify non-zero CLI exit; timeouts never fall through to quota-exhaustion detection."""
    if code == -3:
        return "cancelled"
    if code == -1:
        return "timeout"
    if looks_like_quota_exhausted(stdout, stderr):
        return "quota_exhausted"
    if looks_like_auth_error(stdout, stderr):
        return "auth_error"
    return f"exit_{code}"


def _detect_soft_failure(final_text: str, raw_stdout: str) -> str | None:
    """Detect CLI auth/quota/error payloads returned with exit code 0."""
    is_json_error = False
    stripped = (raw_stdout or "").strip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            top = json.loads(stripped)
            items = top if isinstance(top, list) else [top]
            if any(isinstance(item, dict) and item.get("is_error") is True for item in items):
                is_json_error = True
        except json.JSONDecodeError:
            pass
    if not is_json_error:
        for line in stripped.splitlines():
            cleaned = line.strip()
            if not (cleaned.startswith("{") and cleaned.endswith("}")):
                continue
            try:
                parsed = json.loads(cleaned)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and parsed.get("is_error") is True:
                is_json_error = True
                break

    short_text = (final_text or "").strip()
    if short_text and (is_json_error or len(short_text) <= 600):
        if looks_like_auth_error(short_text, ""):
            return "auth_error"
        if looks_like_quota_exhausted(short_text, ""):
            return "quota_exhausted"
    if is_json_error:
        return "cli_error"
    return None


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
    soft_reason = _detect_soft_failure(final_text, raw_output)
    if soft_reason:
        return EngineInvocationResult(
            ok=False,
            output=f"豆包 CLI 返回错误（{soft_reason}）: {truncate_output(final_text, 4000)}",
            reason=soft_reason,
            engine="doubao",
            model=selected_model,
            usage=usage,
            changed_files=unexpected_changes,
            duration_ms=duration_ms,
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
    soft_reason = _detect_soft_failure(final_text, raw_output)
    if soft_reason:
        return EngineInvocationResult(
            ok=False,
            output=f"Doubao Code CLI 返回错误（{soft_reason}）: {truncate_output(final_text, 4000)}",
            reason=soft_reason,
            engine="doubao_code",
            model=selected_model,
            usage=usage,
            duration_ms=duration_ms,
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


def _ordered_auto_scan_candidates(cfg: BridgeConfig, ledger: QuotaLedger) -> list[str]:
    """Order auto scan candidates by local hot-idle preference, relay order, and quota health."""
    local_prefix: list[str] = []
    if cfg.local_llm_base_url.strip() and probe_local_llm_health(cfg).get("state") == "hot_idle":
        local_prefix.append("local_llm")

    base_pool = ["workbuddy", "doubao", "qoder"]
    pool_ordered: list[str] = []
    for item in cfg.relay_chain:
        mapped = "doubao" if item == "doubao_code" else item
        if mapped in base_pool and mapped not in pool_ordered:
            pool_ordered.append(mapped)
    for item in base_pool:
        if item not in pool_ordered:
            pool_ordered.append(item)

    healthy: list[str] = []
    low: list[str] = []
    critical: list[str] = []
    for item in pool_ordered:
        status = ledger.get_status(item)
        if status in ("healthy", "untracked"):
            healthy.append(item)
        elif status == "low":
            low.append(item)
        elif status == "critical":
            critical.append(item)

    ranked = [*local_prefix, *healthy, *low, *critical]
    if not any(item in ranked for item in base_pool):
        ranked = [*local_prefix, *base_pool]

    deduped: list[str] = []
    for item in ranked:
        if item not in deduped:
            deduped.append(item)
    return deduped


def _invoke_readonly_git_scan(
    engine_name: str,
    workspace: Path,
    task: str,
    model: str,
    cfg: BridgeConfig,
) -> EngineInvocationResult:
    """Run WorkBuddy or Qoder in read-only scan mode with git change tracking."""
    prompt = _build_scan_prompt(task)
    git_before = get_git_status_snapshot(workspace)
    if engine_name == "workbuddy":
        res = invoke_workbuddy(workspace, prompt, model, "plan", cfg, read_only=True)
    else:
        res = invoke_qoder(workspace, prompt, model, cfg, read_only=True)
    git_after = get_git_status_snapshot(workspace)
    unexpected = diff_git_snapshots(git_before, git_after)
    return EngineInvocationResult(
        ok=res.ok,
        output=res.output,
        reason=res.reason,
        engine=res.engine or engine_name,
        model=res.model,
        usage=res.usage,
        changed_files=unexpected,
        duration_ms=res.duration_ms,
    )


def invoke_scan_engine(
    workspace: Path,
    task: str,
    model: str,
    cfg: BridgeConfig,
) -> EngineInvocationResult:
    """Dispatch read-only scan to the configured scan engine (`doubao`, `local_llm`, `workbuddy`, `qoder`, `auto`, or custom engine)."""
    engine_name = cfg.scan_engine.strip() or "doubao"
    if engine_name == "doubao":
        return invoke_doubao(workspace, task, model, cfg)

    if engine_name == "local_llm":
        return invoke_local_llm(workspace, task, model, cfg, scan_mode=True)

    if engine_name in ("workbuddy", "qoder"):
        return _invoke_readonly_git_scan(engine_name, workspace, task, model, cfg)

    if engine_name == "auto":
        ledger = QuotaLedger(cfg.quota_path)
        ledger.reconcile_from_stats(cfg.stats_path)
        candidates = _ordered_auto_scan_candidates(cfg, ledger)
        last_res: EngineInvocationResult | None = None
        for candidate in candidates:
            if is_current_task_cancelled():
                return EngineInvocationResult(
                    ok=False,
                    output="已由用户主动停止。",
                    reason="cancelled",
                    engine="auto",
                )
            if candidate == "doubao":
                res = invoke_doubao(workspace, task, model, cfg)
            elif candidate == "local_llm":
                res = invoke_local_llm(workspace, task, model, cfg, scan_mode=True)
            else:
                res = _invoke_readonly_git_scan(candidate, workspace, task, model, cfg)
            last_res = res
            if res.reason == "cancelled":
                return res
            if res.ok:
                return res
            if not res.changed_files and res.reason in (
                "missing_cli",
                "auth_error",
                "auth_or_quota",
                "quota_exhausted",
            ):
                continue
            return res
        if last_res is not None:
            return last_res
        return EngineInvocationResult(
            ok=False,
            output="自动扫描无可用候选引擎。",
            reason="unknown_engine",
            engine="auto",
        )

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
        output=f"未定义的扫描引擎 `{engine_name}`，请使用 `doubao`、`local_llm`、`workbuddy`、`qoder`、`auto` 或在 `custom_engines` 中声明。",
        reason="unknown_engine",
        engine=engine_name,
    )


def invoke_qoder(
    workspace: Path,
    task: str,
    model: str,
    cfg: BridgeConfig,
    reasoning_effort: str = "",
    read_only: bool = False,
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

    if read_only:
        perm_args = [
            "--permission-mode",
            "default",
            "--disallowed-tools",
            "Edit,Write,NotebookEdit",
        ]
    else:
        perm_args = ["--permission-mode", "accept_edits"]
    cmd = [
        exe,
        "-p",
        "-w",
        str(workspace),
        *perm_args,
        "--no-session-persistence",
    ]
    if reasoning_effort.strip():
        cmd.extend(["--reasoning-effort", reasoning_effort.strip()])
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
    soft_reason = _detect_soft_failure(final_text, raw_output)
    if soft_reason:
        return EngineInvocationResult(
            ok=False,
            output=f"Qoder CLI 返回错误（{soft_reason}）: {truncate_output(final_text, 4000)}",
            reason=soft_reason,
            engine="qoder",
            model=selected_model,
            usage=usage,
            duration_ms=duration_ms,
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


_MODEL_UNAVAILABLE_KEYWORDS = (
    "model not found",
    "unknown model",
    "invalid model",
    "unsupported model",
    "model_not_found",
    "does not exist",
    "no access to model",
    "not available",
    "not supported",
    "overloaded",
    "模型不存在",
    "暂不支持",
    "不可用",
    "无权限",
)


def _looks_like_model_unavailable(text: str) -> bool:
    """Return True when error text indicates a missing, unsupported, or overloaded model."""
    lowered = (text or "").lower()
    return any(keyword in lowered for keyword in _MODEL_UNAVAILABLE_KEYWORDS)


def invoke_workbuddy(
    workspace: Path,
    task: str,
    model: str,
    permission_mode: str,
    cfg: BridgeConfig,
    effort: str = "",
    read_only: bool = False,
    _allow_fallback: bool = True,
    _pre_git_snapshot: list[str] | None = None,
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

    if read_only:
        cmd = [
            exe,
            "-p",
            "-y",
            "--permission-mode",
            "plan",
            "--disallowedTools",
            "Edit,Write",
        ]
    else:
        selected_perm = permission_mode.strip() or cfg.workbuddy_permission_mode
        cmd = [exe, "-p", "-y", "--permission-mode", selected_perm]
    if effort.strip():
        cmd.extend(["--effort", effort.strip()])
    if cfg.json_output_mode:
        cmd.extend(["--output-format", "json"])
    if cfg.workbuddy_no_session_persistence:
        cmd.append("--no-session-persistence")
    if selected_model:
        cmd.extend(["--model", selected_model])

    fallback_model = cfg.workbuddy_fallback_model.strip()
    can_fallback = _allow_fallback and bool(fallback_model) and fallback_model != selected_model
    if can_fallback:
        cmd.extend(["--fallback-model", fallback_model])

    git_before = (
        _pre_git_snapshot
        if _pre_git_snapshot is not None
        else (get_git_status_snapshot(workspace) if can_fallback else None)
    )
    ok, code, stdout, stderr = run_cli_subprocess(cmd, workspace, task.strip(), cfg.coding_cli_timeout_sec)
    duration_ms = int((time.monotonic() - started) * 1000)

    result: EngineInvocationResult
    error_text = ""
    if not ok:
        detail = stderr or stdout or f"退出码 {code}"
        reason = _classify_failure_reason(code, stdout, stderr)
        partial_usage = _parse_partial_usage(stdout, "workbuddy", selected_model, cfg)
        error_text = f"{stdout or ''}\n{stderr or ''}\n{detail}"
        result = EngineInvocationResult(
            ok=False,
            output=f"WorkBuddy CLI 失败（{detail}）",
            reason=reason,
            engine="workbuddy",
            model=selected_model,
            usage=partial_usage,
            duration_ms=duration_ms,
        )
    else:
        raw_output = stdout or stderr
        if not raw_output:
            result = EngineInvocationResult(
                ok=False,
                output="WorkBuddy CLI 返回空输出",
                reason="empty_output",
                engine="workbuddy",
                model=selected_model,
                duration_ms=duration_ms,
            )
        else:
            final_text, usage = _finalize_cli_output(
                raw_output, "workbuddy", selected_model, cfg, parse_json=cfg.json_output_mode
            )
            soft_reason = _detect_soft_failure(final_text, raw_output)
            if soft_reason:
                error_text = f"{final_text}\n{raw_output}"
                result = EngineInvocationResult(
                    ok=False,
                    output=f"WorkBuddy CLI 返回错误（{soft_reason}）: {truncate_output(final_text, 4000)}",
                    reason=soft_reason,
                    engine="workbuddy",
                    model=selected_model,
                    usage=usage,
                    duration_ms=duration_ms,
                )
            else:
                return EngineInvocationResult(
                    ok=True,
                    output=final_text,
                    reason="ok",
                    engine="workbuddy",
                    model=selected_model,
                    usage=usage,
                    duration_ms=duration_ms,
                )

    if (
        can_fallback
        and not result.ok
        and result.reason
        not in (
            "missing_cli",
            "auth_error",
            "auth_or_quota",
            "quota_exhausted",
            "timeout",
            "cancelled",
        )
        and _looks_like_model_unavailable(error_text)
        and git_before is not None
        and not diff_git_snapshots(git_before, get_git_status_snapshot(workspace))
    ):
        return invoke_workbuddy(
            workspace,
            task,
            model=fallback_model,
            permission_mode=permission_mode,
            cfg=cfg,
            effort=effort,
            read_only=read_only,
            _allow_fallback=False,
        )
    return result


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
    soft_reason = _detect_soft_failure(final_text, raw_output)
    if soft_reason:
        return EngineInvocationResult(
            ok=False,
            output=f"自定义引擎 `{name}` 返回错误（{soft_reason}）: {truncate_output(final_text, 4000)}",
            reason=soft_reason,
            engine=name,
            model=selected_model,
            usage=usage,
            duration_ms=duration_ms,
        )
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


_SKIP_TREE_DIRS = frozenset(
    {
        ".git",
        ".dart_tool",
        "build",
        "node_modules",
        "target",
        "dist",
        "__pycache__",
        ".venv",
        "venv",
        ".idea",
        ".pytest_cache",
        ".mypy_cache",
    }
)


def _normalize_openai_base_url(base_url: str) -> str:
    """Normalize an OpenAI-compatible local server base URL (e.g. Ollama / LM Studio / llama.cpp)."""
    cleaned = (base_url or "").strip().rstrip("/")
    if not cleaned:
        return DEFAULT_LOCAL_LLM_BASE_URL
    for suffix in ("/chat/completions", "/models"):
        if cleaned.lower().endswith(suffix):
            cleaned = cleaned[: -len(suffix)].rstrip("/")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.path in ("", "/"):
        cleaned = f"{cleaned}/v1"
    return cleaned


def _build_local_llm_headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    key = (api_key or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _parse_openai_usage(api_response_data: dict[str, Any] | None) -> UsageMetrics:
    """Extract token counters from OpenAI-compatible `usage` payload."""
    if not isinstance(api_response_data, dict):
        return UsageMetrics(estimated_credits=0.0, usage_source="none")
    meta = api_response_data.get("usage")
    if not isinstance(meta, dict):
        return UsageMetrics(estimated_credits=0.0, usage_source="none")

    def _int_or_none(val: Any) -> int | None:
        if isinstance(val, bool) or val is None:
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    in_tok = _int_or_none(meta.get("prompt_tokens"))
    out_tok = _int_or_none(meta.get("completion_tokens"))
    total_tok = _int_or_none(meta.get("total_tokens"))
    if total_tok is None and (in_tok is not None or out_tok is not None):
        total_tok = (in_tok or 0) + (out_tok or 0)
    has_any = any(v is not None for v in (in_tok, out_tok, total_tok))
    return UsageMetrics(
        input_tokens=in_tok,
        output_tokens=out_tok,
        total_tokens=total_tok,
        estimated_credits=0.0,
        usage_source="reported" if has_any else "none",
    )


def _collect_workspace_tree(workspace: Path, max_entries: int = 80) -> str:
    """Collect a bounded directory tree snapshot excluding build/cache folders."""
    entries: list[str] = []
    root = workspace.resolve()
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d for d in dirnames if d not in _SKIP_TREE_DIRS and not d.startswith(".git")
            )
            rel_dir = Path(dirpath).relative_to(root)
            prefix = "" if rel_dir == Path(".") else rel_dir.as_posix() + "/"
            for fname in sorted(filenames):
                entries.append(f"{prefix}{fname}")
                if len(entries) >= max_entries:
                    entries.append(f"... (已截断，仅展示前 {max_entries} 个文件)")
                    return "\n".join(entries)
    except OSError:
        return ""
    return "\n".join(entries)


_GATEWAY_VIRTUAL_TIERS = frozenset(
    {
        "qwen4-fast",
        "qwen4-think",
        "qwen4-xhigh",
        "qwen4-uncensored-quick",
        "qwen4-uncensored-think",
        "qwen4-uncensored-xhigh",
        "qwen4-uncensored-fast",
        "strata-fast",
        "strata-think",
        "strata-xhigh",
        "strata-uncensored-quick",
        "strata-uncensored-think",
        "strata-uncensored-xhigh",
        "strata-uncensored-fast",
    }
)


_ACTIVE_BACKEND_TO_TIERS: dict[str, tuple[str, str]] = {
    "qwen4-basalt-official": ("qwen4-fast", "qwen4-think"),
    "qwen4-basalt-uncensored": ("qwen4-uncensored-quick", "qwen4-uncensored-think"),
    "qwen4-swift": ("qwen4-swift", "qwen4-swift"),
    "qwen4-strata-official": ("strata-fast", "strata-think"),
    "qwen4-strata-uncensored": ("strata-uncensored-quick", "strata-uncensored-think"),
    "nano-strata-ultra": ("nano-strata-ultra", "nano-strata-ultra"),
    "nano-basalt": ("nano-basalt", "nano-basalt"),
}
_MODEL_TO_BACKEND_KEY: dict[str, str] = {
    "qwen4-fast": "qwen4-strata-official",
    "qwen4-think": "qwen4-strata-official",
    "qwen4-xhigh": "qwen4-strata-official",
    "qwen4-official": "qwen4-strata-official",
    "qwen4": "qwen4-strata-official",
    "qwen4-basalt-official": "qwen4-basalt-official",
    "basalt-official": "qwen4-basalt-official",
    "qwen4-uncensored-quick": "qwen4-basalt-uncensored",
    "qwen4-uncensored-think": "qwen4-basalt-uncensored",
    "qwen4-uncensored-xhigh": "qwen4-basalt-uncensored",
    "qwen4-uncensored-fast": "qwen4-basalt-uncensored",
    "qwen4-basalt-uncensored": "qwen4-basalt-uncensored",
    "basalt-uncensored": "qwen4-basalt-uncensored",
    "qwen4-uncensored": "qwen4-basalt-uncensored",
    "qwen4-swift": "qwen4-swift",
    "swift": "qwen4-swift",
    "strata-fast": "qwen4-strata-official",
    "strata-think": "qwen4-strata-official",
    "strata-xhigh": "qwen4-strata-official",
    "qwen4-strata-official": "qwen4-strata-official",
    "strata-official": "qwen4-strata-official",
    "strata-uncensored-quick": "qwen4-strata-uncensored",
    "strata-uncensored-think": "qwen4-strata-uncensored",
    "strata-uncensored-xhigh": "qwen4-strata-uncensored",
    "strata-uncensored-fast": "qwen4-strata-uncensored",
    "qwen4-strata-uncensored": "qwen4-strata-uncensored",
    "strata-uncensored": "qwen4-strata-uncensored",
    "nano-strata-ultra": "nano-strata-ultra",
    "nano-ultra": "nano-strata-ultra",
    "nano-basalt": "nano-basalt",
}
_LOCAL_LLM_BUSY_WINDOW_SEC = 10.0


def probe_local_llm_health(cfg: BridgeConfig, base_url: str = "") -> dict[str, Any]:
    """Quickly inspect gateway `/health` to detect cold/hot_idle/hot_busy backend state."""
    resolved_base = _normalize_openai_base_url(base_url or cfg.local_llm_base_url)
    parts = urllib.parse.urlsplit(resolved_base)
    health_url = f"{parts.scheme}://{parts.netloc}/health"
    req = urllib.request.Request(health_url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(data, dict) or "active_backend" not in data:
            return {"reachable": False, "state": "unknown", "health_url": health_url}
        active = str(data.get("active_backend") or "").strip() or None
        last_used_raw = data.get("last_used_seconds_ago")
        last_used = float(last_used_raw) if isinstance(last_used_raw, (int, float)) else None
        if not active:
            state = "cold"
        elif last_used is not None and last_used < _LOCAL_LLM_BUSY_WINDOW_SEC:
            state = "hot_busy"
        else:
            state = "hot_idle"
        rec_fast, rec_think = _ACTIVE_BACKEND_TO_TIERS.get(active or "", ("", ""))
        return {
            "reachable": True,
            "health_url": health_url,
            "state": state,
            "active_backend": active,
            "last_used_seconds_ago": round(last_used, 1) if last_used is not None else None,
            "idle_unload_seconds": data.get("idle_unload_seconds"),
            "recommended_fast_model": rec_fast,
            "recommended_think_model": rec_think,
        }
    except Exception:  # noqa: BLE001
        return {"reachable": False, "state": "unknown", "health_url": health_url}


def probe_local_llm(
    cfg: BridgeConfig,
    base_url: str = "",
    api_key: str = "",
) -> dict[str, Any]:
    """Probe an OpenAI-compatible local LLM server via `GET {base_url}/models`."""
    resolved_base = _normalize_openai_base_url(base_url or cfg.local_llm_base_url)
    resolved_key = api_key if api_key.strip() else cfg.local_llm_api_key
    models_url = f"{resolved_base}/models"
    configured_model = cfg.local_llm_model.strip()

    req = urllib.request.Request(
        models_url,
        method="GET",
        headers=_build_local_llm_headers(resolved_key),
    )
    timeout_sec = max(2, min(int(cfg.health_probe_timeout_sec or 5), 5))
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        model_ids: list[str] = []
        model_details: list[dict[str, Any]] = []
        raw_list = data.get("data") if isinstance(data, dict) else None
        if isinstance(raw_list, list):
            for entry in raw_list:
                if isinstance(entry, dict) and entry.get("id"):
                    mid = str(entry["id"]).strip()
                    if mid and mid not in model_ids:
                        model_ids.append(mid)
                        model_details.append(
                            {
                                "id": mid,
                                "context_length": entry.get("context_length"),
                                "description": str(entry.get("description") or "").strip(),
                                "loaded": entry.get("loaded"),
                            }
                        )
        return {
            "available": True,
            "base_url": resolved_base,
            "endpoint": models_url,
            "configured_model": configured_model,
            "configured_scan_model": cfg.local_llm_scan_model.strip(),
            "models": model_ids,
            "model_details": model_details,
            "available_models_count": len(model_ids),
            "configured_model_available": (
                (configured_model in model_ids) if (model_ids and configured_model) else None
            ),
            "gateway_health": probe_local_llm_health(cfg, base_url=resolved_base),
            "error": "",
        }
    except urllib.error.HTTPError as exc:
        err_body = _sanitize_probe_text(exc.read().decode("utf-8", errors="replace"), 160)
        return {
            "available": False,
            "base_url": resolved_base,
            "endpoint": models_url,
            "configured_model": configured_model,
            "models": [],
            "available_models_count": 0,
            "configured_model_available": False if configured_model else None,
            "error": f"HTTP {exc.code}: {err_body}" if err_body else f"HTTP {exc.code}",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "base_url": resolved_base,
            "endpoint": models_url,
            "configured_model": configured_model,
            "models": [],
            "available_models_count": 0,
            "configured_model_available": False if configured_model else None,
            "error": _sanitize_probe_text(str(exc), 160),
        }


def invoke_local_llm(
    workspace: Path,
    task: str,
    model: str,
    cfg: BridgeConfig,
    context_files: list[str] | None = None,
    handoff_path: str = "",
    scan_mode: bool = False,
) -> EngineInvocationResult:
    """Invoke an OpenAI-compatible local LLM server (Ollama / LM Studio / llama.cpp / vLLM)."""
    started = time.monotonic()
    base_url = _normalize_openai_base_url(cfg.local_llm_base_url)
    explicit_model = model.strip()
    default_model = (
        (cfg.local_llm_scan_model.strip() or cfg.local_llm_model.strip())
        if scan_mode
        else cfg.local_llm_model.strip()
    )
    selected_model = explicit_model or default_model

    if not explicit_model:
        gw = probe_local_llm_health(cfg, base_url=base_url)
        gw_state = gw.get("state")
        active_backend = str(gw.get("active_backend") or "")
        if gw_state == "hot_idle" and active_backend in _ACTIVE_BACKEND_TO_TIERS:
            rec_fast, rec_think = _ACTIVE_BACKEND_TO_TIERS[active_backend]
            selected_model = rec_fast if scan_mode else rec_think
        elif gw_state == "hot_busy" and active_backend:
            target_backend = _MODEL_TO_BACKEND_KEY.get(selected_model, "")
            if target_backend and target_backend != active_backend:
                return EngineInvocationResult(
                    ok=False,
                    output=(
                        f"本地网关当前正忙（活动后端 `{active_backend}`，{gw.get('last_used_seconds_ago')}s 前刚使用），"
                        "为避免打断当前客户端并触发后端重加载，本次已安全跳过。"
                    ),
                    reason="local_llm_busy",
                    engine="local_llm",
                    model=selected_model,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )

    if not selected_model:
        probe = probe_local_llm(cfg, base_url=base_url)
        if probe.get("available") and probe.get("models"):
            selected_model = str(probe["models"][0]).strip()
        elif not probe.get("available"):
            return EngineInvocationResult(
                ok=False,
                output=(
                    f"无法连接本地模型服务 `{base_url}`（{probe.get('error') or '连接失败'}）。"
                    "请先启动 Ollama / LM Studio / llama.cpp / vLLM，或在控制台「路由与配置」中核对地址。"
                ),
                reason="request_error",
                engine="local_llm",
                model="",
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        else:
            return EngineInvocationResult(
                ok=False,
                output=(
                    f"本地模型服务 `{base_url}` 已连通，但未检测到已加载模型且未配置 `local_llm_model`。"
                    "例如 Ollama 可先执行 `ollama pull <模型名>`，或在控制台「路由与配置」中指定模型名称。"
                ),
                reason="missing_model",
                engine="local_llm",
                model="",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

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

    if scan_mode:
        tree_snapshot = _collect_workspace_tree(workspace)
        system_prompt = (
            "你是代码库与长文档前端初筛助手（只读分析，不直接修改文件）。"
            "请基于提供的目录结构与源码片段给出精炼、准确的中文摘要。"
        )
        user_prompt = _build_scan_prompt(task) + f"\n\n工作区路径: {workspace}\n"
        if tree_snapshot:
            user_prompt += f"\n工作区文件列表（已跳过构建/缓存目录）:\n```\n{tree_snapshot}\n```\n"
    else:
        system_prompt = (
            "你是本地编码助手，当前通过 OpenAI 兼容接口接入 mcp-cli-relay。"
            "请输出精确、可直接落盘的代码修改方案（统一 diff 补丁或完整目标文件内容）及自测建议，供主大脑核查。"
        )
        user_prompt = f"工作区路径: {workspace}\n\n任务说明:\n{task.strip()}\n"

    if handoff_context:
        user_prompt += f"\n当前交接单上下文:\n{handoff_context}\n"
    if source_context:
        user_prompt += f"\n核心源码上下文:\n{source_context}\n"

    chat_url = f"{base_url}/chat/completions"
    body_obj: dict[str, Any] = {
        "model": selected_model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
    }
    if selected_model not in _GATEWAY_VIRTUAL_TIERS:
        body_obj["temperature"] = 0.2
    payload = json.dumps(body_obj).encode("utf-8")

    req = urllib.request.Request(
        chat_url,
        data=payload,
        method="POST",
        headers=_build_local_llm_headers(cfg.local_llm_api_key),
    )

    try:
        with urllib.request.urlopen(req, timeout=cfg.local_llm_timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        duration_ms = int((time.monotonic() - started) * 1000)
        data = json.loads(raw)
        choices = data.get("choices") or []
        message = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
        text = str(message.get("content") or "").strip()
        if not text:
            text = str(message.get("reasoning_content") or "").strip()
        if not text:
            return EngineInvocationResult(
                ok=False,
                output=f"本地模型返回内容为空: {truncate_output(raw, 2000)}",
                reason="empty_output",
                engine="local_llm",
                model=selected_model,
                duration_ms=duration_ms,
            )
        usage = _parse_openai_usage(data)
        return EngineInvocationResult(
            ok=True,
            output=truncate_output(text),
            reason="ok",
            engine="local_llm",
            model=str(data.get("model") or selected_model).strip() or selected_model,
            usage=usage,
            duration_ms=duration_ms,
        )
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        reason = f"http_{exc.code}"
        if exc.code in (401, 403):
            reason = "auth_error"
        elif exc.code == 429:
            reason = "quota_exhausted"
        return EngineInvocationResult(
            ok=False,
            output=f"本地模型 HTTP {exc.code}（{chat_url}）: {truncate_output(err_body, 2000)}",
            reason=reason,
            engine="local_llm",
            model=selected_model,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    except Exception as exc:  # noqa: BLE001
        return EngineInvocationResult(
            ok=False,
            output=f"本地模型请求异常（{chat_url}）: {exc}",
            reason="request_error",
            engine="local_llm",
            model=selected_model,
            duration_ms=int((time.monotonic() - started) * 1000),
        )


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
    if engine_key == "local_llm":
        return f"本地模型 ({cfg.local_llm_model or 'auto'})"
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
        base_reason = "高难度任务启用强力模型与高推理强度（优先 Qoder / WorkBuddy）"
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
    if "local_llm" in final_chain and not pref:
        gw = probe_local_llm_health(cfg)
        if gw.get("state") == "hot_busy":
            non_local = [e for e in final_chain if e not in ("local_llm", "gemini_api")]
            tail_api = [e for e in final_chain if e == "gemini_api"]
            final_chain = [*non_local, "local_llm", *tail_api]
            reasons.append(
                f"本地网关 `{gw.get('active_backend')}` 忙碌中，已将 `local_llm` 后置避免抢卡"
            )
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
    norm_diff = normalize_difficulty(difficulty)
    routing_parts: list[str] = []
    if routing_reason:
        routing_parts.append(f"智能路由: {routing_reason}")
    if norm_diff != "normal":
        routing_parts.append(f"难度: {norm_diff}")
    routing_parts.append(f"顺位: {' -> '.join(chain)}")
    routing_banner = f"[{' | '.join(routing_parts)}]" if (routing_reason or norm_diff != "normal") else ""

    for idx, engine_key in enumerate(chain):
        tier_label = f"Tier {idx + 1}"
        if is_current_task_cancelled():
            return RelayResult(
                ok=False,
                message="[已由用户主动停止] 本次接力任务已中止，请检查工作区 git status / git diff。",
                engine=engine_key,
                tier=tier_label,
                fallback_count=idx,
                reason="cancelled",
                output_chars=0,
                duration_ms=int((time.monotonic() - relay_started) * 1000),
                fallback_trace=list(fallback_notes),
                attempts=attempts,
            )
        display_name = _engine_display_name(engine_key, cfg)
        is_first = idx == 0
        attempt_event_id = uuid.uuid4().hex[:16]

        if engine_key in ("gemini_api", "local_llm"):
            if engine_key == "gemini_api":
                res = invoke_gemini_fallback(
                    workspace,
                    task,
                    cfg,
                    context_files=context_files,
                    handoff_path=handoff_path,
                )
            else:
                res = invoke_local_llm(
                    workspace,
                    task,
                    primary_model if is_first else "",
                    cfg,
                    context_files=context_files,
                    handoff_path=handoff_path,
                    scan_mode=False,
                )
            deducted, deduct_source = _deduct_ledger_for_result(
                ledger, engine_key, res, event_id=attempt_event_id, session_id=sid
            )
            if res.reason == "cancelled":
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
                return RelayResult(
                    ok=False,
                    message="[已由用户主动停止] 当前外部 CLI 已终止，已停止后续接力。建议检查工作区 git status / git diff。",
                    engine=engine_key,
                    tier=tier_label,
                    fallback_count=idx,
                    reason="cancelled",
                    output_chars=0,
                    model=res.model,
                    duration_ms=int((time.monotonic() - relay_started) * 1000),
                    usage=res.usage,
                    fallback_trace=list(fallback_notes),
                    deducted_credits=deducted,
                    deduct_source=deduct_source,
                    event_id=attempt_event_id,
                    attempts=attempts,
                )
            if res.ok:
                trace = "\n".join(f"- {n}" for n in fallback_notes)
                receipt = format_receipt_banner(
                    f"{tier_label} {display_name}",
                    res.model if engine_key == "local_llm" else "",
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
        resolved_model, resolved_effort = resolve_model_and_effort(
            engine_key,
            cfg,
            difficulty=difficulty,
            explicit_model=model_arg,
        )

        if engine_key == "doubao_code":
            res = invoke_doubao_code(workspace, task, resolved_model, resolved_effort, cfg)
        elif engine_key == "qoder":
            res = invoke_qoder(
                workspace, task, resolved_model, cfg, reasoning_effort=resolved_effort
            )
        elif engine_key == "workbuddy":
            res = invoke_workbuddy(
                workspace,
                task,
                resolved_model,
                "",
                cfg,
                effort=resolved_effort,
                _pre_git_snapshot=git_before,
            )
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

        if res.reason == "cancelled":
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
            return RelayResult(
                ok=False,
                message="[已由用户主动停止] 当前外部 CLI 已终止，已停止后续接力。建议检查工作区 git status / git diff。",
                engine=engine_key,
                tier=tier_label,
                fallback_count=idx,
                reason="cancelled",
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
            if norm_diff != "normal" or resolved_effort:
                meta_bits = [f"难度={norm_diff}"]
                if resolved_effort:
                    meta_bits.append(f"effort={resolved_effort}")
                header = header[:-1] + " | " + ", ".join(meta_bits) + "]"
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
