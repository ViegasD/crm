"""Estimate each response using the provider's measured usage and standard USD prices."""

from decimal import Decimal, InvalidOperation
import json
import os

from sqlalchemy import func, select

from app.models.assist import AssistRun


# OpenAI standard rates per million tokens, or per minute for gpt-transcribe.
# https://developers.openai.com/api/docs/pricing
TOKEN_PRICES = {
    "gpt-5.4-mini": ("0.75", "0.075", "4.50"),
    "gpt-6-luna": ("0.10", "0.01", "0.50"),
    "gpt-6.1-terra": ("1.00", "0.05", "5.00"),
}
AUDIO_PRICES = {"gpt-transcribe": "0.0045"}


def _decimal(value, maximum):
    try:
        amount = Decimal(str(value))
        return amount if amount.is_finite() and 0 <= amount <= maximum else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _count(value):
    return value if type(value) is int and 0 <= value < 2**31 else None


def _price_override(model):
    try:
        value = json.loads(os.getenv("CRM_ASSIST_PRICE_USD", "{}")).get(model, {})
        return value if isinstance(value, dict) else {}
    except (ValueError, AttributeError):
        return {}


def measured_fields(model, kind, usage):
    if not isinstance(usage, dict):
        return {}
    incoming, outgoing = _count(usage.get("input_tokens")), _count(usage.get("output_tokens"))
    fields = {"input_tokens": incoming, "output_tokens": outgoing}
    overrides = _price_override(model)
    if kind == "transcript":
        if usage.get("type") == "duration":
            duration = _decimal(usage.get("seconds"), 86_400)
            price = _decimal(overrides.get("per_minute", AUDIO_PRICES.get(model)), 100)
            if duration is not None:
                fields["audio_seconds"] = duration
                if price is not None:
                    fields["estimated_cost_usd"] = duration * price / 60
        return fields
    if incoming is None or outgoing is None:
        return fields
    details = usage.get("input_tokens_details")
    details = details if isinstance(details, dict) else {}
    cached = _count(details.get("cached_tokens", 0))
    write = details.get("cache_write_tokens_details") or {}
    short = _count(write.get("ttl_30m_tokens", 0)) if isinstance(write, dict) else None
    long = _count(write.get("ttl_12h_tokens", 0)) if isinstance(write, dict) else None
    if cached is None or short is None or long is None or cached + short + long > incoming:
        return fields
    fields["cached_input_tokens"] = cached
    default = TOKEN_PRICES.get(model, (None, None, None))
    input_price, cache_price, output_price = (
        _decimal(overrides.get(field, base), 10_000)
        for field, base in zip(("input", "cached_input", "output"), default)
    )
    if input_price is None or cache_price is None or output_price is None:
        return fields
    if model in {"gpt-6-luna", "gpt-6.1-terra"} and incoming > 272_000:
        input_price *= 2
        cache_price *= 2
        output_price *= Decimal("1.5")
    inputs = incoming - cached - short - long
    fields["estimated_cost_usd"] = (
        (Decimal(inputs) + Decimal("1.25") * short + Decimal("2.5") * long) * input_price
        + cached * cache_price + outgoing * output_price
    ) / 1_000_000
    return fields


async def rollup(db, workspace_id, since, *, until=None):
    run = AssistRun
    query = select(
        run.model, run.kind, func.count(), func.count().filter(run.status == "failed"),
        func.sum(run.input_tokens), func.sum(run.output_tokens), func.sum(run.cached_input_tokens),
        func.sum(run.audio_seconds), func.sum(run.estimated_cost_usd),
        func.count(run.estimated_cost_usd), func.count().filter(run.feedback == "used"),
        func.count().filter(run.feedback == "dismissed"),
    ).where(run.workspace_id == workspace_id, run.created_at >= since)
    if until:
        query = query.where(run.created_at < until)
    rows = await db.execute(query.group_by(run.model, run.kind).order_by(run.model, run.kind))
    return [{
        "model": model, "kind": kind, "requests": requests, "failed": failed,
        "input_tokens": incoming, "output_tokens": outgoing, "cached_input_tokens": cached,
        "audio_seconds": float(seconds) if seconds is not None else None,
        "estimated_cost_usd": str(cost) if cost is not None else None,
        "estimated_requests": priced, "used": used, "dismissed": dismissed,
    } for model, kind, requests, failed, incoming, outgoing, cached, seconds, cost, priced, used, dismissed in rows]
