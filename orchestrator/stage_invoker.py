from __future__ import annotations
"""StageInvoker — resolves agent calls for a single pipeline stage."""
import logging
import threading

from config import MEMORY_MIN_RELEVANCE
from utils.capabilities import enforce_capability, CapabilityViolation, can_use_local_tools
from utils.llm_client import current_agent, current_task_local_tools
from utils.stage_context import StageContext, current_stage

logger = logging.getLogger(__name__)

_AGENT_DISPLAY = {
    "pm": "PM", "planner": "Planner", "builder": "Builder",
    "reviewer": "Reviewer", "test_designer": "Test Designer",
    "qa": "QA", "debugger": "Debugger", "research": "Research",
    "productivity": "Productivity", "content": "Content",
    "knowledge": "Knowledge", "synthesis": "Synthesis",
    "monitor": "Monitor", "memory": "Memory", "reflection": "Reflection",
    "evidence_collector": "Evidence Collector",
    "review_synthesizer": "Review Synthesizer",
}

_STAGE_ICONS = {
    "pm": "📋", "planner": "📐", "builder": "🔧", "reviewer": "🔍",
    "test_designer": "📝", "qa": "🧪", "debugger": "🐛",
    "research": "🔬", "productivity": "📅", "content": "✍",
    "knowledge": "🧠", "synthesis": "📊", "monitor": "👁",
    "memory": "💾", "reflection": "🪞",
    "evidence_collector": "🧾",
    "review_synthesizer": "🔍",
}


def stage_start_label(agent_name: str) -> str:
    icon = _STAGE_ICONS.get(agent_name, "⚙")
    display = _AGENT_DISPLAY.get(agent_name, agent_name.title())
    return f"{icon} {display} started"


def stage_done_label(agent_name: str, result) -> str:
    icon = _STAGE_ICONS.get(agent_name, "✓")
    display = _AGENT_DISPLAY.get(agent_name, agent_name.title())
    extra = ""
    if agent_name == "planner" and hasattr(result, "steps"):
        n = len(result.steps)
        extra = f" — {n} step{'s' if n != 1 else ''}"
    elif agent_name == "builder" and hasattr(result, "completed_steps"):
        n = len(result.completed_steps)
        extra = f" — {n} step{'s' if n != 1 else ''} done"
    elif agent_name == "reviewer" and hasattr(result, "verdict"):
        extra = f" — {result.verdict}"
    elif agent_name == "qa" and hasattr(result, "overall_status"):
        extra = f" — {result.overall_status}"
    return f"{icon} {display} done{extra}"


class StageInvoker:
    """Calls the correct agent for a stage, injecting context and enforcing capabilities."""

    def __init__(self, agents: dict, db, run_with_research, memory_agent=None,
                 on_progress=None):
        self._agents = agents
        self._db = db
        self._run_with_research = run_with_research
        self._memory_agent = memory_agent
        # on_progress(task_id, msg) — optional, used for QA chunk progress
        self._on_progress = on_progress

    def call(self, agent_name: str, inputs: dict, task_id: str, reg,
             cancel_event: threading.Event | None = None) -> object:
        token = current_agent.set(agent_name)
        local_token = current_task_local_tools.set(
            self._local_tools_for(agent_name, task_id)
        )
        stage_token = current_stage.set(StageContext(
            task_id=task_id,
            agent=agent_name,
            db=self._db,
            cancelled=cancel_event or threading.Event(),
        ))
        try:
            return self._call_inner(agent_name, inputs, task_id, reg)
        finally:
            current_stage.reset(stage_token)
            current_agent.reset(token)
            current_task_local_tools.reset(local_token)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _local_tools_for(self, agent_name: str, task_id: str) -> dict:
        if not can_use_local_tools(agent_name):
            return {}
        meta = self._db.get_task_metadata(task_id)
        mcps = list(meta.get("local_mcp_servers") or [])
        skills = list(meta.get("local_skills") or [])
        if not mcps and not skills:
            return {}
        return {
            "task_id": task_id,
            "mcp_servers": mcps,
            "skills": skills,
            "db": self._db,
        }

    def _call_inner(self, agent_name: str, inputs: dict, task_id: str, reg) -> object:
        agent = self._agents[agent_name]

        _AGENT_READ_RESOURCE = {
            "planner": "tasks", "builder": "plans", "reviewer": "workspace",
            "test_designer": "workspace", "qa": "workspace", "debugger": "workspace",
            "evidence_collector": "tasks",
            "review_synthesizer": "artifacts",
        }
        read_res = _AGENT_READ_RESOURCE.get(agent_name)
        if read_res:
            try:
                enforce_capability(agent_name, "read", read_res)
            except CapabilityViolation as e:
                self._db.log_capability_use(
                    task_id, agent_name, f"read_{read_res}", str(e), violation=True
                )
                raise

        if agent_name in ("research", "builder"):
            return agent.run(**inputs)

        if reg and reg.research_eligible:
            extra_context = {}
            if agent_name in ("planner", "debugger", "coding") and self._memory_agent:
                try:
                    enforce_capability(agent_name, "read", "memories")
                    task = inputs.get("task", {})
                    desc_words = task.get("description", "").split()[:5]
                    if agent_name == "coding" and task.get("retry_count", 0) > 0:
                        err_words = task.get("last_error", "").split()[:5]
                        # Dedup while preserving order
                        seen = set()
                        keywords = []
                        for w in desc_words + err_words:
                            if w not in seen:
                                seen.add(w)
                                keywords.append(w)
                    else:
                        keywords = desc_words
                    mem_result = self._memory_agent.run(
                        action="query", keywords=keywords, limit=5,
                        min_score=MEMORY_MIN_RELEVANCE,
                    )
                    if mem_result.memories:
                        extra_context["memory"] = [m.content for m in mem_result.memories]
                        for m in mem_result.memories:
                            if m.memory_id is not None:
                                try:
                                    self._db.log_memory_access(
                                        m.memory_id, task_id, agent_name
                                    )
                                except Exception:
                                    pass
                except CapabilityViolation:
                    logger.warning(f"{agent_name} not permitted to read memories")
                except Exception as e:
                    logger.warning(f"Memory query failed for {agent_name}: {e}")

            return self._run_with_research(
                agent.run, **inputs, agent_type=agent_name,
                **({"context": extra_context} if extra_context else {})
            )

        if agent_name == "qa":
            inputs = dict(inputs)
            inputs["progress_callback"] = (
                lambda msg: self._on_progress(task_id, msg) if self._on_progress else None
            )

        return agent.run(**inputs)
