"""Model capability & 2026-11 deprecation/billing/ZDR catalog snapshot.

Consumes compact JSON snapshots exported by `14_llm_model_hub` (v1.4+) and
provides built-in 2026-11-18 defaults so every tool enforces identical
deprecation cutoffs, Sonnet 5.5 parameter guards, and ZDR policies.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

# Empirically measured language token expansion multipliers relative to English
LANG_TOKEN_EXPANSION: dict[str, float] = {
    "en": 1.00,
    "en-US": 1.00,
    "zh-CN": 0.72,
    "zh-TW": 0.78,
    "ja": 0.95,
    "ko": 1.12,
    "fr": 1.18,
    "de": 1.24,
    "es": 1.16,
    "ru": 1.48,
    "ar": 1.62,
    "th": 1.95,
    "lo": 2.34,
}


@dataclass(frozen=True)
class ModelCapability:
    model_id: str
    provider: str
    input_usd_per_1m: float
    output_usd_per_1m: float
    thinking_usd_per_1m: float = 0.0
    deprecation_date_direct: str | None = None
    deprecation_date_bedrock: str | None = None
    deprecation_date_vertex: str | None = None
    default_thinking_mode: str = "none"  # "none" | "adaptive_high" | "reasoning_forced"
    supports_temperature: bool = True
    supports_assistant_prefill: bool = True
    supports_output_config_format: bool = True
    tokenizer_inflation_factor: float = 1.0
    zdr_supported: bool = False
    replacement_model: str | None = None
    notes: str = ""

    def deprecation_date_for(self, endpoint: str = "direct") -> date | None:
        raw = {
            "direct": self.deprecation_date_direct,
            "bedrock": self.deprecation_date_bedrock,
            "vertex": self.deprecation_date_vertex,
        }.get(endpoint, self.deprecation_date_direct)
        if not raw:
            return None
        return date.fromisoformat(raw)

    def is_deprecated(self, *, endpoint: str = "direct", as_of: date | None = None) -> bool:
        cutoff = self.deprecation_date_for(endpoint)
        if cutoff is None:
            return False
        today = as_of or date.today()
        return today >= cutoff


BUILTIN_MODELS: dict[str, ModelCapability] = {
    "claude-opus-4-5": ModelCapability(
        model_id="claude-opus-4-5",
        provider="anthropic",
        input_usd_per_1m=15.0,
        output_usd_per_1m=75.0,
        deprecation_date_direct="2026-11-24",
        deprecation_date_bedrock="2027-02-28",
        deprecation_date_vertex="2027-02-28",
        zdr_supported=True,
        replacement_model="claude-sonnet-5-5",
        notes="Anthropic direct endpoint retires 2026-11-24.",
    ),
    "claude-sonnet-4-5-20250929": ModelCapability(
        model_id="claude-sonnet-4-5-20250929",
        provider="anthropic",
        input_usd_per_1m=3.0,
        output_usd_per_1m=15.0,
        deprecation_date_direct="2026-11-30",
        deprecation_date_bedrock="2027-03-31",
        deprecation_date_vertex="2027-03-31",
        zdr_supported=True,
        replacement_model="claude-sonnet-5-5",
        notes="Anthropic direct endpoint retires 2026-11-30.",
    ),
    "claude-opus-4-8": ModelCapability(
        model_id="claude-opus-4-8",
        provider="anthropic",
        input_usd_per_1m=15.0,
        output_usd_per_1m=75.0,
        deprecation_date_direct="2026-11-30",
        zdr_supported=True,
        replacement_model="claude-opus-5-5",
        notes="Fast mode retires 2026-11-30 on Anthropic direct.",
    ),
    "claude-sonnet-5-5": ModelCapability(
        model_id="claude-sonnet-5-5",
        provider="anthropic",
        input_usd_per_1m=3.0,
        output_usd_per_1m=15.0,
        thinking_usd_per_1m=15.0,
        default_thinking_mode="adaptive_high",
        supports_temperature=False,
        supports_assistant_prefill=False,
        supports_output_config_format=True,
        tokenizer_inflation_factor=1.30,
        zdr_supported=True,
        notes="Default adaptive high thinking; non-default temperature returns HTTP 400; ~30% tokenizer inflation.",
    ),
    "claude-opus-5-5": ModelCapability(
        model_id="claude-opus-5-5",
        provider="anthropic",
        input_usd_per_1m=15.0,
        output_usd_per_1m=75.0,
        thinking_usd_per_1m=75.0,
        default_thinking_mode="adaptive_high",
        supports_temperature=False,
        supports_assistant_prefill=False,
        supports_output_config_format=True,
        tokenizer_inflation_factor=1.30,
        zdr_supported=True,
    ),
    "gpt-5": ModelCapability(
        model_id="gpt-5",
        provider="openai",
        input_usd_per_1m=2.5,
        output_usd_per_1m=10.0,
        thinking_usd_per_1m=10.0,
        default_thinking_mode="reasoning_forced",
        supports_temperature=False,
        supports_assistant_prefill=False,
        zdr_supported=True,
    ),
    "gpt-5-mini": ModelCapability(
        model_id="gpt-5-mini",
        provider="openai",
        input_usd_per_1m=0.25,
        output_usd_per_1m=2.0,
        thinking_usd_per_1m=2.0,
        default_thinking_mode="reasoning_forced",
        supports_temperature=False,
        supports_assistant_prefill=False,
        zdr_supported=True,
    ),
    "o3": ModelCapability(
        model_id="o3",
        provider="openai",
        input_usd_per_1m=2.0,
        output_usd_per_1m=8.0,
        thinking_usd_per_1m=8.0,
        default_thinking_mode="reasoning_forced",
        supports_temperature=False,
        supports_assistant_prefill=False,
        zdr_supported=True,
    ),
    "deepseek-reasoner": ModelCapability(
        model_id="deepseek-reasoner",
        provider="deepseek",
        input_usd_per_1m=0.55,
        output_usd_per_1m=2.19,
        thinking_usd_per_1m=2.19,
        default_thinking_mode="reasoning_forced",
        supports_temperature=False,
        supports_assistant_prefill=False,
        zdr_supported=False,
    ),
    "deepseek-chat": ModelCapability(
        model_id="deepseek-chat",
        provider="deepseek",
        input_usd_per_1m=0.27,
        output_usd_per_1m=1.10,
        supports_temperature=True,
        zdr_supported=False,
    ),
    "gemini-2.5-pro": ModelCapability(
        model_id="gemini-2.5-pro",
        provider="google",
        input_usd_per_1m=1.25,
        output_usd_per_1m=10.0,
        thinking_usd_per_1m=10.0,
        default_thinking_mode="adaptive_high",
        supports_temperature=True,
        zdr_supported=True,
    ),
    "gemini-2.5-flash": ModelCapability(
        model_id="gemini-2.5-flash",
        provider="google",
        input_usd_per_1m=0.15,
        output_usd_per_1m=0.60,
        supports_temperature=True,
        zdr_supported=True,
    ),
    "gemini-4-carbon": ModelCapability(
        model_id="gemini-4-carbon",
        provider="google",
        input_usd_per_1m=4.0,
        output_usd_per_1m=20.0,
        thinking_usd_per_1m=20.0,
        default_thinking_mode="adaptive_high",
        supports_temperature=True,
        zdr_supported=True,
        notes="Intro rate ended 2026-11-30; standard $4/$20 starting 2026-12-01 (output includes thinking).",
    ),
    "gemini-3.8-flash": ModelCapability(
        model_id="gemini-3.8-flash",
        provider="google",
        input_usd_per_1m=0.75,
        output_usd_per_1m=3.75,
        thinking_usd_per_1m=3.75,
        default_thinking_mode="adaptive_high",
        supports_temperature=True,
        zdr_supported=True,
        notes="Intro $0.75/$3.75 through 2026-12-31; doubles to $1.50/$7.50 on 2027-01-01.",
    ),
    "gpt-6.2-astra": ModelCapability(
        model_id="gpt-6.2-astra",
        provider="openai",
        input_usd_per_1m=8.0,
        output_usd_per_1m=40.0,
        thinking_usd_per_1m=40.0,
        default_thinking_mode="reasoning_forced",
        supports_temperature=False,
        supports_assistant_prefill=False,
        zdr_supported=True,
        notes="Applies 2x input/cache and 1.5x output multipliers when request input exceeds 272k tokens.",
    ),
    "gpt-6.2-sol": ModelCapability(
        model_id="gpt-6.2-sol",
        provider="openai",
        input_usd_per_1m=2.0,
        output_usd_per_1m=10.0,
        thinking_usd_per_1m=10.0,
        default_thinking_mode="reasoning_forced",
        supports_temperature=False,
        supports_assistant_prefill=False,
        zdr_supported=True,
        notes="Applies 2x input/cache and 1.5x output multipliers when request input exceeds 272k tokens.",
    ),
    "gpt-6.1-terra": ModelCapability(
        model_id="gpt-6.1-terra",
        provider="openai",
        input_usd_per_1m=1.0,
        output_usd_per_1m=5.0,
        default_thinking_mode="adaptive_high",
        supports_temperature=True,
        zdr_supported=True,
    ),
    "gpt-6-astra": ModelCapability(
        model_id="gpt-6-astra",
        provider="openai",
        input_usd_per_1m=10.0,
        output_usd_per_1m=50.0,
        thinking_usd_per_1m=50.0,
        default_thinking_mode="reasoning_forced",
        supports_temperature=False,
        supports_assistant_prefill=False,
        zdr_supported=True,
        notes="Forbids reasoning_effort='none'.",
    ),
    "claude-sonnet-5": ModelCapability(
        model_id="claude-sonnet-5",
        provider="anthropic",
        input_usd_per_1m=2.0,
        output_usd_per_1m=10.0,
        thinking_usd_per_1m=10.0,
        default_thinking_mode="adaptive_high",
        supports_temperature=False,
        supports_assistant_prefill=False,
        supports_output_config_format=True,
        tokenizer_inflation_factor=1.30,
        zdr_supported=True,
    ),
    "deepseek-v4.1-flash-1017": ModelCapability(
        model_id="deepseek-v4.1-flash-1017",
        provider="deepseek",
        input_usd_per_1m=0.15,
        output_usd_per_1m=0.60,
        supports_temperature=True,
        zdr_supported=False,
        notes="Off-peak $0.15/$0.60; 2x during weekday peak UTC windows.",
    ),
    "mistral-large-4": ModelCapability(
        model_id="mistral-large-4",
        provider="mistral",
        input_usd_per_1m=0.70,
        output_usd_per_1m=2.10,
        supports_temperature=True,
        zdr_supported=True,
    ),
    "hy-mt3": ModelCapability(
        model_id="hy-mt3",
        provider="tencent",
        input_usd_per_1m=0.0,
        output_usd_per_1m=0.0,
        supports_temperature=True,
        zdr_supported=True,
        notes="Open-weight translation model.",
    ),
}


@dataclass
class ModelCatalog:
    models: dict[str, ModelCapability] = field(default_factory=lambda: dict(BUILTIN_MODELS))

    @classmethod
    def from_snapshot(cls, snapshot_path: Path) -> "ModelCatalog":
        models = dict(BUILTIN_MODELS)
        if snapshot_path.is_file():
            raw = json.loads(snapshot_path.read_text(encoding="utf-8"))
            items = raw.get("models", raw) if isinstance(raw, dict) else raw
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict) or not item.get("model_id"):
                        continue
                    mid = str(item["model_id"])
                    models[mid] = ModelCapability(
                        model_id=mid,
                        provider=str(item.get("provider", "unknown")),
                        input_usd_per_1m=float(item.get("input_usd_per_1m", 0.0) or 0.0),
                        output_usd_per_1m=float(item.get("output_usd_per_1m", 0.0) or 0.0),
                        thinking_usd_per_1m=float(item.get("thinking_usd_per_1m", 0.0) or 0.0),
                        deprecation_date_direct=item.get("deprecation_date_direct"),
                        deprecation_date_bedrock=item.get("deprecation_date_bedrock"),
                        deprecation_date_vertex=item.get("deprecation_date_vertex"),
                        default_thinking_mode=str(item.get("default_thinking_mode") or "none"),
                        supports_temperature=bool(item.get("supports_temperature", True)),
                        supports_assistant_prefill=bool(item.get("supports_assistant_prefill", True)),
                        supports_output_config_format=bool(item.get("supports_output_config_format", True)),
                        tokenizer_inflation_factor=float(item.get("tokenizer_inflation_factor", 1.0) or 1.0),
                        zdr_supported=bool(item.get("zdr_supported", False)),
                        replacement_model=item.get("replacement_model"),
                        notes=str(item.get("notes") or ""),
                    )
        return cls(models=models)

    def get(self, model_id: str) -> ModelCapability | None:
        if model_id in self.models:
            return self.models[model_id]
        lower = model_id.lower()
        for key, cap in sorted(self.models.items(), key=lambda kv: len(kv[0]), reverse=True):
            key_lower = key.lower()
            if lower == key_lower or (
                lower.startswith(key_lower)
                and lower[len(key_lower)] in ("-", "_", ".", "/", ":", "@")
            ):
                return cap
        return None

    def estimate_effective_cost_per_1m_chars(
        self,
        model_id: str,
        target_lang: str = "en",
        *,
        thinking_ratio: float = 0.0,
        retry_factor: float = 1.0,
    ) -> float:
        cap = self.get(model_id)
        if not cap:
            return 0.0
        # ~250k tokens per 1M English chars baseline * language multiplier * tokenizer inflation
        lang_mult = LANG_TOKEN_EXPANSION.get(target_lang, LANG_TOKEN_EXPANSION.get(target_lang.split("-")[0], 1.0))
        tokens_1m = 0.25 * lang_mult * cap.tokenizer_inflation_factor
        base = tokens_1m * (cap.input_usd_per_1m + cap.output_usd_per_1m + thinking_ratio * cap.thinking_usd_per_1m)
        return round(base * retry_factor, 4)

    def recommend(
        self,
        *,
        require_zdr: bool = False,
        max_input_usd_per_1m: float | None = None,
        endpoint: str = "direct",
        as_of: date | None = None,
    ) -> list[ModelCapability]:
        candidates: list[ModelCapability] = []
        for cap in self.models.values():
            if cap.is_deprecated(endpoint=endpoint, as_of=as_of):
                continue
            if require_zdr and not cap.zdr_supported:
                continue
            if max_input_usd_per_1m is not None and cap.input_usd_per_1m > max_input_usd_per_1m:
                continue
            candidates.append(cap)
        candidates.sort(key=lambda c: (c.input_usd_per_1m + c.output_usd_per_1m, c.model_id))
        return candidates


def default_catalog() -> ModelCatalog:
    return ModelCatalog()
