"""Unit tests for configuration loading, CLI discovery, and API key checks."""

from __future__ import annotations

import json
from pathlib import Path

from local_cli_bridge.config import (
    DEFAULT_RELAY_CHAIN,
    candidate_cli_dirs,
    is_api_key_configured,
    load_config,
    resolve_cli,
    save_user_config_updates,
)

_SWITCH_ENV_VARS = (
    "BRIDGE_PAUSED",
    "BRIDGE_RELAY_ENABLED",
    "BRIDGE_DISABLED",
    "BRIDGE_AUTO_HOOK_ENABLED",
    "BRIDGE_DISABLE_AUTO_HOOK",
)

# Every env var read by load_config(); cleared so host-machine residue never
# leaks into file/default assertions.
_CONFIG_ENV_VARS = _SWITCH_ENV_VARS + (
    "BRIDGE_CONFIG_PATH",
    "BRIDGE_SCAN_ENGINE",
    "BRIDGE_RELAY_CHAIN",
    "BRIDGE_HANDOFF_PATH",
    "BRIDGE_JSON_OUTPUT",
    "BRIDGE_STATS_PATH",
    "BRIDGE_QUOTA_PATH",
    "BRIDGE_MCP_SOFT_WAIT_SEC",
    "DOUBAO_MODEL",
    "DOUBAO_SCAN_EFFORT",
    "DOUBAO_CODE_MODEL",
    "DOUBAO_CODE_EFFORT",
    "DOUBAO_CODE_PERMISSION_MODE",
    "DOUBAO_TIMEOUT_SEC",
    "QODER_MODEL",
    "QODER_HARD_MODEL",
    "QODER_HARD_EFFORT",
    "WORKBUDDY_MODEL",
    "WORKBUDDY_FALLBACK_MODEL",
    "WORKBUDDY_PERMISSION_MODE",
    "WORKBUDDY_HARD_MODEL",
    "WORKBUDDY_HARD_EFFORT",
    "WORKBUDDY_NO_SESSION_PERSISTENCE",
    "GEMINI_API_KEY",
    "GEMINI_FALLBACK_MODEL",
    "GEMINI_API_TIMEOUT_SEC",
    "LOCAL_LLM_BASE_URL",
    "LOCAL_LLM_MODEL",
    "LOCAL_LLM_SCAN_MODEL",
    "LOCAL_LLM_API_KEY",
    "LOCAL_LLM_TIMEOUT_SEC",
    "CODING_CLI_TIMEOUT_SEC",
    "HEALTH_PROBE_TIMEOUT_SEC",
)


def _isolate_switch_env(monkeypatch) -> None:
    """Clear pause/hook switch env vars so host machine residue never leaks in."""
    for name in _SWITCH_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _isolate_config_env(monkeypatch) -> None:
    """Clear all config-related env vars so file/default assertions stay deterministic."""
    for name in _CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_candidate_cli_dirs_windows_and_posix() -> None:
    nt_dirs = candidate_cli_dirs("nt")
    posix_dirs = candidate_cli_dirs("posix")

    assert any("npm" in str(p).lower() for p in nt_dirs)
    assert any("qoder" in str(p).lower() for p in nt_dirs)
    assert Path("/opt/homebrew/bin") in posix_dirs
    assert Path("/usr/local/bin") in posix_dirs


def test_is_api_key_configured_rejects_placeholders_and_accepts_valid() -> None:
    assert not is_api_key_configured(None)
    assert not is_api_key_configured("")
    assert not is_api_key_configured("替换为真实API_Key")
    assert not is_api_key_configured("your_gemini_api_key_here")
    assert not is_api_key_configured("short_key")
    assert not is_api_key_configured("test_key_中文字符_invalid_123456")
    assert is_api_key_configured("test_dummy_valid_ascii_key_123456")


def test_load_config_precedence_env_over_file(tmp_path: Path, monkeypatch) -> None:
    _isolate_config_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    config_file = tmp_path / "bridge.config.json"
    config_file.write_text(
        json.dumps(
            {
                "qoder_model": "FileModel-Q",
                "workbuddy_model": "FileModel-W",
                "scan_engine": "file_scanner",
                "relay_chain": ["workbuddy", "qoder"],
                "json_output_mode": True,
                "credit_multipliers": {"file_scanner": 0.02, "qoder": 0.3},
                "handoff_path": ".bridge/HANDOFF.md",
                "custom_engines": {
                    "codex": {
                        "executables": ["codex"],
                        "args": ["exec", "-C", "{workspace}", "-"],
                        "timeout_sec": 450,
                        "model": "gpt-5-codex",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(config_file))
    monkeypatch.setenv("QODER_MODEL", "EnvModel-Q")
    monkeypatch.setenv("BRIDGE_SCAN_ENGINE", "env_scanner")
    monkeypatch.setenv("BRIDGE_RELAY_CHAIN", "qoder,codex,gemini_api")
    monkeypatch.setenv("BRIDGE_JSON_OUTPUT", "false")

    cfg = load_config(tmp_path)
    assert cfg.config_source == str(config_file)
    assert cfg.qoder_model == "EnvModel-Q"
    assert cfg.workbuddy_model == "FileModel-W"
    assert cfg.scan_engine == "env_scanner"
    assert cfg.relay_chain == ("qoder", "codex", "gemini_api")
    assert cfg.json_output_mode is False
    assert cfg.credit_multipliers["qoder"] == 0.3
    assert cfg.credit_multipliers["doubao"] == 0.01
    assert cfg.handoff_path == ".bridge/HANDOFF.md"
    assert "codex" in cfg.custom_engines
    assert cfg.custom_engines["codex"].timeout_sec == 450
    assert cfg.paused is False
    assert cfg.auto_hook_enabled is True


def test_load_config_defaults_when_no_file(tmp_path: Path, monkeypatch) -> None:
    _isolate_config_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    cfg = load_config(tmp_path)
    assert cfg.config_source == "builtin_defaults"
    assert cfg.scan_engine == "doubao"
    assert cfg.relay_chain == DEFAULT_RELAY_CHAIN
    assert cfg.paused is False
    assert cfg.auto_hook_enabled is True


def test_resolve_cli_finds_in_extra_dirs(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("local_cli_bridge.config.shutil.which", lambda _name: None)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    exe_name = "mytool.cmd" if Path("C:/").drive else "mytool"
    target = fake_bin / exe_name
    target.write_text("echo ok", encoding="utf-8")

    found = resolve_cli(["mytool"], extra_dirs=[fake_bin])
    assert found == str(target)


def test_pause_switch_defaults_are_unpaused_and_hook_enabled(
    tmp_path: Path, monkeypatch
) -> None:
    _isolate_config_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    cfg = load_config(tmp_path)
    assert cfg.paused is False
    assert cfg.auto_hook_enabled is True


def test_save_user_config_updates_bool_switches_atomic_and_persisted(
    tmp_path: Path, monkeypatch
) -> None:
    _isolate_config_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    target = tmp_path / ".local-cli-bridge" / "bridge.config.json"
    target.parent.mkdir(parents=True)
    # 遗留旧键 relay_enabled=True：写入 paused 后应自动清理旧键。
    target.write_text(
        json.dumps({"relay_enabled": True, "auto_hook_enabled": True}),
        encoding="utf-8",
    )

    save_user_config_updates(
        {"paused": True, "auto_hook_enabled": False}, target_path=target
    )
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["paused"] is True
    assert saved["auto_hook_enabled"] is False
    assert "relay_enabled" not in saved

    # Non-bool values (e.g. integer 0) must never overwrite a bool switch.
    save_user_config_updates({"paused": 0, "auto_hook_enabled": 0}, target_path=target)
    saved_invalid = json.loads(target.read_text(encoding="utf-8"))
    assert saved_invalid["paused"] is True
    assert saved_invalid["auto_hook_enabled"] is False
    assert "relay_enabled" not in saved_invalid

    # Atomic write: no leftover temp files next to the config file.
    leftovers = [p for p in target.parent.iterdir() if p.name != target.name]
    assert leftovers == []

    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(target))
    cfg = load_config()
    assert cfg.paused is True
    assert cfg.auto_hook_enabled is False

    save_user_config_updates(
        {"paused": False, "auto_hook_enabled": True}, target_path=target
    )
    cfg_after = load_config()
    assert cfg_after.paused is False
    assert cfg_after.auto_hook_enabled is True
    persisted = json.loads(target.read_text(encoding="utf-8"))
    assert persisted["paused"] is False
    assert persisted["auto_hook_enabled"] is True
    assert "relay_enabled" not in persisted


def test_legacy_relay_enabled_config_maps_to_paused(tmp_path: Path, monkeypatch) -> None:
    _isolate_config_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    config_file = tmp_path / "bridge.config.json"
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(config_file))

    # 只有旧键 relay_enabled=False -> paused=True
    config_file.write_text(json.dumps({"relay_enabled": False}), encoding="utf-8")
    cfg = load_config(tmp_path)
    assert cfg.paused is True
    assert cfg.auto_hook_enabled is True

    # 旧键 relay_enabled=True -> paused=False
    config_file.write_text(json.dumps({"relay_enabled": True}), encoding="utf-8")
    cfg_enabled = load_config(tmp_path)
    assert cfg_enabled.paused is False

    # 同时存在 paused 与旧键时，以 paused 为准
    config_file.write_text(
        json.dumps({"paused": False, "relay_enabled": False}), encoding="utf-8"
    )
    assert load_config(tmp_path).paused is False


def test_pause_switch_env_overrides(tmp_path: Path, monkeypatch) -> None:
    _isolate_config_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    config_file = tmp_path / "bridge.config.json"
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(config_file))

    # 优先级：BRIDGE_PAUSED > BRIDGE_RELAY_ENABLED（取反） > BRIDGE_DISABLED > 文件值
    cases = [
        ({"paused": False}, {}, False),
        ({"paused": True}, {}, True),
        ({"paused": False}, {"BRIDGE_DISABLED": "1"}, True),
        ({"paused": True}, {"BRIDGE_DISABLED": "0"}, False),
        ({"paused": False}, {"BRIDGE_RELAY_ENABLED": "0"}, True),
        ({"paused": True}, {"BRIDGE_RELAY_ENABLED": "1"}, False),
        ({"paused": True}, {"BRIDGE_RELAY_ENABLED": "1", "BRIDGE_DISABLED": "1"}, False),
        ({"paused": False}, {"BRIDGE_RELAY_ENABLED": "0", "BRIDGE_DISABLED": "0"}, True),
        ({"paused": True}, {"BRIDGE_RELAY_ENABLED": "0", "BRIDGE_PAUSED": "0"}, False),
        ({"paused": False}, {"BRIDGE_RELAY_ENABLED": "1", "BRIDGE_PAUSED": "1"}, True),
        ({"paused": False}, {"BRIDGE_DISABLED": "1", "BRIDGE_PAUSED": "0"}, False),
        ({"relay_enabled": False}, {}, True),
        ({"relay_enabled": True}, {}, False),
        ({"relay_enabled": False}, {"BRIDGE_PAUSED": "0"}, False),
    ]
    for file_payload, extra_env, expected_paused in cases:
        _isolate_switch_env(monkeypatch)
        config_file.write_text(json.dumps(file_payload), encoding="utf-8")
        for name, value in extra_env.items():
            monkeypatch.setenv(name, value)
        assert load_config(tmp_path).paused is expected_paused, (file_payload, extra_env)


def test_auto_hook_switch_env_overrides(tmp_path: Path, monkeypatch) -> None:
    _isolate_config_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    config_file = tmp_path / "bridge.config.json"
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(config_file))

    # 文件值生效
    config_file.write_text(json.dumps({"auto_hook_enabled": False}), encoding="utf-8")
    assert load_config(tmp_path).auto_hook_enabled is False

    # BRIDGE_AUTO_HOOK_ENABLED 覆盖文件值
    monkeypatch.setenv("BRIDGE_AUTO_HOOK_ENABLED", "1")
    assert load_config(tmp_path).auto_hook_enabled is True
    monkeypatch.delenv("BRIDGE_AUTO_HOOK_ENABLED")

    # BRIDGE_DISABLE_AUTO_HOOK 取反后覆盖文件值
    config_file.write_text(json.dumps({"auto_hook_enabled": True}), encoding="utf-8")
    monkeypatch.setenv("BRIDGE_DISABLE_AUTO_HOOK", "1")
    assert load_config(tmp_path).auto_hook_enabled is False
    monkeypatch.delenv("BRIDGE_DISABLE_AUTO_HOOK")

    monkeypatch.setenv("BRIDGE_AUTO_HOOK_ENABLED", "0")
    assert load_config(tmp_path).auto_hook_enabled is False


def test_workspace_config_inherits_global_pause_switches(
    tmp_path: Path, monkeypatch
) -> None:
    _isolate_config_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    global_cfg = tmp_path / ".local-cli-bridge" / "bridge.config.json"
    global_cfg.parent.mkdir(parents=True)
    global_cfg.write_text(
        json.dumps({"paused": True, "auto_hook_enabled": False}),
        encoding="utf-8",
    )
    monkeypatch.setattr("local_cli_bridge.config.default_config_path", lambda: global_cfg)

    ws = tmp_path / "ws"
    ws.mkdir()
    ws_cfg = ws / "bridge.config.json"
    ws_cfg.write_text(json.dumps({"doubao_model": "WS-Doubao"}), encoding="utf-8")

    cfg = load_config(ws)
    assert cfg.config_source == str(ws_cfg)
    assert cfg.doubao_model == "WS-Doubao"
    assert cfg.paused is True
    assert cfg.auto_hook_enabled is False

    # Workspace explicitly setting paused wins over the global default, while
    # the untouched auto_hook_enabled still inherits the global default.
    ws_cfg.write_text(
        json.dumps({"doubao_model": "WS-Doubao", "paused": False}),
        encoding="utf-8",
    )
    cfg_ws_explicit = load_config(ws)
    assert cfg_ws_explicit.paused is False
    assert cfg_ws_explicit.auto_hook_enabled is False

    # Workspace explicitly setting both switches wins over the global default.
    ws_cfg.write_text(
        json.dumps(
            {"doubao_model": "WS-Doubao", "paused": False, "auto_hook_enabled": True}
        ),
        encoding="utf-8",
    )
    cfg_ws_both = load_config(ws)
    assert cfg_ws_both.paused is False
    assert cfg_ws_both.auto_hook_enabled is True

    # Global legacy relay_enabled=False is inherited as paused=True.
    global_cfg.write_text(
        json.dumps({"relay_enabled": False, "auto_hook_enabled": False}),
        encoding="utf-8",
    )
    ws_cfg.write_text(json.dumps({"doubao_model": "WS-Doubao"}), encoding="utf-8")
    cfg_legacy_global = load_config(ws)
    assert cfg_legacy_global.paused is True
    assert cfg_legacy_global.auto_hook_enabled is False

    # Workspace legacy relay_enabled=True wins over the global paused=True.
    ws_cfg.write_text(
        json.dumps({"doubao_model": "WS-Doubao", "relay_enabled": True}),
        encoding="utf-8",
    )
    cfg_ws_legacy = load_config(ws)
    assert cfg_ws_legacy.paused is False
    assert cfg_ws_legacy.auto_hook_enabled is False