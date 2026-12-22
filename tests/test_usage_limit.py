"""LLM usage limit: detect, pause all work until the reset, re-queue — never
fail, escalate or notify a human (live benchmark finding, 2026-12-15).

Also the router misroute found in the same run ("Create flatten.py …" sent to
research_quick).
"""
from __future__ import annotations

import json
import time
import types
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from utils import usage_pause

REAL_MSG = "You've hit your 5-hour limit · resets 11pm (Asia/Calcutta)"


class TestDetection:
    @pytest.mark.parametrize("text", [
        REAL_MSG, "Claude AI usage limit reached|1734300000",
        "You've hit your weekly limit · resets Mon 9am",
    ])
    def test_recognised(self, text):
        assert usage_pause.looks_like_usage_limit(text)

    @pytest.mark.parametrize("text", [
        '{"insights": ["token buckets limit request rates"], "summary": "x"}',
        "A rate limiter caps how often a client may call; the limit resets each window. " * 8,
        "",
    ])
    def test_not_confused_with_answers(self, text):
        assert not usage_pause.looks_like_usage_limit(text)

    @pytest.mark.parametrize("sdk_error", ["rate_limit", "error"])
    def test_usage_limit_wins_over_sdk_error_code(self, sdk_error):
        from utils.llm_client import check_result_text, LlmUsageLimitError
        with pytest.raises(LlmUsageLimitError):
            check_result_text(REAL_MSG, sdk_error)
        assert usage_pause.is_paused()

    def test_other_sdk_errors_do_not_pause(self):
        from utils.llm_client import check_result_text, LlmRateLimitError
        with pytest.raises(LlmRateLimitError):
            check_result_text("Too many requests", "rate_limit")
        assert not usage_pause.is_paused()

    def test_check_result_text_raises_and_trips(self):
        from utils.llm_client import check_result_text, LlmUsageLimitError
        with pytest.raises(LlmUsageLimitError):
            check_result_text(REAL_MSG)
        assert usage_pause.is_paused()

    def test_normal_text_passes_through(self):
        from utils.llm_client import check_result_text
        assert check_result_text('{"ok": true}') == '{"ok": true}'
        assert not usage_pause.is_paused()


class TestResetParsing:
    def test_named_timezone(self):
        tz = ZoneInfo("Asia/Calcutta")
        now = datetime(2026, 12, 15, 19, 0, tzinfo=tz)
        ts = usage_pause.parse_reset(REAL_MSG, now=now)
        assert datetime.fromtimestamp(ts, tz) == datetime(2026, 12, 15, 23, 0, tzinfo=tz)

    def test_rolls_to_next_day(self):
        tz = ZoneInfo("Asia/Calcutta")
        now = datetime(2026, 12, 15, 23, 30, tzinfo=tz)
        ts = usage_pause.parse_reset(REAL_MSG, now=now)
        assert datetime.fromtimestamp(ts, tz).day == 16

    def test_minutes_and_am(self):
        tz = ZoneInfo("UTC")
        now = datetime(2026, 12, 15, 1, 0, tzinfo=tz)
        ts = usage_pause.parse_reset("limit · resets 3:30am (UTC)", now=now)
        assert datetime.fromtimestamp(ts, tz).strftime("%H:%M") == "03:30"

    def test_unparseable_uses_fallback(self, monkeypatch):
        import config
        monkeypatch.setattr(config, "USAGE_LIMIT_FALLBACK_PAUSE_MIN", 30)
        until = usage_pause.trip("Claude AI usage limit reached")
        assert 29 * 60 < until - time.time() <= 30 * 60 + 1


class TestPipelineRequeue:
    def _run(self, tmp_path, monkeypatch, agent_behaviour):
        import orchestrator.pipeline_executor as pe
        import utils.workspace as uw
        from db.schema import initialize_db
        from db.manager import DatabaseManager
        from tests.integration.conftest import wired_executor
        from tests.integration.test_e2e_self_reliability import _passing_agents

        monkeypatch.setattr(pe, "OUTPUTS_DIR", str(tmp_path / "out"))
        monkeypatch.setattr(uw, "WORKSPACE_DIR", str(tmp_path / "ws"))
        notified = []
        import utils.notify as notify
        monkeypatch.setattr(notify, "human_needed", lambda *a, **k: notified.append(a))
        initialize_db(str(tmp_path / "d.db"))
        db = DatabaseManager(str(tmp_path / "d.db"))
        db.create_task("u1", "build it")
        agents = _passing_agents()
        agents["qa"] = types.SimpleNamespace(run=agent_behaviour)
        wired_executor("build_and_test", db, agents).execute("u1")
        return db, agents, notified

    def test_raised_limit_requeues_at_stage(self, tmp_path, monkeypatch):
        from utils.llm_client import LlmUsageLimitError

        def qa(*a, **k):
            usage_pause.trip(REAL_MSG)
            raise LlmUsageLimitError(REAL_MSG)

        db, agents, notified = self._run(tmp_path, monkeypatch, qa)
        t = db.get_task("u1")
        assert t["status"] == "pending" and t["resume_from"] == "qa"
        assert db.get_pending_clarifications() == [] and notified == []
        assert agents["coding"].calls == 1                     # no retry burned
        out = json.load(open(tmp_path / "out" / "u1.json"))
        assert out["status"] == "pending" and "usage limit" in out["error"]

    def test_swallowed_limit_still_requeues(self, tmp_path, monkeypatch):
        """An agent that catches the error and returns a degraded result."""
        from tests.integration.test_e2e_self_reliability import _qa

        def qa(*a, **k):
            usage_pause.trip(REAL_MSG)
            return _qa()                                        # looks like a pass

        db, agents, notified = self._run(tmp_path, monkeypatch, qa)
        t = db.get_task("u1")
        assert t["status"] == "pending" and t["resume_from"] == "qa"
        assert agents["verifier"].calls == 0                   # degraded result not acted on


class TestOrchestrator:
    def test_dispatch_paused(self, monkeypatch):
        from orchestrator.orchestrator import Orchestrator
        usage_pause.trip(REAL_MSG)
        submitted = []
        ns = types.SimpleNamespace(
            db=types.SimpleNamespace(get_tasks_by_status=lambda s: [{"task_id": "x"}]),
            _pool=types.SimpleNamespace(submit=lambda *a: submitted.append(a)),
        )
        Orchestrator._dispatch_ready_tasks(ns)
        assert submitted == []

    def test_decider_does_not_defer_infra_to_a_human(self, monkeypatch):
        import utils.decider as dec
        from utils.llm_client import LlmUsageLimitError

        def boom(*a, **k):
            raise LlmUsageLimitError(REAL_MSG)

        monkeypatch.setattr(dec, "call_llm", boom)
        with pytest.raises(LlmUsageLimitError):
            dec.decide({"task_id": "t"}, "q")


@pytest.mark.parametrize("desc", [
    "Create flatten.py with flatten(d: dict, sep: str = '.') -> dict. Include pytest tests.",
    "Write durations.py with parse_duration(s). Include pytest tests.",
    "Build a CLI module todo.py with argparse",
])
def test_code_intent_guard_catches_bare_verbs(desc):
    from orchestrator.router import PIPELINE_TEMPLATES, _enforce_code_intent
    routed = _enforce_code_intent(PIPELINE_TEMPLATES["research_quick"], desc)
    assert routed.pipeline_type == "build_and_test"


@pytest.mark.parametrize("desc", [
    "Explain how Python's asyncio event loop works",
    "Compare monorepo vs polyrepo for a 40-engineer team",
    "Write a short summary of the Kafka rebalance protocol",
])
def test_code_intent_guard_leaves_research_alone(desc):
    from orchestrator.router import PIPELINE_TEMPLATES, _enforce_code_intent
    routed = _enforce_code_intent(PIPELINE_TEMPLATES["research_quick"], desc)
    assert routed.pipeline_type == "research_quick"


@pytest.mark.parametrize("desc,expected", [
    ("Create flatten.py with flatten(d). Include pytest tests.", "build_and_test"),
    ("Parser must raise ValueError on bad input", "build_and_test"),
    ("Hack together a throwaway script that prints the date", "plan_and_build"),
    ("Quick throwaway script to rename my files, no tests needed", "plan_and_build"),
    ("Quick prototype, don\u2019t write any unit tests", "plan_and_build"),
    ("Throwaway script that prints the latest news", "plan_and_build"),
    ("Throwaway script, no tests, but it must reject bad input", "build_and_test"),
    ("Prototype a parser and write unit tests", "build_and_test"),
])
def test_verification_guard(desc, expected):
    from orchestrator.router import PIPELINE_TEMPLATES, _enforce_verification
    assert _enforce_verification(PIPELINE_TEMPLATES["plan_and_build"], desc).pipeline_type == expected
