from __future__ import annotations
import logging
from utils.retry import retry
from utils.result_types import SpecResult
from agents.pm.llm import generate_spec

logger = logging.getLogger(__name__)

# Concern classes that, when named in a task, demand quantified NFRs in the spec.
_NFR_KEYWORDS = (
    "latency", "throughput", "availability", "uptime", "sla", "scalab",
    "performance", "concurren", "rate limit", "rate-limit", "security",
    "analytics", "observability", "p99", "p95", "qps", "rps",
)


def _build_result(spec: dict) -> SpecResult:
    return SpecResult(
        user_stories=spec.get("user_stories", []),
        acceptance_criteria=spec.get("acceptance_criteria", []),
        edge_cases=spec.get("edge_cases", []),
        non_functional_requirements=spec.get("non_functional_requirements", []),
        raw=spec,
    )


class PMAgent:
    def run(self, task: dict, context: dict = None) -> SpecResult:
        task_id = task["task_id"]
        logger.info(f"Generating spec for {task_id}")

        spec = retry(lambda: generate_spec(task))
        result = _build_result(spec)

        # Deterministic completeness gate: if the task names an NFR concern class
        # but the spec produced no non-functional requirements, re-prompt ONCE with
        # an explicit demand. Schema is the contract, the prompt enforces it, this
        # gate verifies it. (Mirrors the research re-prompt-once pattern.)
        desc = (task.get("description") or "").lower()
        if not result.non_functional_requirements and any(k in desc for k in _NFR_KEYWORDS):
            logger.info(
                f"[pm] {task_id}: task names NFR concerns but spec had none — "
                f"re-prompting once for quantified NFRs"
            )
            demand = (
                "Your previous spec omitted non_functional_requirements, but this task "
                "names performance/availability/scalability/security/rate-limiting/"
                "analytics concerns. Regenerate the FULL spec and this time you MUST "
                "populate non_functional_requirements with quantified NFRs (concrete "
                "numbers and units)."
            )
            try:
                spec2 = generate_spec(task, extra_instruction=demand)
                if spec2.get("non_functional_requirements"):
                    result = _build_result(spec2)
            except Exception as e:
                logger.warning(f"[pm] {task_id}: NFR re-prompt failed ({e}); keeping first spec")

        logger.info(
            f"Spec ready for {task_id}: "
            f"{len(result.user_stories)} stories, "
            f"{len(result.acceptance_criteria)} criteria, "
            f"{len(result.edge_cases)} edge cases, "
            f"{len(result.non_functional_requirements)} NFRs"
        )
        return result
