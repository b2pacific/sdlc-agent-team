from __future__ import annotations
import logging
from utils.capabilities import CAPABILITY_MATRIX
from utils.result_types import PipelineDefinition

logger = logging.getLogger(__name__)

# Imported lazily inside validate_pipeline to avoid a circular import at
# module load time (agent_registry imports result_types which is fine, but
# pipeline_validator is imported before agent_registry finishes registering).
_registry = None


def _get_registry():
    global _registry
    if _registry is None:
        from orchestrator.agent_registry import registry
        _registry = registry
    return _registry

# Agents that must appear earlier in the pipeline for a given agent's inputs
AGENT_DEPENDENCIES: dict[str, list[str]] = {
    "pm": [],
    "research": [],
    "planner": [],
    "builder": ["planner"],
    "reviewer": [],       # can run without planner (review_only), plan_steps defaults to []
    "qa": [],             # can run without planner (qa_only), plan_steps defaults to []
    "debugger": ["qa"],
    "memory": [],
    "reflection": [],
    "scheduler": [],
    "productivity": [],
    "content": [],
    "chat": [],
    # review_deep pipeline ordering: collector → synthesizer.
    "evidence_collector": [],
    "review_synthesizer": ["evidence_collector"],
}


class PipelineValidationError(Exception):
    pass


def validate_pipeline(pipeline: PipelineDefinition):
    stage_agents = [s.agent for s in pipeline.stages]

    for i, stage in enumerate(pipeline.stages):
        # Check agent exists
        if stage.agent not in CAPABILITY_MATRIX:
            raise PipelineValidationError(
                f"Stage {i}: unknown agent '{stage.agent}'. "
                f"Known agents: {list(CAPABILITY_MATRIX.keys())}"
            )

        # on_failure: forward jumps allowed only to trigger_on_failure_only stages.
        # Backward jumps (replanning, retry) are always allowed.
        if stage.on_failure is not None:
            try:
                target_idx = stage_agents.index(stage.on_failure)
            except ValueError:
                raise PipelineValidationError(
                    f"Stage {i} ({stage.agent}): on_failure target "
                    f"'{stage.on_failure}' not found in pipeline stages"
                )
            if target_idx > i and not pipeline.stages[target_idx].trigger_on_failure_only:
                raise PipelineValidationError(
                    f"Stage {i} ({stage.agent}): on_failure target "
                    f"'{stage.on_failure}' is a forward jump but is not marked "
                    f"trigger_on_failure_only"
                )

        # on_success_loop: must point to an earlier stage (always a loop-back).
        if stage.on_success_loop is not None:
            try:
                target_idx = stage_agents.index(stage.on_success_loop)
            except ValueError:
                raise PipelineValidationError(
                    f"Stage {i} ({stage.agent}): on_success_loop target "
                    f"'{stage.on_success_loop}' not found in pipeline stages"
                )
            if target_idx >= i:
                raise PipelineValidationError(
                    f"Stage {i} ({stage.agent}): on_success_loop target "
                    f"'{stage.on_success_loop}' must appear before this stage"
                )

        # Check required dependencies are present earlier
        for dep in AGENT_DEPENDENCIES.get(stage.agent, []):
            if dep not in stage_agents[:i]:
                raise PipelineValidationError(
                    f"Stage {i} ({stage.agent}): requires '{dep}' "
                    f"to appear earlier in the pipeline"
                )

        # Check required_inputs declared on the AgentRegistration.
        # This is the authoritative source; AGENT_DEPENDENCIES above is the
        # legacy fallback for agents not yet migrated to AgentRegistration.
        reg = _get_registry().get(stage.agent)
        if reg:
            for req in reg.required_inputs:
                if req not in stage_agents[:i]:
                    raise PipelineValidationError(
                        f"Stage {i} ({stage.agent}): required_inputs declares "
                        f"'{req}' but it does not appear as an earlier stage in "
                        f"pipeline '{pipeline.pipeline_type}'"
                    )

    logger.debug(
        f"Pipeline '{pipeline.pipeline_type}' validated: "
        f"{' -> '.join(stage_agents)}"
    )
