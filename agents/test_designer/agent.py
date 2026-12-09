"""TestDesigner — phases 1-4 of the legacy QA flow.

Reads the workspace, builds a structured code inventory, optionally pulls
similar past test cases from the registry, generates structured test
cases, and orders them by priority.

Does NOT generate executable test code or run anything. The QA agent
takes this result as input when test execution is also wanted; the
`test_design` pipeline returns it directly to the user.
"""
from __future__ import annotations
import logging

from utils.retry import retry
from utils.workspace import (
    read_workspace_files, filter_workspace_to_plan, resolve_task_workspace,
)
from utils.result_types import TestDesignResult
from utils.model_router import model_for
from agents.qa.llm import analyze_code, generate_test_cases

logger = logging.getLogger(__name__)

_PRIORITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}


class TestDesignerAgent:
    def __init__(self, db=None):
        self._db = db

    def run(self, task: dict, plan_steps: list = None) -> TestDesignResult:
        task_id = task["task_id"]
        plan_steps = plan_steps or []
        logger.info(f"Designing tests for {task_id}")

        workspace, _ = resolve_task_workspace(task)
        workspace_files = read_workspace_files(workspace)
        # Mirror what QA used to do: scope to plan-touched paths so big
        # external repos don't blow up the LLM payload.
        workspace_files = filter_workspace_to_plan(workspace_files, plan_steps)
        plan = {"steps": plan_steps}

        logger.info(f"[{task_id}] Analyzing code structure")
        td_model = model_for("test_designer")
        code_analysis = retry(lambda: analyze_code(task, workspace_files, model=td_model))

        past_cases = []
        if self._db:
            targets = [f["name"] for f in code_analysis.get("functions", [])]
            targets += [c["name"] for c in code_analysis.get("classes", [])]
            if targets:
                try:
                    past_cases = self._db.find_similar_test_cases(targets)
                except Exception as e:
                    logger.warning(f"[{task_id}] Failed to query past test cases: {e}")

        logger.info(f"[{task_id}] Generating structured test cases")
        test_cases = retry(
            lambda: generate_test_cases(task, plan, workspace_files,
                                        code_analysis, past_cases, model=td_model)
        )
        if not isinstance(test_cases, list):
            test_cases = test_cases.get("test_cases", []) if isinstance(test_cases, dict) else []

        test_cases.sort(
            key=lambda tc: _PRIORITY_ORDER.get(tc.get("priority", "medium"), 2)
        )

        n_funcs = len(code_analysis.get("functions", []))
        n_classes = len(code_analysis.get("classes", []))
        summary = (
            f"{len(test_cases)} test cases designed across "
            f"{n_funcs} function(s) and {n_classes} class(es), "
            f"prioritised critical → low."
        )
        logger.info(f"Test design ready for {task_id}: {summary}")

        return TestDesignResult(
            code_analysis=code_analysis,
            test_cases=test_cases,
            summary=summary,
        )
