"""Bounded-Retry LLM Transport Client, Circuit Breaker & JSONL Audit Telemetry."""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .catalog import ModelCatalog, default_catalog
from .sanitizer import sanitize_request


@dataclass
class LLMCallTelemetry:
    timestamp: str
    tool_id: str
    model_id: str
    endpoint: str
    status: str  # "ok" | "error" | "circuit_open"
    attempts: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    thinking_tokens: int = 0
    cache_read_tokens: int = 0
    usd_cost: float = 0.0
    latency_ms: int = 0
    sanitization_notes: tuple[str, ...] = ()
    error_code: str = ""


class CircuitBreaker:
    """Simple per-provider failure circuit breaker."""

    def __init__(self, failure_threshold: int = 5, reset_timeout_s: float = 60.0) -> None:
        self.failure_threshold = failure_threshold
        self.reset_timeout_s = reset_timeout_s
        self._failures = 0
        self._opened_at: float | None = None

    def allow_request(self) -> bool:
        if self._opened_at is None:
            return True
        if (time.monotonic() - self._opened_at) >= self.reset_timeout_s:
            self._opened_at = None
            self._failures = 0
            return True
        return False

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.failure_threshold:
            self._opened_at = time.monotonic()


class LLMClient:
    """Transport wrapper with request sanitization, bounded retries, and cost logging."""

    RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 529})

    def __init__(
        self,
        tool_id: str,
        *,
        catalog: ModelCatalog | None = None,
        audit_log_path: Path | None = None,
        max_retries: int = 3,
        base_backoff_s: float = 0.5,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self.tool_id = tool_id
        self.catalog = catalog or default_catalog()
        self.audit_log_path = audit_log_path
        self.max_retries = max(1, int(max_retries))
        self.base_backoff_s = base_backoff_s
        self._shared_breaker = breaker
        self._breakers: dict[str, CircuitBreaker] = {}
        self.breaker = breaker or CircuitBreaker()

    def _breaker_for(self, model_id: str, endpoint: str) -> CircuitBreaker:
        if self._shared_breaker is not None:
            return self._shared_breaker
        cap = self.catalog.get(model_id) if model_id else None
        provider = cap.provider if cap else (model_id.split("-")[0].lower() if model_id else "default")
        key = f"{provider}:{endpoint}"
        cb = self._breakers.get(key)
        if cb is None:
            cb = CircuitBreaker(
                failure_threshold=self.breaker.failure_threshold,
                reset_timeout_s=self.breaker.reset_timeout_s,
            )
            self._breakers[key] = cb
        return cb

    def _compute_cost(
        self,
        model_id: str,
        prompt_tokens: int,
        completion_tokens: int,
        thinking_tokens: int,
        cache_read_tokens: int,
    ) -> float:
        cap = self.catalog.get(model_id)
        if not cap:
            return 0.0
        cost = (
            (prompt_tokens / 1_000_000.0) * cap.input_usd_per_1m
            + (cache_read_tokens / 1_000_000.0) * cap.input_usd_per_1m * 0.1
            + (completion_tokens / 1_000_000.0) * cap.output_usd_per_1m
            + (thinking_tokens / 1_000_000.0) * (cap.thinking_usd_per_1m or cap.output_usd_per_1m)
        )
        return round(cost, 6)

    def _write_audit(self, telemetry: LLMCallTelemetry) -> None:
        if not self.audit_log_path:
            return
        # High-signal logging: always record errors, sanitization mutations, or expensive calls
        self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_log_path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(asdict(telemetry), ensure_ascii=False) + "\n")

    def invoke(
        self,
        payload: dict[str, Any],
        transport_fn: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        endpoint: str = "direct",
        task_profile: str = "routine_translation",
        require_zdr: bool = False,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> tuple[dict[str, Any], LLMCallTelemetry]:
        model_id = str(payload.get("model", ""))
        breaker = self._breaker_for(model_id, endpoint)
        if not breaker.allow_request():
            tel = LLMCallTelemetry(
                timestamp=datetime.now(timezone.utc).isoformat(),
                tool_id=self.tool_id,
                model_id=model_id,
                endpoint=endpoint,
                status="circuit_open",
                attempts=0,
                error_code="CIRCUIT_OPEN",
            )
            self._write_audit(tel)
            raise RuntimeError("LLM circuit breaker is open; retry later")

        sanitized, notes = sanitize_request(
            payload,
            catalog=self.catalog,
            endpoint=endpoint,
            task_profile=task_profile,
            require_zdr=require_zdr,
        )

        started = time.monotonic()
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                response = transport_fn(sanitized)
                usage = response.get("usage") or {}
                pt = int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0)
                ct = int(usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0)
                tt = int(usage.get("thinking_tokens", 0) or 0)
                cr = int(usage.get("cache_read_tokens", usage.get("cache_read_input_tokens", 0)) or 0)
                cost = self._compute_cost(str(sanitized.get("model", "")), pt, ct, tt, cr)
                breaker.record_success()
                tel = LLMCallTelemetry(
                    timestamp=datetime.now(timezone.utc).isoformat(),
                    tool_id=self.tool_id,
                    model_id=str(sanitized.get("model", "")),
                    endpoint=endpoint,
                    status="ok",
                    attempts=attempt,
                    prompt_tokens=pt,
                    completion_tokens=ct,
                    thinking_tokens=tt,
                    cache_read_tokens=cr,
                    usd_cost=cost,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    sanitization_notes=tuple(notes),
                )
                try:
                    self._write_audit(tel)
                except OSError:
                    pass
                return response, tel
            except Exception as exc:
                last_exc = exc
                status_code = getattr(exc, "status_code", None)
                retryable = status_code in self.RETRYABLE_STATUSES or isinstance(exc, TimeoutError)
                if not retryable or attempt >= self.max_retries:
                    if status_code not in (400, 401, 403, 404, 422):
                        breaker.record_failure()
                    tel = LLMCallTelemetry(
                        timestamp=datetime.now(timezone.utc).isoformat(),
                        tool_id=self.tool_id,
                        model_id=str(sanitized.get("model", "")),
                        endpoint=endpoint,
                        status="error",
                        attempts=attempt,
                        latency_ms=int((time.monotonic() - started) * 1000),
                        sanitization_notes=tuple(notes),
                        error_code=str(status_code or type(exc).__name__),
                    )
                    try:
                        self._write_audit(tel)
                    except OSError:
                        pass
                    raise
                sleep_fn(self.base_backoff_s * (2 ** (attempt - 1)))

        assert last_exc is not None
        raise last_exc
