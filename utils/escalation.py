from __future__ import annotations
"""
Escalation — non-blocking, resumable human-in-the-loop for stuck tasks.

When a pipeline exhausts its retry budget (replan / debug / verifier loops all
spent), the old behaviour was a bare ``failed`` / ``qa_exhausted`` terminal
state — a dead end. This module turns that into a *crisp, specific ask*:

1. A small LLM summarises what was attempted, why it's stuck, and the single
   most useful thing a human could provide (a decision, a value, a credential,
   a clarification). It also classifies whether that answer is
   *implementation-level* (resume at the stuck stage) or *requirements-level*
   (resume from the top so the change propagates).
2. We create a ``clarification`` approval (the record type the chat UI already
   renders) and push it over WebSocket — but do NOT block the worker thread.
3. The task is parked in ``needs_input`` with ``escalation_context`` +
   ``resume_from`` persisted. The worker thread is freed immediately.

``resume_escalated_task`` is the other half: when the human answers, the answer
is posted as a steering-context note and the task flips back to ``pending``.
``_dispatch_ready_tasks`` re-picks it, and (because ``resume_from`` is set) the
orchestrator loads the persisted pipeline and resumes from the recorded stage
instead of re-routing and re-running from scratch.
"""
import json
import logging

from utils.llm_client import call_llm
from utils.llm_parsing import parse_llm_json
from utils.model_router import model_for
from utils import task_inbox

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = """You are the escalation writer for an autonomous multi-agent \
software team. A task has exhausted its automatic retry budget and needs a human. \
Write the single, specific thing you need from the human to get unblocked — not a \
status report. Be concrete: name the decision, value, credential, or clarification.

The team can already gather context on its own (local repos, GitHub, the public \
web). So the ask must be something a human genuinely owns and the team could NOT \
discover by itself: a product/scope decision, a private credential or access, an \
approval for an irreversible action, or a genuine ambiguity in what was requested. \
Never escalate a purely factual gap ("what does library X do", "where is the config") \
— that should have been resolved by searching. If the blocker is factual, say so in \
the question and frame it as the specific decision that remains.

Also decide where work should resume once answered:
- "stuck_stage": the answer is implementation-level (a value, a credential, which \
library, a config) — resume at the stage that failed.
- "requirements": the answer changes what the task should DO (ambiguous scope, \
"did you mean X or Y") — resume from the top so the change propagates.

Respond with STRICT JSON only:
{"question": "<one specific ask, <=2 sentences>", "resume_hint": "stuck_stage|requirements"}"""


def resolve_or_escalate(task_id: str, agent: str, failure_context: str, db,
                        stuck_stage: str, first_stage: str,
                        human_only: bool = False) -> tuple[str, int | None]:
    """Phase 2 entry point for a stage that exhausted its retry budget.

    Returns ``("resolved", None)`` when the tech-lead decider answered and the
    task was re-queued to resume, ``("parked", clarification_id)`` when a human
    is needed (task in ``needs_input``, human notified), or ``("failed", None)``
    when neither worked (caller falls back to a terminal failure).

    ``human_only`` skips the decider (e.g. the cost ceiling: spending more is
    always the human's call).
    """
    from config import MAX_AUTONOMOUS_DECISIONS
    from utils import decider

    level = decider.autonomy_level()
    try:
        question, resume_hint = _compose_ask(task_id, agent, failure_context, db)
    except Exception as e:
        logger.warning("[%s] escalation LLM failed (%s) — using generic ask", task_id, e)
        question = (
            f"The '{agent}' stage exhausted its retry budget and is stuck. "
            f"Last error: {(failure_context or 'unknown')[:300]}. "
            f"What should the team do to get unblocked?"
        )
        resume_hint = "stuck_stage"

    if level != "supervised" and not human_only:
        used = decider.escalations_resolved(db, task_id)
        if used < MAX_AUTONOMOUS_DECISIONS:
            task = db.get_task(task_id) or {"task_id": task_id}
            d = decider.decide(task, question, failure_context, stage=agent)
            decider.record(db, task_id, kind="escalation", stage=agent,
                           question=question, decision=d)
            if d.answered:
                resume_from = first_stage if resume_hint == "requirements" else stuck_stage
                task_inbox.post_note(task_id, decider.format_for_team(d),
                                     source="decider", db=db)
                db.update_task_fields(
                    task_id, status="pending", dispatched_at=None,
                    resume_from=resume_from,
                    escalation_context=json.dumps({
                        "agent": agent, "stuck_stage": stuck_stage,
                        "question": question, "auto_resolved": True,
                        "answer": d.answer[:1000],
                    }),
                )
                logger.info(
                    "[%s] escalation at '%s' resolved autonomously (%d/%d) → "
                    "resume_from=%s: %s", task_id, agent, used + 1,
                    MAX_AUTONOMOUS_DECISIONS, resume_from, d.answer[:160],
                )
                return "resolved", None
            logger.info("[%s] decider deferred to a human (%s): %s",
                        task_id, d.category, d.rationale[:160])
        else:
            logger.info(
                "[%s] autonomous decision budget used (%d/%d) — a human is needed",
                task_id, used, MAX_AUTONOMOUS_DECISIONS,
            )

    clar_id = escalate(task_id, agent, failure_context, db, stuck_stage, first_stage,
                       _precomposed=(question, resume_hint))
    if clar_id is None:
        return "failed", None
    try:
        from utils import notify
        notify.human_needed(task_id, question)
    except Exception as e:  # noqa: BLE001
        logger.debug("[%s] notify failed: %s", task_id, e)
    return "parked", clar_id


def escalate(task_id: str, agent: str, failure_context: str, db,
             stuck_stage: str, first_stage: str,
             _precomposed: tuple[str, str] | None = None) -> int | None:
    """Park *task_id* in ``needs_input`` with a crisp human ask. Non-blocking.

    Returns the clarification approval id, or None if escalation could not be
    created (caller should fall back to a bare terminal failure).

    - ``stuck_stage``: the stage that exhausted its budget (implementation-level
      resume target).
    - ``first_stage``: the pipeline's first stage (requirements-level resume
      target).
    """
    if _precomposed is not None:
        question, resume_hint = _precomposed
    else:
        try:
            question, resume_hint = _compose_ask(task_id, agent, failure_context, db)
        except Exception as e:
            logger.warning("[%s] escalation LLM failed (%s) — using generic ask", task_id, e)
            question = (
                f"The '{agent}' stage exhausted its retry budget and is stuck. "
                f"Last error: {(failure_context or 'unknown')[:300]}. "
                f"What should the team do to get unblocked?"
            )
            resume_hint = "stuck_stage"

    resume_from = first_stage if resume_hint == "requirements" else stuck_stage

    try:
        clarification_id = db.create_approval(
            task_id=task_id,
            agent=agent,
            action_type="clarification",
            description=question,
            payload={"question": question, "choices": [], "escalation": True},
        )
    except Exception as e:
        logger.error("[%s] failed to create escalation clarification: %s", task_id, e)
        return None

    db.update_task_fields(
        task_id,
        status="needs_input",
        escalation_context=json.dumps({
            "agent": agent,
            "stuck_stage": stuck_stage,
            "question": question,
            "failure_context": (failure_context or "")[:2000],
        }),
        resume_from=resume_from,
    )

    _push(clarification_id, task_id, agent, question)
    logger.info(
        "[%s] escalated at stage '%s' → needs_input (resume_from=%s, clar=%s)",
        task_id, agent, resume_from, clarification_id,
    )
    return clarification_id


def open_cost_window(task_id: str, db) -> None:
    """Count the cost ceiling from what has been spent so far. Only for an explicit
    request by a person, or a bounded number of times."""
    job = db.job_cost(task_id)      # a split task and its parts share one window
    own = float((db.get_task_metadata(task_id) or {}).get("cost_usd_total", 0.0) or 0.0)
    meta = db.get_task_metadata(job["root"]) or {}
    meta["cost_baseline_usd"] = job["others_usd"] + own
    db.set_task_metadata(job["root"], meta)


def resume_escalated_task(task_id: str, answer: str, db) -> bool:
    """Feed a human answer back to a parked task and re-queue it.

    Posts the answer as a steering-context note (the executor drains it into the
    resumed stage's prompt) and flips ``needs_input`` → ``pending``. Idempotent
    and safe to call for tasks that are not parked — returns False in that case.
    """
    task = db.get_task(task_id)
    if not task or task.get("status") != "needs_input":
        return False

    try:
        task_inbox.post_context(
            task_id,
            f"Answer to the team's escalation question: {answer}",
            source="user",
            db=db,
        )
    except Exception as e:
        # Even if the inbox post fails, still unblock — carry the answer in
        # review_feedback so the resumed stage sees it.
        logger.warning("[%s] inbox post failed on resume (%s) — using feedback", task_id, e)
        db.update_task_fields(task_id, review_feedback=f"Human answer: {answer}")

    # A human answering is an explicit go-ahead: restart the cost-ceiling
    # window from what has been spent so far.
    try:
        open_cost_window(task_id, db)
    except Exception as e:  # noqa: BLE001
        logger.debug("[%s] could not reset cost window: %s", task_id, e)
    db.update_task_fields(task_id, status="pending", dispatched_at=None)
    logger.info("[%s] escalation answered → re-queued (pending)", task_id)
    return True


# --------------------------------------------------------------------------- internals
def _compose_ask(task_id: str, agent: str, failure_context: str, db):
    task = db.get_task(task_id)
    description = (task or {}).get("description", "")
    user_content = (
        f"TASK: {description}\n\n"
        f"STUCK STAGE: {agent}\n\n"
        f"WHAT WAS TRIED / WHY IT FAILED:\n{(failure_context or 'unknown')[:1500]}"
    )
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]
    content = call_llm(messages, model=model_for("escalation"), agent="escalation")
    parsed = parse_llm_json(content, source="escalation")
    question = str(parsed.get("question", "")).strip()
    resume_hint = parsed.get("resume_hint", "stuck_stage")
    if resume_hint not in ("stuck_stage", "requirements"):
        resume_hint = "stuck_stage"
    if not question:
        raise ValueError("empty question")
    return question, resume_hint


def _push(clarification_id: int, task_id: str, agent: str, question: str) -> None:
    try:
        from chat.server import notify_clarification_request
        notify_clarification_request(
            clarification_id=clarification_id,
            task_id=task_id,
            agent=agent,
            question=question,
            choices=None,
        )
    except Exception as e:
        logger.debug("[%s] escalation WebSocket push failed: %s", task_id, e)
