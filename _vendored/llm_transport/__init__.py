"""HS-Dashboard V3 Shared LLM Transport Kernel (build-time vendored).

Provides unified model catalog metadata (deprecation cutoffs, ZDR flags,
thinking defaults, tokenizer inflation), request parameter sanitization for
Sonnet 5.5 / Opus 5.5 / reasoning families, DPAPI/AES-GCM credential storage,
and bounded retry + cost telemetry.
"""
from .catalog import (
    LANG_TOKEN_EXPANSION,
    ModelCapability,
    ModelCatalog,
    default_catalog,
)
from .credentials import CredentialStore, redact_secret
from .sanitizer import (
    DeprecatedModelError,
    ZDRComplianceError,
    sanitize_request,
)
from .client import LLMClient, LLMCallTelemetry, CircuitBreaker
from .pricing_dec2026 import (
    estimate_dec2026_request_cost,
    estimate_deepl_char_cost,
    is_deepseek_peak_utc,
    load_pricing_catalog,
)
from . import wmt26_routing

__all__ = [
    "LANG_TOKEN_EXPANSION",
    "ModelCapability",
    "ModelCatalog",
    "default_catalog",
    "CredentialStore",
    "redact_secret",
    "DeprecatedModelError",
    "ZDRComplianceError",
    "sanitize_request",
    "LLMClient",
    "LLMCallTelemetry",
    "CircuitBreaker",
    "load_pricing_catalog",
    "is_deepseek_peak_utc",
    "estimate_dec2026_request_cost",
    "estimate_deepl_char_cost",
    "wmt26_routing",
]
