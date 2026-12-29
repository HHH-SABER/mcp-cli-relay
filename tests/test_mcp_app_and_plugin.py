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
    app_set_relay_mode,
    app_unlock_pool,
    app_upsert_custom_engine,
    execute_with_doubao,
    execute_with_qoder,
    execute_with_workbuddy,
    list_bridge_jobs,
    manage_quota_budget,
    mcp,
    open_relay_dashboard,
    relay_dashboard_html,
    scan_with_doubao,
    set_relay_mode,
    wait_bridge_job,
)

_SWITCH_ENV_VARS = (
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
        "app_unlock_pool",
    ):
        assert by_name[app_only_tool].meta == {"ui": {"visibility": ["app"]}}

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
    env.pop("BRIDGE_DISABLE_AUTO_HOOK", None)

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


def test_pre_invocation_hook_relay_switch_matrix(tmp_path: Path) -> None:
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

    def run_hook(cfg_payload: dict | None) -> dict:
        if cfg_payload is None:
            cfg_file.unlink(missing_ok=True)
        else:
            cfg_file.write_text(json.dumps(cfg_payload), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps(
                {"invocationNum": 0, "lastUserInput": "帮我修复登录页按钮重叠的 bug"},
                ensure_ascii=False,
            ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=5,
        )
        assert proc.returncode == 0
        return json.loads(proc.stdout)

    # Case 1: both switches on (default, no config file) -> injects auto reminder
    out_on = run_hook(None)
    msg_on = out_on["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[mcp-cli-relay 自动协作提醒]" in msg_on
    assert out_on["terminationBehavior"] == ""

    # Case 2: relay on but auto hook off -> silent {}
    assert run_hook({"relay_enabled": True, "auto_hook_enabled": False}) == {}

    # Case 3: relay off overrides the static routing rules -> closed notice
    out_off = run_hook({"relay_enabled": False})
    msg_off = out_off["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[mcp-cli-relay 状态: 已关闭]" in msg_off
    assert "严禁调用 scan_with_doubao" in msg_off


def test_set_relay_mode_query_and_persist(tmp_path: Path, monkeypatch) -> None:
    _isolate_switch_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    # conftest.py autouse fixture 已将 config.default_config_path / server.default_config_path
    # 与 BRIDGE_CONFIG_PATH 一并隔离到该路径，这里直接沿用同一落盘位置。
    expected_cfg = tmp_path / "_isolated_bridge.config.json"

    queried = json.loads(set_relay_mode())
    assert queried["ok"] is True
    assert queried["relay_enabled"] is True
    assert queried["auto_hook_enabled"] is True
    assert queried["env_overrides"] == []
    assert queried["config_path"] == str(expected_cfg)

    updated = json.loads(set_relay_mode(relay_enabled=False, auto_hook_enabled=False))
    assert updated["relay_enabled"] is False
    assert updated["auto_hook_enabled"] is False

    persisted = json.loads(expected_cfg.read_text(encoding="utf-8"))
    assert persisted["relay_enabled"] is False
    assert persisted["auto_hook_enabled"] is False

    requery = json.loads(set_relay_mode())
    assert requery["relay_enabled"] is False
    assert requery["auto_hook_enabled"] is False


def test_app_relay_mode_tools_and_dashboard_state(tmp_path: Path, monkeypatch) -> None:
    _isolate_switch_env(monkeypatch)
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(tmp_path / "stats.jsonl"))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(tmp_path / "quotas.json"))
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    # conftest.py autouse fixture 已同时 patch config 与 server 的 default_config_path，
    # 这里无需再单独 patch；直接复用同一隔离路径校验落盘内容。
    global_cfg = tmp_path / "_isolated_bridge.config.json"

    res_save = app_save_bridge_config(relay_enabled=False, auto_hook_enabled=False)
    assert res_save.is_error is False
    assert res_save.structured_content["ok"] is True
    saved = res_save.structured_content["saved"]["saved"]
    assert saved["relay_enabled"] is False
    assert saved["auto_hook_enabled"] is False
    persisted = json.loads(global_cfg.read_text(encoding="utf-8"))
    assert persisted["relay_enabled"] is False
    assert persisted["auto_hook_enabled"] is False

    state = _build_dashboard_state()
    assert state["config"]["relay_enabled"] is False
    assert state["config"]["auto_hook_enabled"] is False

    res_toggle = app_set_relay_mode(relay_enabled=True)
    assert res_toggle.is_error is False
    assert res_toggle.structured_content["ok"] is True
    assert res_toggle.structured_content["relay_enabled"] is True
    assert res_toggle.structured_content["auto_hook_enabled"] is False

    state_after = _build_dashboard_state()
    assert state_after["config"]["relay_enabled"] is True
    assert state_after["config"]["auto_hook_enabled"] is False


def _fail_stub(stub_name: str):
    def _stub(*_args, **_kwargs):
        pytest.fail(f"`{stub_name}` 不应在接力总开关关闭时被调用")

    return _stub


def test_relay_disabled_guard_blocks_all_dispatch_tools(tmp_path: Path, monkeypatch) -> None:
    _isolate_switch_env(monkeypatch)
    cfg_file = tmp_path / "bridge.config.json"
    cfg_file.write_text(json.dumps({"relay_enabled": False}), encoding="utf-8")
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

    for fn_res in (
        scan_with_doubao(str(ws), "扫描任务"),
        execute_with_doubao(str(ws), "开发任务"),
        execute_with_workbuddy(str(ws), "修复任务"),
        execute_with_qoder(str(ws), "接力任务"),
    ):
        assert "[mcp-cli-relay 已关闭]" in fn_res or "[mcp-cli-relay 已暂停]" in fn_res


def test_relay_on_auto_hook_off_does_not_block_scan(tmp_path: Path, monkeypatch) -> None:
    _isolate_switch_env(monkeypatch)
    cfg_file = tmp_path / "bridge.config.json"
    cfg_file.write_text(
        json.dumps({"relay_enabled": True, "auto_hook_enabled": False}),
        encoding="utf-8",
    )
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(cfg_file))
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(tmp_path / "stats.jsonl"))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(tmp_path / "quotas.json"))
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
    assert "[mcp-cli-relay 已关闭]" not in result
    assert "[scan_with_doubao 成功" in result
    assert "全库扫描摘要OK" in result


def test_bundled_dashboard_html_includes_relay_toggle() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    html_path = repo_root / "src" / "local_cli_bridge" / "ui" / "dashboard.html"
    html = html_path.read_text(encoding="utf-8")
    assert "app_set_relay_mode" in html
    assert "toggle-pause" in html
    assert "switch-relay" in html
    assert "switch-auto-hook" in html
    # esbuild 压缩会把中文字面量转义为 \uXXXX（如 暂停 -> \u6682\u505c），
    # 统一小写后比对转义序列，同时兼容未转义的原始中文。
    assert "暂停" in html or "\\u6682\\u505c" in html.lower()
