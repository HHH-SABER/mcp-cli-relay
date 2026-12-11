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
)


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
