"""Unit tests for pause/resume controls, subprocess/job cancellation, and UI hooks."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from local_cli_bridge.config import load_config, save_user_config_updates
from local_cli_bridge.engines import (
    EngineInvocationResult,
    run_relay_execution,
)
from local_cli_bridge.jobs import JobManager
from local_cli_bridge.quota import QuotaLedger
from local_cli_bridge.runner import get_active_cancel_event, run_cli_subprocess
from local_cli_bridge.server import (
    app_set_paused,
    control_bridge,
    execute_with_doubao,
    execute_with_local_llm,
    execute_with_qoder,
    execute_with_workbuddy,
    list_bridge_jobs,
    scan_with_doubao,
)
from local_cli_bridge.config import BridgeConfig


@pytest.fixture(autouse=True)
def _isolated_bridge_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Route all bridge files and config writes into tmp_path and forbid network access."""
    cfg_file = tmp_path / "bridge.config.json"
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(cfg_file))
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(tmp_path / "stats.jsonl"))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(tmp_path / "quotas.json"))
    monkeypatch.setenv("BRIDGE_PERSIST_JOBS", "0")
    monkeypatch.setenv("LOCAL_LLM_BASE_URL", "")
    monkeypatch.delenv("BRIDGE_PAUSED", raising=False)
    monkeypatch.delenv("BRIDGE_DISABLE_AUTO_HOOK", raising=False)
    monkeypatch.setattr("local_cli_bridge.config.default_config_path", lambda: cfg_file)
    monkeypatch.setattr("local_cli_bridge.server.default_config_path", lambda: cfg_file)

    def _no_network(*_args, **_kwargs):
        raise AssertionError("unit tests must not access external network")

    monkeypatch.setattr("urllib.request.urlopen", _no_network)
    return cfg_file


def test_config_paused_and_bool_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolated_bridge_env: Path
) -> None:
    cfg_file = _isolated_bridge_env
    monkeypatch.delenv("BRIDGE_PAUSED", raising=False)
    assert load_config().paused is False

    save_user_config_updates({"paused": True, "auto_hook_enabled": False})
    saved = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved["paused"] is True
    assert saved["auto_hook_enabled"] is False
    assert load_config().paused is True

    cfg_file.write_text(json.dumps({"paused": False}), encoding="utf-8")
    monkeypatch.setenv("BRIDGE_PAUSED", "1")
    assert load_config().paused is True


def test_paused_blocks_dispatch_but_allows_management_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolated_bridge_env: Path
) -> None:
    cfg_file = _isolated_bridge_env
    ws = tmp_path / "workspace"
    ws.mkdir()
    cfg_file.write_text(json.dumps({"paused": True}), encoding="utf-8")
    monkeypatch.delenv("BRIDGE_PAUSED", raising=False)

    def _forbidden_cli(*_args, **_kwargs):
        pytest.fail("paused dispatch must not resolve or execute external CLIs")

    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", _forbidden_cli)
    monkeypatch.setattr("local_cli_bridge.engines.run_cli_subprocess", _forbidden_cli)
    monkeypatch.setattr("local_cli_bridge.config.resolve_cli", _forbidden_cli)

    for dispatch in (
        scan_with_doubao,
        execute_with_doubao,
        execute_with_workbuddy,
        execute_with_local_llm,
        execute_with_qoder,
    ):
        result = dispatch(str(ws), "测试暂停拦截")
        assert "[mcp-cli-relay 已暂停]" in result

    status_payload = json.loads(control_bridge(action="status"))
    assert status_payload["paused"] is True
    jobs_payload = json.loads(list_bridge_jobs())
    assert isinstance(jobs_payload.get("jobs"), list)

    # app_set_paused builds a dashboard snapshot; avoid real CLI discovery scans there.
    monkeypatch.setattr("local_cli_bridge.server.discover_installed_clis", lambda _cfg: [])
    resume_res = app_set_paused(paused=False)
    assert resume_res.is_error is False
    assert resume_res.structured_content is not None
    assert resume_res.structured_content["ok"] is True
    assert resume_res.structured_content["paused"] is False
    assert load_config().paused is False
    assert json.loads(control_bridge(action="status"))["paused"] is False


def test_pre_invocation_hook_respects_paused_and_control_phrases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolated_bridge_env: Path
) -> None:
    cfg_file = _isolated_bridge_env
    hook_path = Path(__file__).resolve().parents[1] / "plugin" / "hooks" / "pre_invocation.py"
    spec = importlib.util.spec_from_file_location("pause_cancel_pre_invocation_hook", hook_path)
    assert spec is not None and spec.loader is not None
    hook_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook_mod)

    def _run_main(last_input: str) -> dict:
        stdin_mock = io.StringIO(
            json.dumps({"invocationNum": 0, "lastUserInput": last_input}, ensure_ascii=False)
        )
        stdout_mock = io.StringIO()
        monkeypatch.setattr(sys, "stdin", stdin_mock)
        monkeypatch.setattr(sys, "stdout", stdout_mock)
        hook_mod.main()
        return json.loads(stdout_mock.getvalue())

    monkeypatch.delenv("BRIDGE_PAUSED", raising=False)
    cfg_file.write_text(json.dumps({"paused": True}), encoding="utf-8")
    assert _run_main("请帮我实现一个新的并发调度模块") == {}

    cfg_file.write_text(json.dumps({"paused": False}), encoding="utf-8")
    monkeypatch.setenv("BRIDGE_PAUSED", "1")
    assert _run_main("请帮我实现一个新的并发调度模块") == {}

    monkeypatch.delenv("BRIDGE_PAUSED", raising=False)
    for phrase in ("暂停多模型协作", "启动多模型"):
        assert _run_main(phrase) == {}


def test_run_cli_subprocess_cancel_event_kills_real_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
    cancel_event = threading.Event()

    def _cancel_later() -> None:
        time.sleep(0.25)
        cancel_event.set()

    cancel_thread = threading.Thread(target=_cancel_later, daemon=True)
    cancel_thread.start()
    started = time.monotonic()
    ok, code, _stdout, stderr = run_cli_subprocess(
        cmd, cwd=tmp_path, stdin_text=None, timeout_sec=10, cancel_event=cancel_event
    )
    elapsed = time.monotonic() - started
    cancel_thread.join(timeout=2.0)

    assert ok is False
    assert code == -3
    assert elapsed < 5.0
    assert "已由用户主动停止" in stderr

    pre_cancelled = threading.Event()
    pre_cancelled.set()

    def _no_popen(*_args, **_kwargs):
        raise AssertionError("subprocess must not start when cancel_event is already set")

    monkeypatch.setattr(subprocess, "Popen", _no_popen)
    ok2, code2, _out2, err2 = run_cli_subprocess(
        cmd, cwd=tmp_path, stdin_text=None, timeout_sec=10, cancel_event=pre_cancelled
    )
    assert ok2 is False
    assert code2 == -3
    assert "已由用户主动停止" in err2


def test_job_manager_cancel_job_and_cancel_all(tmp_path: Path) -> None:
    manager = JobManager(jobs_dir=tmp_path / "jobs")

    def _wait_for_cancel() -> str:
        ev = get_active_cancel_event()
        assert ev is not None
        ev.wait(timeout=10.0)
        return "stopped" if ev.is_set() else "timeout"

    _ok, _banner, job = manager.submit_and_wait(
        tool="test_cancel",
        engine_hint="workbuddy",
        workspace=str(tmp_path),
        task_summary="cancel single job",
        fn=_wait_for_cancel,
        wait_sec=0.05,
    )
    assert job.status == "running"
    cancel_res = manager.cancel_job(job.job_id)
    assert cancel_res["ok"] is True
    assert job.done_event.wait(timeout=5.0)
    assert job.status == "cancelled"

    jobs = []
    for idx in range(2):
        _ok2, _banner2, j = manager.submit_and_wait(
            tool="test_cancel_all",
            engine_hint="qoder",
            workspace=str(tmp_path),
            task_summary=f"cancel all {idx}",
            fn=_wait_for_cancel,
            wait_sec=0.05,
        )
        assert j.status == "running"
        jobs.append(j)

    all_res = manager.cancel_all_running()
    assert all_res["ok"] is True
    assert all_res["count"] == 2
    assert set(all_res["cancelled_ids"]) == {j.job_id for j in jobs}
    for j in jobs:
        assert j.done_event.wait(timeout=5.0)
        assert j.status == "cancelled"

    missing = manager.cancel_job("missing")
    assert missing["ok"] is False
    assert missing["reason"] == "not_found"


def test_relay_stops_immediately_on_cancelled_without_fallback_or_exhaustion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    quota_file = tmp_path / "quotas.json"
    stats_file = tmp_path / "stats.jsonl"
    ledger = QuotaLedger(quota_file)
    ledger.calibrate("workbuddy", 500.0)
    ledger.calibrate("qoder", 300.0)
    assert ledger.get_status("workbuddy") == "healthy"

    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: [])

    wb_calls: list[int] = []

    def _cancelled_wb(*_args, **_kwargs) -> EngineInvocationResult:
        wb_calls.append(1)
        return EngineInvocationResult(
            ok=False,
            output="已由用户主动停止。",
            reason="cancelled",
            engine="workbuddy",
            duration_ms=50,
        )

    def _qoder_must_not_run(*_args, **_kwargs):
        raise AssertionError("should not fallback")

    monkeypatch.setattr("local_cli_bridge.engines.invoke_workbuddy", _cancelled_wb)
    monkeypatch.setattr("local_cli_bridge.engines.invoke_qoder", _qoder_must_not_run)

    cfg = BridgeConfig(
        relay_chain=("workbuddy", "qoder"),
        quota_path=quota_file,
        stats_path=stats_file,
        local_llm_base_url="",
    )
    result = run_relay_execution(ws, "执行到一半被取消的任务", cfg, write_handoff=False)

    assert result.ok is False
    assert result.reason == "cancelled"
    assert wb_calls == [1]
    assert QuotaLedger(quota_file).get_status("workbuddy") != "exhausted"


def test_dashboard_html_contains_pause_and_stop_controls() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    ts_source = repo_root / "ui-src" / "src" / "main.ts"
    bundled_html = repo_root / "src" / "local_cli_bridge" / "ui" / "dashboard.html"
    target = ts_source if ts_source.is_file() else bundled_html
    content = target.read_text(encoding="utf-8")
    for marker in (
        "toggle-pause",
        "stop-jobs",
        "app_set_paused",
        "app_cancel_jobs",
        "paused-banner",
    ):
        assert marker in content
