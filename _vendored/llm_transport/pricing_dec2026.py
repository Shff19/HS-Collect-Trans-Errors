"""Data-driven 2026-12 Model Pricing & Hidden Billing Factor Calculator.

Loads official model pricing rates from `14_llm_model_hub/model_hub/config/dec2026_routing_pricing.json`
rather than hardcoding rate cards inside Python guard modules.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def load_pricing_catalog(config_path: Path) -> dict[str, Any]:
    """Load the verified JSON pricing catalog from 14_llm_model_hub config."""
    path = Path(config_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "models" not in data:
        raise ValueError(f"Invalid pricing catalog format in {path}")
    return data


def is_deepseek_peak_utc(ts_utc: datetime) -> bool:
    """Return True during DeepSeek weekday 2x UTC peak windows (Mon-Fri 01:00-04:00 & 06:00-10:00 UTC)."""
    utc_dt = ts_utc.astimezone(timezone.utc) if ts_utc.tzinfo else ts_utc.replace(tzinfo=timezone.utc)
    if utc_dt.weekday() >= 5:
        return False
    h = utc_dt.hour
    return (1 <= h < 4) or (6 <= h < 10)


def estimate_dec2026_request_cost(
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    *,
    cached_input_tokens: int = 0,
    is_peak_utc: bool = False,
    as_of_date: str = "2026-12-01",
    catalog: dict[str, Any],
) -> dict[str, Any]:
    """Compute true task-level cost using a caller-supplied config catalog."""
    models = catalog["models"] if isinstance(catalog.get("models"), dict) else catalog
    if model_id not in models:
        raise KeyError(f"Unknown model_id in pricing catalog: {model_id}")
    spec = models[model_id]
    in_price = float(spec["input_per_1m"])
    cached_price = float(spec.get("cached_input_per_1m", in_price * 0.5))
    out_price = float(spec["output_per_1m"])
    applied_factors: list[str] = []

    if model_id == "gemini-4-carbon" and as_of_date < "2026-12-01" and "promo_before_2026_12_01" in spec:
        in_price, cached_price, out_price = [float(x) for x in spec["promo_before_2026_12_01"]]
        applied_factors.append("gemini4_carbon_pre_dec01_promo")
    elif model_id == "gemini-4-carbon":
        applied_factors.append("gemini4_carbon_dec01_2x_standard_rate")

    if model_id == "gemini-3.8-flash" and as_of_date < "2027-01-01" and "promo_before_2027_01_01" in spec:
        in_price, cached_price, out_price = [float(x) for x in spec["promo_before_2027_01_01"]]
        applied_factors.append("gemini38_flash_pre_2027_intro_rate")
    elif model_id == "gemini-3.8-flash":
        applied_factors.append("gemini38_flash_2027_2x_standard_rate")

    infl = float(spec.get("tokenizer_inflation", 1.0))
    eff_in_tokens = int(round(input_tokens * infl))
    eff_cached_tokens = int(round(cached_input_tokens * infl))
    eff_out_tokens = int(round(output_tokens * infl))
    if infl != 1.0:
        applied_factors.append(f"tokenizer_inflation_{infl:.2f}x")

    long_thresh = spec.get("long_ctx_threshold")
    if long_thresh and (eff_in_tokens + eff_cached_tokens) > int(long_thresh):
        in_mult = float(spec.get("long_ctx_input_mult", 1.0))
        out_mult = float(spec.get("long_ctx_output_mult", 1.0))
        in_price *= in_mult
        cached_price *= in_mult
        out_price *= out_mult
        applied_factors.append(f"long_context_over_{long_thresh}")

    if is_peak_utc and "peak_utc_mult" in spec:
        mult = float(spec["peak_utc_mult"])
        in_price *= mult
        cached_price *= mult
        out_price *= mult
        applied_factors.append(f"peak_utc_{mult:.1f}x")

    cost_usd = (
        (eff_in_tokens / 1_000_000.0) * in_price
        + (eff_cached_tokens / 1_000_000.0) * cached_price
        + (eff_out_tokens / 1_000_000.0) * out_price
    )
    return {
        "model_id": model_id,
        "effective_input_tokens": eff_in_tokens,
        "effective_cached_input_tokens": eff_cached_tokens,
        "effective_output_tokens": eff_out_tokens,
        "effective_input_per_1m": round(in_price, 4),
        "effective_cached_input_per_1m": round(cached_price, 4),
        "effective_output_per_1m": round(out_price, 4),
        "estimated_cost_usd": round(cost_usd, 6),
        "applied_factors": applied_factors,
    }


def estimate_deepl_char_cost(
    tier: str,
    chars: int,
    *,
    deepl_tiers: dict[str, Any],
) -> dict[str, Any]:
    """Estimate DeepL Developer/Growth character-based billing cost."""
    key = tier.strip().lower()
    if key not in deepl_tiers:
        raise KeyError(f"Unknown DeepL tier: {tier}")
    spec = deepl_tiers[key]
    base_monthly = float(spec["base_monthly_usd"])
    per_1m = float(spec["per_1m_chars_usd"])
    usage_cost = (max(0, int(chars)) / 1_000_000.0) * per_1m
    return {
        "tier": key,
        "chars": int(chars),
        "base_monthly_usd": base_monthly,
        "per_1m_chars_usd": per_1m,
        "usage_cost_usd": round(usage_cost, 6),
        "total_with_base_usd": round(base_monthly + usage_cost, 6),
    }
