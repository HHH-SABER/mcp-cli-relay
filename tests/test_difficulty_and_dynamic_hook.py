"""Unit tests for hard-model config, difficulty tiers, CLI flags, scan/relay routing, and dynamic hook."""

from __future__ import annotations

from dataclasses import replace
import importlib.util
import io
import json
from pathlib import Path
import sys

from local_cli_bridge.config import BridgeConfig, load_config, save_user_config_updates
from local_cli_bridge.engines import (
    EngineInvocationResult,
    invoke_qoder,
    invoke_scan_engine,
    invoke_workbuddy,
    resolve_model_and_effort,
    run_relay_execution,
)
from local_cli_bridge.quota import QuotaLedger


def _pair(cmd: list[str], flag: str) -> str:
    idx = cmd.index(flag)
    return cmd[idx + 1]


def test_config_hard_model_defaults_and_empty_override(tmp_path: Path, monkeypatch) -> None:
    cfg_path = tmp_path / "bridge.config.json"
    cfg_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(tmp_path / "quotas.json"))
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(tmp_path / "stats.jsonl"))
    monkeypatch.delenv("WORKBUDDY_HARD_MODEL", raising=False)
    monkeypatch.delenv("WORKBUDDY_HARD_EFFORT", raising=False)
    monkeypatch.delenv("QODER_HARD_MODEL", raising=False)
    monkeypatch.delenv("QODER_HARD_EFFORT", raising=False)

    cfg = load_config()
    assert cfg.workbuddy_hard_model == "deepseek-v4-pro"
    assert cfg.workbuddy_hard_effort == "high"
    assert cfg.qoder_hard_model == ""
    assert cfg.qoder_hard_effort == "high"

    monkeypatch.setenv("WORKBUDDY_HARD_MODEL", "")
    assert load_config().workbuddy_hard_model == ""
    monkeypatch.delenv("WORKBUDDY_HARD_MODEL", raising=False)

    save_user_config_updates(
        {"workbuddy_hard_model": "glm-5.4", "qoder_hard_model": "qoder-pro-max"},
        target_path=cfg_path,
    )
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["workbuddy_hard_model"] == "glm-5.4"
    assert saved["qoder_hard_model"] == "qoder-pro-max"

    save_user_config_updates(
        {"workbuddy_hard_model": "", "qoder_hard_model": ""},
        target_path=cfg_path,
    )
    cleared = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cleared["workbuddy_hard_model"] == ""
    assert cleared["qoder_hard_model"] == ""


def test_resolve_model_and_effort_tiers() -> None:
    cfg = BridgeConfig()
    wb_default = cfg.workbuddy_model
    qoder_default = cfg.qoder_model
    doubao_model = cfg.doubao_code_model
    doubao_effort = cfg.doubao_code_effort

    for easy_alias in ("easy", "light"):
        assert resolve_model_and_effort("workbuddy", cfg, difficulty=easy_alias) == (wb_default, "low")
        assert resolve_model_and_effort("qoder", cfg, difficulty=easy_alias) == (qoder_default, "low")
        assert resolve_model_and_effort("doubao_code", cfg, difficulty=easy_alias) == (doubao_model, "low")

    for engine, default_model in (("workbuddy", wb_default), ("qoder", qoder_default)):
        assert resolve_model_and_effort(engine, cfg, difficulty="normal") == (default_model, "")
    assert resolve_model_and_effort("doubao_code", cfg, difficulty="normal") == (doubao_model, doubao_effort)

    assert resolve_model_and_effort("workbuddy", cfg, difficulty="hard") == ("deepseek-v4-pro", "high")
    assert resolve_model_and_effort("workbuddy", cfg, difficulty="complex") == ("deepseek-v4-pro", "high")
    # qoder_hard_model defaults to "" and falls back to qoder_model while keeping hard effort
    assert resolve_model_and_effort("qoder", cfg, difficulty="hard") == (qoder_default, "high")
    assert resolve_model_and_effort("qoder", cfg, difficulty="complex") == (qoder_default, "high")
    assert resolve_model_and_effort("doubao_code", cfg, difficulty="hard") == (doubao_model, doubao_effort)
    assert resolve_model_and_effort("doubao_code", cfg, difficulty="complex") == (doubao_model, doubao_effort)

    custom_cfg = replace(cfg, qoder_hard_model="qoder-hard-x")
    assert resolve_model_and_effort("qoder", custom_cfg, difficulty="hard") == ("qoder-hard-x", "high")

    for engine in ("workbuddy", "qoder", "doubao_code"):
        assert resolve_model_and_effort(
            engine,
            custom_cfg,
            difficulty="hard",
            explicit_model="explicit-model",
            explicit_effort="medium",
        ) == ("explicit-model", "medium")
        assert resolve_model_and_effort(
            engine,
            custom_cfg,
            difficulty="easy",
            explicit_model="explicit-easy",
            explicit_effort="xhigh",
        ) == ("explicit-easy", "xhigh")


def test_invoke_workbuddy_hard_and_readonly_flags(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    cfg = BridgeConfig(json_output_mode=False)
    seen_cmds: list[list[str]] = []

    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", lambda _names: "codebuddy.cmd")

    def fake_run(cmd, _cwd, _stdin, _timeout):
        seen_cmds.append(cmd)
        return True, 0, "ok", ""

    monkeypatch.setattr("local_cli_bridge.engines.run_cli_subprocess", fake_run)

    res_normal = invoke_workbuddy(
        ws, "实现功能", "deepseek-v4-pro", "acceptEdits", cfg, effort="high", read_only=False
    )
    assert res_normal.ok is True
    cmd_normal = seen_cmds[-1]
    assert _pair(cmd_normal, "--effort") == "high"
    assert "--disallowedTools" not in cmd_normal

    res_ro = invoke_workbuddy(
        ws, "只读分析", "deepseek-v4-pro", "acceptEdits", cfg, effort="high", read_only=True
    )
    assert res_ro.ok is True
    cmd_ro = seen_cmds[-1]
    assert _pair(cmd_ro, "--permission-mode") == "plan"
    assert _pair(cmd_ro, "--disallowedTools") == "Edit,Write"


def test_invoke_qoder_reasoning_effort_and_readonly_flags(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    cfg = BridgeConfig(json_output_mode=False)
    seen_cmds: list[list[str]] = []

    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", lambda _names: "qoderclicn.exe")

    def fake_run(cmd, _cwd, _stdin, _timeout):
        seen_cmds.append(cmd)
        return True, 0, "ok", ""

    monkeypatch.setattr("local_cli_bridge.engines.run_cli_subprocess", fake_run)

    res_normal = invoke_qoder(ws, "实现功能", "MiniMax-M4", cfg, reasoning_effort="high", read_only=False)
    assert res_normal.ok is True
    cmd_normal = seen_cmds[-1]
    assert _pair(cmd_normal, "--reasoning-effort") == "high"
    assert _pair(cmd_normal, "--permission-mode") == "accept_edits"

    res_ro = invoke_qoder(ws, "只读分析", "MiniMax-M4", cfg, reasoning_effort="high", read_only=True)
    assert res_ro.ok is True
    cmd_ro = seen_cmds[-1]
    assert _pair(cmd_ro, "--permission-mode") == "default"
    assert _pair(cmd_ro, "--disallowed-tools") == "Edit,Write,NotebookEdit"


def test_invoke_scan_engine_workbuddy_and_auto_skips_low_doubao(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    quota_file = tmp_path / "quotas.json"
    stats_file = tmp_path / "stats.jsonl"
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(quota_file))
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(stats_file))
    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: [])
    monkeypatch.setattr(
        "local_cli_bridge.engines.probe_local_llm_health",
        lambda _cfg: {"reachable": False, "state": "unknown"},
    )

    # 1) Explicit scan_engine="workbuddy" invokes invoke_workbuddy(..., read_only=True)
    wb_calls: list[dict] = []

    def fake_wb(_ws, _task, model, _perm, _cfg, **kwargs):
        wb_calls.append({"model": model, **kwargs})
        return EngineInvocationResult(ok=True, output="wb scan ok", reason="ok", engine="workbuddy", model=model)

    monkeypatch.setattr("local_cli_bridge.engines.invoke_workbuddy", fake_wb)
    cfg_wb = BridgeConfig(
        scan_engine="workbuddy",
        quota_path=quota_file,
        stats_path=stats_file,
        local_llm_base_url="",
    )
    res_wb = invoke_scan_engine(ws, "扫描目录", "glm-5.3-flash", cfg_wb)
    assert res_wb.ok is True
    assert len(wb_calls) == 1
    assert wb_calls[0]["read_only"] is True

    # 2) scan_engine="auto" prefers healthy workbuddy over low doubao when local_llm unavailable
    wb_calls.clear()
    doubao_calls: list[str] = []
    ledger = QuotaLedger(quota_file)
    ledger.calibrate("doubao", 415.0, low_threshold=800.0, critical_threshold=200.0)
    ledger.calibrate("workbuddy", 1100.0, low_threshold=150.0, critical_threshold=50.0)
    ledger.calibrate("qoder", 927.0, low_threshold=120.0, critical_threshold=40.0)
    assert ledger.get_status("doubao") == "low"
    assert ledger.get_status("workbuddy") == "healthy"

    def fake_doubao(_ws, _task, model, _cfg):
        doubao_calls.append(model)
        return EngineInvocationResult(ok=True, output="doubao scan", reason="ok", engine="doubao", model=model)

    monkeypatch.setattr("local_cli_bridge.engines.invoke_doubao", fake_doubao)
    cfg_auto = replace(cfg_wb, scan_engine="auto")
    res_auto = invoke_scan_engine(ws, "自动扫描", "", cfg_auto)
    assert res_auto.ok is True
    assert res_auto.engine == "workbuddy"
    assert len(wb_calls) == 1
    assert wb_calls[0]["read_only"] is True
    assert doubao_calls == []

    # 3) scan_engine="auto" falls back to next candidate when first returns missing_cli without changes
    order: list[str] = []
    wb_calls.clear()

    def missing_wb(_ws, _task, model, _perm, _cfg, **_kwargs):
        order.append("workbuddy")
        return EngineInvocationResult(
            ok=False, output="workbuddy missing", reason="missing_cli", engine="workbuddy", model=model
        )

    def ok_qoder(_ws, _task, model, _cfg, **_kwargs):
        order.append("qoder")
        return EngineInvocationResult(ok=True, output="qoder scan ok", reason="ok", engine="qoder", model=model)

    monkeypatch.setattr("local_cli_bridge.engines.invoke_workbuddy", missing_wb)
    monkeypatch.setattr("local_cli_bridge.engines.invoke_qoder", ok_qoder)
    res_fallback = invoke_scan_engine(ws, "自动扫描降级", "", cfg_auto)
    assert res_fallback.ok is True
    assert res_fallback.engine == "qoder"
    assert order == ["workbuddy", "qoder"]
    assert doubao_calls == []


def test_run_relay_execution_hard_passes_hard_model_and_effort(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    quota_file = tmp_path / "quotas.json"
    stats_file = tmp_path / "stats.jsonl"
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(quota_file))
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(stats_file))
    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: [])

    ledger = QuotaLedger(quota_file)
    ledger.calibrate("workbuddy", 500.0, low_threshold=150.0, critical_threshold=50.0)
    ledger.calibrate("qoder", 300.0, low_threshold=120.0, critical_threshold=40.0)
    ledger.mark_exhausted("qoder")
    ledger.mark_exhausted("doubao")
    assert ledger.get_status("qoder") == "exhausted"
    assert ledger.get_status("workbuddy") == "healthy"

    qoder_calls: list[object] = []
    doubao_calls: list[object] = []
    wb_calls: list[dict] = []

    monkeypatch.setattr(
        "local_cli_bridge.engines.invoke_qoder",
        lambda *_a, **_kw: qoder_calls.append(1) or EngineInvocationResult(ok=False, reason="exhausted", output="no"),
    )
    monkeypatch.setattr(
        "local_cli_bridge.engines.invoke_doubao_code",
        lambda *_a, **_kw: doubao_calls.append(1) or EngineInvocationResult(ok=False, reason="exhausted", output="no"),
    )

    def fake_wb(_ws, _task, model, _perm, _cfg, **kwargs):
        wb_calls.append({"model": model, **kwargs})
        return EngineInvocationResult(
            ok=True, output="hard task solved", reason="ok", engine="workbuddy", model=model, duration_ms=100
        )

    monkeypatch.setattr("local_cli_bridge.engines.invoke_workbuddy", fake_wb)

    cfg = BridgeConfig(
        relay_chain=("qoder", "workbuddy", "gemini_api"),
        workbuddy_hard_model="glm-5.4",
        workbuddy_hard_effort="xhigh",
        quota_path=quota_file,
        stats_path=stats_file,
        local_llm_base_url="",
    )
    result = run_relay_execution(ws, "解决高难度并发问题", cfg, difficulty="hard", write_handoff=False)
    assert result.ok is True
    assert result.engine == "workbuddy"
    assert qoder_calls == []
    assert doubao_calls == []
    assert len(wb_calls) == 1
    assert wb_calls[0]["model"] == "glm-5.4"
    assert wb_calls[0]["effort"] == "xhigh"
    assert "难度: hard" in result.message


def test_pre_invocation_hook_dynamic_routing_and_difficulty(tmp_path: Path, monkeypatch) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    hook_path = repo_root / "plugin" / "hooks" / "pre_invocation.py"

    quota_file = tmp_path / "quotas.json"
    cfg_file = tmp_path / "bridge.config.json"
    quota_file.write_text(
        json.dumps(
            {
                "pools": {
                    "doubao": {"remaining": 300, "low_threshold": 800, "critical_threshold": 200},
                    "workbuddy": {"remaining": 1200, "low_threshold": 150, "critical_threshold": 50},
                    "qoder": {"remaining": 900, "low_threshold": 120, "critical_threshold": 40},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    cfg_file.write_text(
        json.dumps(
            {
                "scan_engine": "auto",
                "relay_chain": ["workbuddy", "qoder", "doubao_code", "gemini_api"],
                "workbuddy_hard_model": "deepseek-v4-pro",
                "workbuddy_hard_effort": "high",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(quota_file))
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(cfg_file))
    monkeypatch.setenv("LOCAL_LLM_BASE_URL", "")
    monkeypatch.delenv("BRIDGE_DISABLE_AUTO_HOOK", raising=False)

    def _no_network(*_a, **_kw):
        raise AssertionError("network access is forbidden in unit tests")

    monkeypatch.setattr("urllib.request.urlopen", _no_network)

    spec = importlib.util.spec_from_file_location("test_pre_invocation_hook_mod", hook_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    stdin_mock = io.StringIO(
        json.dumps({"invocationNum": 0, "lastUserInput": "帮我设计高并发调度架构并修复疑难 bug"}, ensure_ascii=False)
    )
    stdout_mock = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin_mock)
    monkeypatch.setattr(sys, "stdout", stdout_mock)

    mod.main()

    out = json.loads(stdout_mock.getvalue())
    msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "execute_with_workbuddy" in msg
    assert "doubao 余额受限" in msg
    assert "请勿主动点名 execute_with_doubao" in msg
    assert "自动路由至 `workbuddy`" in msg
    assert 'difficulty="hard"' in msg
    assert "deepseek-v4-pro/high" in msg


def test_workbuddy_default_and_fallback_config(tmp_path: Path, monkeypatch) -> None:
    cfg_path = tmp_path / "bridge.config.json"
    cfg_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(cfg_path))
    monkeypatch.delenv("WORKBUDDY_MODEL", raising=False)
    monkeypatch.delenv("WORKBUDDY_FALLBACK_MODEL", raising=False)

    cfg = load_config()
    assert cfg.workbuddy_model == "kimi-k3.2-flash"
    assert cfg.workbuddy_fallback_model == "deepseek-v4.1-flash"

    monkeypatch.setenv("WORKBUDDY_FALLBACK_MODEL", "")
    assert load_config().workbuddy_fallback_model == ""
    monkeypatch.delenv("WORKBUDDY_FALLBACK_MODEL", raising=False)

    save_user_config_updates(
        {"workbuddy_fallback_model": "deepseek-v4.1-flash"},
        target_path=cfg_path,
    )
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["workbuddy_fallback_model"] == "deepseek-v4.1-flash"

    save_user_config_updates(
        {"workbuddy_fallback_model": ""},
        target_path=cfg_path,
    )
    cleared = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cleared["workbuddy_fallback_model"] == ""


def test_invoke_workbuddy_fallback_flag_and_retry_on_unavailable(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    cfg = BridgeConfig(json_output_mode=False)
    seen_cmds: list[list[str]] = []
    outcomes = [
        (False, 1, "", "Error: model not found: kimi-k3.2-flash"),
        (True, 0, "OK", ""),
    ]

    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", lambda _names: "codebuddy.cmd")
    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: [])

    def fake_run(cmd, _cwd, _stdin, _timeout):
        seen_cmds.append(cmd)
        return outcomes[len(seen_cmds) - 1]

    monkeypatch.setattr("local_cli_bridge.engines.run_cli_subprocess", fake_run)

    res = invoke_workbuddy(
        ws, "只读分析", "kimi-k3.2-flash", "acceptEdits", cfg, effort="high", read_only=True
    )

    assert len(seen_cmds) == 2
    cmd_first = seen_cmds[0]
    assert _pair(cmd_first, "--model") == "kimi-k3.2-flash"
    assert _pair(cmd_first, "--fallback-model") == "deepseek-v4.1-flash"
    assert _pair(cmd_first, "--effort") == "high"
    assert _pair(cmd_first, "--permission-mode") == "plan"
    assert _pair(cmd_first, "--disallowedTools") == "Edit,Write"

    cmd_second = seen_cmds[1]
    assert _pair(cmd_second, "--model") == "deepseek-v4.1-flash"
    assert "--fallback-model" not in cmd_second
    assert _pair(cmd_second, "--effort") == "high"
    assert _pair(cmd_second, "--permission-mode") == "plan"
    assert _pair(cmd_second, "--disallowedTools") == "Edit,Write"

    assert res.ok is True
    assert res.model == "deepseek-v4.1-flash"
