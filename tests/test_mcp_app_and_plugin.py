"""Unit tests for the native MCP App dashboard, app-only tools, and Antigravity plugin."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import mcp.types as mcp_types
import pytest

from local_cli_bridge.config import save_user_config_updates
from local_cli_bridge.engines import EngineInvocationResult
from local_cli_bridge.server import (
    APP_URI,
    _build_dashboard_state,
    app_calibrate_pool,
    app_deduct_external,
    app_delete_custom_engine,
    app_discover_clis,
    app_get_dashboard_state,
    app_reconcile_stats,
    app_run_health_check,
    app_save_bridge_config,
    app_set_paused,
    app_unlock_pool,
    app_upsert_custom_engine,
    control_bridge,
    execute_with_doubao,
    execute_with_local_llm,
    execute_with_qoder,
    execute_with_workbuddy,
    list_bridge_jobs,
    manage_quota_budget,
    mcp,
    open_relay_dashboard,
    relay_dashboard_html,
    scan_with_doubao,
    wait_bridge_job,
)

_SWITCH_ENV_VARS = (
    "BRIDGE_PAUSED",
    "BRIDGE_RELAY_ENABLED",
    "BRIDGE_DISABLED",
    "BRIDGE_AUTO_HOOK_ENABLED",
    "BRIDGE_DISABLE_AUTO_HOOK",
)


def _isolate_switch_env(monkeypatch) -> None:
    """Clear relay/hook switch env vars so host machine residue never leaks in."""
    for name in _SWITCH_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_mcp_app_resource_and_tool_metadata() -> None:
    tools = asyncio.run(mcp.list_tools())
    by_name = {t.name: t for t in tools}

    assert "open_relay_dashboard" in by_name
    dash_meta = by_name["open_relay_dashboard"].meta or {}
    assert dash_meta["ui"]["resourceUri"] == APP_URI
    entrypoints = dash_meta["com.google.antigravity/ui"]["entrypoints"]
    assert {ep["type"] for ep in entrypoints} == {"aux_pane", "global"}

    for inline_tool in ("manage_quota_budget", "get_bridge_stats"):
        assert by_name[inline_tool].meta["ui"]["resourceUri"] == APP_URI

    for app_only_tool in (
        "app_get_dashboard_state",
        "app_calibrate_pool",
        "app_deduct_external",
        "app_reconcile_stats",
        "app_run_health_check",
        "app_save_bridge_config",
        "app_discover_clis",
        "app_upsert_custom_engine",
        "app_delete_custom_engine",
        "app_set_paused",
        "app_unlock_pool",
    ):
        assert by_name[app_only_tool].meta == {"ui": {"visibility": ["app"]}}

    assert "control_bridge" in by_name
    assert "set_relay_mode" not in by_name
    assert "app_set_relay_mode" not in by_name

    resources = asyncio.run(mcp.list_resources())
    ui_res = [r for r in resources if str(r.uri) == APP_URI]
    assert len(ui_res) == 1
    assert ui_res[0].mime_type == "text/html;profile=mcp-app"

    html = relay_dashboard_html()
    assert "<html" in html.lower()
    assert len(html.encode("utf-8")) < 10 * 1024 * 1024


def test_open_dashboard_and_app_only_tools_end_to_end(tmp_path: Path, monkeypatch) -> None:
    stats_file = tmp_path / "stats.jsonl"
    quota_file = tmp_path / "quotas.json"
    cfg_file = tmp_path / "bridge.config.json"
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(stats_file))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(quota_file))
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(cfg_file))
    monkeypatch.setattr("local_cli_bridge.server.default_config_path", lambda: cfg_file)
    monkeypatch.setattr(
        "local_cli_bridge.server.save_user_config_updates",
        lambda updates: save_user_config_updates(updates, target_path=cfg_file),
    )

    manage_quota_budget(action="set", engine="workbuddy", remaining=434.65)

    res_open = open_relay_dashboard()
    assert isinstance(res_open, mcp_types.CallToolResult)
    assert res_open.is_error is False
    assert res_open.structured_content is not None
    assert res_open.structured_content["initial_tab"] == "overview"
    assert res_open.structured_content["quota"]["pools"]["workbuddy"]["remaining"] == 434.65

    res_state = app_get_dashboard_state()
    assert res_state.structured_content["quota"]["pools"]["workbuddy"]["remaining"] == 434.65

    res_ded = app_deduct_external(engine="workbuddy", amount=4.65, note="桌面会话")
    assert res_ded.structured_content["ok"] is True
    assert res_ded.structured_content["updated"]["remaining"] == 430.0

    res_cal = app_calibrate_pool(engine="workbuddy", remaining=425.0, note="UI校准")
    assert res_cal.structured_content["updated"]["drift"] == -5.0
    assert res_cal.structured_content["state"]["quota"]["pools"]["workbuddy"]["remaining"] == 425.0

    res_rec = app_reconcile_stats()
    assert res_rec.structured_content["ok"] is True

    res_save = app_save_bridge_config(
        scan_engine="doubao",
        relay_chain=["workbuddy", "doubao_code", "qoder", "gemini_api"],
        doubao_code_effort="high",
    )
    assert res_save.structured_content["ok"] is True
    saved_json = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved_json["relay_chain"] == ["workbuddy", "doubao_code", "qoder", "gemini_api"]
    assert saved_json["doubao_code_effort"] == "high"

    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", lambda names: f"/mock/{names[0]}")
    res_health = app_run_health_check(deep=False)
    assert res_health.structured_content["health"]["clis"]["doubao"]["available"] is True


def test_cli_discovery_and_custom_engine_crud(tmp_path: Path, monkeypatch) -> None:
    cfg_file = tmp_path / "bridge.config.json"
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(cfg_file))
    monkeypatch.setattr("local_cli_bridge.config.default_config_path", lambda: cfg_file)
    monkeypatch.setattr("local_cli_bridge.server.default_config_path", lambda: cfg_file)
    monkeypatch.setattr(
        "local_cli_bridge.config.resolve_cli",
        lambda names: f"/mock/bin/{names[0]}" if names[0] in ("doubao", "claude", "codex") else None,
    )

    disc = app_discover_clis()
    assert disc.structured_content["ok"] is True
    by_id = {item["id"]: item for item in disc.structured_content["clis"]}
    assert by_id["claude_code"]["available"] is True
    assert by_id["claude_code"]["kind"] == "preset"
    assert by_id["gemini_cli"]["available"] is False

    bad = app_upsert_custom_engine(name="qoder", executables=["qoder"])
    assert bad.is_error is True

    added = app_upsert_custom_engine(
        name="claude_code",
        executables=["claude"],
        args=["-p", "--model", "{model}"],
        model="sonnet",
        add_to_relay=True,
    )
    assert added.structured_content["ok"] is True
    saved = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert "claude_code" in saved["custom_engines"]
    assert "claude_code" in saved["relay_chain"]

    # Setting scan_engine to custom and then deleting must clean relay_chain and reset scan_engine
    app_save_bridge_config(scan_engine="claude_code")
    deleted = app_delete_custom_engine(name="claude_code")
    assert deleted.structured_content["ok"] is True
    saved_after = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert "claude_code" not in saved_after["custom_engines"]
    assert "claude_code" not in saved_after["relay_chain"]
    assert saved_after["scan_engine"] == "doubao"


def test_soft_wait_background_job_handoff_and_app_unlock(tmp_path: Path, monkeypatch) -> None:
    import re
    import time

    ws = tmp_path / "repo"
    ws.mkdir()
    stats_file = tmp_path / "stats.jsonl"
    quota_file = tmp_path / "quotas.json"
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(stats_file))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(quota_file))
    monkeypatch.setenv("BRIDGE_PERSIST_JOBS", "0")

    from local_cli_bridge.quota import QuotaLedger

    manage_quota_budget(action="set", engine="doubao", remaining=7727.0)
    QuotaLedger(quota_file).mark_exhausted("doubao")
    res_unlock = app_unlock_pool(engine="doubao")
    assert res_unlock.structured_content["ok"] is True
    assert res_unlock.structured_content["updated"]["status"] == "healthy"

    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", lambda _names: "doubao.cmd")
    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: [])

    def slow_cli(*_a, **_kw):
        time.sleep(0.25)
        out = json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "result": {"type": "text", "content": "异步后台扫描已完成"},
                "tool_calls": [{"name": "read"}],
            },
            ensure_ascii=False,
        )
        return True, 0, out, ""

    monkeypatch.setattr("local_cli_bridge.engines.run_cli_subprocess", slow_cli)

    first_resp = scan_with_doubao(str(ws), "慢扫描测试", wait_sec=0.05)
    assert "[后台任务运行中" in first_resp
    m = re.search(r"job_id:\s*(job-[a-z0-9]+)", first_resp)
    assert m is not None
    job_id = m.group(1)

    jobs_payload = json.loads(list_bridge_jobs())
    assert any(j["job_id"] == job_id for j in jobs_payload["jobs"])

    final_resp = wait_bridge_job(job_id=job_id, wait_sec=5.0)
    assert "[scan_with_doubao 成功" in final_resp
    assert "异步后台扫描已完成" in final_resp


def test_antigravity_plugin_bundle_is_valid() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    plugin_dir = repo_root / "plugin"
    manifest_path = plugin_dir / "plugin.json"
    assert manifest_path.is_file()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    allowed_keys = {
        "name",
        "displayName",
        "version",
        "description",
        "logo",
        "suggestedPrompts",
        "author",
        "homepage",
        "repository",
        "disabled",
    }
    assert set(manifest.keys()).issubset(allowed_keys)
    assert manifest["name"] == "mcp-cli-relay"
    assert len(manifest["suggestedPrompts"]) == 3
    assert (plugin_dir / manifest["logo"]).is_file()
    assert (plugin_dir / "mcp_config.json").is_file()
    assert (plugin_dir / "rules" / "AGENTS.md").is_file()
    assert (plugin_dir / "skills" / "multi-model-relay" / "SKILL.md").is_file()
    assert (plugin_dir / "hooks.json").is_file()
    assert (plugin_dir / "hooks" / "pre_invocation.py").is_file()

    hooks_cfg = json.loads((plugin_dir / "hooks.json").read_text(encoding="utf-8"))
    assert hooks_cfg["mcp-cli-relay-auto-route"]["enabled"] is True
    assert hooks_cfg["mcp-cli-relay-auto-route"]["PreInvocation"][0]["command"].endswith("pre_invocation.py")


def test_pre_invocation_hook_protojson_contract(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    hook_script = repo_root / "plugin" / "hooks" / "pre_invocation.py"
    quota_file = tmp_path / "quotas.json"
    quota_file.write_text(
        json.dumps(
            {
                "pools": {
                    "doubao": {"remaining": 7727.0, "low_threshold": 800, "critical_threshold": 200},
                    "workbuddy": {"remaining": 426.44, "low_threshold": 150, "critical_threshold": 50},
                }
            }
        ),
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["BRIDGE_QUOTA_PATH"] = str(quota_file)
    env["BRIDGE_CONFIG_PATH"] = str(tmp_path / "missing_cfg.json")
    for name in _SWITCH_ENV_VARS:
        env.pop(name, None)

    def run_hook(payload: dict, extra_env: dict[str, str] | None = None) -> dict:
        run_env = {**env, **(extra_env or {})}
        proc = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=run_env,
            timeout=5,
        )
        assert proc.returncode == 0
        return json.loads(proc.stdout)

    # Case 1: invocationNum=0 on coding task -> injects strict PreInvocationHookResult
    out_coding = run_hook({"invocationNum": 0, "lastUserInput": "帮我修复登录页按钮重叠的 bug"})
    assert set(out_coding.keys()) == {"injectSteps", "terminationBehavior"}
    assert out_coding["terminationBehavior"] == ""
    msg = out_coding["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[mcp-cli-relay 自动协作提醒]" in msg
    assert "≤3 文件" in msg
    assert "doubao:7727(充足)" in msg
    assert "workbuddy:426.44(充足)" in msg

    # Case 2: invocationNum > 0 -> silent {}
    assert run_hook({"invocationNum": 1, "lastUserInput": "帮我修复登录页按钮重叠的 bug"}) == {}

    # Case 3: academic exemption -> silent {}
    assert run_hook({"invocationNum": 0, "lastUserInput": "帮我润色本科毕业论文第三章"}) == {}

    # Case 4: env disable -> silent {}
    assert (
        run_hook(
            {"invocationNum": 0, "lastUserInput": "帮我修复登录页按钮重叠的 bug"},
            extra_env={"BRIDGE_DISABLE_AUTO_HOOK": "1"},
        )
        == {}
    )


def test_pre_invocation_hook_pause_and_auto_hook_matrix(tmp_path: Path) -> None:
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    hook_script = repo_root / "plugin" / "hooks" / "pre_invocation.py"
    quota_file = tmp_path / "quotas.json"
    quota_file.write_text(
        json.dumps({"pools": {"doubao": {"remaining": 7727.0, "low_threshold": 800, "critical_threshold": 200}}}),
        encoding="utf-8",
    )
    cfg_file = tmp_path / "bridge.config.json"

    env = dict(os.environ)
    env["BRIDGE_QUOTA_PATH"] = str(quota_file)
    env["BRIDGE_CONFIG_PATH"] = str(cfg_file)
    for name in _SWITCH_ENV_VARS:
        env.pop(name, None)

    def run_hook(cfg_payload: dict | None, extra_env: dict[str, str] | None = None) -> dict:
        if cfg_payload is None:
            cfg_file.unlink(missing_ok=True)
        else:
            cfg_file.write_text(json.dumps(cfg_payload), encoding="utf-8")
        run_env = {**env, **(extra_env or {})}
        proc = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(
                {"invocationNum": 0, "lastUserInput": "帮我修复登录页按钮重叠的 bug"},
                ensure_ascii=False,
            ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=run_env,
            timeout=5,
        )
        assert proc.returncode == 0
        return json.loads(proc.stdout)

    # Case 1: 默认（无配置文件，未暂停且自动提醒开启）-> 注入自动协作提醒
    out_on = run_hook(None)
    msg_on = out_on["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[mcp-cli-relay 自动协作提醒]" in msg_on
    assert out_on["terminationBehavior"] == ""

    # Case 2: 显式未暂停且自动提醒开启 -> 注入
    out_enabled = run_hook({"paused": False, "auto_hook_enabled": True})
    assert "[mcp-cli-relay 自动协作提醒]" in out_enabled["injectSteps"][0]["systemMessage"]["systemMessage"]

    # Case 3: 自动提醒关闭（未暂停）-> 静默 {}
    assert run_hook({"paused": False, "auto_hook_enabled": False}) == {}
    assert run_hook({"relay_enabled": True, "auto_hook_enabled": False}) == {}

    # Case 4: paused=True -> 静默 {}
    assert run_hook({"paused": True, "auto_hook_enabled": True}) == {}
    assert run_hook({"paused": True}) == {}

    # Case 5: 旧配置 relay_enabled=False 兼容为 paused=True -> 静默 {}
    assert run_hook({"relay_enabled": False}) == {}

    # Case 6: 旧配置 relay_enabled=True 且自动提醒开启 -> 注入
    out_legacy_on = run_hook({"relay_enabled": True, "auto_hook_enabled": True})
    assert "[mcp-cli-relay 自动协作提醒]" in out_legacy_on["injectSteps"][0]["systemMessage"]["systemMessage"]

    # Case 7: 环境变量优先级高于文件：BRIDGE_PAUSED=0 覆盖文件 paused=True
    out_env_resume = run_hook({"paused": True}, extra_env={"BRIDGE_PAUSED": "0"})
    assert "[mcp-cli-relay 自动协作提醒]" in out_env_resume["injectSteps"][0]["systemMessage"]["systemMessage"]

    # Case 8: 环境变量暂停 / 关闭自动提醒 -> 静默 {}
    assert run_hook({"paused": False}, extra_env={"BRIDGE_PAUSED": "1"}) == {}
    assert run_hook({"paused": False}, extra_env={"BRIDGE_RELAY_ENABLED": "0"}) == {}
    assert run_hook({"paused": False}, extra_env={"BRIDGE_DISABLED": "1"}) == {}
    assert run_hook({"paused": False}, extra_env={"BRIDGE_DISABLE_AUTO_HOOK": "1"}) == {}
    assert run_hook({"paused": False}, extra_env={"BRIDGE_AUTO_HOOK_ENABLED": "0"}) == {}


def test_control_bridge_status_pause_resume_and_auto_hook(tmp_path: Path, monkeypatch) -> None:
    _isolate_switch_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    # conftest.py autouse fixture 已将 config.default_config_path / server.default_config_path
    # 与 BRIDGE_CONFIG_PATH 一并隔离到该路径，这里直接沿用同一落盘位置。
    expected_cfg = tmp_path / "_isolated_bridge.config.json"

    queried = json.loads(control_bridge(action="status"))
    assert queried["paused"] is False
    assert queried["auto_hook_enabled"] is True
    assert queried["env_overrides"] == []
    assert "hint" not in queried
    assert queried["running_jobs"] == []
    assert queried["running_jobs_count"] == 0

    paused = json.loads(control_bridge(action="pause"))
    assert paused["ok"] is True
    assert paused["paused"] is True
    assert paused["auto_hook_enabled"] is True
    assert paused["env_overrides"] == []
    assert "hint" not in paused
    persisted = json.loads(expected_cfg.read_text(encoding="utf-8"))
    assert persisted["paused"] is True
    assert "relay_enabled" not in persisted
    assert json.loads(control_bridge(action="status"))["paused"] is True

    hook_off = json.loads(control_bridge(auto_hook_enabled=False))
    assert hook_off["paused"] is True
    assert hook_off["auto_hook_enabled"] is False
    persisted = json.loads(expected_cfg.read_text(encoding="utf-8"))
    assert persisted["paused"] is True
    assert persisted["auto_hook_enabled"] is False

    requery = json.loads(control_bridge(action="status"))
    assert requery["paused"] is True
    assert requery["auto_hook_enabled"] is False

    resumed = json.loads(control_bridge(action="resume"))
    assert resumed["ok"] is True
    assert resumed["paused"] is False
    assert resumed["auto_hook_enabled"] is False
    persisted = json.loads(expected_cfg.read_text(encoding="utf-8"))
    assert persisted["paused"] is False
    assert persisted["auto_hook_enabled"] is False
    assert json.loads(control_bridge(action="status"))["paused"] is False


def test_control_bridge_reports_env_overrides(tmp_path: Path, monkeypatch) -> None:
    _isolate_switch_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    expected_cfg = tmp_path / "_isolated_bridge.config.json"

    for env_name in ("BRIDGE_PAUSED", "BRIDGE_RELAY_ENABLED", "BRIDGE_DISABLED"):
        # BRIDGE_PAUSED=1 / BRIDGE_RELAY_ENABLED=0 / BRIDGE_DISABLED=1 都覆盖为 paused=True
        value = "0" if env_name == "BRIDGE_RELAY_ENABLED" else "1"
        monkeypatch.setenv(env_name, value)
        status = json.loads(control_bridge(action="status"))
        assert status["paused"] is True
        assert status["env_overrides"] == [env_name]
        assert env_name in status["hint"]
        monkeypatch.delenv(env_name)

    monkeypatch.setenv("BRIDGE_AUTO_HOOK_ENABLED", "0")
    status_hook = json.loads(control_bridge(action="status"))
    assert status_hook["auto_hook_enabled"] is False
    assert status_hook["env_overrides"] == ["BRIDGE_AUTO_HOOK_ENABLED"]
    assert "环境变量覆盖" in status_hook["hint"]
    monkeypatch.delenv("BRIDGE_AUTO_HOOK_ENABLED")

    # 环境变量覆盖时，pause / resume 的返回仍以环境变量为准，并附带 env_overrides 与 hint
    monkeypatch.setenv("BRIDGE_PAUSED", "1")
    paused = json.loads(control_bridge(action="pause"))
    assert paused["paused"] is True
    assert paused["env_overrides"] == ["BRIDGE_PAUSED"]
    assert "BRIDGE_PAUSED" in paused["hint"]

    resumed = json.loads(control_bridge(action="resume"))
    assert resumed["paused"] is True
    assert resumed["env_overrides"] == ["BRIDGE_PAUSED"]
    assert "环境变量覆盖" in resumed["hint"]
    persisted = json.loads(expected_cfg.read_text(encoding="utf-8"))
    assert persisted["paused"] is False


def test_app_pause_tools_and_dashboard_state(tmp_path: Path, monkeypatch) -> None:
    _isolate_switch_env(monkeypatch)
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(tmp_path / "stats.jsonl"))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(tmp_path / "quotas.json"))
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    # conftest.py autouse fixture 已同时 patch config 与 server 的 default_config_path，
    # 这里无需再单独 patch；直接复用同一隔离路径校验落盘内容。
    global_cfg = tmp_path / "_isolated_bridge.config.json"
    # 遗留旧键 relay_enabled 在写入 paused 后应被自动清理
    global_cfg.write_text(
        json.dumps({"relay_enabled": True, "auto_hook_enabled": True}),
        encoding="utf-8",
    )

    res_save = app_save_bridge_config(paused=True, auto_hook_enabled=False)
    assert res_save.is_error is False
    assert res_save.structured_content["ok"] is True
    saved = res_save.structured_content["saved"]["saved"]
    assert saved["paused"] is True
    assert saved["auto_hook_enabled"] is False
    assert "relay_enabled" not in saved
    persisted = json.loads(global_cfg.read_text(encoding="utf-8"))
    assert persisted["paused"] is True
    assert persisted["auto_hook_enabled"] is False
    assert "relay_enabled" not in persisted

    state = _build_dashboard_state()
    assert state["paused"] is True
    assert state["config"]["paused"] is True
    assert state["config"]["auto_hook_enabled"] is False

    # app_set_paused 只传 paused：auto_hook_enabled 保持原值
    res_resume = app_set_paused(paused=False)
    assert res_resume.is_error is False
    assert res_resume.structured_content["ok"] is True
    assert res_resume.structured_content["paused"] is False
    assert res_resume.structured_content["auto_hook_enabled"] is False
    state_resume = _build_dashboard_state()
    assert state_resume["config"]["paused"] is False
    assert state_resume["config"]["auto_hook_enabled"] is False

    # app_set_paused 只传 auto_hook_enabled：paused 保持原值
    res_hook_on = app_set_paused(auto_hook_enabled=True)
    assert res_hook_on.is_error is False
    assert res_hook_on.structured_content["paused"] is False
    assert res_hook_on.structured_content["auto_hook_enabled"] is True
    state_hook_on = _build_dashboard_state()
    assert state_hook_on["config"]["paused"] is False
    assert state_hook_on["config"]["auto_hook_enabled"] is True

    # 同时切换两项且状态同步落盘
    res_both = app_set_paused(paused=True, auto_hook_enabled=False)
    assert res_both.is_error is False
    assert res_both.structured_content["paused"] is True
    assert res_both.structured_content["auto_hook_enabled"] is False
    assert res_both.structured_content["state"]["config"]["paused"] is True
    assert res_both.structured_content["state"]["config"]["auto_hook_enabled"] is False
    state_after = _build_dashboard_state()
    assert state_after["config"]["paused"] is True
    assert state_after["config"]["auto_hook_enabled"] is False
    persisted_after = json.loads(global_cfg.read_text(encoding="utf-8"))
    assert persisted_after["paused"] is True
    assert persisted_after["auto_hook_enabled"] is False


def _fail_stub(stub_name: str):
    def _stub(*_args, **_kwargs):
        pytest.fail(f"`{stub_name}` 不应在桥接暂停时被调用")

    return _stub


def test_paused_guard_blocks_all_dispatch_tools(tmp_path: Path, monkeypatch) -> None:
    _isolate_switch_env(monkeypatch)
    cfg_file = tmp_path / "bridge.config.json"
    cfg_file.write_text(json.dumps({"paused": True}), encoding="utf-8")
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(cfg_file))
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    ws = tmp_path / "repo"
    ws.mkdir()

    monkeypatch.setattr(
        "local_cli_bridge.server.invoke_scan_engine", _fail_stub("invoke_scan_engine")
    )
    monkeypatch.setattr(
        "local_cli_bridge.server.invoke_doubao_code", _fail_stub("invoke_doubao_code")
    )
    monkeypatch.setattr(
        "local_cli_bridge.server.invoke_workbuddy", _fail_stub("invoke_workbuddy")
    )
    monkeypatch.setattr(
        "local_cli_bridge.server.run_relay_execution", _fail_stub("run_relay_execution")
    )
    monkeypatch.setattr(
        "local_cli_bridge.server.invoke_local_llm", _fail_stub("invoke_local_llm")
    )

    for fn_res in (
        scan_with_doubao(str(ws), "扫描任务"),
        execute_with_doubao(str(ws), "开发任务"),
        execute_with_workbuddy(str(ws), "修复任务"),
        execute_with_qoder(str(ws), "接力任务"),
        execute_with_local_llm(str(ws), "本地任务"),
    ):
        assert "[mcp-cli-relay 已暂停]" in fn_res

    # 旧配置 relay_enabled=False 同样兼容为暂停拦截
    cfg_file.write_text(json.dumps({"relay_enabled": False}), encoding="utf-8")
    assert "[mcp-cli-relay 已暂停]" in scan_with_doubao(str(ws), "扫描任务")


def test_unpaused_auto_hook_off_does_not_block_scan(tmp_path: Path, monkeypatch) -> None:
    _isolate_switch_env(monkeypatch)
    cfg_file = tmp_path / "bridge.config.json"
    cfg_file.write_text(
        json.dumps({"paused": False, "auto_hook_enabled": False}),
        encoding="utf-8",
    )
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(cfg_file))
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(tmp_path / "stats.jsonl"))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(tmp_path / "quotas.json"))
    monkeypatch.setenv("BRIDGE_PERSIST_JOBS", "0")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    ws = tmp_path / "repo"
    ws.mkdir()

    def fake_scan(workspace, task, model, cfg, *args, **kwargs):
        return EngineInvocationResult(
            ok=True,
            output="全库扫描摘要OK",
            reason="",
            engine="doubao",
            model=cfg.doubao_model,
        )

    monkeypatch.setattr("local_cli_bridge.server.invoke_scan_engine", fake_scan)

    result = scan_with_doubao(str(ws), "扫描任务", wait_sec=2.0)
    assert "[mcp-cli-relay 已暂停]" not in result
    assert "[scan_with_doubao 成功" in result
    assert "全库扫描摘要OK" in result


def test_bundled_dashboard_html_includes_pause_controls() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    html_path = repo_root / "src" / "local_cli_bridge" / "ui" / "dashboard.html"
    html = html_path.read_text(encoding="utf-8")
    assert "app_set_paused" in html
    assert "toggle-pause" in html
    assert "switch-auto-hook" in html
    # esbuild 压缩会把中文字面量转义为 \uXXXX（如 暂停 -> \u6682\u505c），
    # 统一小写后比对转义序列，同时兼容未转义的原始中文。
    assert "暂停" in html or "\\u6682\\u505c" in html.lower()
    # 已删除的旧接力开关入口不得残留在打包产物中。
    assert "app_set_relay_mode" not in html
    assert "switch-relay" not in html
    assert "toggle-relay" not in html
