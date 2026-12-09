from __future__ import annotations
import json
import logging

from utils.result_types import ResearchEvidenceBundle, ResearchObservation
from utils.tool_runner import ToolRunner
from utils.capabilities import CAPABILITY_MATRIX
from utils.llm_client import run_with_tools, LlmTruncatedError
from utils.llm_parsing import parse_llm_json
from utils.model_router import model_for
from agents.research_investigator.llm import INVESTIGATOR_SYSTEM_PROMPT
from config import (
    CLAUDE_CODE_RESEARCH_INVESTIGATOR_MAX_BUDGET_USD,
    CLAUDE_CODE_RESEARCH_INVESTIGATOR_MAX_TURNS,
    CLAUDE_CODE_RESEARCH_INVESTIGATOR_EFFORT,
)

logger = logging.getLogger(__name__)


def _parse_bundle_json(content: str) -> dict:
    try:
        return parse_llm_json(content, source="research_investigator")
    except ValueError:
        return {}


class ResearchInvestigatorAgent:
    """Stage 1 of the research_deep pipeline.

    Runs a reactive run_with_tools loop, tagging every observation as
    verified / inferred / not_checked. Returns a ResearchEvidenceBundle
    consumed by ResearchSynthesizerAgent (stage 2).
    """

    def run(self, query: str, task_id: str = "", task_context: str = "") -> ResearchEvidenceBundle:
        logger.info(f"[research_investigator] Starting for task={task_id} query={query[:80]}")

        tool_runner = ToolRunner(
            allowed_tools=CAPABILITY_MATRIX["research_investigator"].tools()
        )

        context_note = f"\n\nAdditional context: {task_context}" if task_context else ""
        messages = [
            {"role": "system", "content": INVESTIGATOR_SYSTEM_PROMPT},
            {"role": "user", "content": f"Research query: {query}{context_note}"},
        ]

        try:
            raw = run_with_tools(
                messages,
                tool_runner.definitions,
                tool_runner,
                model=model_for("research_investigator"),
                agent="research_investigator",
                opts_override={
                    "max_budget_usd": CLAUDE_CODE_RESEARCH_INVESTIGATOR_MAX_BUDGET_USD,
                    "max_turns": CLAUDE_CODE_RESEARCH_INVESTIGATOR_MAX_TURNS,
                    "effort": CLAUDE_CODE_RESEARCH_INVESTIGATOR_EFFORT,
                },
            )
        except LlmTruncatedError as exc:
            raise RuntimeError(
                f"Research investigator truncated ({exc.reason}) after {exc.num_turns} turns. "
                f"Raise CLAUDE_CODE_RESEARCH_INVESTIGATOR_MAX_TURNS / "
                f"CLAUDE_CODE_RESEARCH_INVESTIGATOR_MAX_BUDGET_USD in .env. "
                f"Last narration: {exc.salvaged[:300]!r}"
            ) from exc
        except Exception as e:
            logger.error(f"[research_investigator] run_with_tools failed: {e}")
            raise

        meta = _parse_bundle_json(raw)
        logger.info(
            f"[research_investigator] Done for task={task_id}: "
            f"{len(meta.get('observations', []))} observations"
        )

        raw_obs = meta.get("observations") or []
        observations = []
        for o in raw_obs:
            try:
                observations.append(ResearchObservation(
                    tag=o.get("tag", "not_checked"),
                    statement=o.get("statement", ""),
                    evidence=o.get("evidence", ""),
                    source=o.get("source", ""),
                ))
            except Exception:
                pass

        return ResearchEvidenceBundle(
            observations=observations,
            sources_visited=meta.get("sources_visited") or [],
            open_questions=meta.get("open_questions") or [],
            notes=meta.get("notes", ""),
        )
