from __future__ import annotations
import logging
from db.manager import DatabaseManager
from agents.memory.agent import MemoryAgent
from utils.memory_recall import project_of
from utils.retry import retry
from utils.result_types import ReflectionResult
from agents.reflection.llm import analyze_outcomes
from config import REFLECTION_HISTORY_DEPTH

logger = logging.getLogger(__name__)


class ReflectionAgent:
    def __init__(self, db: DatabaseManager, memory_agent: MemoryAgent):
        self._db = db
        self._memory = memory_agent

    def run(self, task_ids: list = None) -> ReflectionResult:
        # 1. Gather task data
        if task_ids:
            tasks = [t for t in (self._db.get_task(tid) for tid in task_ids) if t]
        else:
            tasks = self._db.get_recent_terminal_tasks(limit=REFLECTION_HISTORY_DEPTH)

        if not tasks:
            logger.info("Reflection: no tasks to analyze")
            return ReflectionResult(summary="No tasks to analyze")

        # 2. Gather all related artifacts
        # (The legacy debug_reports table is no longer written: the Debugger
        # agent was folded into the coding agent, so it isn't read here.)
        all_builds, all_reviews, all_qa = [], [], []
        for t in tasks:
            tid = t["task_id"]
            all_builds.extend(self._db.get_builds_for_task(tid))
            all_reviews.extend(self._db.get_reviews_for_task(tid))
            all_qa.extend(self._db.get_qa_reports_for_task(tid))

        # 3. Get existing memories for context (avoid re-discovering known patterns)
        existing = self._memory.run(
            action="query", keywords=["pattern", "error", "failure"], limit=10
        )
        existing_data = [
            {"content": m.content, "category": m.category}
            for m in existing.memories
        ]

        # 4. LLM analysis
        try:
            raw = retry(lambda: analyze_outcomes(
                tasks=tasks,
                builds=all_builds,
                reviews=all_reviews,
                qa_reports=all_qa,
                existing_memories=existing_data,
            ))
        except Exception as e:
            logger.error(f"Reflection LLM failed: {e}")
            return ReflectionResult(summary=f"Reflection LLM failed: {e}")

        result = ReflectionResult(
            patterns_detected=raw.get("patterns_detected", []),
            improvement_suggestions=raw.get("improvement_suggestions", []),
            failure_analysis=raw.get("failure_analysis", []),
            summary=raw.get("summary", ""),
        )

        # 5. Store findings as memories. What spans several projects applies everywhere.
        projects = {t["task_id"]: project_of(t) for t in tasks}
        shared = set(projects.values())
        repo = shared.pop() if len(shared) == 1 else None
        for pattern in result.patterns_detected:
            self._memory._store_single(
                "semantic", "pattern", pattern, ["reflection"], repo=repo
            )

        for analysis in result.failure_analysis:
            task_id = analysis.get("task_id", "unknown")
            root_cause = analysis.get("root_cause", "")
            recommendation = analysis.get("recommendation", "")
            content = f"Task {task_id}: {root_cause} -> {recommendation}"
            self._memory._store_single(
                "episodic", "error", content, ["reflection", "failure"],
                source_task_id=task_id, repo=projects.get(task_id, repo),
            )

        for suggestion in result.improvement_suggestions:
            self._memory._store_single(
                "semantic", "decision", suggestion, ["reflection"], repo=repo
            )

        logger.info(
            f"Reflection complete: {len(result.patterns_detected)} patterns, "
            f"{len(result.failure_analysis)} failure(s) analyzed, "
            f"{len(result.improvement_suggestions)} suggestion(s)"
        )
        return result
