"""Comparator Agent — diffs team pipeline output vs reference agent output.

Loaded by the `comparator` pipeline after both the main task and its `_ref`
counterpart have completed. Produces a ComparisonResult with:
- Shared findings (both found)
- Team-only findings (team found, reference missed)
- Reference-only findings (reference found, team missed) — the most valuable
- Quality score and improvement suggestions for the team pipeline
"""
from __future__ import annotations
import json
import logging
import os
import re

from utils.result_types import ComparisonResult
from utils.llm_client import call_llm
from utils.model_router import model_for

logger = logging.getLogger(__name__)

_COMPARATOR_SYSTEM = "You are a precise quality analyst. Return STRICT JSON only — no markdown, no code fences."

_COMPARATOR_PROMPT = """\
Compare two outputs produced for the same task.

TEAM OUTPUT (pipeline: {pipeline_type}):
{team_output}

REFERENCE OUTPUT (single-shot independent agent):
{reference_output}

Task description: {description}

Analyze both outputs. Produce:
{{
  "shared_findings": [
    "Finding semantically present in BOTH outputs — be concrete"
  ],
  "team_only": [
    "Finding in team output NOT in reference — list what the reference missed"
  ],
  "reference_only": [
    "Finding in reference NOT in team — THESE ARE TEAM GAPS (most important)"
  ],
  "quality_score": 0.0,
  "coverage_notes": "2-3 sentences: how complete was the team vs reference? depth differences?",
  "improvement_suggestions": [
    "Specific, actionable way the team pipeline could improve based on gaps"
  ],
  "team_summary": "1-sentence characterization of team output quality",
  "reference_summary": "1-sentence characterization of reference output quality"
}}

quality_score: 0.0–1.0. Fraction of reference findings covered by the team.
reference_only items are the most important — they show what the team's pipeline failed to surface.
Be concrete: paraphrase actual findings, not meta-comments like "more detail needed".
"""


class ComparatorAgent:
    def __init__(self, db=None):
        self._db = db

    def run(self, task: dict, context: dict | None = None) -> ComparisonResult:
        task_id = task.get("task_id", "")
        description = task.get("description", "")

        metadata = task.get("metadata_json") or {}
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except Exception:
                metadata = {}

        base_task_id = metadata.get("base_task_id", "")
        ref_task_id = f"{base_task_id}_ref"

        # Discover the pipeline type from the base task's pipeline record
        pipeline_type = metadata.get("pipeline_type", "")
        if not pipeline_type and self._db:
            pipeline_rec = self._db.get_pipeline(base_task_id)
            if pipeline_rec:
                pipeline_type = pipeline_rec.get("pipeline_type", "unknown")
        pipeline_type = pipeline_type or "unknown"

        logger.info(
            f"[comparator] Comparing {base_task_id} vs {ref_task_id} "
            f"(pipeline={pipeline_type})"
        )

        team_output = self._load_team_output(base_task_id)
        ref_output = self._load_reference_output(ref_task_id)

        if not team_output:
            logger.warning(f"[comparator] No team output found for {base_task_id}")
        if not ref_output:
            logger.warning(f"[comparator] No reference output found for {ref_task_id}")

        prompt = _COMPARATOR_PROMPT.format(
            pipeline_type=pipeline_type,
            team_output=json.dumps(team_output or {"error": "not found"}, indent=2)[:8000],
            reference_output=json.dumps(ref_output or {"error": "not found"}, indent=2)[:8000],
            description=(description or "")[:500],
        )

        try:
            raw = call_llm(
                [
                    {"role": "system", "content": _COMPARATOR_SYSTEM},
                    {"role": "user", "content": prompt},
                ],
                model=model_for("comparator"),
                agent="comparator",
            )
        except Exception as e:
            logger.error(f"[comparator] LLM call failed: {e}")
            result = ComparisonResult(
                task_id=base_task_id,
                pipeline_type=pipeline_type,
                shared_findings=[],
                team_only=[],
                reference_only=[],
                quality_score=0.0,
                coverage_notes=f"Comparison failed: {e}",
                improvement_suggestions=[],
                team_summary="",
                reference_summary="",
            )
            self._persist(base_task_id, ref_task_id, pipeline_type, result)
            return result

        try:
            cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip())
            cleaned = re.sub(r"\s*```$", "", cleaned)
            m = re.search(r"\{.*\}", cleaned, re.DOTALL)
            if m:
                cleaned = m.group(0)
            data = json.loads(cleaned)
            result = ComparisonResult(
                task_id=base_task_id,
                pipeline_type=pipeline_type,
                shared_findings=data.get("shared_findings", []),
                team_only=data.get("team_only", []),
                reference_only=data.get("reference_only", []),
                quality_score=float(data.get("quality_score", 0.0)),
                coverage_notes=data.get("coverage_notes", ""),
                improvement_suggestions=data.get("improvement_suggestions", []),
                team_summary=data.get("team_summary", ""),
                reference_summary=data.get("reference_summary", ""),
            )
        except Exception as e:
            logger.error(f"[comparator] Failed to parse response: {e}\n{raw[:500]}")
            result = ComparisonResult(
                task_id=base_task_id,
                pipeline_type=pipeline_type,
                shared_findings=[],
                team_only=[],
                reference_only=[],
                quality_score=0.0,
                coverage_notes=raw[:2000],
                improvement_suggestions=[],
                team_summary="",
                reference_summary="",
            )

        self._persist(base_task_id, ref_task_id, pipeline_type, result)
        return result

    # ------------------------------------------------------------------
    # Output loading
    # ------------------------------------------------------------------

    def _load_team_output(self, task_id: str) -> dict | None:
        """Load the terminal stage output from the team pipeline.

        Checks DB agent_results in priority order (review pipelines store
        results differently from research/coding pipelines), then falls back
        to the outputs JSON file written by pipeline_executor.
        """
        if self._db:
            for agent in [
                "review_synthesizer", "reviewer", "coding", "research",
                "test_designer", "qa", "productivity", "content",
                "synthesis", "knowledge_query", "knowledge_ingest",
            ]:
                rec = self._db.get_agent_result(task_id, agent)
                if rec:
                    return rec.get("result", {})

        return self._load_outputs_file(task_id)

    def _load_reference_output(self, ref_task_id: str) -> dict | None:
        if self._db:
            rec = self._db.get_agent_result(ref_task_id, "reference_agent")
            if rec:
                return rec.get("result", {})

        return self._load_outputs_file(ref_task_id)

    def _load_outputs_file(self, task_id: str) -> dict | None:
        from config import OUTPUTS_DIR
        path = os.path.join(OUTPUTS_DIR, f"{task_id}.json")
        if os.path.exists(path):
            try:
                with open(path) as f:
                    return json.load(f).get("result") or {}
            except Exception:
                pass
        return None

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _persist(
        self, base_task_id: str, ref_task_id: str,
        pipeline_type: str, result: ComparisonResult,
    ) -> None:
        if self._db:
            try:
                self._db.save_comparison(
                    base_task_id=base_task_id,
                    ref_task_id=ref_task_id,
                    pipeline_type=pipeline_type,
                    comparison=result.model_dump(),
                )
            except Exception as e:
                logger.warning(f"[comparator] Failed to save comparison to DB: {e}")

        # Always write the comparison file next to the main output
        from config import OUTPUTS_DIR
        os.makedirs(OUTPUTS_DIR, exist_ok=True)
        out_path = os.path.join(OUTPUTS_DIR, f"{base_task_id}_comparison.json")
        try:
            with open(out_path, "w") as f:
                json.dump(result.model_dump(), f, indent=2)
            logger.info(f"[comparator] Comparison written to {out_path}")
        except Exception as e:
            logger.warning(f"[comparator] Failed to write comparison file: {e}")
