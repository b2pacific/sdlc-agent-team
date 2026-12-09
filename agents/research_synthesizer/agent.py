from __future__ import annotations
import json
import logging

from utils.result_types import ResearchEvidenceBundle, ResearchResult
from utils.llm_client import call_llm
from utils.llm_parsing import parse_llm_json
from utils.model_router import model_for
from agents.research_synthesizer.llm import SYNTHESIZER_SYSTEM_PROMPT

logger = logging.getLogger(__name__)


def _parse_result_json(content: str) -> dict:
    try:
        return parse_llm_json(content, source="research_synthesizer")
    except ValueError:
        return {}


class ResearchSynthesizerAgent:
    """Stage 2 of the research_deep pipeline.

    No tool access — deliberate. The synthesizer can only structure what
    the investigator verified. Anything unverified stays absent or flagged
    as a gap, preventing hallucination under deliverable pressure.
    """

    def run(self, query: str, bundle: ResearchEvidenceBundle,
            task_id: str = "") -> ResearchResult:
        logger.info(f"[research_synthesizer] Synthesizing for task={task_id} "
                    f"obs={len(bundle.observations)}")

        bundle_payload = {
            "query": query,
            "observations": [
                {
                    "tag": o.tag,
                    "statement": o.statement,
                    "evidence": o.evidence,
                    "source": o.source,
                }
                for o in bundle.observations
            ],
            "sources_visited": bundle.sources_visited,
            "open_questions": bundle.open_questions,
            "notes": bundle.notes,
        }

        messages = [
            {"role": "system", "content": SYNTHESIZER_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(bundle_payload)},
        ]

        raw = call_llm(messages, model=model_for("research_synthesizer"),
                       agent="research_synthesizer")
        data = _parse_result_json(raw)

        if not data:
            logger.warning(
                f"[research_synthesizer] Could not parse JSON from synthesizer output "
                f"({len(raw)} chars); building fallback from observations"
            )
            verified_insights = [
                o.statement for o in bundle.observations
                if o.tag in ("verified", "inferred")
            ]
            return ResearchResult(
                insights=verified_insights,
                sources=bundle.sources_visited,
                summary=bundle.notes or "Research completed. See observations for details.",
            )

        return ResearchResult(
            insights=data.get("insights") or [],
            sources=data.get("sources") or bundle.sources_visited,
            summary=data.get("summary", ""),
        )
