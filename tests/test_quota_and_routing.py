"""Unit tests for QuotaLedger, smart routing, execute_with_doubao, and manage_quota_budget."""

from __future__ import annotations

import json
from pathlib import Path

from local_cli_bridge.config import BridgeConfig
from local_cli_bridge.engines import select_smart_relay_chain
from local_cli_bridge.quota import QuotaLedger, account_pool_for_engine
from local_cli_bridge.server import (
    execute_with_doubao,
    execute_with_qoder,
    get_bridge_stats,
    manage_quota_budget,
)


def test_quota_ledger_calibrate_deduct_exhaust_and_markdown(tmp_path: Path) -> None:
    assert account_pool_for_engine("doubao_code") == "doubao"
    ledger = QuotaLedger(tmp_path / "quotas.json")

    ledger.calibrate("doubao", 1000.0, low_threshold=300.0, critical_threshold=100.0)
    ledger.calibrate("workbuddy", 200.0, low_threshold=150.0, critical_threshold=50.0)
    assert ledger.get_status("doubao_code") == "healthy"
    assert ledger.get_status("workbuddy") == "healthy"
    assert ledger.get_status("qoder") == "untracked"

    # Deduct from doubao_code -> hits doubao pool
    updated_db = ledger.deduct("doubao_code", 750.0, source="estimated")
    assert updated_db is not None
    assert updated_db["remaining"] == 250.0
    assert ledger.get_status("doubao_code") == "low"

    # Deduct WorkBuddy into critical
    updated_wb = ledger.deduct("workbuddy", 160.0, source="reported")
    assert updated_wb is not None
    assert updated_wb["remaining"] == 40.0
    assert ledger.get_status("workbuddy") == "critical"

    # Mark qoder exhausted
    ledger.mark_exhausted("qoder")
    assert ledger.get_status("qoder") == "exhausted"

    md = ledger.format_markdown_summary()
    assert "`doubao`: 约 **250**（偏低" in md
    assert "`workbuddy`: 约 **40**（告急" in md
    assert "`qoder`: 约 **0**（已耗尽" in md


def test_select_smart_relay_chain_by_workload_difficulty_and_quota(tmp_path: Path) -> None:
    cfg = BridgeConfig(quota_path=tmp_path / "quotas.json")
    ledger = QuotaLedger(cfg.quota_path)
    ledger.calibrate("doubao", 7727.0, 800.0, 200.0)
    ledger.calibrate("workbuddy", 497.83, 150.0, 50.0)
    ledger.calibrate("qoder", 409.0, 120.0, 40.0)

    chain_large, _ = select_smart_relay_chain(cfg, ledger, workload="large", difficulty="normal")
    assert chain_large == ["doubao_code", "workbuddy", "qoder", "gemini_api"]

    chain_small, _ = select_smart_relay_chain(cfg, ledger, workload="small", difficulty="normal")
    assert chain_small == ["workbuddy", "doubao_code", "qoder", "gemini_api"]

    chain_hard, _ = select_smart_relay_chain(cfg, ledger, workload="small", difficulty="hard")
    assert chain_hard == ["qoder", "doubao_code", "workbuddy", "gemini_api"]

    chain_pref, _ = select_smart_relay_chain(cfg, ledger, preferred_engine="workbuddy")
    assert chain_pref[0] == "workbuddy"

    # When workbuddy drops to low, small workload switches priority to doubao_code
    ledger.calibrate("workbuddy", 100.0, 150.0, 50.0)
    chain_small_low, reason_low = select_smart_relay_chain(
        cfg, ledger, workload="small", difficulty="normal"
    )
    assert chain_small_low[0] == "doubao_code"
    assert "余额偏低" in reason_low

    # When qoder hits critical, even hard difficulty demotes qoder below healthy pools
    ledger.calibrate("qoder", 30.0, 120.0, 40.0)
    chain_hard_crit, _ = select_smart_relay_chain(cfg, ledger, difficulty="hard")
    assert chain_hard_crit[0] == "doubao_code"
    assert chain_hard_crit.index("qoder") > chain_hard_crit.index("workbuddy")


def test_execute_with_doubao_coding_mode_and_ledger_deduction(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    stats_file = tmp_path / "stats.jsonl"
    quota_file = tmp_path / "quotas.json"
    empty_cfg = tmp_path / "empty_bridge.config.json"
    empty_cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(stats_file))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(quota_file))
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(empty_cfg))

    manage_quota_budget(action="set", engine="doubao", remaining=7727.0)

    seen_cmds: list[list[str]] = []
    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", lambda _names: "doubao.cmd")
    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: [])

    def fake_run(cmd, _cwd, _stdin, _timeout):
        seen_cmds.append(cmd)
        out_json = json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "result": {"type": "text", "content": "已完成大型重构"},
                "tool_calls": [{"name": "write"}],
            },
            ensure_ascii=False,
        )
        return True, 0, out_json, ""

    monkeypatch.setattr("local_cli_bridge.engines.run_cli_subprocess", fake_run)

    out = execute_with_doubao(str(ws), "完成重构")
    assert "[execute_with_doubao 成功" in out
    assert "[协作回执 |" in out
    assert "--permission-mode" in seen_cmds[0]
    assert "always_allow" in seen_cmds[0]
    assert "--effort" in seen_cmds[0]
    assert "max" in seen_cmds[0]

    status = json.loads(manage_quota_budget(action="status"))
    assert status["pools"]["doubao"]["remaining"] < 7727.0

    md_report = get_bridge_stats(workspace_dir=str(ws), since_minutes=60, format="markdown")
    assert "**各引擎参考余量**" in md_report
    assert "`doubao`" in md_report


def test_execute_with_qoder_smart_routing_deducts_real_workbuddy_credit(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(tmp_path / "stats.jsonl"))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(tmp_path / "quotas.json"))

    manage_quota_budget(action="set", engine="doubao", remaining=7727.0, low_threshold=800.0)
    manage_quota_budget(action="set", engine="workbuddy", remaining=497.83, low_threshold=150.0)
    manage_quota_budget(action="set", engine="qoder", remaining=409.0, low_threshold=120.0)

    monkeypatch.setattr(
        "local_cli_bridge.engines.resolve_cli",
        lambda names: "codebuddy.cmd" if "codebuddy" in names[0] else "doubao.cmd",
    )
    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: [])

    wb_events = [
        {
            "type": "message",
            "role": "assistant",
            "providerData": {"rawUsage": {"credit": 5.5}},
            "content": [{"type": "output_text", "text": "修复完成"}],
        },
        {
            "type": "result",
            "subtype": "success",
            "result": "修复完成",
            "usage": {"input_tokens": 12000, "output_tokens": 300},
        },
    ]
    monkeypatch.setattr(
        "local_cli_bridge.engines.run_cli_subprocess",
        lambda *_a, **_kw: (True, 0, json.dumps(wb_events, ensure_ascii=False), ""),
    )

    out = execute_with_qoder(str(ws), "修一个小 bug", workload="small")
    assert "WorkBuddy CLI" in out
    assert "官方积分: 5.5" in out

    status = json.loads(manage_quota_budget(action="status"))
    assert status["pools"]["workbuddy"]["remaining"] == 492.33


def test_cross_session_reconciliation_and_idempotency(tmp_path: Path, monkeypatch) -> None:
    stats_file = tmp_path / "stats.jsonl"
    quota_file = tmp_path / "quotas.json"
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    empty_cfg = tmp_path / "empty_bridge.config.json"
    empty_cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(stats_file))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(quota_file))
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(empty_cfg))

    manage_quota_budget(action="set", engine="workbuddy", remaining=434.65)

    from local_cli_bridge.stats import StatsRecorder
    from local_cli_bridge.telemetry import UsageMetrics

    recorder = StatsRecorder(stats_file)
    recorder.record(
        "execute_with_workbuddy",
        "workbuddy",
        "direct",
        True,
        60000,
        workspace=str(ws_a),
        model="glm-5.3-flash",
        task_summary="会话 A 任务",
        usage=UsageMetrics(reported_credits=10.5, usage_source="reported"),
        event_id="evt-sess-a",
        session_id="session-alpha",
        deducted_credits=10.5,
        deduct_source="reported",
    )
    recorder.record(
        "execute_with_qoder",
        "workbuddy",
        "Tier 2",
        True,
        30000,
        workspace=str(ws_b),
        model="glm-5.3",
        task_summary="会话 B 任务",
        usage=UsageMetrics(reported_credits=4.15, usage_source="reported"),
        event_id="evt-sess-b",
        session_id="session-beta",
        deducted_credits=4.15,
        deduct_source="reported",
    )

    first = json.loads(manage_quota_budget(action="status"))
    assert first["reconcile_info"]["reconciled_events"] == 2
    assert first["pools"]["workbuddy"]["remaining"] == 420.0
    assert first["pools"]["workbuddy"]["sessions_count_since_calibration"] == 2

    # Second status/reconcile call must be idempotent and never double-deduct
    second = json.loads(manage_quota_budget(action="reconcile"))
    assert second["reconciled"]["reconciled_events"] == 0
    assert second["snapshot"]["pools"]["workbuddy"]["remaining"] == 420.0

    stats_summary = json.loads(get_bridge_stats(workspace_dir=str(ws_a), since_calibration=True))
    assert stats_summary["cross_session_since_calibration"]["sessions_count"] == 2
    assert stats_summary["cross_session_since_calibration"]["total_deducted_credits"] == 14.65


def test_timed_out_tier1_attempt_deducts_and_records_before_fallback(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    stats_file = tmp_path / "stats.jsonl"
    quota_file = tmp_path / "quotas.json"
    empty_cfg = tmp_path / "empty_bridge.config.json"
    empty_cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(stats_file))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(quota_file))
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(empty_cfg))
    monkeypatch.setenv("BRIDGE_SESSION_ID", "session-timeout-test")
    monkeypatch.setenv("BRIDGE_RELAY_CHAIN", "qoder,workbuddy,gemini_api")

    manage_quota_budget(action="set", engine="qoder", remaining=329.0)
    manage_quota_budget(action="set", engine="workbuddy", remaining=434.65)
    manage_quota_budget(action="set", engine="doubao", remaining=7727.0)

    monkeypatch.setattr(
        "local_cli_bridge.engines.resolve_cli",
        lambda names: "qoderclicn.exe" if "qoder" in names[0] else "codebuddy.cmd",
    )
    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: [])

    from local_cli_bridge.engines import EngineInvocationResult

    monkeypatch.setattr(
        "local_cli_bridge.engines.invoke_qoder",
        lambda *_a, **_kw: EngineInvocationResult(
            ok=False,
            output="Qoder CLI 失败（执行超时（超过 600 秒）。）",
            reason="exit_-1",
            engine="qoder",
            model="MiniMax-M4",
            duration_ms=600000,
        ),
    )
    wb_events = [
        {
            "type": "message",
            "role": "assistant",
            "providerData": {"rawUsage": {"credit": 6.5}},
            "content": [{"type": "output_text", "text": "接力完成"}],
        },
        {
            "type": "result",
            "subtype": "success",
            "result": "接力完成",
            "usage": {"input_tokens": 10000, "output_tokens": 500},
        },
    ]
    monkeypatch.setattr(
        "local_cli_bridge.engines.run_cli_subprocess",
        lambda *_a, **_kw: (True, 0, json.dumps(wb_events, ensure_ascii=False), ""),
    )

    out = execute_with_qoder(str(ws), "高难度修复", preferred_engine="qoder")
    assert "WorkBuddy CLI 自动接力" in out

    status = json.loads(manage_quota_budget(action="status"))
    # Qoder timed out for 10 min -> 10 * 3.5 = 35.0 timeout_estimated deducted
    assert status["pools"]["qoder"]["remaining"] == 294.0
    assert status["pools"]["qoder"]["last_deduct_source"] == "timeout_estimated"
    assert status["pools"]["workbuddy"]["remaining"] == 428.15

    lines = stats_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    records = [json.loads(line) for line in lines]
    assert records[0]["engine"] == "qoder"
    assert records[0]["is_relay_attempt"] is True
    assert records[0]["deducted_credits"] == 35.0
    assert records[1]["engine"] == "workbuddy"
    assert records[1]["deducted_credits"] == 6.5


def test_rate_learning_calibration_drift_and_manual_deduct(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(tmp_path / "stats.jsonl"))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(tmp_path / "quotas.json"))

    manage_quota_budget(action="set", engine="workbuddy", remaining=450.0)
    ledger = QuotaLedger(tmp_path / "quotas.json")
    ledger.deduct(
        "workbuddy",
        12.0,
        source="reported",
        event_id="evt-learn-1",
        session_id="s-learn",
        usage_sample={"duration_ms": 120000, "total_tokens": 100000},
    )
    rates = ledger.get_learned_rates("workbuddy")
    assert rates["sample_count"] == 1
    assert rates["credits_per_minute"] == 6.0
    assert rates["credits_per_1k_tokens"] == 0.12

    cal = json.loads(
        manage_quota_budget(action="set", engine="workbuddy", remaining=434.65, note="人工截图标定")
    )
    assert cal["updated"]["previous_expected_remaining"] == 438.0
    assert cal["updated"]["drift"] == -3.35
    assert len(cal["updated"]["calibration_history"]) == 2

    deducted = json.loads(
        manage_quota_budget(action="deduct", engine="workbuddy", amount=4.65, note="桌面端独立对话")
    )
    assert deducted["ok"] is True
    assert deducted["updated"]["remaining"] == 430.0

    # Reconcile must not double-deduct the manual entry already applied
    rec = json.loads(manage_quota_budget(action="reconcile"))
    assert rec["reconciled"]["reconciled_events"] == 0
    assert rec["snapshot"]["pools"]["workbuddy"]["remaining"] == 430.0


def test_concurrent_quota_deductions_are_lossless(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    ledger = QuotaLedger(tmp_path / "quotas.json")
    ledger.calibrate("qoder", 100.0)

    def _worker(idx: int) -> None:
        ledger.deduct("qoder", 1.5, source="reported", event_id=f"conc-{idx}", session_id=f"s-{idx % 3}")

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_worker, range(20)))

    snap = ledger.snapshot()
    assert snap["pools"]["qoder"]["remaining"] == 70.0
    assert snap["pools"]["qoder"]["spent_since_calibration"] == 30.0
    assert snap["pools"]["qoder"]["sessions_count_since_calibration"] == 3


def test_timeout_never_marks_exhausted_and_cooldown_auto_recovers(tmp_path: Path, monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone
    from local_cli_bridge.server import scan_with_doubao

    ws = tmp_path / "repo"
    ws.mkdir()
    stats_file = tmp_path / "stats.jsonl"
    quota_file = tmp_path / "quotas.json"
    empty_cfg = tmp_path / "empty_bridge.config.json"
    empty_cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(stats_file))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(quota_file))
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(empty_cfg))

    manage_quota_budget(action="set", engine="doubao", remaining=7727.0)
    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", lambda _names: "doubao.cmd")
    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: [])
    # Even if partial stdout includes 'quota' / 'login', code=-1 timeout must classify as 'timeout'
    monkeypatch.setattr(
        "local_cli_bridge.engines.run_cli_subprocess",
        lambda *_a, **_kw: (False, -1, "scanning login and quota files...", "执行超时（超过 240 秒）。"),
    )

    out = scan_with_doubao(str(ws), "扫库")
    assert "[scan_with_doubao 失败]" in out

    status = json.loads(manage_quota_budget(action="status"))
    assert status["pools"]["doubao"]["status"] == "healthy"
    assert status["pools"]["doubao"]["temporarily_exhausted"] is False

    # Genuine mark_exhausted expires automatically after cooldown_minutes
    ledger = QuotaLedger(quota_file)
    ledger.mark_exhausted("doubao", cooldown_minutes=1)
    assert ledger.get_status("doubao") == "exhausted"

    raw = ledger._load()
    raw["pools"]["doubao"]["exhausted_until"] = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    ledger._save(raw)
    assert ledger.get_status("doubao") == "healthy"

    # Manual unlock clears flag immediately
    ledger.mark_exhausted("doubao", cooldown_minutes=30)
    assert ledger.get_status("doubao") == "exhausted"
    unlocked = json.loads(manage_quota_budget(action="unlock", engine="doubao"))
    assert unlocked["ok"] is True
    assert unlocked["updated"]["status"] == "healthy"
