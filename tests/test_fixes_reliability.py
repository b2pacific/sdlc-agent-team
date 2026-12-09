"""Tests for the reliability fixes surfaced by the eval harness.

Covers, per fix:
- Fix 1: reviewer severity-gated predicate + verdict/severity reconciliation +
  the `advisory` stage flag on full_sdlc's reviewer.
- Fix 2: router independent requirement derivation.
- Fix 3: decomposer explicit-decomposition intent detection.
- Fix 5: SpecResult NFR field + PM's deterministic NFR re-prompt gate.
"""
from __future__ import annotations

from utils.result_types import ReviewResult, SpecResult, PipelineStage


# ---------------------------------------------------------------------------
# Fix 1 — reviewer severity gating
# ---------------------------------------------------------------------------

class TestReviewerSeverityGate:
    def _pred(self, verdict, findings):
        from orchestrator.failure_predicates import reviewer_verdict_not_approved
        return reviewer_verdict_not_approved(
            ReviewResult(verdict=verdict, summary="", findings=findings, citations=[])
        )

    def test_minor_only_does_not_block(self):
        # changes_requested with only minor/suggestion findings is advisory.
        assert self._pred("changes_requested",
                          [{"severity": "minor", "issue": "nit"}]) is False

    def test_no_findings_does_not_block(self):
        assert self._pred("changes_requested", []) is False

    def test_critical_blocks(self):
        assert self._pred("changes_requested",
                          [{"severity": "critical", "issue": "bug"}]) is True

    def test_major_blocks(self):
        assert self._pred("commented",
                          [{"severity": "major", "issue": "bug"}]) is True

    def test_blocked_verdict_blocks_even_without_findings(self):
        # A reviewer that failed to run must still trigger the repair loop.
        assert self._pred("blocked", []) is True

    def test_approved_does_not_block(self):
        assert self._pred("approved", []) is False


class TestVerdictReconciliation:
    def test_approved_with_critical_is_downgraded(self, monkeypatch):
        from agents.reviewer import agent as rv
        monkeypatch.setattr(rv, "resolve_task_workspace", lambda task: ("/tmp/ws_none", False))
        monkeypatch.setattr(rv, "read_workspace_files", lambda ws: {})
        monkeypatch.setattr(rv, "git_touched_files", lambda ws, c: [])
        monkeypatch.setattr(rv, "retry", lambda fn: fn())
        monkeypatch.setattr(rv, "generate_review", lambda t, p, w: {
            "verdict": "approved", "summary": "s",
            "findings": [{"severity": "critical", "issue": "x", "suggestion": "y"}],
        })
        res = rv.ReviewerAgent().run({"task_id": "t", "description": "do the work"}, [])
        assert res.verdict == "changes_requested"


class TestAdvisoryFlag:
    def test_default_false(self):
        assert PipelineStage(agent="x").advisory is False

    def test_full_sdlc_reviewer_is_advisory(self):
        from orchestrator.router import PIPELINE_TEMPLATES
        reviewer_stages = [s for s in PIPELINE_TEMPLATES["full_sdlc"].stages
                           if s.agent == "reviewer"]
        assert reviewer_stages and reviewer_stages[0].advisory is True


# ---------------------------------------------------------------------------
# Fix 2 — router independent requirement derivation
# ---------------------------------------------------------------------------

class TestRequirementDerivation:
    def _d(self, text):
        from orchestrator.router import _derive_required_resources
        return _derive_required_resources(text)

    def test_code_fix_needs_workspace_and_shell(self):
        r = self._d("The module flatten.py has a bug. Fix flatten.py and add pytest tests.")
        assert {"workspace_write", "shell_exec"} <= r

    def test_implement_module_triggers(self):
        assert self._d("Implement a token_bucket.py module with unit tests") != set()

    def test_research_question_does_not_trigger(self):
        assert self._d("Explain how Kafka consumer group rebalancing works. Cite sources.") == set()

    def test_comparison_does_not_trigger(self):
        assert self._d("Compare asyncio vs threading for I/O-bound work.") == set()

    def test_spec_with_nonfunctional_word_does_not_trigger(self):
        # "non-functional requirements" must not match a bare "function" object.
        assert self._d("Write a product spec with non-functional requirements.") == set()


# ---------------------------------------------------------------------------
# Fix 3 — decomposer explicit-intent detection
# ---------------------------------------------------------------------------

class TestCodeIntentGuard:
    def _guard(self, pipeline_name, text):
        from orchestrator.router import _enforce_code_intent, PIPELINE_TEMPLATES
        return _enforce_code_intent(PIPELINE_TEMPLATES[pipeline_name], text).pipeline_type

    def test_code_task_on_research_is_upgraded(self):
        # The keyword-fallback misroute: a code-fix task landing on research_quick
        # must be upgraded to a build pipeline (path-independent of the LLM).
        out = self._guard("research_quick",
                          "The module flatten.py has a bug. Fix flatten.py and add pytest tests.")
        assert out == "build_and_test"

    def test_code_task_on_full_sdlc_is_unchanged(self):
        # full_sdlc already satisfies workspace_write/shell_exec — no downgrade.
        out = self._guard("full_sdlc",
                          "Implement token_bucket.py module with pytest unit tests")
        assert out == "full_sdlc"

    def test_research_question_on_research_is_unchanged(self):
        out = self._guard("research_quick",
                          "Explain how Kafka consumer group rebalancing works.")
        assert out == "research_quick"


class TestDecomposeIntent:
    def _w(self, text):
        from agents.decomposer.agent import _wants_decomposition
        return _wants_decomposition(text)

    def test_break_into_subtasks(self):
        assert self._w("Build a CLI app. Break this into a dependency-ordered set of sub-tasks.")

    def test_pinned_decompose(self):
        assert self._w("Do the thing.\n\nPipeline type: decompose")

    def test_plain_task_not_flagged(self):
        assert self._w("Build a fibonacci script with tests") is False


# ---------------------------------------------------------------------------
# Fix 5 — PM NFR field + deterministic gate
# ---------------------------------------------------------------------------

class TestPMNfrGate:
    def test_spec_result_has_nfr_field(self):
        s = SpecResult(non_functional_requirements=["p99 < 50ms"])
        assert s.non_functional_requirements == ["p99 < 50ms"]

    def test_gate_reprompts_when_nfr_named_but_missing(self, monkeypatch):
        from agents.pm import agent as pm
        calls = []

        def fake_generate_spec(task, extra_instruction=""):
            calls.append(extra_instruction)
            base = {"user_stories": [], "acceptance_criteria": ["c"], "edge_cases": []}
            base["non_functional_requirements"] = (["p99 read latency < 50ms"]
                                                   if extra_instruction else [])
            return base

        monkeypatch.setattr(pm, "generate_spec", fake_generate_spec)
        monkeypatch.setattr(pm, "retry", lambda fn: fn())
        res = pm.PMAgent().run({
            "task_id": "t",
            "description": "Design a URL shortener with latency and availability targets.",
        })
        assert res.non_functional_requirements == ["p99 read latency < 50ms"]
        assert len(calls) == 2  # first pass empty -> re-prompted once

    def test_gate_silent_when_no_nfr_concern(self, monkeypatch):
        from agents.pm import agent as pm
        calls = []

        def fake_generate_spec(task, extra_instruction=""):
            calls.append(extra_instruction)
            return {"user_stories": [], "acceptance_criteria": ["c"],
                    "edge_cases": [], "non_functional_requirements": []}

        monkeypatch.setattr(pm, "generate_spec", fake_generate_spec)
        monkeypatch.setattr(pm, "retry", lambda fn: fn())
        res = pm.PMAgent().run({"task_id": "t", "description": "List CRUD user stories."})
        assert res.non_functional_requirements == []
        assert len(calls) == 1  # no NFR concern named -> no re-prompt
