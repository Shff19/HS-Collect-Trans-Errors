"""WMT-2026 P1 Quantization-Chunking Metadata & Pragmatic Low-Resource Routing
(`shared/llm_transport/wmt26_routing.py`).

Aligned with:
- WMT26MC (ACL 2026.wmt-main.52) & Quantization-Chunking (.46): INT4/FP8 post-training
  quantization with calibrated document chunk size; avoids aggressive pruning/low-rank.
- LiLa (.60) & AraAsian (.54): routes ultra-low-resource & non-English cross-script
  pairs to fine-tuned encoder-decoder NMT (NLLB/MADLAD) instead of small LLMs.
- MIST (.50): guards <4B small LLMs against English leakage on non-English pairs.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

ULTRA_LOW_RESOURCE_LANGS = frozenset(
    {
        "ain", "ccp", "yrl", "hsb", "sa", "bo", "ti", "om", "ln", "wo",
        "gn", "qu", "ay", "dz", "km", "lo", "my", "si", "ne", "ps",
    }
)

_EN_STOPWORDS_RE = re.compile(
    r"\b(?:the|and|that|with|from|this|have|will|translation|here is)\b", re.IGNORECASE
)


@dataclass(frozen=True)
class WMT26ModelProfile:
    model_id: str
    quantization_tier: str  # "INT4" | "FP8" | "BF16" | "cloud"
    recommended_chunk_tokens: int
    low_resource_nmt_preferred: bool = False
    small_model_en_leak_guard: bool = False
    parameter_billions: float = 0.0


BUILTIN_WMT26_PROFILES: dict[str, WMT26ModelProfile] = {
    "nllb-200-3.3b-ft": WMT26ModelProfile(
        model_id="nllb-200-3.3b-ft",
        quantization_tier="FP8",
        recommended_chunk_tokens=512,
        low_resource_nmt_preferred=True,
        small_model_en_leak_guard=False,
        parameter_billions=3.3,
    ),
    "madlad400-3b-mt": WMT26ModelProfile(
        model_id="madlad400-3b-mt",
        quantization_tier="INT4",
        recommended_chunk_tokens=512,
        low_resource_nmt_preferred=True,
        small_model_en_leak_guard=False,
        parameter_billions=3.0,
    ),
    "gemma-4-9b-int4": WMT26ModelProfile(
        model_id="gemma-4-9b-int4",
        quantization_tier="INT4",
        recommended_chunk_tokens=1024,
        low_resource_nmt_preferred=False,
        small_model_en_leak_guard=False,
        parameter_billions=9.0,
    ),
    "qwen3.5-2b-int4": WMT26ModelProfile(
        model_id="qwen3.5-2b-int4",
        quantization_tier="INT4",
        recommended_chunk_tokens=512,
        low_resource_nmt_preferred=False,
        small_model_en_leak_guard=True,
        parameter_billions=2.0,
    ),
    "vertical-gemma3-1b-qe": WMT26ModelProfile(
        model_id="vertical-gemma3-1b-qe",
        quantization_tier="FP8",
        recommended_chunk_tokens=1536,
        low_resource_nmt_preferred=False,
        small_model_en_leak_guard=False,
        parameter_billions=1.0,
    ),
}


def recommend_wmt26_engine_route(
    source_lang: str,
    target_lang: str,
    *,
    prefer_local_private: bool = False,
) -> dict[str, Any]:
    """Pragmatic WMT-2026 routing: LLM+Harness for high-resource, fine-tuned NMT for ultra-low-resource."""
    src = (source_lang or "en").split("-")[0].lower()
    tgt = (target_lang or "en").split("-")[0].lower()

    if src in ULTRA_LOW_RESOURCE_LANGS or tgt in ULTRA_LOW_RESOURCE_LANGS:
        prof = BUILTIN_WMT26_PROFILES["nllb-200-3.3b-ft"]
        return {
            "route_class": "LOW_RESOURCE_FINETUNED_NMT",
            "recommended_model": prof.model_id,
            "quantization_tier": prof.quantization_tier,
            "recommended_chunk_tokens": prof.recommended_chunk_tokens,
            "en_leak_guard_required": True,
            "reason": "Ultra-low-resource pair: fine-tuned NLLB/MADLAD avoids LLM hallucination and English leakage.",
        }

    if prefer_local_private:
        prof = BUILTIN_WMT26_PROFILES["gemma-4-9b-int4"]
        return {
            "route_class": "LOCAL_QUANTIZED_LLM_HARNESS",
            "recommended_model": prof.model_id,
            "quantization_tier": prof.quantization_tier,
            "recommended_chunk_tokens": prof.recommended_chunk_tokens,
            "en_leak_guard_required": (src != "en" and tgt != "en"),
            "reason": "Local zero-egress INT4 quantized model with calibrated 1024-token chunking.",
        }

    return {
        "route_class": "CLOUD_LLM_STRONG_HARNESS",
        "recommended_model": "claude-sonnet-5-5",
        "quantization_tier": "cloud",
        "recommended_chunk_tokens": 2048,
        "en_leak_guard_required": (src != "en" and tgt != "en"),
        "reason": "High-resource language pair routed to One-Step LLM + Strong Harness.",
    }


def detect_small_model_english_leakage(
    source_lang: str,
    target_lang: str,
    target_text: str,
) -> dict[str, Any]:
    """MIST (.50) English-leakage guard for non-English language pairs on <4B models."""
    src = (source_lang or "").split("-")[0].lower()
    tgt = (target_lang or "").split("-")[0].lower()
    if src == "en" or tgt == "en":
        return {"leaked": False, "matches": []}
    matches = _EN_STOPWORDS_RE.findall(target_text or "")
    return {
        "leaked": len(matches) >= 2,
        "matches": matches,
    }
