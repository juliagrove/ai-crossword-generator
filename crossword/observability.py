"""Structured generation logs with request-local correlation and monotonic timing."""

import json
import logging
import math
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from time import perf_counter
from uuid import uuid4


logger = logging.getLogger("crossword.generation")
_generation_id = ContextVar("crossword_generation_id", default=None)


def error_diagnostics(exc):
    """Unwrap SDK errors, keeping only diagnostic fields, never error messages."""
    chain = []
    current = exc
    while current is not None and len(chain) < 8 and all(current is not item for item in chain):
        chain.append(current)
        current = current.__cause__ or current.__context__
    result = {
        "error_type": type(exc).__name__,
        "root_error_type": type(chain[-1]).__name__,
        "error_chain": [type(item).__name__ for item in chain],
    }

    def identifier(value):
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./:-]{1,180}", value) else None

    def seconds(value):
        if isinstance(value, str):
            value = value.removesuffix("s")
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return math.ceil(number) if math.isfinite(number) and 0 <= number <= 604800 else None

    for item in chain:
        response = getattr(item, "response", None)
        status = (
            getattr(item, "code", None) or getattr(item, "status_code", None)
            or getattr(response, "status_code", None)
        )
        if isinstance(status, int):
            result["error_status_code"] = status
        provider_status = identifier(getattr(item, "status", None))
        if provider_status:
            result["provider_status"] = provider_status
        headers = getattr(response, "headers", {}) or {}
        delay = seconds(headers.get("retry-after"))
        if delay is not None:
            result["retry_after_seconds"] = delay
        payload = getattr(item, "details", None)
        if not isinstance(payload, dict):
            continue
        error = payload.get("error", payload)
        if not isinstance(error, dict):
            continue
        details = error.get("details", [])
        if not isinstance(details, list):
            continue
        for detail in details:
            if not isinstance(detail, dict):
                continue
            if str(detail.get("@type", "")).endswith("RetryInfo"):
                delay = seconds(detail.get("retryDelay"))
                if delay is not None:
                    result["retry_after_seconds"] = max(result.get("retry_after_seconds", 0), delay)
            if str(detail.get("@type", "")).endswith("QuotaFailure"):
                violations = detail.get("violations", [])
                if not isinstance(violations, list):
                    continue
                quotas = []
                for violation in violations[:10]:
                    if not isinstance(violation, dict):
                        continue
                    quota = {}
                    for source, target in [("quotaMetric", "metric"), ("quotaId", "id")]:
                        value = identifier(violation.get(source))
                        if value:
                            quota[target] = value
                    dimensions = violation.get("quotaDimensions", {})
                    if isinstance(dimensions, dict):
                        model = identifier(dimensions.get("model"))
                        if model:
                            quota["model"] = model
                    value = violation.get("quotaValue")
                    if isinstance(value, (int, str)) and str(value).isdigit():
                        quota["limit"] = int(value)
                    if quota:
                        quotas.append(quota)
                if quotas:
                    result["quota_violations"] = quotas
    if result.get("error_status_code") == 429 or any("RateLimitError" in name for name in result["error_chain"]):
        result["error_status_code"] = 429
        result["error_code"] = "rate_limited"
    return result


class GenerationLogFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
            **getattr(record, "event_data", {}),
        })


def log_event(event, *, level=logging.INFO, **fields):
    logger.log(level, event, extra={"event_data": {
        **fields, "generation_id": _generation_id.get(),
    }})


@contextmanager
def generation_context():
    existing = _generation_id.get()
    if existing is not None:
        yield existing
        return
    identifier = uuid4().hex
    token = _generation_id.set(identifier)
    try:
        yield identifier
    finally:
        _generation_id.reset(token)


@contextmanager
def timed_stage(event, *, slow_after_ms=None, **fields):
    """Yield success fields; errors log their type, never provider error payloads."""
    started = perf_counter()
    details = {}
    log_event(f"{event}.started", **fields)
    try:
        yield details
    except Exception as exc:
        log_event(
            f"{event}.failed", level=logging.ERROR,
            **{**fields, **details, **error_diagnostics(exc)},
            duration_ms=round((perf_counter() - started) * 1000, 2),
        )
        raise
    else:
        elapsed = round((perf_counter() - started) * 1000, 2)
        log_event(
            f"{event}.completed",
            level=logging.ERROR if details.get("outcome") == "error" else logging.INFO,
            **{**fields, **details}, duration_ms=elapsed,
        )
        if slow_after_ms is not None and elapsed >= slow_after_ms:
            log_event(
                f"{event}.slow", level=logging.WARNING, **fields,
                duration_ms=elapsed, threshold_ms=slow_after_ms,
            )
