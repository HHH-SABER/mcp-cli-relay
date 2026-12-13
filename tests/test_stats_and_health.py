"""Unit tests for JSONL statistics recording and shallow/deep health checks."""

from __future__ import annotations

import json
from pathlib import Path

from local_cli_bridge.server import check_bridge_health, get_bridge_stats
from local_cli_bridge.stats import StatsRecorder
from local_cli_bridge.telemetry import UsageMetrics


def test_stats_recorder_and_tool_summary(tmp_path: Path, monkeypatch) -> None:
    stats_file = tmp_path / "stats.jsonl"
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(stats_file))

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    recorder = StatsRecorder(stats_file)
    recorder.record(
        "scan_with_doubao",
        "doubao",
        "scan",
        True,
        120,
        output_chars=300,
        workspace=str(ws_a),
        model="deepseek-v4",
        task_summary="扫描代码",
        usage=UsageMetrics(estimated_credits=0.01, usage_source="estimated"),
    )
    recorder.record(
        "execute_with_qoder",
        "workbuddy",
        "Tier 2",
        True,
        450,
        fallback_count=1,
        workspace=str(ws_a),
        model="glm-5.3",
        task_summary="修改接口",
        changed_files=[" M a.py", " M b.py"],
        usage=UsageMetrics(
            input_tokens=400,
            output_tokens=150,
            reported_credits=0.25,
            estimated_credits=0.25,
            usage_source="reported",
        ),
    )
    recorder.record(
        "execute_with_qoder",
        "none",
        "none",
        False,
        300,
        fallback_count=3,
        reason="all_failed",
        workspace=str(ws_b),
    )

    summary = json.loads(get_bridge_stats(limit=10))
    assert summary["total_calls"] == 3
    assert summary["success_calls"] == 2
    assert summary["fallback_triggered_calls"] == 2
    assert summary["total_input_tokens"] == 400
    assert summary["total_output_tokens"] == 150
    assert summary["total_reported_credits"] == 0.25
    assert summary["total_changed_files"] == 2
    assert summary["by_engine"]["doubao"] == 1
    assert summary["by_engine"]["workbuddy"] == 1
    assert len(summary["recent"]) == 3

    md = get_bridge_stats(limit=10, workspace_dir=str(ws_a), since_minutes=60, format="markdown")
    assert "### 协作分工与消耗战报" in md
    assert "`scan_with_doubao`" in md
    assert "改 2 文件" in md
    assert "all_failed" not in md
    assert "Antigravity 主大脑" in md
    assert "实际入账记扣" in md


def test_check_bridge_health_shallow_and_deep_redacts_tokens(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(tmp_path / "stats.jsonl"))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(tmp_path / "quotas.json"))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(
        "local_cli_bridge.engines.resolve_cli",
        lambda names: f"/mock/bin/{names[0]}",
    )

    shallow = json.loads(check_bridge_health(deep=False))
    assert shallow["server"] == "local-cli-bridge"
    assert shallow["clis"]["doubao"]["available"] is True
    assert "quota_ledger" in shallow
    assert "version" not in shallow["clis"]["doubao"]

    def fake_run(cmd, cwd=None, stdin_text=None, timeout_sec=0):  # noqa: ARG001
        if "auth" in cmd:
            return True, 0, "logged_in=true token=super_secret_token_value", ""
        if "model" in cmd and "list" in cmd:
            return (
                True,
                0,
                json.dumps(
                    {
                        "type": "result",
                        "result": {
                            "type": "model_list",
                            "models": [{"id": "person-deepseek-v4-1-flash-261017"}],
                        },
                    }
                ),
                "",
            )
        if "--list-models" in cmd:
            return True, 0, "MODEL\nMiniMax-M4\nGLM-5.3-Flash\n", ""
        return True, 0, "1.2.3", ""

    monkeypatch.setattr("local_cli_bridge.engines.run_cli_subprocess", fake_run)

    deep = json.loads(check_bridge_health(deep=True))
    assert deep["clis"]["doubao"]["version"]["summary"] == "1.2.3"
    assert deep["clis"]["doubao"]["models_probe"]["configured_scan_model_available"] is True
    assert deep["clis"]["qoder"]["models_probe"]["configured_model_available"] is True
    auth_summary = deep["clis"]["doubao"]["auth_status"]["summary"]
    assert "super_secret_token_value" not in auth_summary
    assert "token=***" in auth_summary
