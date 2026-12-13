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
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(stats_file))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(quota_file))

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
