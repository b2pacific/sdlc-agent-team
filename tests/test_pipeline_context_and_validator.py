"""Tests for F0.2 (PipelineContext) and F0.3 (pipeline validator wiring checks).

F0.2: reset_for_jump() must clear plan_id and build_id so retries create fresh
      DB rows rather than pointing at the previous attempt's IDs.

F0.3: A pipeline template with 'debugger' but no upstream 'qa' stage must fail
      validation at startup (not at runtime with a confusing KeyError).
"""
from __future__ import annotations

import pytest
from collections import defaultdict

from orchestrator.pipeline_context import PipelineContext
from orchestrator.pipeline_validator import validate_pipeline, PipelineValidationError
from utils.result_types import PipelineDefinition, PipelineStage


# ---------------------------------------------------------------------------
# F0.2 — PipelineContext.reset_for_jump clears IDs
# ---------------------------------------------------------------------------

class TestPipelineContextResetForJump:
    def _make_stages(self, *agents):
        return [PipelineStage(agent=a) for a in agents]

    def test_initial_ids_are_none(self):
        ctx = PipelineContext()
        assert ctx.plan_id is None
        assert ctx.build_id is None

    def test_ids_assigned_before_reset(self):
        ctx = PipelineContext()
        ctx.plan_id = 42
        ctx.build_id = 7
        assert ctx.plan_id == 42
        assert ctx.build_id == 7

    def test_reset_for_jump_clears_plan_and_build_ids(self):
        ctx = PipelineContext()
        ctx.plan_id = 42
        ctx.build_id = 7
        stages = self._make_stages("planner", "builder", "reviewer")
        # Jump from reviewer (idx=2) back to planner (idx=0)
        ctx.reset_for_jump(target_idx=0, current_idx=2, stages=stages)
        assert ctx.plan_id is None, "plan_id must be cleared on jump"
        assert ctx.build_id is None, "build_id must be cleared on jump"

    def test_reset_clears_intermediate_stage_outputs(self):
        ctx = PipelineContext()
        stages = self._make_stages("planner", "builder", "reviewer")
        ctx.stage_outputs["planner"] = object()
        ctx.stage_outputs["builder"] = object()
        ctx.stage_outputs["reviewer"] = object()
        ctx.reset_for_jump(target_idx=0, current_idx=2, stages=stages)
        assert "planner" not in ctx.stage_outputs
        assert "builder" not in ctx.stage_outputs
        assert "reviewer" not in ctx.stage_outputs

    def test_reset_preserves_outputs_before_target(self):
        ctx = PipelineContext()
        stages = self._make_stages("pm", "planner", "builder")
        sentinel = object()
        ctx.stage_outputs["pm"] = sentinel
        ctx.stage_outputs["planner"] = object()
        ctx.stage_outputs["builder"] = object()
        # Jump back to planner (idx=1) from builder (idx=2)
        ctx.reset_for_jump(target_idx=1, current_idx=2, stages=stages)
        assert ctx.stage_outputs.get("pm") is sentinel, "pm output before target must be kept"
        assert "planner" not in ctx.stage_outputs
        assert "builder" not in ctx.stage_outputs

    def test_ids_survive_until_reset(self):
        ctx = PipelineContext()
        ctx.plan_id = 99
        ctx.build_id = 55
        stages = self._make_stages("planner", "builder")
        # No jump yet — IDs intact
        assert ctx.plan_id == 99
        assert ctx.build_id == 55
        ctx.reset_for_jump(target_idx=0, current_idx=1, stages=stages)
        assert ctx.plan_id is None
        assert ctx.build_id is None

    def test_retry_counts_preserved_across_reset(self):
        ctx = PipelineContext()
        ctx.retry_counts[1] = 2
        stages = self._make_stages("planner", "builder")
        ctx.reset_for_jump(target_idx=0, current_idx=1, stages=stages)
        assert ctx.retry_counts[1] == 2, "retry_counts must survive reset so the loop terminates"


# ---------------------------------------------------------------------------
# F0.3 — Pipeline validator rejects debugger without upstream qa
# ---------------------------------------------------------------------------

def _pipeline(*agents, pipeline_type="test_pipeline"):
    stages = [PipelineStage(agent=a) for a in agents]
    return PipelineDefinition(
        pipeline_type=pipeline_type,
        stages=stages,
        terminal_status="completed",
    )


class TestPipelineValidatorDebuggerWiring:
    def test_debugger_without_qa_raises(self):
        """Debugger without an upstream QA stage must raise PipelineValidationError."""
        p = _pipeline("planner", "builder", "debugger")
        with pytest.raises(PipelineValidationError, match="qa"):
            validate_pipeline(p)

    def test_debugger_with_qa_passes(self):
        """Debugger with QA upstream must not raise."""
        p = _pipeline("planner", "builder", "qa", "debugger",
                      pipeline_type="build_and_test")
        # Should not raise
        validate_pipeline(p)

    def test_builder_without_planner_raises(self):
        """Builder requires planner to appear earlier."""
        p = _pipeline("pm", "builder")
        with pytest.raises(PipelineValidationError, match="planner"):
            validate_pipeline(p)

    def test_builder_with_planner_passes(self):
        p = _pipeline("planner", "builder", pipeline_type="plan_and_build")
        validate_pipeline(p)

    def test_unknown_agent_raises(self):
        p = _pipeline("nonexistent_agent")
        with pytest.raises(PipelineValidationError, match="nonexistent_agent"):
            validate_pipeline(p)

    def test_on_failure_target_missing_raises(self):
        stages = [
            PipelineStage(agent="builder", on_failure="nonexistent"),
            PipelineStage(agent="planner"),
        ]
        p = PipelineDefinition(
            pipeline_type="bad_template",
            stages=stages,
            terminal_status="completed",
        )
        with pytest.raises(PipelineValidationError, match="nonexistent"):
            validate_pipeline(p)

    def test_all_registered_templates_pass_validation(self):
        """Every built-in PIPELINE_TEMPLATES entry must pass validate_pipeline."""
        from orchestrator.router import PIPELINE_TEMPLATES
        for name, template in PIPELINE_TEMPLATES.items():
            try:
                validate_pipeline(template)
            except PipelineValidationError as e:
                pytest.fail(f"Built-in template '{name}' failed validation: {e}")
