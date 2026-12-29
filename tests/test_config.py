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
    "BRIDGE_RELAY_ENABLED",
    "BRIDGE_DISABLED",
    "BRIDGE_AUTO_HOOK_ENABLED",
    "BRIDGE_DISABLE_AUTO_HOOK",
)


def _isolate_switch_env(monkeypatch) -> None:
    """Clear relay/hook switch env vars so host machine residue never leaks in."""
    for name in _SWITCH_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("BRIDGE_CONFIG_PATH", raising=False)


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


def test_load_config_defaults_when_no_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("BRIDGE_CONFIG_PATH", raising=False)
    monkeypatch.delenv("BRIDGE_SCAN_ENGINE", raising=False)
    monkeypatch.delenv("BRIDGE_RELAY_CHAIN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    cfg = load_config(tmp_path)
    assert cfg.config_source == "builtin_defaults"
    assert cfg.scan_engine == "doubao"
    assert cfg.relay_chain == DEFAULT_RELAY_CHAIN


def test_resolve_cli_finds_in_extra_dirs(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("local_cli_bridge.config.shutil.which", lambda _name: None)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    exe_name = "mytool.cmd" if Path("C:/").drive else "mytool"
    target = fake_bin / exe_name
    target.write_text("echo ok", encoding="utf-8")

    found = resolve_cli(["mytool"], extra_dirs=[fake_bin])
    assert found == str(target)


def test_relay_switch_defaults_are_enabled(tmp_path: Path, monkeypatch) -> None:
    _isolate_switch_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    cfg = load_config(tmp_path)
    assert cfg.relay_enabled is True
    assert cfg.auto_hook_enabled is True


def test_save_user_config_updates_bool_switches_atomic_and_persisted(
    tmp_path: Path, monkeypatch
) -> None:
    _isolate_switch_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    target = tmp_path / ".local-cli-bridge" / "bridge.config.json"

    save_user_config_updates({"relay_enabled": True, "auto_hook_enabled": True}, target_path=target)

    # Non-bool values (e.g. integer 0) must never overwrite a bool switch.
    save_user_config_updates({"relay_enabled": 0, "auto_hook_enabled": 0}, target_path=target)
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["relay_enabled"] is True
    assert saved["auto_hook_enabled"] is True

    # Atomic write: no leftover temp files next to the config file.
    leftovers = [p for p in target.parent.iterdir() if p.name != target.name]
    assert leftovers == []

    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(target))
    cfg = load_config()
    assert cfg.relay_enabled is True
    assert cfg.auto_hook_enabled is True

    save_user_config_updates({"relay_enabled": False, "auto_hook_enabled": False}, target_path=target)
    cfg_after = load_config()
    assert cfg_after.relay_enabled is False
    assert cfg_after.auto_hook_enabled is False
    persisted = json.loads(target.read_text(encoding="utf-8"))
    assert persisted["relay_enabled"] is False
    assert persisted["auto_hook_enabled"] is False


def test_relay_switch_env_overrides(tmp_path: Path, monkeypatch) -> None:
    _isolate_switch_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    assert load_config(tmp_path).relay_enabled is True
    assert load_config(tmp_path).auto_hook_enabled is True

    monkeypatch.setenv("BRIDGE_RELAY_ENABLED", "0")
    assert load_config(tmp_path).relay_enabled is False
    monkeypatch.delenv("BRIDGE_RELAY_ENABLED")

    monkeypatch.setenv("BRIDGE_DISABLED", "1")
    assert load_config(tmp_path).relay_enabled is False
    monkeypatch.delenv("BRIDGE_DISABLED")

    monkeypatch.setenv("BRIDGE_DISABLE_AUTO_HOOK", "1")
    assert load_config(tmp_path).auto_hook_enabled is False
    monkeypatch.delenv("BRIDGE_DISABLE_AUTO_HOOK")

    monkeypatch.setenv("BRIDGE_AUTO_HOOK_ENABLED", "0")
    assert load_config(tmp_path).auto_hook_enabled is False
    monkeypatch.delenv("BRIDGE_AUTO_HOOK_ENABLED")

    # BRIDGE_RELAY_ENABLED takes precedence over BRIDGE_DISABLED.
    monkeypatch.setenv("BRIDGE_RELAY_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_DISABLED", "1")
    assert load_config(tmp_path).relay_enabled is True


def test_workspace_config_inherits_global_relay_switches(tmp_path: Path, monkeypatch) -> None:
    _isolate_switch_env(monkeypatch)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    global_cfg = tmp_path / ".local-cli-bridge" / "bridge.config.json"
    global_cfg.parent.mkdir(parents=True)
    global_cfg.write_text(
        json.dumps({"relay_enabled": False, "auto_hook_enabled": False}),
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
    assert cfg.relay_enabled is False
    assert cfg.auto_hook_enabled is False

    # Workspace explicitly enabling relay wins over the global default.
    ws_cfg.write_text(
        json.dumps({"doubao_model": "WS-Doubao", "relay_enabled": True}),
        encoding="utf-8",
    )
    cfg_ws_explicit = load_config(ws)
    assert cfg_ws_explicit.relay_enabled is True
    assert cfg_ws_explicit.auto_hook_enabled is False
