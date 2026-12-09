"""Tests for orchestrator.failure_classifier.classify_stage_failure."""
from __future__ import annotations

import pytest

from orchestrator.failure_classifier import FailureKind, classify_stage_failure


# We define synthetic stand-ins by name so the classifier (which uses
# class-name introspection) routes them as expected. This mirrors the
# pattern used in tests/test_circuit_breaker.py and avoids needing to
# construct the real SDK exceptions with their specific args.
def _make_exc(name: str):
    cls = type(name, (Exception,), {})
    return cls("synthetic")


class TestClassification:
    def test_circuit_open_aborts(self):
        kind, backoff = classify_stage_failure(_make_exc("LlmCircuitOpen"))
        assert kind is FailureKind.ABORT
        assert backoff == 0.0

    def test_rate_limit_backoff(self):
        kind, backoff = classify_stage_failure(_make_exc("LlmRateLimitError"))
        assert kind is FailureKind.RETRY_WITH_BACKOFF
        assert backoff > 0

    @pytest.mark.parametrize("name", [
        "LlmEmptyResponseError",
        "LlmIdleTimeoutError",
        "LlmTimeoutError",
        "LlmFirstMessageTimeoutError",
    ])
    def test_infra_classes_retry_once(self, name):
        kind, backoff = classify_stage_failure(_make_exc(name))
        assert kind is FailureKind.RETRY_ONCE_THEN_ABORT
        assert backoff == 0.0

    def test_unknown_exception_falls_through_to_retry(self):
        kind, backoff = classify_stage_failure(ValueError("oops"))
        assert kind is FailureKind.RETRY
        assert backoff == 0.0

    def test_runtime_error_retries(self):
        kind, backoff = classify_stage_failure(RuntimeError("boom"))
        assert kind is FailureKind.RETRY
        assert backoff == 0.0


class TestRealSDKExceptionsRoute:
    """Smoke test: the actual SDK exception classes resolve correctly."""

    def test_real_circuit_open(self):
        from utils.llm_client import LlmCircuitOpen
        kind, _ = classify_stage_failure(LlmCircuitOpen("real"))
        assert kind is FailureKind.ABORT

    def test_real_empty_response(self):
        from utils.llm_client import LlmEmptyResponseError
        kind, _ = classify_stage_failure(LlmEmptyResponseError("real"))
        assert kind is FailureKind.RETRY_ONCE_THEN_ABORT

    def test_real_rate_limit(self):
        from utils.llm_client import LlmRateLimitError
        kind, backoff = classify_stage_failure(LlmRateLimitError("real"))
        assert kind is FailureKind.RETRY_WITH_BACKOFF
        assert backoff >= 15.0
