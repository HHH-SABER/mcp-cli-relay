"""Unit tests for the native MCP App dashboard, app-only tools, and Antigravity plugin."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import mcp.types as mcp_types

from local_cli_bridge.config import save_user_config_updates
from local_cli_bridge.server import (
    APP_URI,
    app_calibrate_pool,
    app_deduct_external,
    app_delete_custom_engine,
    app_discover_clis,
    app_get_dashboard_state,
    app_reconcile_stats,
    app_run_health_check,
    app_save_bridge_config,
    app_upsert_custom_engine,
    manage_quota_budget,
    mcp,
    open_relay_dashboard,
    relay_dashboard_html,
)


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
