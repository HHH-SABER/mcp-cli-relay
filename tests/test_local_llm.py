"""Tests for built-in OpenAI-compatible local_llm engine and hot/cold gateway scheduling."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading

from local_cli_bridge import config, engines, server, telemetry


def test_local_llm_url_normalization_and_zero_credits(tmp_path: Path) -> None:
    assert engines._normalize_openai_base_url("") == config.DEFAULT_LOCAL_LLM_BASE_URL
    assert engines._normalize_openai_base_url("http://127.0.0.1:11434") == "http://127.0.0.1:11434/v1"
    assert engines._normalize_openai_base_url("http://127.0.0.1:1234/v1/") == "http://127.0.0.1:1234/v1"
    assert (
        engines._normalize_openai_base_url("http://127.0.0.1:8080/v1/chat/completions")
        == "http://127.0.0.1:8080/v1"
    )
    assert (
        engines._normalize_openai_base_url("http://localhost:9000/api/v1/models")
        == "http://localhost:9000/api/v1"
    )

    amt, src = telemetry.compute_deduction_amount(
        usage=telemetry.UsageMetrics(input_tokens=500, output_tokens=200, total_tokens=700, usage_source="reported"),
        engine="local_llm",
        model="qwen4-think",
        duration_ms=10000,
        ok=True,
    )
    assert (amt, src) == (0.0, "none")

    cfg_file = tmp_path / "bridge.config.json"
    saved = config.save_user_config_updates(
        {
            "local_llm_base_url": "http://127.0.0.1:8081/v1",
            "local_llm_model": "qwen4-think",
            "local_llm_scan_model": "",
            "local_llm_timeout_sec": 540,
            "local_llm_api_key": "local-secret",
        },
        target_path=cfg_file,
    )
    assert saved["saved"]["local_llm_scan_model"] == ""
    assert saved["saved"]["local_llm_timeout_sec"] == 540
    assert saved["saved"]["local_llm_api_key"] == "local-secret"
    assert "local_llm" in config._RESERVED_ENGINE_IDS
    assert config.DEFAULT_CREDIT_MULTIPLIERS["local_llm"] == 0.0
    assert config.DEFAULT_CREDIT_MULTIPLIERS["person-deepseek-v4-1-flash-261214"] == 0.01


def test_local_llm_probe_scan_relay_and_hot_cold_scheduling(tmp_path: Path) -> None:
    gw_state = {"active_backend": None, "last_used_seconds_ago": None}
    requests_log: list[tuple[str, str, str | None, dict | None]] = []

    class MockHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            pass

        def do_GET(self):
            requests_log.append(("GET", self.path, self.headers.get("Authorization"), None))
            if self.path == "/health":
                body = json.dumps(
                    {
                        "ok": True,
                        "active_backend": gw_state["active_backend"],
                        "last_used_seconds_ago": gw_state["last_used_seconds_ago"],
                        "idle_unload_seconds": 600,
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/v1/models":
                body = json.dumps(
                    {
                        "data": [
                            {
                                "id": "qwen4-fast",
                                "context_length": 131072,
                                "description": "fast tier",
                                "loaded": False,
                            },
                            {"id": "qwen4-think", "context_length": 131072},
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            ln = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(ln).decode("utf-8"))
            requests_log.append(("POST", self.path, self.headers.get("Authorization"), payload))
            if self.path == "/v1/chat/completions":
                body = json.dumps(
                    {
                        "model": payload["model"],
                        "choices": [{"message": {"content": "local mock ok"}}],
                        "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    httpd = HTTPServer(("127.0.0.1", 0), MockHandler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "demo.py").write_text("x = 1\n", encoding="utf-8")
        cfg = config.BridgeConfig(
            local_llm_base_url=f"http://127.0.0.1:{port}",
            local_llm_model="qwen4-think",
            local_llm_scan_model="qwen4-fast",
            local_llm_api_key="my-key",
            scan_engine="local_llm",
            relay_chain=("local_llm", "doubao_code", "gemini_api"),
            quota_path=tmp_path / "quotas.json",
            stats_path=tmp_path / "stats.jsonl",
        )

        # Cold state: probe succeeds, scan picks qwen4-fast without forcing temperature, code picks qwen4-think
        probe = engines.probe_local_llm(cfg)
        assert probe["available"] is True
        assert probe["available_models_count"] == 2
        assert probe["model_details"][0]["description"] == "fast tier"
        assert probe["gateway_health"]["state"] == "cold"

        scan_res = engines.invoke_scan_engine(ws, "summarize", "", cfg)
        assert scan_res.ok is True
        assert scan_res.model == "qwen4-fast"
        assert scan_res.usage.total_tokens == 60
        assert scan_res.usage.estimated_credits == 0.0

        relay_res = engines.run_relay_execution(ws, "refactor", cfg, write_handoff=False)
        assert relay_res.ok is True
        assert relay_res.engine == "local_llm"
        assert relay_res.deducted_credits == 0.0

        # Non-virtual explicit model keeps temperature=0.2
        explicit_res = engines.invoke_local_llm(ws, "hello", "qwen3:8b", cfg)
        assert explicit_res.ok is True

        posts = [r for r in requests_log if r[0] == "POST"]
        assert posts[0][2] == "Bearer my-key"
        assert posts[0][3]["model"] == "qwen4-fast" and "temperature" not in posts[0][3]
        assert posts[1][3]["model"] == "qwen4-think" and "temperature" not in posts[1][3]
        assert posts[2][3]["model"] == "qwen3:8b" and posts[2][3]["temperature"] == 0.2

        # Hot idle: reuses active backend's matching tier instead of kicking it out
        gw_state["active_backend"] = "qwen4-strata-uncensored"
        gw_state["last_used_seconds_ago"] = 45.0
        hot_scan = engines.invoke_local_llm(ws, "scan hot", "", cfg, scan_mode=True)
        hot_code = engines.invoke_local_llm(ws, "code hot", "", cfg, scan_mode=False)
        assert hot_scan.ok and hot_scan.model == "strata-uncensored-quick"
        assert hot_code.ok and hot_code.model == "strata-uncensored-think"

        # Hot busy: skips backend switch & demotes local_llm in smart relay chain
        gw_state["last_used_seconds_ago"] = 2.0
        busy_res = engines.invoke_local_llm(ws, "code busy", "", cfg, scan_mode=False)
        assert not busy_res.ok and busy_res.reason == "local_llm_busy"

        chain, reason = engines.select_smart_relay_chain(cfg, engines.QuotaLedger(cfg.quota_path))
        assert chain == ["doubao_code", "local_llm", "gemini_api"]
        assert "忙碌中" in reason
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_server_exports_and_dashboard_ui_markers(tmp_path: Path, monkeypatch) -> None:
    cfg_file = tmp_path / "bridge.config.json"
    cfg_file.write_text(json.dumps({"local_llm_api_key": "secret-token"}), encoding="utf-8")
    monkeypatch.setenv("BRIDGE_CONFIG_PATH", str(cfg_file))

    tools = asyncio.run(server.mcp.list_tools())
    by_name = {t.name: t for t in tools}
    assert "execute_with_local_llm" in by_name
    assert by_name["app_probe_local_llm"].meta == {"ui": {"visibility": ["app"]}}

    state = server._build_dashboard_state()
    assert state["config"]["local_llm_api_key_configured"] is True
    assert "local_llm_api_key" not in state["config"]

    html = server.relay_dashboard_html()
    assert "add-pool" in html
    assert "probe-local-llm" in html
    assert "local_llm_scan_model" in html


def test_workbuddy_exit_zero_401_is_treated_as_auth_error_without_deduction(
    tmp_path: Path, monkeypatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    quota_file = tmp_path / "quotas.json"
    ledger = engines.QuotaLedger(quota_file)
    ledger.calibrate("workbuddy", remaining=500.0)

    monkeypatch.setattr("local_cli_bridge.engines.resolve_cli", lambda _names: "codebuddy.cmd")
    monkeypatch.setattr(
        "local_cli_bridge.engines.run_cli_subprocess",
        lambda *_a, **_kw: (
            True,
            0,
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": True,
                    "result": (
                        "401 Authentication required. Please use /login command to sign in to your account "
                        "(auth-type:cli-external-link,token-type:Bearer,token-length:1655)"
                    ),
                }
            ),
            "",
        ),
    )

    cfg = config.BridgeConfig(quota_path=quota_file, stats_path=tmp_path / "stats.jsonl")
    res = engines.invoke_workbuddy(ws, "test", "glm-5.3-flash", "acceptEdits", cfg)
    assert res.ok is False
    assert res.reason == "auth_error"

    deducted, source = engines._deduct_ledger_for_result(ledger, "workbuddy", res)
    assert (deducted, source) == (0.0, "none")
    assert ledger.snapshot()["pools"]["workbuddy"]["remaining"] == 500.0
    assert ledger.get_status("workbuddy") == "healthy"

    # Also ensure long valid outputs containing auth keywords are NOT falsely rejected
    long_code = "def check():\n" + "    # comment about unauthorized\n" * 40 + "    return True\n"
    assert engines._detect_soft_failure(long_code, long_code) is None


def test_gateway_virtual_tier_mappings_include_xhigh_and_nano() -> None:
    for tier in ("strata-xhigh", "qwen4-xhigh", "strata-uncensored-xhigh", "qwen4-uncensored-xhigh"):
        assert tier in engines._GATEWAY_VIRTUAL_TIERS
    assert engines._MODEL_TO_BACKEND_KEY["qwen4-fast"] == "qwen4-strata-official"
    assert engines._MODEL_TO_BACKEND_KEY["qwen4-think"] == "qwen4-strata-official"
    assert engines._MODEL_TO_BACKEND_KEY["qwen4-xhigh"] == "qwen4-strata-official"
    assert engines._MODEL_TO_BACKEND_KEY["strata-uncensored-xhigh"] == "qwen4-strata-uncensored"
    assert engines._MODEL_TO_BACKEND_KEY["qwen4-uncensored-xhigh"] == "qwen4-basalt-uncensored"
    assert engines._ACTIVE_BACKEND_TO_TIERS["nano-strata-ultra"] == ("nano-strata-ultra", "nano-strata-ultra")
    assert engines._MODEL_TO_BACKEND_KEY["nano-ultra"] == "nano-strata-ultra"
    assert engines._MODEL_TO_BACKEND_KEY["nano-basalt"] == "nano-basalt"

