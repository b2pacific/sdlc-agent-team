"""Shared fixtures for integration tests.

Provides:
- db(tmp_path)   — real DatabaseManager backed by a temp SQLite file
- make_task(db)  — helper that inserts a task row and returns the task dict
- stub_agent     — factory for agents whose .run() returns a canned result
- wired_executor — builds a PipelineExecutor with stub agents for a named template
"""
from __future__ import annotations

import pathlib
import pytest

from db.schema import initialize_db
from db.manager import DatabaseManager
from orchestrator.pipeline_executor import PipelineExecutor
from orchestrator.router import PIPELINE_TEMPLATES


# ---------------------------------------------------------------------------
# Core DB fixture
# ---------------------------------------------------------------------------

@pytest.fixture()
def db(tmp_path):
    db_path = str(tmp_path / "test.db")
    initialize_db(db_path)
    return DatabaseManager(db_path)


# ---------------------------------------------------------------------------
# Task creation helper
# ---------------------------------------------------------------------------

def make_task(db: DatabaseManager, task_id: str = "t1",
              description: str = "test task") -> dict:
    """Insert a task row and return the dict as get_task() would return it."""
    db.create_task(task_id, description)
    return db.get_task(task_id)


# ---------------------------------------------------------------------------
# Stub agent factory
# ---------------------------------------------------------------------------

class StubAgent:
    """An agent whose .run() returns a fixed canned result without LLM calls."""

    def __init__(self, result):
        self._result = result

    def run(self, *args, **kwargs):
        return self._result


def stub_agent(result) -> StubAgent:
    return StubAgent(result)


# ---------------------------------------------------------------------------
# Executor builder
# ---------------------------------------------------------------------------

def noop_validate(agent_name, result, expected_type, task_id):
    """Skip type validation in integration tests — stub results may be minimal."""


def noop_wipe(task_id):
    pass


def noop_research(fn, *args, **kwargs):
    """Bypass the research-loop wrapper; just call the agent directly."""
    kwargs.pop("agent_type", None)
    kwargs.pop("context", None)
    return fn(*args, **kwargs)


def wired_executor(
    pipeline_name: str,
    db: DatabaseManager,
    agents: dict,
    on_status_change=None,
) -> PipelineExecutor:
    """Return a PipelineExecutor for *pipeline_name* wired with *agents*.

    Missing agent slots are filled with a stub that raises RuntimeError so
    tests fail fast if they unexpectedly invoke a stage they didn't set up.

    Opt-in pre-flight stages (`context_scout`, `decomposer`) that the router
    prepends when their flags are on are stripped unless the test explicitly
    wired an agent for them, so a test targeting a template's core stages is
    unaffected by the ambient CONTEXT_SCOUT_ENABLED / DECOMPOSITION_ENABLED env.
    """
    template = PIPELINE_TEMPLATES[pipeline_name]

    _OPTIONAL_PREFLIGHT = ("context_scout", "decomposer")
    kept = [
        s for s in template.stages
        if s.agent not in _OPTIONAL_PREFLIGHT or s.agent in agents
    ]
    if len(kept) != len(template.stages):
        template = template.model_copy(update={"stages": kept})

    class _MissingAgent:
        def __init__(self, name):
            self._name = name

        def run(self, *a, **kw):
            raise RuntimeError(f"Unexpected call to unregistered agent: {self._name}")

    full_agents = {
        stage.agent: agents.get(stage.agent, _MissingAgent(stage.agent))
        for stage in template.stages
    }

    return PipelineExecutor(
        pipeline=template,
        agents=full_agents,
        db=db,
        run_with_research=noop_research,
        validate_output=noop_validate,
        wipe_workspace=noop_wipe,
        on_status_change=on_status_change,
    )
