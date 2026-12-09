from __future__ import annotations
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class PipelineContext:
    """Per-execution state for a single pipeline run.

    Consolidates the loose locals that pipeline_executor.execute() previously
    scattered across its scope. The key invariant: every on_failure jump calls
    reset_for_jump(), which zeroes plan_id and build_id so the next
    planner+builder run creates fresh DB rows instead of reusing the previous
    attempt's IDs.
    """
    plan_id: Optional[int] = None
    build_id: Optional[int] = None
    stage_outputs: dict = field(default_factory=dict)
    retry_counts: dict = field(default_factory=lambda: defaultdict(int))
    jumped_to: set = field(default_factory=set)
    # Per-(stage_idx, FailureKind) counter for the RETRY_ONCE_THEN_ABORT
    # strategy. Lets the classifier abort on the second occurrence of an
    # infrastructure exception class at a given stage, independent of the
    # generic ``retry_counts`` budget. Keys are (stage_idx, kind.value).
    kind_retry_counts: dict = field(default_factory=lambda: defaultdict(int))

    def reset_for_jump(self, target_idx: int, current_idx: int, stages,
                       preserve: list[str] | None = None) -> None:
        """Clear per-attempt state when an on_failure backward jump fires.

        Clears stage_outputs for stages in [target_idx, current_idx] and
        resets plan_id/build_id so subsequent _record_result calls create
        fresh rows linked to the new attempt rather than the previous one.
        Agents listed in `preserve` are exempted from the wipe so their
        output survives into the retry (e.g. test_designer when qa fails).
        """
        keep = set(preserve or [])
        for s in stages[target_idx:current_idx + 1]:
            if s.agent not in keep:
                self.stage_outputs.pop(s.agent, None)
        self.plan_id = None
        self.build_id = None
