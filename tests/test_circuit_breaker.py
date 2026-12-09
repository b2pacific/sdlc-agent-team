"""Tests for F1.2 — LLM circuit breaker.

Validates:
1. No exception raised when threshold not reached.
2. Circuit opens after THRESHOLD timeouts within the window.
3. Open circuit raises LlmCircuitOpen immediately (fast-fail).
4. Circuit half-opens after RECOVER_SEC and allows one probe through.
5. Successful call resets the circuit.
6. retry() treats LlmCircuitOpen as non-retryable.
"""
from __future__ import annotations

import time
from unittest import mock

import pytest


# ---------------------------------------------------------------------------
# Unit tests for LlmCircuitBreaker
# ---------------------------------------------------------------------------

class TestLlmCircuitBreaker:
    def _make_cb(self):
        from utils.llm_client import LlmCircuitBreaker
        cb = LlmCircuitBreaker()
        cb.THRESHOLD = 3
        cb.WINDOW_SEC = 300
        cb.RECOVER_SEC = 60
        return cb

    def test_no_error_below_threshold(self):
        cb = self._make_cb()
        cb.record_timeout("claude", "model-x")
        cb.record_timeout("claude", "model-x")
        # 2 < 3, circuit still closed
        cb.check("claude", "model-x")  # must not raise

    def test_opens_at_threshold(self):
        from utils.llm_client import LlmCircuitOpen
        cb = self._make_cb()
        for _ in range(3):
            cb.record_timeout("claude", "model-x")
        with pytest.raises(LlmCircuitOpen):
            cb.check("claude", "model-x")

    def test_fourth_call_fast_fails(self):
        from utils.llm_client import LlmCircuitOpen
        cb = self._make_cb()
        for _ in range(3):
            cb.record_timeout("claude", "model-x")
        with pytest.raises(LlmCircuitOpen):
            cb.check("claude", "model-x")
        with pytest.raises(LlmCircuitOpen):
            cb.check("claude", "model-x")

    def test_half_open_after_recover(self):
        from utils.llm_client import LlmCircuitOpen
        cb = self._make_cb()
        cb.RECOVER_SEC = 0  # instant recovery
        for _ in range(3):
            cb.record_timeout("claude", "model-x")
        # Circuit opened, but recover window is 0 → half-open probe allowed
        cb.check("claude", "model-x")  # must not raise

    def test_window_evicts_old_timestamps(self):
        cb = self._make_cb()
        cb.WINDOW_SEC = 1  # 1-second window
        for _ in range(3):
            cb.record_timeout("claude", "model-x")
        # Wait for all timestamps to fall out of the 1-second window
        time.sleep(1.1)
        # Record a fresh timeout — old ones evicted, count resets to 1
        cb.record_timeout("claude", "model-x")
        cb.check("claude", "model-x")  # must not raise (only 1 in window)

    def test_different_models_are_independent(self):
        from utils.llm_client import LlmCircuitOpen
        cb = self._make_cb()
        for _ in range(3):
            cb.record_timeout("claude", "model-a")
        # model-b is untouched
        cb.check("claude", "model-b")  # must not raise
        with pytest.raises(LlmCircuitOpen):
            cb.check("claude", "model-a")

    def test_reset_clears_open_circuit(self):
        cb = self._make_cb()
        for _ in range(3):
            cb.record_timeout("claude", "model-x")
        cb.reset("claude", "model-x")
        cb.check("claude", "model-x")  # must not raise


# ---------------------------------------------------------------------------
# Integration: retry() treats LlmCircuitOpen as non-retryable
# ---------------------------------------------------------------------------

class TestRetryWithCircuitOpen:
    def test_circuit_open_not_retried(self):
        from utils.llm_client import LlmCircuitOpen
        from utils.retry import retry

        call_count = [0]

        def failing():
            call_count[0] += 1
            raise LlmCircuitOpen("circuit open")

        with pytest.raises(LlmCircuitOpen):
            retry(failing, retries=3, delay=0)

        assert call_count[0] == 1, "LlmCircuitOpen should not be retried"

    def test_other_errors_are_retried(self):
        from utils.retry import retry

        call_count = [0]

        def failing():
            call_count[0] += 1
            raise ValueError("transient")

        with pytest.raises(ValueError):
            retry(failing, retries=3, delay=0)

        assert call_count[0] == 3, "ValueError should be retried up to 3 times"
