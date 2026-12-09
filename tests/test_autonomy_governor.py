"""Workstream A — autonomy governor.

A1: run_with_tools (OpenAI path) bounds its tool-calling loop by tier and forces
    a final tools-free answer on cap-hit.
A2: the pipeline executor stops and escalates before a stage when the per-task
    cost ceiling is reached, instead of overspending silently.
A3: the ask-policy surfaces (ask_user tool description + escalation prompt)
    instruct agents to gather context before asking a human.
"""
from __future__ import annotations

import json
import os

import pytest


# --------------------------------------------------------------------------- helpers
class _Fn:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments


class _ToolCall:
    def __init__(self, i):
        self.id = f"call_{i}"
        self.function = _Fn("noop_tool", "{}")


class _Msg:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class _Choice:
    def __init__(self, message, finish_reason):
        self.message = message
        self.finish_reason = finish_reason


class _Resp:
    def __init__(self, choice):
        self.choices = [choice]
        self.usage = None


class _FakeCompletions:
    """Records every create() call. Returns a tool_calls response whenever
    `tools` is supplied, and a final text response when it is not — so the loop
    keeps calling tools until the governor drops `tools` to force an answer."""

    def __init__(self, recorder):
        self._rec = recorder

    def create(self, **kwargs):
        self._rec.append(kwargs)
        if "tools" in kwargs:
            return _Resp(_Choice(_Msg(tool_calls=[_ToolCall(len(self._rec))]),
                                 "tool_calls"))
        return _Resp(_Choice(_Msg(content="FINAL ANSWER"), "stop"))


class _FakeClient:
    def __init__(self, recorder):
        self.chat = type("chat", (), {"completions": _FakeCompletions(recorder)})()


class _FakeToolRunner:
    def execute(self, name, args):
        return {"ok": True}


# --------------------------------------------------------------------------- A1
class TestToolTurnCap:
    def _patch(self, monkeypatch, recorder):
        import utils.llm_client as lc
        monkeypatch.setattr(lc, "USE_CLAUDE_CODE", False)
        monkeypatch.setattr(lc, "client", _FakeClient(recorder))

    def test_cap_forces_final_answer(self, monkeypatch):
        import utils.llm_client as lc
        rec: list = []
        self._patch(monkeypatch, rec)

        out = lc.run_with_tools(
            messages=[{"role": "user", "content": "go"}],
            tools=[{"type": "function", "function": {"name": "noop_tool"}}],
            tool_runner=_FakeToolRunner(),
            model="gpt-x",
            opts_override={"max_turns": 3},
        )

        assert out == "FINAL ANSWER"
        # 3 tool rounds (tools passed) + 1 forced final (no tools) = 4 create calls
        assert len(rec) == 4
        assert all("tools" in c for c in rec[:3])
        assert "tools" not in rec[-1]

    def test_returns_immediately_when_model_stops(self, monkeypatch):
        import utils.llm_client as lc
        rec: list = []
        # A client that returns content on the very first call, even with tools.
        monkeypatch.setattr(lc, "USE_CLAUDE_CODE", False)

        class _StopClient:
            class chat:
                class completions:
                    @staticmethod
                    def create(**kwargs):
                        rec.append(kwargs)
                        return _Resp(_Choice(_Msg(content="DONE"), "stop"))

        monkeypatch.setattr(lc, "client", _StopClient())
        out = lc.run_with_tools(
            messages=[{"role": "user", "content": "go"}],
            tools=[{"type": "function", "function": {"name": "noop_tool"}}],
            tool_runner=_FakeToolRunner(),
            model="gpt-x",
            opts_override={"max_turns": 5},
        )
        assert out == "DONE"
        assert len(rec) == 1  # no tool loop

    def test_fast_tier_uses_fast_cap(self, monkeypatch):
        import utils.llm_client as lc
        from config import MAX_TOOL_TURNS_FAST
        rec: list = []
        self._patch(monkeypatch, rec)

        lc.run_with_tools(
            messages=[{"role": "user", "content": "go"}],
            tools=[{"type": "function", "function": {"name": "noop_tool"}}],
            tool_runner=_FakeToolRunner(),
            model="gpt-x",
            agent="qa",  # fast tier
        )
        # fast-tier tool rounds + 1 forced final
        assert len(rec) == MAX_TOOL_TURNS_FAST + 1


# --------------------------------------------------------------------------- A2
@pytest.fixture
def db(tmp_path):
    os.environ["DB_PATH"] = str(tmp_path / "test.db")
    from db.schema import init_db
    from db.manager import DatabaseManager
    init_db(str(tmp_path / "test.db"))
    return DatabaseManager(str(tmp_path / "test.db"))


def _mini_executor(db):
    from orchestrator.pipeline_executor import PipelineExecutor
    from utils.result_types import PipelineDefinition, PipelineStage
    pipeline = PipelineDefinition(
        pipeline_type="full_sdlc",
        stages=[PipelineStage(agent="coding")],
        terminal_status="qa_passed",
    )
    return PipelineExecutor(
        pipeline=pipeline, agents={}, db=db,
        run_with_research=lambda *a, **k: None,
        validate_output=lambda *a, **k: None,
        wipe_workspace=lambda *a, **k: None,
    )


class TestCostCeiling:
    def test_ceiling_parks_task_before_stage(self, db, monkeypatch):
        import orchestrator.pipeline_executor as pe
        import utils.escalation as esc

        # Over the ceiling regardless of reset_task_cost().
        monkeypatch.setattr(pe, "get_task_cost",
                            lambda: {"cost_usd": 9.99, "input_tokens": 0, "output_tokens": 0})
        monkeypatch.setattr(pe, "TASK_COST_CEILING_USD", 1.0)
        # Avoid the escalation LLM.
        monkeypatch.setattr(esc, "_compose_ask",
                            lambda *a, **k: ("Approve continuing past the cost limit?", "stuck_stage"))

        db.create_task("t1", "build a thing")
        _mini_executor(db).execute("t1")

        task = db.get_task("t1")
        # Parked for human input rather than run (agents={} would have KeyError'd
        # if the coding stage had actually been invoked).
        assert task["status"] == "needs_input"
        assert task["resume_from"] == "coding"

    def test_disabled_when_ceiling_zero(self, db, monkeypatch):
        import orchestrator.pipeline_executor as pe
        import utils.escalation as esc
        monkeypatch.setattr(pe, "get_task_cost",
                            lambda: {"cost_usd": 9.99, "input_tokens": 0, "output_tokens": 0})
        monkeypatch.setattr(pe, "TASK_COST_CEILING_USD", 0.0)
        monkeypatch.setattr(esc, "_compose_ask",
                            lambda *a, **k: ("what now?", "stuck_stage"))

        db.create_task("t2", "build a thing")
        # With the ceiling disabled the cost check must NOT fire. The stage then
        # runs and crashes on the empty agents map, which the crash path escalates
        # — so the task may still land in needs_input, but for the CRASH reason,
        # never the cost governor. Assert the escalation context proves that.
        _mini_executor(db).execute("t2")
        ctx = db.get_task("t2").get("escalation_context") or ""
        assert "cost ceiling" not in ctx.lower()


# --------------------------------------------------------------------------- A3
class TestAskPolicySurfaces:
    def test_ask_user_description_demands_gather_first(self):
        from utils.tool_runner import TOOL_REGISTRY
        desc = TOOL_REGISTRY["ask_user"]["function"]["description"].lower()
        assert "last resort" in desc
        assert "web_search" in desc or "search_github" in desc
        assert "credential" in desc

    def test_escalation_prompt_forbids_factual_asks(self):
        from utils.escalation import _SYSTEM_PROMPT
        p = _SYSTEM_PROMPT.lower()
        assert "never escalate" in p or "factual" in p
        assert "credential" in p
