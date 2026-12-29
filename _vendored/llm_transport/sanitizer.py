"""LLM Request Parameter Sanitizer & Compliance Guardrails.

Solves 2026-11 production pitfalls across all 11 LLM-calling tools:
  - Blocks retired direct endpoints (2026-11-24 / 2026-11-30) with replacement hints.
  - Enforces ZDR (Zero Data Retention) gate for enterprise/regulated payloads.
  - Strips `temperature`, `top_p`, and trailing `role: "assistant"` prefill messages
    for `claude-sonnet-5-5`, `claude-opus-5-5`, `o1`/`o3`/`o4`/`gpt-5`/`deepseek-reasoner`/`qwq`.
  - Caps adaptive thinking (`thinking: {"type": "between_tools"}` / `effort: "low"`)
    for routine translation to prevent silent output-token bill spikes.
  - Migrates legacy `response_format` JSON schemas to `output_config.format`.
"""
from __future__ import annotations

import copy
import re
from datetime import date
from typing import Any

from .catalog import ModelCatalog, default_catalog

REASONING_FAMILY_RE = re.compile(
    r"^(?:o1|o3|o4|gpt-5|gpt-6(?:\.2)?-(?:astra|sol)|deepseek-reasoner|qwq|claude-(?:sonnet|opus)-5(?:-5)?)",
    re.IGNORECASE,
)


class DeprecatedModelError(ValueError):
    """Raised when attempting to invoke a retired model endpoint."""


class ZDRComplianceError(PermissionError):
    """Raised when a ZDR-required request targets a non-ZDR model."""


def is_reasoning_or_55_model(model_id: str, catalog: ModelCatalog) -> bool:
    cap = catalog.get(model_id)
    if cap and not cap.supports_temperature:
        return True
    return bool(REASONING_FAMILY_RE.match(model_id or ""))


def sanitize_request(
    payload: dict[str, Any],
    *,
    catalog: ModelCatalog | None = None,
    endpoint: str = "direct",
    task_profile: str = "routine_translation",  # "routine_translation" | "complex_reasoning" | "judge"
    require_zdr: bool = False,
    as_of: date | None = None,
    allow_deprecated: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Return a sanitized deep-copy of an LLM request payload and audit notes."""
    cat = catalog or default_catalog()
    req = copy.deepcopy(payload)
    notes: list[str] = []
    model_id = str(req.get("model") or "").strip()
    cap = cat.get(model_id)

    # 1. Deprecation hard gate
    if cap and cap.is_deprecated(endpoint=endpoint, as_of=as_of) and not allow_deprecated:
        hint = f" Use '{cap.replacement_model}' instead." if cap.replacement_model else ""
        raise DeprecatedModelError(
            f"Model '{model_id}' is retired on endpoint '{endpoint}' "
            f"(cutoff {cap.deprecation_date_for(endpoint)}).{hint}"
        )

    # 2. ZDR hard gate
    if require_zdr:
        if cap is None or not cap.zdr_supported:
            raise ZDRComplianceError(
                f"Model '{model_id}' is not certified for Zero Data Retention (ZDR)."
            )

    # 3. Reasoning / Claude 5.5 parameter stripping (prevents HTTP 400)
    if is_reasoning_or_55_model(model_id, cat):
        for forbidden in ("temperature", "top_p", "top_k"):
            if forbidden in req:
                req.pop(forbidden, None)
                notes.append(f"stripped:{forbidden}")

        # Strip deprecated assistant prefill message
        messages = req.get("messages")
        if isinstance(messages, list) and messages and messages[-1].get("role") == "assistant":
            messages.pop()
            notes.append("stripped:assistant_prefill")

    # 3b. GPT-6 Astra forbids reasoning_effort="none"
    if model_id.lower().startswith("gpt-6-astra") and str(req.get("reasoning_effort", "")).lower() == "none":
        req["reasoning_effort"] = "low"
        notes.append("upgraded:reasoning_effort_none->low")

    # 4. Adaptive thinking budget cap for Anthropic Claude 5.5 routine translation only
    if (
        cap
        and cap.provider == "anthropic"
        and cap.default_thinking_mode == "adaptive_high"
        and task_profile == "routine_translation"
    ):
        if "thinking" not in req:
            req["thinking"] = {"type": "between_tools"}
            notes.append("injected:thinking_between_tools")
        if "effort" not in req:
            req["effort"] = "low"
            notes.append("injected:effort_low")

    # 5. Migrate legacy response_format to output_config.format when supported
    if "response_format" in req and cap and cap.provider == "anthropic" and cap.supports_output_config_format:
        legacy_fmt = req.pop("response_format")
        if isinstance(legacy_fmt, dict):
            req.setdefault("output_config", {})["format"] = legacy_fmt
            notes.append("migrated:response_format->output_config.format")

    return req, notes
