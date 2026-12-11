"""Unit tests for JSON telemetry parsing, credit estimation, and receipt banners."""

from __future__ import annotations

import json

from local_cli_bridge.telemetry import (
    UsageMetrics,
    enrich_estimated_credits,
    format_receipt_banner,
    parse_cli_json_output,
    parse_gemini_usage,
)


def test_parse_qoder_json_output_extracts_usage_and_credits() -> None:
    payload = {
        "type": "result",
        "subtype": "success",
        "num_turns": 2,
        "result": "已完成接口修改",
        "total_cost_usd": 0.012,
        "total_credits": 0.25,
        "usage": {
            "input_tokens": 1200,
            "cache_read_input_tokens": 300,
            "output_tokens": 450,
        },
    }
    text, usage = parse_cli_json_output(json.dumps(payload, ensure_ascii=False))
    assert text == "已完成接口修改"
    assert usage.input_tokens == 1200
    assert usage.output_tokens == 450
    assert usage.total_tokens == 1650
    assert usage.reported_credits == 0.25
    assert usage.reported_cost_usd == 0.012
    assert usage.num_turns == 2
    assert usage.usage_source == "reported"


def test_parse_workbuddy_json_array_extracts_result_and_raw_usage_credit() -> None:
    events = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        {
            "type": "message",
            "role": "assistant",
            "providerData": {"rawUsage": {"credit": 4.89, "prompt_tokens": 26749, "completion_tokens": 2}},
            "content": [{"type": "output_text", "text": "OK"}],
        },
        {
            "type": "result",
            "subtype": "success",
            "result": "OK",
            "num_turns": 2,
            "usage": {"input_tokens": 26749, "output_tokens": 2, "cache_read_input_tokens": 3072},
        },
    ]
    text, usage = parse_cli_json_output(json.dumps(events, ensure_ascii=False))
    assert text == "OK"
    assert usage.input_tokens == 26749
    assert usage.output_tokens == 2
    assert usage.total_tokens == 26751
    assert usage.reported_credits == 4.89
    assert usage.num_turns == 2
    assert usage.usage_source == "reported"


def test_parse_doubao_json_with_surrounding_cli_chat_logs() -> None:
    raw = (
        '[cli-chat] {"level":"info","eventName":"cli_task_started"}\n'
        + json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "result": {"type": "text", "content": "`src/app.py:1-20` 核心逻辑"},
                "tool_calls": [{"name": "read"}, {"name": "search"}],
            },
            ensure_ascii=False,
        )
        + '\n[cli-chat] {"level":"info","eventName":"cli_task_finished"}\n'
    )
    text, usage = parse_cli_json_output(raw)
    assert text == "`src/app.py:1-20` 核心逻辑"
    assert usage.tool_calls_count == 2
    assert usage.usage_source == "none"


def test_parse_plain_text_falls_back_cleanly() -> None:
    text, usage = parse_cli_json_output("plain text response")
    assert text == "plain text response"
    assert usage == UsageMetrics()


def test_parse_gemini_usage_and_enrich_estimated_credits() -> None:
    usage = parse_gemini_usage(
        {
            "usageMetadata": {
                "promptTokenCount": 500,
                "candidatesTokenCount": 200,
                "totalTokenCount": 700,
            }
        }
    )
    assert usage.input_tokens == 500
    assert usage.output_tokens == 200
    assert usage.total_tokens == 700
    assert usage.usage_source == "reported"

    enriched = enrich_estimated_credits(
        UsageMetrics(),
        engine="doubao",
        model="person-deepseek-v4-1-flash-261017",
        credit_multipliers={"doubao": 0.01},
    )
    assert enriched.estimated_credits == 0.01
    assert enriched.usage_source == "estimated"


def test_format_receipt_banner() -> None:
    usage = UsageMetrics(
        input_tokens=100,
        output_tokens=50,
        reported_credits=0.25,
        estimated_credits=0.25,
        usage_source="reported",
    )
    banner = format_receipt_banner(
        "Tier 1 Qoder CLI",
        "MiniMax-M4",
        1500,
        usage,
        changed_files=[" M a.py", " M b.py"],
        fallback_count=1,
    )
    assert banner.startswith("[协作回执 |")
    assert "引擎: Tier 1 Qoder CLI (MiniMax-M4)" in banner
    assert "耗时: 1.5s" in banner
    assert "接力降级: 1 次" in banner
    assert "变动文件: 2" in banner
    assert "官方积分: 0.25" in banner
    assert "参考倍率: 0.25x" in banner
    assert "Tokens: in=100/out=50" in banner
