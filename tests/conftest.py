"""Pytest global fixtures isolating user-level quota, stats, and config files."""

from __future__ import annotations

from pathlib import Path
import pytest


@pytest.fixture(autouse=True)
def _isolate_bridge_user_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any unit test from reading or mutating the user's real ~/.local-cli-bridge/ files."""
    isolated_stats = tmp_path / "_isolated_stats.jsonl"
    isolated_quota = tmp_path / "_isolated_quotas.json"
    isolated_cfg = tmp_path / "_isolated_bridge.config.json"

    monkeypatch.setenv("BRIDGE_STATS_PATH", str(isolated_stats))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(isolated_quota))
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(isolated_cfg))

    import local_cli_bridge.config as cfg_mod
    import local_cli_bridge.server as srv_mod

    monkeypatch.setattr(cfg_mod, "default_config_path", lambda: isolated_cfg)
    monkeypatch.setattr(srv_mod, "default_config_path", lambda: isolated_cfg)
