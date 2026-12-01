# model/providers/retry.py - Provider retry policy and error classification
import asyncio
import random
import socket
import time
import urllib.error
from collections import Counter
from dataclasses import dataclass, field
from contextlib import suppress
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import wraps
from typing import Any, AsyncIterator, Callable, Dict, Optional, TypeVar

import httpx

from ...config.types import StreamChunk, StreamStatus
from ..base import logger as provider_logger


RETRYABLE_HTTP_STATUSES = {408, 409, 429, 500, 502, 503, 504, 529}


class RetryableHTTPError(RuntimeError):
    def __init__(
        self,
        status: int,
        body: str,
        headers: Optional[Dict[str, str]] = None,
    ):
        self.status = status
        self.body = body
        self.headers = headers or {}
        super().__init__(f"HTTP {status}: {body}")


@dataclass(frozen=True)
class RetryPolicy:
    max_request_retries: int
    max_stream_retries: int
    base_delay_seconds: float
    max_delay_seconds: float
    jitter_fraction: float
    request_limits: dict[str, int | None] = field(default_factory=dict)

    @classmethod
    def from_config(cls, config: Dict[str, Any]) -> "RetryPolicy":
        transport = config["model_transport"]
        return cls(
            max_request_retries=int(transport["max_request_retries"]),
            max_stream_retries=int(transport["max_stream_retries"]),
            base_delay_seconds=float(transport["retry_base_delay_seconds"]),
            max_delay_seconds=float(transport["retry_max_delay_seconds"]),
            jitter_fraction=float(transport["retry_jitter_fraction"]),
            request_limits=config.get("model_retries", {}).get("request", {}),
        )

    def request_budget(self, *, stream: bool = False) -> "RetryBudget":
        return RetryBudget(
            self.request_limits,
            self.max_stream_retries if stream else self.max_request_retries,
        )


@dataclass
class RetryBudget:
    limits: dict[str, int | None]
    default_limit: int
    counts: Counter[str] = field(default_factory=Counter, init=False)

    @property
    def total(self) -> int:
        return self.counts.total()

    def try_retry(self, category: str) -> bool:
        limit = self.limits.get(category)
        # 单独设置的错误按类别计数；未设置的错误沿用该阶段的总次数限制。
        used, limit = (self.total, self.default_limit) if limit is None else (self.counts[category], limit)
        if used >= limit:
            return False
        self.counts[category] += 1
        return True


@dataclass(frozen=True)
class RetryDecision:
    retryable: bool
    category: str
    status: Optional[int] = None
    retry_after_seconds: Optional[float] = None

    @property
    def code(self) -> str:
        return str(self.status) if self.status is not None else self.category.upper()


T = TypeVar("T")


def report_provider_status(generate):
    """沿现有模型流报告静默等待和重试边界，计时刷新由界面完成。"""
    @wraps(generate)
    async def stream(self, model, messages, stream_controller=None, *args, **kwargs):
        source = generate(self, model, messages, stream_controller, *args, **kwargs)
        pending = None
        started_at = time.time()
        retry_count = stream_controller.retry_count if stream_controller else 0
        error_code = None
        visible_phase = None

        def status_chunk(phase):
            return StreamChunk(
                status=StreamStatus.CONTENT,
                event_type="provider_status",
                node_id=stream_controller.node_id if stream_controller else None,
                payload={
                    "phase": phase,
                    "started_at": started_at,
                    "retry_count": retry_count,
                    "error_code": error_code,
                },
            )

        try:
            while True:
                pending = asyncio.create_task(anext(source))
                if visible_phase is None:
                    done, _ = await asyncio.wait({pending}, timeout=1.0)
                    if not done:
                        visible_phase = "waiting"
                        yield status_chunk("waiting")
                try:
                    chunk = await pending
                except StopAsyncIteration:
                    break
                if chunk.get("event_type") == "provider_status":
                    phase = chunk["payload"]["phase"]
                    if phase == "retry_wait":
                        error_code = chunk["payload"]["error_code"]
                        visible_phase = phase
                    elif phase == "retrying":
                        retry_count += 1
                        if stream_controller:
                            stream_controller.retry_count = retry_count
                        started_at = time.time()
                        visible_phase = None
                    yield status_chunk(phase)
                    continue
                if chunk.get("status") == StreamStatus.ERROR:
                    error_code = chunk["metadata"]["error_code"]
                    yield status_chunk("error")
                elif visible_phase is not None or error_code is not None:
                    error_code = None
                    yield status_chunk("active")
                visible_phase = None
                started_at = time.time()
                yield chunk
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await source.aclose()

    return stream


def classify_retry_error(error: BaseException) -> RetryDecision:
    status = getattr(error, "status", None)
    if isinstance(status, int):
        retry_after = _retry_after_seconds(getattr(error, "headers", None))
        if getattr(error, "code", "") == "subscription_sharing_usage_limit_exceeded":
            return RetryDecision(False, "rate_limit", status, retry_after)
        if status in RETRYABLE_HTTP_STATUSES:
            if status == 429 or status == 529:
                category = "rate_limit"
            elif status in {408, 504}:
                category = "timeout"
            else:
                category = "server_error"
            return RetryDecision(True, category, status, retry_after)
        if status >= 500:
            return RetryDecision(True, "server_error", status, retry_after)
        if status in {401, 403}:
            return RetryDecision(False, "authentication_failed", status, retry_after)
        return RetryDecision(False, "permanent_http_error", status, retry_after)

    if isinstance(error, (TimeoutError, socket.timeout)):
        return RetryDecision(True, "timeout")
    if isinstance(error, urllib.error.URLError):
        if isinstance(error.reason, TimeoutError):
            return RetryDecision(True, "timeout")
        return RetryDecision(True, "network")
    if isinstance(error, (ConnectionError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return RetryDecision(True, "network")
    if isinstance(error, httpx.TimeoutException):
        return RetryDecision(True, "timeout")
    if isinstance(error, httpx.RequestError):
        return RetryDecision(True, "network")

    return RetryDecision(False, "unknown")


def retry_delay_seconds(
    attempt: int,
    policy: RetryPolicy,
    decision: Optional[RetryDecision] = None,
) -> float:
    if decision and decision.retry_after_seconds is not None:
        base = decision.retry_after_seconds
    else:
        base = policy.base_delay_seconds * (2 ** min(max(attempt - 1, 0), 1023))
    delay = min(max(base, 0), policy.max_delay_seconds)
    if policy.jitter_fraction <= 0 or delay <= 0:
        return delay
    jitter = random.uniform(1 - policy.jitter_fraction, 1 + policy.jitter_fraction)
    return max(0, delay * jitter)


def run_with_retries(
    operation: Callable[[], T],
    policy: RetryPolicy,
    *,
    stream: bool = False,
    label: str = "provider request",
    logger: Any = None,
) -> T:
    budget = policy.request_budget(stream=stream)
    while True:
        try:
            return operation()
        except Exception as exc:
            decision = classify_retry_error(exc)
            if not decision.retryable or not budget.try_retry(decision.category):
                raise
            delay = retry_delay_seconds(budget.total, policy, decision)
            if logger:
                logger.warning(
                    f"{label} failed with retryable {decision.category}; "
                    f"retry {budget.total} in {delay:.2f}s: {exc}"
                )
            if delay > 0:
                time.sleep(delay)


async def sleep_before_retry(
    failures: int,
    policy: RetryPolicy,
    decision: RetryDecision,
    *,
    label: str,
) -> AsyncIterator[StreamChunk]:
    delay = retry_delay_seconds(failures, policy, decision)
    provider_logger.warning(
        "%s failed [%s]; retry %s in %.2fs",
        label, decision.code, failures, delay,
    )
    yield StreamChunk(
        status=StreamStatus.CONTENT,
        event_type="provider_status",
        payload={
            "phase": "retry_wait", "started_at": time.time(),
            "retry_count": failures - 1, "error_code": decision.code,
        },
    )
    if delay > 0:
        await asyncio.sleep(delay)
    yield StreamChunk(
        status=StreamStatus.CONTENT,
        event_type="provider_status",
        payload={
            "phase": "retrying", "started_at": time.time(),
            "retry_count": failures, "error_code": decision.code,
        },
    )


def _retry_after_seconds(headers: Any) -> Optional[float]:
    if not headers:
        return None
    raw = None
    if isinstance(headers, dict):
        raw = headers.get("Retry-After") or headers.get("retry-after")
    else:
        try:
            raw = headers.get("Retry-After")
        except Exception:
            raw = None
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        pass
    try:
        parsed = parsedate_to_datetime(str(raw))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
