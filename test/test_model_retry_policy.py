import socket
from urllib.error import URLError

import pytest

from backend.core.config.config import DEFAULT_MODEL_TRANSPORT
from backend.core.model.providers.retry import (
    RetryPolicy,
    RetryableHTTPError,
    classify_retry_error,
    retry_delay_seconds,
    run_with_retries,
)


def test_retry_matrix_marks_transient_errors_retryable():
    retryable = [
        (RetryableHTTPError(408, "request timeout"), "timeout"),
        (RetryableHTTPError(409, "conflict"), "server_error"),
        (RetryableHTTPError(429, "rate limited"), "rate_limit"),
        (RetryableHTTPError(500, "server error"), "server_error"),
        (RetryableHTTPError(502, "bad gateway"), "server_error"),
        (RetryableHTTPError(503, "unavailable"), "server_error"),
        (RetryableHTTPError(504, "gateway timeout"), "timeout"),
        (RetryableHTTPError(529, "overloaded"), "rate_limit"),
        (TimeoutError("timed out"), "timeout"),
        (URLError(socket.timeout("socket timed out")), "timeout"),
        (ConnectionResetError("reset"), "network"),
    ]

    for error, category in retryable:
        decision = classify_retry_error(error)
        assert decision.retryable, f"{error!r} should be retryable"
        assert decision.category == category


def test_retry_matrix_rejects_permanent_errors():
    permanent = [
        RetryableHTTPError(400, "invalid request"),
        RetryableHTTPError(401, "unauthorized"),
        RetryableHTTPError(403, "forbidden"),
        RetryableHTTPError(404, "not found"),
        RetryableHTTPError(413, "context too large"),
        ValueError("local bug"),
    ]

    for error in permanent:
        decision = classify_retry_error(error)
        assert not decision.retryable, f"{error!r} should not be retryable"


def test_retry_delay_uses_exponential_backoff_with_cap_and_retry_after():
    policy = RetryPolicy(
        max_request_retries=3,
        max_stream_retries=1,
        base_delay_seconds=0.5,
        max_delay_seconds=2.0,
        jitter_fraction=0.0,
    )

    assert retry_delay_seconds(1, policy) == 0.5
    assert retry_delay_seconds(2, policy) == 1.0
    assert retry_delay_seconds(3, policy) == 2.0
    assert retry_delay_seconds(4, policy) == 2.0

    error = RetryableHTTPError(429, "rate limited", headers={"Retry-After": "3"})
    decision = classify_retry_error(error)
    assert decision.retry_after_seconds == 3.0
    assert retry_delay_seconds(1, policy, decision) == 2.0


def test_non_stream_retry_limits_count_each_configured_error_independently():
    policy = RetryPolicy.from_config({
        "model_transport": {**DEFAULT_MODEL_TRANSPORT, "max_request_retries": 1, "retry_max_delay_seconds": 0},
        "model_retries": {"request": {"network": 2, "rate_limit": 1, "timeout": 0}},
    })
    failures = [
        ConnectionResetError(), RetryableHTTPError(429, ""), ConnectionResetError(), TimeoutError(),
    ]
    calls = []

    def operation():
        calls.append(None)
        raise failures[len(calls) - 1]

    with pytest.raises(TimeoutError):
        run_with_retries(operation, policy)
    assert len(calls) == 4
