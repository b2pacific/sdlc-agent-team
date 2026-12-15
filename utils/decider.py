"""Tech-lead decider — lets the team answer its own questions (Phase 2).

Before this, every stuck stage parked the task in ``needs_input`` until a human
answered, and ``ask_user`` blocked (or silently returned a default). Most of
those questions are implementation choices a senior engineer would just make:
which library, how to treat an ambiguous edge case, whether a flaky check
matters.

``decide()`` asks a smart model to act as that engineer. It either:

- **answers**: gives a concrete decision plus the assumption it rests on. The
  caller feeds it back to the team and the work continues; every such
  decision is recorded on the task (``autonomous_decisions`` in metadata and
  in the output JSON) so a human can review what was assumed; or
- **defers to a human** when the question is genuinely human-owned:
  credentials / access, an irreversible or externally visible action, a change
  to what is being delivered (scope), or spending beyond the agreed budget.

Policy is set by ``AUTONOMY_LEVEL`` (see config.py). ``supervised`` never
consults the decider.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from utils.llm_client import call_llm
from utils.llm_parsing import parse_llm_json
from utils.model_router import model_for

logger = logging.getLogger(__name__)

HUMAN_CATEGORIES = frozenset({"credentials", "irreversible", "scope", "budget"})

_SYSTEM_PROMPT = """You are the tech lead of an autonomous software team. A team \
member is blocked and has a question. Decide whether YOU can answer it, the way a \
senior engineer would, or whether it genuinely needs the human who owns the work.

Defer to the human ONLY for these categories:
- "credentials": secrets, API keys, accounts, private access the team doesn't have
- "irreversible": actions that are externally visible or can't be undone \
(publishing, pushing to shared branches, sending messages, payments, deleting \
user data, production changes)
- "scope": the answer would materially change WHAT is delivered versus what was \
asked (not HOW it is built)
- "budget": spending more money/time than the limit that was set

Everything else you answer yourself: implementation choices, libraries, \
reasonable interpretations of ambiguous wording, edge-case behaviour, test \
strategy, how to fix a failing check, whether to simplify. Prefer the most \
conservative, conventional option that satisfies the request as written. If a \
stage failed repeatedly, give a concrete different approach, not "try again".

Respond with STRICT JSON only:
{"decision": "answer" | "human",
 "category": "implementation" | "credentials" | "irreversible" | "scope" | "budget",
 "answer": "<the concrete decision/instruction for the team; empty if human>",
 "assumption": "<the assumption your answer rests on, one sentence>",
 "rationale": "<one sentence>"}"""


@dataclass
class Decision:
    decision: str                 # "answer" | "human"
    category: str = "implementation"
    answer: str = ""
    assumption: str = ""
    rationale: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def answered(self) -> bool:
        return self.decision == "answer" and bool(self.answer.strip())


def autonomy_level() -> str:
    from config import AUTONOMY_LEVEL
    level = (AUTONOMY_LEVEL or "autonomous").lower()
    return level if level in ("supervised", "autonomous", "unattended") else "autonomous"


def decide(task: dict, question: str, context: str = "", stage: str = "") -> Decision:
    """Ask the tech lead. Never raises: on any failure, defers to a human."""
    user = (
        f"TASK: {task.get('description', '')}\n\n"
        f"STAGE: {stage or 'unknown'}\n\n"
        f"QUESTION: {question}\n\n"
        f"CONTEXT (what was tried / why it is stuck):\n{(context or '')[:3000]}"
    )
    try:
        content = call_llm(
            [{"role": "system", "content": _SYSTEM_PROMPT},
             {"role": "user", "content": user}],
            model=model_for("decider"), agent="decider",
        )
        parsed = parse_llm_json(content, source="decider")
        d = Decision(
            decision=str(parsed.get("decision", "human")).lower(),
            category=str(parsed.get("category", "implementation")).lower(),
            answer=str(parsed.get("answer", "") or ""),
            assumption=str(parsed.get("assumption", "") or ""),
            rationale=str(parsed.get("rationale", "") or ""),
        )
    except Exception as e:  # noqa: BLE001 — a broken decider must fail safe
        if type(e).__name__ == "LlmUsageLimitError":
            raise  # infrastructure, not a question for a human
        logger.warning("[%s] decider failed (%s) — deferring to a human",
                       task.get("task_id"), e)
        return Decision("human", "implementation", rationale=f"decider error: {e}")
    # Guardrail: a human-owned category is never auto-answered, whatever the
    # model said in "decision".
    if d.category in HUMAN_CATEGORIES:
        d.decision = "human"
    if d.decision not in ("answer", "human"):
        d.decision = "human"
    return d


# ---------------------------------------------------------------------------
# Decision ledger (task metadata)
# ---------------------------------------------------------------------------

def _meta(db, task_id: str) -> dict:
    try:
        return db.get_task_metadata(task_id) or {}
    except Exception:
        return {}


def decisions_for(db, task_id: str) -> list[dict]:
    return list(_meta(db, task_id).get("autonomous_decisions", []))


def record(db, task_id: str, *, kind: str, stage: str, question: str,
           decision: Decision) -> None:
    """Append a decision to the task's ledger (best effort)."""
    meta = _meta(db, task_id)
    ledger = list(meta.get("autonomous_decisions", []))
    ledger.append({
        "at": datetime.now(timezone.utc).isoformat(),
        "kind": kind,                       # "escalation" | "ask_user"
        "stage": stage,
        "question": question[:1000],
        "decision": decision.decision,
        "category": decision.category,
        "answer": decision.answer[:2000],
        "assumption": decision.assumption[:500],
        "rationale": decision.rationale[:500],
    })
    meta["autonomous_decisions"] = ledger
    try:
        db.set_task_metadata(task_id, meta)
    except Exception as e:  # noqa: BLE001
        logger.warning("[%s] could not record decision: %s", task_id, e)


def escalations_resolved(db, task_id: str) -> int:
    return sum(1 for d in decisions_for(db, task_id)
               if d.get("kind") == "escalation" and d.get("decision") == "answer")


def format_for_team(decision: Decision) -> str:
    return (
        "Tech-lead decision (made autonomously; no human was asked): "
        f"{decision.answer.strip()}"
        + (f"\nAssumption: {decision.assumption.strip()}" if decision.assumption else "")
        + "\nState this assumption in your final summary."
    )
