"""CLI JSON usage parsing, credit estimation, and single-line collaboration receipts."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
from typing import Any


@dataclass(frozen=True)
class UsageMetrics:
    """Normalized token, turn, and credit usage metrics for one invocation."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    reported_credits: float | None = None
    reported_cost_usd: float | None = None
    estimated_credits: float | None = None
    num_turns: int | None = None
    tool_calls_count: int | None = None
    usage_source: str = "none"

    def to_dict(self) -> dict[str, Any]:
        """Serialize non-empty fields to a JSON-friendly dictionary."""
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "reported_credits": self.reported_credits,
            "reported_cost_usd": self.reported_cost_usd,
            "estimated_credits": self.estimated_credits,
            "num_turns": self.num_turns,
            "tool_calls_count": self.tool_calls_count,
            "usage_source": self.usage_source,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> UsageMetrics:
        """Restore UsageMetrics from a stored JSON dictionary."""
        if not isinstance(data, dict):
            return cls()
        return cls(
            input_tokens=data.get("input_tokens"),
            output_tokens=data.get("output_tokens"),
            total_tokens=data.get("total_tokens"),
            reported_credits=data.get("reported_credits"),
            reported_cost_usd=data.get("reported_cost_usd"),
            estimated_credits=data.get("estimated_credits"),
            num_turns=data.get("num_turns"),
            tool_calls_count=data.get("tool_calls_count"),
            usage_source=str(data.get("usage_source") or "none"),
        )


def _to_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _to_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _extract_result_and_extra_credits(raw_stdout: str) -> tuple[dict[str, Any] | None, float | None]:
    """Extract a JSON result payload and any array-level rawUsage credits from CLI stdout."""
    cleaned = (raw_stdout or "").strip()
    if not cleaned:
        return None, None

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict) and "result" in parsed:
            return parsed, None
        if isinstance(parsed, list):
            payload: dict[str, Any] | None = None
            credit_sum = 0.0
            seen_credit = False
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                provider_data = item.get("providerData")
                if isinstance(provider_data, dict):
                    raw_usage = provider_data.get("rawUsage")
                    if isinstance(raw_usage, dict):
                        cred = _to_float(raw_usage.get("credit"))
                        if cred is not None:
                            credit_sum += cred
                            seen_credit = True
            for item in reversed(parsed):
                if isinstance(item, dict) and "result" in item:
                    payload = item
                    break
            return payload, (round(credit_sum, 6) if seen_credit else None)
    except json.JSONDecodeError:
        pass

    for line in reversed(cleaned.splitlines()):
        candidate = line.strip()
        if not (candidate.startswith("{") and candidate.endswith("}")):
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "result" in parsed:
            return parsed, None
    return None, None


def _sum_model_usage(model_usage: Any) -> tuple[int | None, int | None, float | None, float | None]:
    """Aggregate token, cost, and credit counters across `modelUsage` entries."""
    if not isinstance(model_usage, dict) or not model_usage:
        return None, None, None, None

    in_sum = 0
    out_sum = 0
    cost_sum = 0.0
    credit_sum = 0.0
    seen_tokens = False
    seen_cost = False
    seen_credits = False

    for entry in model_usage.values():
        if not isinstance(entry, dict):
            continue
        in_val = _to_int(entry.get("inputTokens"))
        cache_read = _to_int(entry.get("cacheReadInputTokens")) or 0
        cache_create = _to_int(entry.get("cacheCreationInputTokens")) or 0
        out_val = _to_int(entry.get("outputTokens"))
        if in_val is not None or out_val is not None:
            seen_tokens = True
            in_sum += (in_val or 0) + cache_read + cache_create
            out_sum += out_val or 0

        c_usd = _to_float(entry.get("costUSD"))
        if c_usd is not None:
            seen_cost = True
            cost_sum += c_usd

        cred = _to_float(entry.get("credits"))
        if cred is not None:
            seen_credits = True
            credit_sum += cred

    return (
        in_sum if seen_tokens else None,
        out_sum if seen_tokens else None,
        round(cost_sum, 6) if seen_cost else None,
        round(credit_sum, 6) if seen_credits else None,
    )


def parse_cli_json_output(raw_stdout: str) -> tuple[str, UsageMetrics]:
    """Parse structured JSON stdout from Qoder/CodeBuddy/Doubao CLIs; fallback to raw text."""
    payload, extra_credits = _extract_result_and_extra_credits(raw_stdout)
    if payload is None:
        return raw_stdout, UsageMetrics()

    raw_result = payload.get("result")

    # Doubao schema: {"result": {"type": "text", "content": "..."}, "tool_calls": [...]}
    if isinstance(raw_result, dict):
        content = str(raw_result.get("content", "")).strip()
        tool_calls = payload.get("tool_calls")
        tool_calls_count = len(tool_calls) if isinstance(tool_calls, list) else None
        return content, UsageMetrics(tool_calls_count=tool_calls_count)

    # Qoder / CodeBuddy / Claude Code schema: {"result": "...", "usage": {...}, "total_credits": ...}
    if not isinstance(raw_result, str):
        return raw_stdout, UsageMetrics()

    text = raw_result.strip()
    usage_obj = payload.get("usage")
    input_tokens: int | None = None
    output_tokens: int | None = None
    has_reported = False

    if isinstance(usage_obj, dict):
        has_reported = True
        base_in = _to_int(usage_obj.get("input_tokens"))
        cache_read = _to_int(usage_obj.get("cache_read_input_tokens")) or 0
        cache_create = _to_int(usage_obj.get("cache_creation_input_tokens")) or 0
        if base_in is not None and base_in > 0 and cache_read <= base_in:
            input_tokens = base_in
        elif base_in is not None or cache_read or cache_create:
            input_tokens = (base_in or 0) + cache_read + cache_create
        output_tokens = _to_int(usage_obj.get("output_tokens"))

    mu_in, mu_out, mu_cost, mu_credits = _sum_model_usage(payload.get("modelUsage"))
    if (input_tokens or 0) == 0 and (output_tokens or 0) == 0 and (mu_in or 0) + (mu_out or 0) > 0:
        input_tokens = mu_in
        output_tokens = mu_out
        has_reported = True

    total_tokens: int | None = None
    if input_tokens is not None or output_tokens is not None:
        total_tokens = (input_tokens or 0) + (output_tokens or 0)

    reported_credits = _to_float(payload.get("total_credits"))
    if reported_credits is None:
        reported_credits = mu_credits
    if reported_credits is None:
        reported_credits = extra_credits
    if reported_credits is not None:
        has_reported = True

    reported_cost = _to_float(payload.get("total_cost_usd"))
    if reported_cost is None:
        reported_cost = mu_cost
    if reported_cost is not None:
        has_reported = True

    num_turns = _to_int(payload.get("num_turns"))

    metrics = UsageMetrics(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        reported_credits=reported_credits,
        reported_cost_usd=reported_cost,
        num_turns=num_turns,
        usage_source="reported" if has_reported else "none",
    )
    return text, metrics


def parse_gemini_usage(api_response_data: dict[str, Any] | None) -> UsageMetrics:
    """Extract token counters from Gemini REST API `usageMetadata`."""
    if not isinstance(api_response_data, dict):
        return UsageMetrics()
    meta = api_response_data.get("usageMetadata")
    if not isinstance(meta, dict):
        return UsageMetrics()

    prompt_tokens = _to_int(meta.get("promptTokenCount"))
    cand_tokens = _to_int(meta.get("candidatesTokenCount"))
    total_tokens = _to_int(meta.get("totalTokenCount"))
    if total_tokens is None and (prompt_tokens is not None or cand_tokens is not None):
        total_tokens = (prompt_tokens or 0) + (cand_tokens or 0)

    has_any = any(v is not None for v in (prompt_tokens, cand_tokens, total_tokens))
    return UsageMetrics(
        input_tokens=prompt_tokens,
        output_tokens=cand_tokens,
        total_tokens=total_tokens,
        usage_source="reported" if has_any else "none",
    )


def enrich_estimated_credits(
    usage: UsageMetrics,
    engine: str,
    model: str,
    credit_multipliers: dict[str, float],
) -> UsageMetrics:
    """Attach reference credit multiplier estimation when configured."""
    weight: float | None = None
    if model and model in credit_multipliers:
        weight = _to_float(credit_multipliers[model])
    elif engine and engine in credit_multipliers:
        weight = _to_float(credit_multipliers[engine])

    if weight is None:
        return usage

    new_source = "estimated" if usage.usage_source == "none" else usage.usage_source
    return replace(
        usage,
        estimated_credits=round(weight, 4),
        usage_source=new_source,
    )


def format_receipt_banner(
    engine_label: str,
    model: str,
    duration_ms: int,
    usage: UsageMetrics,
    changed_files: list[str] | None = None,
    fallback_count: int = 0,
) -> str:
    """Format a concise single-line collaboration receipt banner."""
    model_part = f" ({model})" if model else ""
    parts = [f"引擎: {engine_label}{model_part}", f"耗时: {duration_ms / 1000:.1f}s"]

    if fallback_count > 0:
        parts.append(f"接力降级: {fallback_count} 次")

    if changed_files is not None:
        parts.append(f"变动文件: {len(changed_files)}")

    if usage.reported_credits is not None:
        parts.append(f"官方积分: {usage.reported_credits:g}")

    if usage.estimated_credits is not None:
        parts.append(f"参考倍率: {usage.estimated_credits:g}x")

    if usage.input_tokens is not None or usage.output_tokens is not None:
        in_tok = usage.input_tokens if usage.input_tokens is not None else 0
        out_tok = usage.output_tokens if usage.output_tokens is not None else 0
        parts.append(f"Tokens: in={in_tok}/out={out_tok}")
    elif usage.tool_calls_count is not None:
        parts.append(f"工具调用: {usage.tool_calls_count}")

    return "[协作回执 | " + " | ".join(parts) + "]"
