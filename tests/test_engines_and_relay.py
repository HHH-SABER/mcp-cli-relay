"""Unit tests for engine adapters, relay fallback, dirty-workspace guard, and context injection."""

from __future__ import annotations

import io
import json
from pathlib import Path

from local_cli_bridge.config import BridgeConfig, CustomEngineConfig
from local_cli_bridge.server import (
    execute_with_qoder,
    execute_with_workbuddy,
    scan_with_doubao,
)


def _setup_workspace(tmp_path: Path, monkeypatch) -> Path:
    ws = tmp_path / "repo"
    ws.mkdir()
    stats_file = tmp_path / "stats.jsonl"
    quota_file = tmp_path / "quotas.json"
    monkeypatch.setenv("BRIDGE_STATS_PATH", str(stats_file))
    monkeypatch.setenv("BRIDGE_QUOTA_PATH", str(quota_file))
    monkeypatch.setenv("BRIDGE_RELAY_CHAIN", "qoder,workbuddy,gemini_api")
    return ws


def test_scan_with_doubao_warns_on_unexpected_git_change(tmp_path: Path, monkeypatch) -> None:
    ws = _setup_workspace(tmp_path, monkeypatch)
    snapshots = iter([[" M existing.py"], [" M existing.py", "?? surprise.txt"]])

    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", lambda _names: "doubao.cmd")
    monkeypatch.setattr(
        "local_cli_bridge.engines.get_git_status_snapshot",
        lambda _ws: next(snapshots),
    )
    monkeypatch.setattr(
        "local_cli_bridge.engines.run_cli_subprocess",
        lambda *_a, **_kw: (True, 0, "`src/main.py:1-15` 摘要内容", ""),
    )

    out = scan_with_doubao(str(ws), "检查代码结构")
    assert "[scan_with_doubao 成功" in out
    assert "警告：只读扫描期间检测到工作区变化" in out
    assert "surprise.txt" in out
    assert (ws / "HANDOFF.md").is_file()


def test_execute_with_workbuddy_passes_no_session_persistence(tmp_path: Path, monkeypatch) -> None:
    ws = _setup_workspace(tmp_path, monkeypatch)
    captured_cmds: list[list[str]] = []

    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", lambda _names: "codebuddy.cmd")

    def fake_run(cmd, _cwd, _stdin, _timeout):
        captured_cmds.append(cmd)
        return True, 0, "WorkBuddy 完成改动", ""

    monkeypatch.setattr("local_cli_bridge.engines.run_cli_subprocess", fake_run)

    out = execute_with_workbuddy(str(ws), "实现一个函数")
    assert "[execute_with_workbuddy 成功" in out
    assert "[协作回执 |" in out
    assert "--no-session-persistence" in captured_cmds[0]
    assert "--output-format" in captured_cmds[0]


def test_execute_with_qoder_tier1_success_with_json_receipt(tmp_path: Path, monkeypatch) -> None:
    ws = _setup_workspace(tmp_path, monkeypatch)
    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", lambda _names: "qoderclicn.exe")
    snapshots = iter([[], [" M src/api.py", " M tests/test_api.py"]])
    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: next(snapshots))
    qoder_json = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "result": "Tier 1 Qoder done",
            "total_credits": 0.5,
            "usage": {"input_tokens": 800, "output_tokens": 200},
        },
        ensure_ascii=False,
    )
    monkeypatch.setattr(
        "local_cli_bridge.engines.run_cli_subprocess",
        lambda *_a, **_kw: (True, 0, qoder_json, ""),
    )

    out = execute_with_qoder(str(ws), "修改接口")
    assert "[协作回执 |" in out
    assert "变动文件: 2" in out
    assert "官方积分: 0.5" in out
    assert "Tokens: in=800/out=200" in out
    assert "[实际执行层级: Tier 1 - Qoder CLI]" in out
    assert "Tier 1 Qoder done" in out

    stats_lines = (tmp_path / "stats.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(stats_lines) == 1
    entry = json.loads(stats_lines[0])
    assert len(entry["changed_files"]) == 2
    assert entry["usage"]["reported_credits"] == 0.5


def test_execute_with_qoder_quota_fallbacks_to_workbuddy(tmp_path: Path, monkeypatch) -> None:
    ws = _setup_workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "local_cli_bridge.engines.resolve_cli",
        lambda names: "qoderclicn.exe" if "qoder" in names[0] else "codebuddy.cmd",
    )
    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: [])

    def fake_run(cmd, _cwd, _stdin, _timeout):
        if "qoder" in cmd[0]:
            return False, 1, "", "Error 429: quota exceeded"
        return True, 0, "WorkBuddy 接力完成", ""

    monkeypatch.setattr("local_cli_bridge.engines.run_cli_subprocess", fake_run)

    out = execute_with_qoder(str(ws), "重构模块")
    assert "Tier 2 - WorkBuddy CLI 自动接力" in out
    assert "WorkBuddy 接力完成" in out


def test_execute_with_qoder_aborts_on_dirty_workspace_unless_allowed(tmp_path: Path, monkeypatch) -> None:
    ws = _setup_workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "local_cli_bridge.engines.resolve_cli",
        lambda names: "qoderclicn.exe" if "qoder" in names[0] else "codebuddy.cmd",
    )

    # First call (before Qoder): clean; Second call (after Qoder fail): dirty
    snapshots = iter([[], [" M half_baked.py"], [], []])
    monkeypatch.setattr(
        "local_cli_bridge.engines.get_git_status_snapshot",
        lambda _ws: next(snapshots),
    )

    calls: list[str] = []

    def fake_run(cmd, _cwd, _stdin, _timeout):
        calls.append(cmd[0])
        if "qoder" in cmd[0]:
            return False, 1, "", "Runtime crash"
        return True, 0, "WorkBuddy completed", ""

    monkeypatch.setattr("local_cli_bridge.engines.run_cli_subprocess", fake_run)

    blocked = execute_with_qoder(str(ws), "修 bug", allow_dirty_fallback=False)
    assert "自动接力已熔断" in blocked
    assert "half_baked.py" in blocked
    assert calls == ["qoderclicn.exe"]

    # When explicitly allowed, relay proceeds to Tier 2
    snapshots2 = iter([[], [" M half_baked.py"], [], []])
    monkeypatch.setattr(
        "local_cli_bridge.engines.get_git_status_snapshot",
        lambda _ws: next(snapshots2),
    )
    calls.clear()
    allowed = execute_with_qoder(str(ws), "修 bug", allow_dirty_fallback=True)
    assert "Tier 2 - WorkBuddy CLI 自动接力" in allowed
    assert calls == ["qoderclicn.exe", "codebuddy.cmd"]


def test_execute_with_qoder_tier3_gemini_injects_context_files(tmp_path: Path, monkeypatch) -> None:
    ws = _setup_workspace(tmp_path, monkeypatch)
    target_file = ws / "app.py"
    target_file.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

    monkeypatch.setenv("GEMINI_API_KEY", "test_valid_ascii_key_123456")
    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", lambda _names: None)
    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: [])

    captured_payload: dict[str, object] = {}

    class FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def fake_urlopen(req, timeout=0):  # noqa: ARG001
        captured_payload.update(json.loads(req.data.decode("utf-8")))
        body = json.dumps(
            {
                "candidates": [
                    {"content": {"parts": [{"text": "--- a/app.py\n+++ b/app.py\n+patch"}]}}
                ]
            }
        ).encode("utf-8")
        return FakeResp(body)

    monkeypatch.setattr("local_cli_bridge.engines.urllib.request.urlopen", fake_urlopen)

    out = execute_with_qoder(str(ws), "优化 greet 函数", context_files=["app.py"])
    assert "Tier 3 - Gemini API" in out
    assert "--- a/app.py" in out
    prompt_text = captured_payload["contents"][0]["parts"][0]["text"]
    assert "def greet():" in prompt_text


def test_custom_engine_in_relay_chain(tmp_path: Path, monkeypatch) -> None:
    ws = _setup_workspace(tmp_path, monkeypatch)
    monkeypatch.delenv("BRIDGE_RELAY_CHAIN", raising=False)
    config_file = ws / "bridge.config.json"
    config_file.write_text(
        json.dumps(
            {
                "relay_chain": ["codex", "workbuddy"],
                "custom_engines": {
                    "codex": {
                        "executables": ["codex"],
                        "args": ["exec", "-C", "{workspace}", "-m", "{model}", "-"],
                        "timeout_sec": 300,
                        "model": "gpt-5-codex",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "local_cli_bridge.engines.resolve_cli",
        lambda names: "codex.exe" if names == ["codex"] else None,
    )
    monkeypatch.setattr("local_cli_bridge.engines.get_git_status_snapshot", lambda _ws: [])

    seen_cmds: list[list[str]] = []

    def fake_run(cmd, _cwd, _stdin, _timeout):
        seen_cmds.append(cmd)
        return True, 0, "Codex custom ok", ""

    monkeypatch.setattr("local_cli_bridge.engines.run_cli_subprocess", fake_run)

    out = execute_with_qoder(str(ws), "跑自定义引擎")
    assert "Tier 1 - Custom CLI (codex)" in out
    assert "Codex custom ok" in out
    assert seen_cmds[0] == ["codex.exe", "exec", "-C", str(ws), "-m", "gpt-5-codex", "-"]


def test_custom_scan_engine_replaces_doubao(tmp_path: Path, monkeypatch) -> None:
    ws = _setup_workspace(tmp_path, monkeypatch)
    (ws / "bridge.config.json").write_text(
        json.dumps(
            {
                "scan_engine": "fast_scanner",
                "custom_engines": {
                    "fast_scanner": {
                        "executables": ["gemini"],
                        "args": ["-p", "-", "-m", "{model}"],
                        "timeout_sec": 180,
                        "model": "gemini-flash",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    snapshots = iter([[], ["?? touched.txt"]])
    monkeypatch.setattr(
        "local_cli_bridge.engines.resolve_cli",
        lambda names: "gemini.exe" if names == ["gemini"] else None,
    )
    monkeypatch.setattr(
        "local_cli_bridge.engines.get_git_status_snapshot",
        lambda _ws: next(snapshots),
    )

    seen_inputs: list[tuple[list[str], str]] = []

    def fake_run(cmd, _cwd, stdin_text, _timeout):
        seen_inputs.append((cmd, stdin_text))
        return True, 0, "`src/index.py:1-20` 扫描摘要", ""

    monkeypatch.setattr("local_cli_bridge.engines.run_cli_subprocess", fake_run)

    out = scan_with_doubao(str(ws), "梳理核心模块")
    assert "[scan_with_doubao 成功 | 引擎: fast_scanner" in out
    assert "警告：只读扫描期间检测到工作区变化: ?? touched.txt" in out
    assert seen_inputs[0][0] == ["gemini.exe", "-p", "-", "-m", "gemini-flash"]
    assert "只读检索，不要修改任何代码或文件" in seen_inputs[0][1]
    assert "梳理核心模块" in seen_inputs[0][1]
