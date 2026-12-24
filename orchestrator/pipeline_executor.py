from __future__ import annotations
import concurrent.futures
import contextvars
import glob as globmod
import threading
import time as _stage_clock
import json
import logging
import os
import shutil

from config import (
    OUTPUTS_DIR, WORKSPACE_DIR, RETRY_ALERT_THRESHOLD, TASK_COST_CEILING_USD,
    STAGE_WALLCLOCK_BUDGET_SEC, STAGE_WALLCLOCK_BUDGET_OVERRIDES, WORKER_THREADS,
)
from agents.delivery import followup
from utils import checkout, task_inbox, usage_pause
from utils.llm_client import reset_task_cost, get_task_cost, get_stage_usage
from utils.result_types import (
    PipelineDefinition,
    ReviewResult,
)
from orchestrator.agent_registry import registry
from orchestrator.failure_classifier import (
    FailureKind, classify_stage_failure, StageTimeoutError,
)
from orchestrator.pipeline_context import PipelineContext
from orchestrator.skip_predicates import SKIP_PREDICATES
from orchestrator.failure_predicates import FAILURE_PREDICATES
from orchestrator.stage_invoker import StageInvoker, stage_start_label, stage_done_label
from orchestrator.result_recorder import ResultRecorder

logger = logging.getLogger(__name__)


class PipelineExecutor:
    def __init__(self, pipeline, agents, db,
                 run_with_research, validate_output, wipe_workspace,
                 memory_agent=None, reflection_agent=None,
                 on_status_change=None):
        self._pipeline: PipelineDefinition = pipeline
        self._agents = agents
        self._db = db
        self._run_with_research = run_with_research
        self._validate_output = validate_output
        self._wipe_workspace = wipe_workspace
        self._memory_agent = memory_agent
        self._reflection_agent = reflection_agent
        self._on_status_change = on_status_change

        self._invoker = StageInvoker(
            agents=agents,
            db=db,
            run_with_research=run_with_research,
            memory_agent=memory_agent,
            on_progress=lambda tid, msg: self._notify(tid, "qa_progress", extra={"message": msg}),
        )
        self._recorder = ResultRecorder(db)

    # resume_from marker: every part is done and there is no code to join.
    _PARTS_DONE = "parts_done"

    def execute(self, task_id: str, resume_from: str | None = None):
        """Run the pipeline, persisting cumulative LLM spend across resumes.

        Spend used to reset on every (re)run, so a task resumed after an
        escalation — now routinely, by the tech-lead decider — could exceed its
        cost ceiling many times over. ``cost_usd_total`` accumulates across
        runs; the ceiling applies to spend since ``cost_baseline_usd``, which a
        human answer resets (see escalation.resume_escalated_task). A split task and
        its parts share one ceiling (``db.job_cost``).
        """
        meta = {}
        try:
            meta = self._db.get_task_metadata(task_id) or {}
        except Exception:
            pass
        self._cost_prior = float(meta.get("cost_usd_total", 0.0) or 0.0)
        self._usage_prior = meta.get("usage_by_stage") or {}
        try:
            return self._execute(task_id, resume_from)
        finally:
            self._persist_cost(task_id)

    def _spent_total(self) -> float:
        return getattr(self, "_cost_prior", 0.0) + (get_task_cost().get("cost_usd", 0.0) or 0.0)

    def _job_cost(self, task_id: str) -> tuple[float, int]:
        """Spend that counts towards the ceiling, and how many tasks share what is left."""
        try:
            job = self._db.job_cost(task_id)
            return (self._spent_total() + job["others_usd"] - job["baseline_usd"],
                    min(job["runnable"], WORKER_THREADS))
        except Exception as e:
            logger.warning(f"[{task_id}] could not read the job's cost: {e}")
            return self._spent_total(), 1

    def _wait_for_parts(self, task_id: str, result) -> None:
        """Park a split task until its parts are done. It depends on them, so the normal
        dispatch picks it up again then, or fails it when a part fails."""
        parts = result.spawned_task_ids
        self._db.update_task_fields(
            task_id, status="pending", dispatched_at=None,
            resume_from="coding" if result.needs_build else self._PARTS_DONE)
        logger.info(f"[{task_id}] waiting for {len(parts)} part(s): {', '.join(parts)}")
        self._notify(task_id, "waiting_for_parts", extra={
            "message": f"⏳ Split into {len(parts)} part(s); this task finishes after them",
            "parts": parts,
        })

    def _persist_cost(self, task_id: str) -> None:
        try:
            meta = self._db.get_task_metadata(task_id) or {}
            meta["cost_usd_total"] = round(self._spent_total(), 6)
            meta["usage_by_stage"] = self._usage_by_stage()
            self._db.set_task_metadata(task_id, meta)
        except Exception as e:
            logger.debug(f"[{task_id}] could not persist cost: {e}")

    def _usage_by_stage(self) -> dict:
        """Tokens and cost per agent, earlier runs of this task included."""
        merged = {k: dict(v) for k, v in getattr(self, "_usage_prior", {}).items()}
        for agent, totals in get_stage_usage().items():
            row = merged.setdefault(agent, {})
            for key, value in totals.items():
                row[key] = round(row.get(key, 0) + value, 6)
        return merged

    def _execute(self, task_id: str, resume_from: str | None = None):
        stages = self._pipeline.stages
        ctx = PipelineContext()
        reflection_triggered = False
        reset_task_cost(None)
        if TASK_COST_CEILING_USD > 0:
            # Parts running at the same time can't see each other's unsaved spend, so
            # each may use only its share of what is left.
            spent, sharing = self._job_cost(task_id)
            reset_task_cost((TASK_COST_CEILING_USD - spent) / sharing)

        # Track steering messages applied across the run for the output JSON.
        # Each entry: {stage: <agent_name>, kind: <note|context>, content: <str>}
        steering_applied: list[dict] = []

        stage_idx = 0

        # ----- Resume-from-stage (WS4 escalation resume) -------------------
        # A task parked in needs_input and later answered comes back with a
        # resume_from marker. Start the loop at that stage and rehydrate the
        # upstream outputs the resume target consumes from DB (not a re-run of
        # the upstream LLM stages). Clear the marker so a fresh failure here
        # doesn't wrongly re-trigger resume.
        if resume_from == self._PARTS_DONE:
            stage_idx = len(stages)
            self._db.update_task_fields(task_id, resume_from=None)
        elif resume_from:
            agents = [s.agent for s in stages]
            if resume_from == "test_designer" and resume_from not in agents and "qa" in agents:
                resume_from = "qa"      # QA designs its own tests in this pipeline
            try:
                idx = self._find_stage_index(resume_from)
                stage_idx = idx
                ctx.stage_outputs.update(
                    self._rehydrate_stage_outputs(task_id, stages, idx)
                )
                logger.info(
                    f"[{task_id}] resuming pipeline at stage '{resume_from}' "
                    f"(idx {idx}) with {len(ctx.stage_outputs)} rehydrated output(s)"
                )
            except ValueError:
                logger.warning(
                    f"[{task_id}] resume_from '{resume_from}' not in pipeline — "
                    f"running from the start"
                )
            self._db.update_task_fields(task_id, resume_from=None)
        while stage_idx < len(stages):
            stage = stages[stage_idx]
            agent_name = stage.agent

            if stage.trigger_on_failure_only and stage_idx not in ctx.jumped_to:
                stage_idx += 1
                continue

            task = self._db.get_task(task_id)

            # ----- Task steering inbox: cancel + drain ---------------------
            # Checked between every stage. Cancel exits gracefully (workspace
            # preserved). Note/context messages get merged into the task dict
            # so each agent's prompt builder can surface them.
            root = (self._db.get_task_metadata(task_id) or {}).get("root_task_id")
            if (task_inbox.is_cancel_pending(task_id, self._db)
                    or (root and task_inbox.is_cancel_pending(root, self._db))):
                drained = task_inbox.drain(task_id, stage_idx, agent_name, self._db)
                reasons = [m.content for m in drained if m.kind == "cancel"]
                reason = reasons[0] if reasons else "user requested"
                logger.info(f"[{task_id}] cancel requested — exiting cleanly: {reason}")
                self._db.update_task_status(task_id, "cancelled")
                self._db.update_task_fields(
                    task_id, last_error=f"cancelled: {reason}",
                )
                self._notify(task_id, "cancelled", extra={
                    "message": f"⏹ Task cancelled by user: {reason}",
                    "reason": reason,
                })
                self._write_cancellation_output(
                    task_id, reason, ctx.stage_outputs, steering_applied,
                )
                self._cleanup_snapshots(task_id)
                return

            drained = task_inbox.drain(task_id, stage_idx, agent_name, self._db)
            if drained:
                notes = [m.content for m in drained if m.kind in ("note", "context")]
                if notes:
                    task = dict(task)  # shallow copy — don't mutate cached row
                    existing = task.get("steering_notes") or []
                    task["steering_notes"] = list(existing) + notes
                    for m in drained:
                        if m.kind in ("note", "context"):
                            steering_applied.append({
                                "stage": agent_name,
                                "kind": m.kind,
                                "content": m.content,
                            })
                    self._notify(task_id, "steering_delivered", extra={
                        "message": f"✉ Steering delivered to {agent_name}: "
                                   f"{len(notes)} note(s)",
                        "agent": agent_name,
                        "messages": notes,
                    })

            # A follow-up round on the task's pull request: what was asked for there.
            if asked := followup.notes_for(task):
                task = {**task, "steering_notes": list(task.get("steering_notes") or []) + asked}

            if stage.skip_if and stage_idx not in ctx.jumped_to:
                predicate = SKIP_PREDICATES.get(stage.skip_if)
                if predicate is None:
                    logger.warning(
                        f"Unknown skip_if predicate '{stage.skip_if}' on stage "
                        f"'{agent_name}' — running stage."
                    )
                else:
                    planner_out = ctx.stage_outputs.get("coding")
                    if planner_out is not None and hasattr(planner_out, "completed_steps"):
                        plan_steps = planner_out.completed_steps
                    elif planner_out is not None and hasattr(planner_out, "steps"):
                        plan_steps = planner_out.steps
                    else:
                        plan_steps = []
                    build_out = ctx.stage_outputs.get("coding")
                    if predicate(plan_steps, build_out, task):
                        logger.info(
                            f"Skipping stage '{agent_name}' for {task_id}: "
                            f"predicate '{stage.skip_if}' returned True"
                        )
                        self._db.log_capability_use(
                            task_id, agent_name, "skipped", stage.skip_if,
                            violation=False,
                        )
                        stage_idx += 1
                        continue

            if agent_name in ctx.reuse:
                ctx.reuse.discard(agent_name)
                logger.info(f"[{task_id}] reusing '{agent_name}' output from before the fix")
                stage_idx += 1
                continue

            # ----- Autonomy governor (A2): per-task cost ceiling -----------
            # Stop before spending more if this task has already hit its USD
            # ceiling. Escalate (park in needs_input) rather than overspend
            # silently. Only bites on backends that report cost (SDK path);
            # on the raw OpenAI path cost stays 0 and the A1 turn cap bounds it.
            if TASK_COST_CEILING_USD > 0:
                spent, _ = self._job_cost(task_id)
                if spent >= TASK_COST_CEILING_USD:
                    logger.warning(
                        f"[{task_id}] cost ceiling ${TASK_COST_CEILING_USD:.2f} "
                        f"reached (spent ${spent:.2f}) before stage '{agent_name}'"
                    )
                    self._notify(task_id, "cost_ceiling", extra={
                        "message": (
                            f"⏸ Task hit its ${TASK_COST_CEILING_USD:.2f} cost "
                            f"ceiling (spent ${spent:.2f}) — pausing for approval"
                        ),
                        "agent": agent_name,
                        "spent_usd": round(spent, 4),
                        "ceiling_usd": TASK_COST_CEILING_USD,
                    })
                    self._escalate_or_fail(
                        task_id, agent_name,
                        f"Task reached its cost ceiling: spent ${spent:.2f} of the "
                        f"${TASK_COST_CEILING_USD:.2f} limit before the '{agent_name}' "
                        f"stage. Approve continuing, raise the limit, or narrow scope.",
                        human_only=True,
                    )
                    return

            # ----- Own clone of the user's repository ----------------------
            agents = [s.agent for s in stages]
            task = checkout.follow(task, agents, self._db)
            # Here, not at the start: context_scout may only just have found it, and
            # a task that gets split needs the work of its parts.
            if agent_name not in ("context_scout", "decomposer"):
                if checkout.needed(task, agents, self._db):
                    try:
                        checkout.prepare(task, self._db, read_only=not
                                         checkout.WRITING_STAGES.intersection(agents))
                    except checkout.CheckoutError as e:
                        logger.error(f"[{task_id}] no checkout: {e}")
                        self._stage_started = _stage_clock.time()
                        self._escalate_or_fail(
                            task_id, agent_name, f"Could not prepare the repository: {e}",
                            human_only=True)
                        return
                    # Keep what was added in memory (steering notes).
                    task = {**task, **self._db.get_task(task_id)}
                if agent_name != "deliver":     # the PR text quotes the user's words
                    task = checkout.localise(task)

            # Crash-recovery checkpoint: a restart resumes near here instead of
            # re-running the whole pipeline (see db.reset_stale_tasks).
            try:
                self._db.update_task_fields(task_id, checkpoint_stage=agent_name)
            except Exception as e:
                logger.debug(f"[{task_id}] checkpoint write failed: {e}")

            reg = registry.get(agent_name)
            status_label = reg.status_label if reg else agent_name
            inputs = reg.resolve_inputs(task, ctx.stage_outputs, self._db) if reg else {"task": task}

            self._notify(task_id, f"{agent_name}_started",
                         extra={"message": stage_start_label(agent_name)})

            self._preflight_citation_check(agent_name, task_id)

            self._stage_started = _stage_clock.time()
            try:
                result = self._call_with_budget(agent_name, inputs, task_id, reg)
            except Exception as exc:
                if usage_pause.tripped_since(self._stage_started):
                    self._requeue_for_usage_limit(task_id, agent_name)
                    return
                # Any unhandled agent exception (LlmIdleTimeoutError,
                # LlmTimeoutError, etc.) used to bypass the entire retry
                # path and crash to the orchestrator's catch-all. Now we
                # classify by exception kind so circuit-open aborts
                # immediately, rate-limit backs off, and truncation/empty
                # retries at most once per stage instead of burning the
                # full retry budget on infrastructure issues.
                err_msg = f"{type(exc).__name__}: {exc}"
                kind, backoff = classify_stage_failure(exc)
                logger.error(
                    f"Stage '{agent_name}' raised {type(exc).__name__} for "
                    f"{task_id} (kind={kind.value}): {exc}",
                    exc_info=True,
                )
                self._db.update_task_fields(task_id, last_error=err_msg)

                if kind == FailureKind.ABORT:
                    logger.warning(
                        f"Stage '{agent_name}' aborted for {task_id}: "
                        f"non-retryable ({type(exc).__name__})"
                    )
                    fail_status = "qa_exhausted" if agent_name == "qa" else "failed"
                    self._db.update_task_status(task_id, fail_status)
                    self._notify(task_id, fail_status)
                    self._write_crash_output(task_id, agent_name, exc)
                    return

                # RETRY_ONCE_THEN_ABORT: if we've already retried this exact
                # kind at this stage, refuse to repeat — the second hit
                # signals the salvage path can't recover. Tracked separately
                # from the generic retry_counts budget so the stage's normal
                # max_retries still works for ordinary agent failures.
                if kind == FailureKind.RETRY_ONCE_THEN_ABORT:
                    kind_key = (stage_idx, kind.value)
                    if ctx.kind_retry_counts[kind_key] >= 1:
                        logger.warning(
                            f"Stage '{agent_name}' for {task_id}: "
                            f"{type(exc).__name__} repeated after one retry — aborting"
                        )
                        fail_status = "qa_exhausted" if agent_name == "qa" else "failed"
                        self._db.update_task_status(task_id, fail_status)
                        self._notify(task_id, fail_status)
                        self._write_crash_output(task_id, agent_name, exc)
                        return
                    ctx.kind_retry_counts[kind_key] += 1

                if kind == FailureKind.RETRY_WITH_BACKOFF and backoff > 0:
                    import time as _time
                    logger.info(
                        f"Stage '{agent_name}' for {task_id}: rate-limit "
                        f"backoff {backoff}s before retry"
                    )
                    _time.sleep(backoff)

                if stage.on_failure is not None and ctx.retry_counts[stage_idx] < stage.max_retries:
                    ctx.retry_counts[stage_idx] += 1
                    attempt = ctx.retry_counts[stage_idx]
                    from orchestrator.stage_invoker import _AGENT_DISPLAY
                    self._notify(task_id, "retrying", extra={
                        "message": (
                            f"⚠ {_AGENT_DISPLAY.get(agent_name, agent_name)} crashed — "
                            f"retrying (attempt {attempt}/{stage.max_retries}): {err_msg}"
                        ),
                        "agent": agent_name,
                        "attempt": attempt,
                        "max_retries": stage.max_retries,
                        "failure_kind": kind.value,
                    })
                    self._db.increment_retry(task_id)
                    target_idx = self._find_stage_index(stage.on_failure)
                    ctx.jumped_to.add(target_idx)
                    ctx.reset_for_jump(target_idx, stage_idx, stages, preserve=stage.preserve_outputs)
                    stage_idx = target_idx
                    continue
                logger.warning(
                    f"Stage '{agent_name}' crashed for {task_id} "
                    f"(retries exhausted or no fallback)"
                )
                if self._escalate_or_fail(task_id, agent_name, err_msg):
                    return
                self._write_crash_output(task_id, agent_name, exc)
                return

            if usage_pause.tripped_since(self._stage_started):
                # The agent may have swallowed the error and returned a degraded
                # result; don't record, judge or act on it. Resume after reset.
                self._requeue_for_usage_limit(task_id, agent_name)
                return

            expected_type = reg.output_type if reg else None
            if expected_type:
                self._validate_output(agent_name, result, expected_type, task_id)

            if agent_name in ("test_designer", "qa", "review_synthesizer"):
                self._run_citation_validation(agent_name, result, task_id, ctx.stage_outputs, task)

            ctx.stage_outputs[agent_name] = result

            with self._db.transact():
                self._db.update_task_status(task_id, status_label)
                self._recorder.record(agent_name, result, task_id, ctx)

            self._notify(task_id, status_label,
                         extra={"message": stage_done_label(agent_name, result)})

            if agent_name == "decomposer" and result.spawned_task_ids:
                self._wait_for_parts(task_id, result)
                return

            agent_fail = reg.is_failure(result) if reg else False
            policy_fail = False
            if stage.failure_predicate:
                stage_predicate = FAILURE_PREDICATES.get(stage.failure_predicate)
                if stage_predicate is None:
                    logger.warning(
                        f"Unknown failure_predicate '{stage.failure_predicate}' "
                        f"on stage '{agent_name}' — ignoring policy layer"
                    )
                else:
                    policy_fail = stage_predicate(result)
            is_fail = agent_fail or policy_fail
            if is_fail:
                if stage.on_failure is not None and ctx.retry_counts[stage_idx] < stage.max_retries:
                    ctx.retry_counts[stage_idx] += 1
                    total_retries = sum(ctx.retry_counts.values())
                    if (total_retries >= RETRY_ALERT_THRESHOLD
                            and self._reflection_agent
                            and not reflection_triggered):
                        reflection_triggered = True
                        logger.warning(
                            f"Retry spike for {task_id}: {total_retries} total "
                            f"retries, triggering immediate reflection"
                        )
                        try:
                            self._reflection_agent.run(task_ids=[task_id])
                        except Exception as e:
                            logger.warning(f"Spike-triggered reflection failed: {e}")
                    attempt = ctx.retry_counts[stage_idx]
                    from orchestrator.stage_invoker import _AGENT_DISPLAY
                    self._notify(task_id, "retrying", extra={
                        "message": (
                            f"⚠ {_AGENT_DISPLAY.get(agent_name, agent_name)} failed — "
                            f"replanning (attempt {attempt}/{stage.max_retries})"
                        ),
                        "agent": agent_name,
                        "attempt": attempt,
                        "max_retries": stage.max_retries,
                    })
                    self._handle_failure(agent_name, result, task_id, task)
                    target_idx = self._find_stage_index(stage.on_failure)
                    ctx.jumped_to.add(target_idx)
                    ctx.reset_for_jump(target_idx, stage_idx, stages, preserve=stage.preserve_outputs)
                    stage_idx = target_idx
                    continue
                elif stage.advisory:
                    # Advisory stage (e.g. reviewer) exhausted its repair loop.
                    # It must never terminally block: proceed to the downstream
                    # objective gates (QA + verifier), which decide the terminal
                    # status. The unresolved review is logged for visibility.
                    logger.warning(
                        f"Advisory stage '{agent_name}' did not converge for "
                        f"{task_id} after {stage.max_retries} attempts — "
                        f"proceeding to objective gates. "
                        f"Last summary: {getattr(result, 'summary', '')[:200]}"
                    )
                    self._notify(task_id, "reviewing", extra={
                        "message": (
                            f"Reviewer did not fully converge; deferring to QA + "
                            f"verifier (objective gates)."
                        ),
                        "agent": agent_name,
                    })
                    stage_idx += 1
                    continue
                else:
                    logger.warning(
                        f"Stage '{agent_name}' failed for {task_id} "
                        f"(retries exhausted or no fallback)"
                    )
                    error_context = (
                        getattr(result, "error", "")
                        or getattr(result, "summary", "")
                        or (task.get("review_feedback") if isinstance(task, dict) else "")
                        or f"{agent_name} failed after exhausting {stage.max_retries} retries"
                    )
                    self._escalate_or_fail(task_id, agent_name, error_context)
                    return

            stage_idx += 1

        self._cleanup_snapshots(task_id)
        self._db.update_task_status(task_id, self._pipeline.terminal_status)
        output = self._write_output(task_id, ctx.stage_outputs, steering_applied)
        if self._pipeline.pipeline_type in ("research_quick", "research_deep"):
            self._write_research_md(task_id, ctx.stage_outputs)
        extra = get_task_cost()
        done = output.get("checkout")
        if done:
            where = (f"✓ Done: branch {done['branch']} in {done['repo']}" if done["published"]
                     else f"✓ Done, no branch added to {done['repo']}")
            extra = {**extra, "message": " ".join([where, *done["notes"]])}
        self._notify(task_id, self._pipeline.terminal_status,
                     result=output.get("result"), extra=extra)
        logger.info(
            f"Pipeline '{self._pipeline.pipeline_type}' completed for {task_id} "
            f"-> {self._pipeline.terminal_status}"
        )

    # ------------------------------------------------------------------
    # Pre-flight manifest check
    # ------------------------------------------------------------------

    _CITATION_AWARE_STAGES = frozenset(
        ("reviewer", "test_designer", "qa",
         "review_synthesizer", "evidence_collector")
    )

    def _preflight_citation_check(self, agent_name: str, task_id: str) -> None:
        if agent_name not in self._CITATION_AWARE_STAGES:
            return

        ws_path = os.path.join(WORKSPACE_DIR, task_id)
        if not os.path.isdir(ws_path):
            return

        try:
            from utils.dependency_resolver import _get_adapter
            from pathlib import Path
            _get_adapter(Path(ws_path))
            logger.debug(
                f"[{task_id}] preflight: dependency resolver ready for {agent_name}"
            )
        except ValueError:
            logger.debug(
                f"[{task_id}] preflight: no manifest found for {agent_name} "
                f"— citation checks will be skipped"
            )
        except Exception as exc:
            logger.warning(
                f"[{task_id}] preflight: dependency resolver degraded for "
                f"{agent_name}: {exc} — citations may fail validation"
            )
            self._notify(task_id, "citation_warning", extra={
                "message": f"⚠ Dependency resolver degraded for {agent_name}: {exc}",
                "agent": agent_name,
            })

    # ------------------------------------------------------------------
    # Citation validation
    # ------------------------------------------------------------------

    def _run_citation_validation(
        self, agent_name: str, result, task_id: str, stage_outputs: dict,
        task: dict | None = None,
    ) -> None:
        from orchestrator.citation_validator import (
            validate_stage_output, should_reject_stage, ENFORCE_CITATIONS,
        )
        from config import WORKSPACE_DIR
        import pathlib

        workspace = None
        if task and task.get("workspace_path"):
            wp = task["workspace_path"]
            if os.path.isdir(wp):
                workspace = pathlib.Path(wp)
        if workspace is None:
            if stage_outputs.get("coding") is not None:
                ws_path = os.path.join(WORKSPACE_DIR, task_id)
                if os.path.isdir(ws_path):
                    workspace = pathlib.Path(ws_path)

        vr = validate_stage_output(agent_name, result, workspace)

        for w in vr.warnings:
            self._notify(task_id, "citation_warning",
                         extra={"message": f"⚠ Citation: {w}", "agent": agent_name})

        if should_reject_stage(vr):
            err_msg = "; ".join(vr.errors)
            logger.error(
                f"Citation validation rejected '{agent_name}' for {task_id}: {err_msg}"
            )
            self._notify(task_id, "citation_rejected", extra={
                "message": f"✗ Citation validation failed for {agent_name}: {err_msg}",
                "agent": agent_name,
            })
            if hasattr(result, "verdict"):
                object.__setattr__(result, "verdict", "blocked")
                object.__setattr__(result, "summary",
                                   f"[citation-rejected] {result.summary}\n\nErrors: {err_msg}")
            elif hasattr(result, "success"):
                object.__setattr__(result, "success", False)
                object.__setattr__(result, "error", f"[citation-rejected] {err_msg}")
            elif hasattr(result, "overall_status"):
                object.__setattr__(result, "overall_status", "failed")
                object.__setattr__(result, "summary",
                                   f"[citation-rejected] {result.summary}\n\nErrors: {err_msg}")

    # ------------------------------------------------------------------
    # Failure handling
    # ------------------------------------------------------------------

    def _handle_failure(self, agent_name, result, task_id, task):
        from utils.result_types import CodingResult, DeliveryResult
        if agent_name == "deliver" and isinstance(result, DeliveryResult):
            # CI failed on the pushed draft PR. Feed the failing logs to the
            # coding agent and do NOT wipe/reset the workspace: the commits are
            # already pushed and the fix must land on top of them.
            self._db.update_task_fields(
                task_id, last_error=result.error, last_failed_step=None,
                review_feedback=None,
            )
            self._db.increment_retry(task_id)
            return
        if agent_name == "coding" and isinstance(result, CodingResult):
            self._db.update_task_fields(
                task_id,
                last_error=result.error,
                last_failed_step=None,
                review_feedback=None,
            )
            self._db.increment_retry(task_id)
            self._snapshot_workspace(task_id, task.get("retry_count", 0))
            self._wipe_workspace(task_id)

        elif agent_name == "reviewer" and isinstance(result, ReviewResult):
            from agents.reviewer.agent import ReviewerAgent
            feedback = ReviewerAgent.format_feedback(result)
            logger.info(f"Review requested changes for {task_id}: {feedback[:120]}")
            self._db.update_task_fields(
                task_id,
                review_feedback=feedback,
                last_error=None,
                last_failed_step=None,
            )
            self._db.increment_retry(task_id)

        elif agent_name == "qa":
            from utils.result_types import QAResult
            if isinstance(result, QAResult):
                from agents.qa.agent import format_qa_feedback
                self._db.update_task_fields(
                    task_id,
                    last_error=format_qa_feedback(result),
                    last_failed_step=None,
                    review_feedback=None,
                )
            self._db.increment_retry(task_id)

        elif agent_name == "verifier":
            from utils.result_types import VerificationResult
            if isinstance(result, VerificationResult):
                from agents.verifier.agent import format_verifier_feedback
                self._db.update_task_fields(
                    task_id,
                    last_error=format_verifier_feedback(result),
                    last_failed_step=None,
                    review_feedback=None,
                )
            self._db.increment_retry(task_id)

    # ------------------------------------------------------------------
    # Workspace snapshots
    # ------------------------------------------------------------------

    def _snapshot_workspace(self, task_id: str, retry_count: int):
        from config import WORKSPACE_SNAPSHOT_ENABLED
        from utils.workspace import resolve_task_workspace
        if not WORKSPACE_SNAPSHOT_ENABLED:
            return
        task = self._db.get_task(task_id) or {"task_id": task_id}
        workspace, is_external = resolve_task_workspace(task)
        if is_external:
            return
        if not os.path.exists(workspace):
            return
        snapshot_path = os.path.join(
            WORKSPACE_DIR, f"{task_id}__snapshot_{retry_count}"
        )
        try:
            shutil.copytree(workspace, snapshot_path)
            logger.info(f"Workspace snapshot created: {snapshot_path}")
        except Exception as e:
            logger.warning(f"Workspace snapshot failed for {task_id}: {e}")

    def _cleanup_snapshots(self, task_id: str):
        from utils.workspace import remove_tree
        pattern = os.path.join(WORKSPACE_DIR, f"{task_id}__snapshot_*")
        for snap in globmod.glob(pattern):
            try:
                remove_tree(snap)
            except Exception as e:
                logger.warning(f"Snapshot cleanup failed for {snap}: {e}")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _notify(self, task_id: str, status: str, result=None, extra: dict = None):
        if self._on_status_change:
            try:
                merged = {}
                if extra:
                    merged.update(extra)
                if result is not None:
                    merged["result"] = result
                self._on_status_change(task_id, status, merged if merged else None)
            except Exception as e:
                logger.debug(f"on_status_change callback failed for {task_id}: {e}")

    def _find_stage_index(self, agent_name):
        for i, stage in enumerate(self._pipeline.stages):
            if stage.agent == agent_name:
                return i
        raise ValueError(f"Stage '{agent_name}' not found in pipeline")

    def _call_with_budget(self, agent_name, inputs, task_id, reg):
        """Invoke a stage under a wall-clock budget.

        A stage that exceeds its budget raises StageTimeoutError, which the
        caller's ``except`` handler classifies as RETRY_ONCE_THEN_ABORT — so a
        wedged LLM call / tool loop becomes a routed failure instead of hanging
        the worker forever. On timeout the underlying thread is abandoned
        (Python can't kill it) but flagged cancelled, which ends its LLM call
        within seconds and refuses new ones. Budget 0 disables the cap.
        """
        budget = STAGE_WALLCLOCK_BUDGET_OVERRIDES.get(
            agent_name, STAGE_WALLCLOCK_BUDGET_SEC
        )
        cancel_event = threading.Event()
        if not budget or budget <= 0:
            return self._invoker.call(
                agent_name, inputs, task_id, reg, cancel_event=cancel_event,
            )
        pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"stage-{agent_name}"
        )
        # Run the stage under a copy of this thread's context so ContextVars —
        # notably the per-task cost bucket — are shared with the stage thread.
        ctx = contextvars.copy_context()
        fut = pool.submit(
            ctx.run, self._invoker.call, agent_name, inputs, task_id, reg,
            cancel_event=cancel_event,
        )
        try:
            return fut.result(timeout=budget)
        except concurrent.futures.TimeoutError:
            # The thread cannot be killed. Flag it cancelled so workspace tools
            # refuse further reads/writes/commands from the abandoned attempt
            # while the retry works in the same workspace, and its LLM calls stop.
            cancel_event.set()
            raise StageTimeoutError(
                f"stage '{agent_name}' exceeded its {budget}s wall-clock budget"
            )
        finally:
            # Do NOT join a timed-out worker (that would re-introduce the hang).
            pool.shutdown(wait=False)

    def _escalate_or_fail(self, task_id, agent_name, error_context,
                          human_only: bool = False) -> bool:
        """Terminal exhaustion → decide autonomously, else escalate, else fail.

        Phase 2: the tech-lead decider first tries to answer (task re-queued to
        resume — no human involved). Only a human-owned question, or one past
        the per-task decision budget, parks the task in ``needs_input`` (and
        notifies the human). Returns True unless it fell back to a bare
        terminal failure.
        """
        from utils import escalation
        if usage_pause.is_paused() or usage_pause.tripped_since(getattr(self, "_stage_started", 1e18)):
            self._requeue_for_usage_limit(task_id, agent_name)
            return True
        fail_status = "qa_exhausted" if agent_name == "qa" else "failed"
        outcome, clar_id = "failed", None
        try:
            outcome, clar_id = escalation.resolve_or_escalate(
                task_id, agent_name, error_context or "", self._db,
                stuck_stage=agent_name,
                first_stage=self._pipeline.stages[0].agent,
                human_only=human_only,
            )
        except Exception as e:
            logger.warning(f"[{task_id}] escalation raised: {e}")
            if usage_pause.is_paused():
                self._requeue_for_usage_limit(task_id, agent_name)
                return True
        if outcome == "resolved":
            self._notify(task_id, "auto_resolved", extra={
                "message": f"🤖 {agent_name} was stuck — the tech lead decided how "
                           f"to proceed; resuming automatically",
                "agent": agent_name,
            })
            return True
        if outcome == "parked":
            # Authoritative output artifact for THIS run — otherwise a prior
            # run's outputs/{task_id}.json (e.g. a stale 'completed') is left in
            # place and misreported as the current outcome.
            self._write_status_output(task_id, "needs_input", agent_name, error_context)
            self._notify(task_id, "needs_input", extra={
                "message": f"⏸ {agent_name} is stuck — parked awaiting your input",
                "agent": agent_name,
                "clarification_id": clar_id,
            })
            return True
        self._db.update_task_status(task_id, fail_status)
        self._write_status_output(task_id, fail_status, agent_name, error_context)
        self._notify(task_id, fail_status)
        return False

    def _requeue_for_usage_limit(self, task_id: str, agent_name: str) -> None:
        """Park the task as pending, to resume at this stage after the reset.

        Not a failure: no escalation, no human notification, no retry spent.
        The orchestrator dispatches nothing while utils.usage_pause is paused.
        """
        from datetime import datetime
        until = usage_pause.paused_until()
        when = datetime.fromtimestamp(until).astimezone().isoformat(timespec="minutes") if until else "?"
        logger.warning(
            f"[{task_id}] LLM usage limit during '{agent_name}' — re-queued to "
            f"resume at '{agent_name}' after {when}"
        )
        self._db.update_task_fields(task_id, status="pending", dispatched_at=None,
                                    resume_from=agent_name)
        self._write_status_output(
            task_id, "pending", agent_name,
            f"Paused: the LLM usage limit was reached during '{agent_name}'. "
            f"The task resumes there automatically after {when}.",
        )
        self._notify(task_id, "paused_usage_limit", extra={
            "message": f"⏸ Usage limit reached — resuming at {agent_name} after {when}",
            "agent": agent_name, "resume_after": when,
        })

    def _publish_checkout(self, task_id: str) -> dict:
        """Hand the task's branch to the user's repository; what to put in the output."""
        try:
            report = checkout.publish(task_id, self._db)
        except Exception as e:  # noqa: BLE001 — the work is still in the checkout
            logger.warning(f"[{task_id}] could not publish the task's branch: {e}", exc_info=True)
            return {}
        return {"checkout": report} if report else {}

    def _decisions(self, task_id: str) -> list:
        try:
            from utils import decider
            return decider.decisions_for(self._db, task_id)
        except Exception:
            return []

    def _write_status_output(self, task_id, status, agent_name, error_context):
        """Write an authoritative outputs/{task_id}.json for a paused/failed run.

        Invariant: the output artifact must reflect THIS run's outcome, never a
        previous run's. Escalation/failure used to return without writing, so a
        stale artifact could masquerade as the current result.
        """
        try:
            os.makedirs(OUTPUTS_DIR, exist_ok=True)
            output_path = os.path.join(OUTPUTS_DIR, f"{task_id}.json")
            with open(output_path, "w") as f:
                json.dump({
                    "task_id": task_id,
                    "pipeline_type": self._pipeline.pipeline_type,
                    "status": status,
                    "stuck_stage": agent_name,
                    "error": (error_context or "")[:2000],
                    "autonomous_decisions": self._decisions(task_id),
                    "cost_usd_total": round(self._spent_total(), 4),
                    **self._publish_checkout(task_id),
                }, f, indent=2)
        except Exception as write_err:
            logger.warning(f"Failed to write status output for {task_id}: {write_err}")

    def _rehydrate_stage_outputs(self, task_id, stages, resume_idx):
        """Seed stage_outputs for a resumed run from DB-persisted artifacts.

        Needs-driven + best-effort: reconstructs only the upstream outputs a
        downstream resolver reads out of stage_outputs (coding, test_designer).
        The dominant resume targets — coding and verifier — read their inputs
        from DB directly and need nothing here. Resolvers already tolerate a
        missing entry (they fall back to empty plan_steps / all-workspace
        files), so a reconstruction failure degrades to a single-stage re-run
        rather than crashing.
        """
        import json as _json
        from utils.result_types import CodingResult, TestDesignResult

        outputs: dict = {}
        upstream = {s.agent for s in stages[:resume_idx]}

        if "coding" in upstream:
            try:
                builds = self._db.get_builds_for_task(task_id)
                src = [b for b in builds if b.get("status") != "failed"] or builds
                if src:
                    completed = _json.loads(src[-1].get("completed_steps_json") or "[]")
                    steps = [
                        (s.get("summary") or s.get("output") or str(s))
                        if isinstance(s, dict) else str(s)
                        for s in completed
                    ]
                    outputs["coding"] = CodingResult(success=True, completed_steps=steps)
            except Exception as e:
                logger.warning(f"[{task_id}] coding rehydration failed: {e}")

        if "test_designer" in upstream:
            try:
                qa = self._db.get_latest_qa_report(task_id)
                if qa:
                    outputs["test_designer"] = TestDesignResult(
                        test_cases=_json.loads(qa.get("test_cases_json") or "[]"),
                        code_analysis=_json.loads(qa.get("code_analysis_json") or "{}"),
                    )
            except Exception as e:
                logger.warning(f"[{task_id}] test_designer rehydration failed: {e}")

        return outputs

    def _write_crash_output(self, task_id: str, agent_name: str, exc: Exception):
        """Record a stage-level crash to outputs/{task_id}.json.

        Closes the observability gap that used to require grepping SQLite
        to figure out what went wrong when an agent threw mid-pipeline.
        """
        try:
            os.makedirs(OUTPUTS_DIR, exist_ok=True)
            output_path = os.path.join(OUTPUTS_DIR, f"{task_id}.json")
            payload = {
                "task_id": task_id,
                "pipeline_type": self._pipeline.pipeline_type,
                "status": "failed",
                "failed_stage": agent_name,
                "error_type": type(exc).__name__,
                "error": str(exc),
                **self._publish_checkout(task_id),
            }
            with open(output_path, "w") as f:
                json.dump(payload, f, indent=2)
            logger.info(f"Crash output written to {output_path}")
        except Exception as write_err:
            logger.warning(
                f"Failed to write crash output for {task_id}: {write_err}"
            )

    def _write_output(self, task_id, stage_outputs, steering_applied=None):
        os.makedirs(OUTPUTS_DIR, exist_ok=True)
        output_path = os.path.join(OUTPUTS_DIR, f"{task_id}.json")

        # The result is the last stage that actually produced output: optional
        # trailing stages (e.g. an opt-in `deliver` that was skipped) must not
        # blank out the real result.
        last_result = None
        for stage in reversed(self._pipeline.stages):
            if stage_outputs.get(stage.agent) is not None:
                last_result = stage_outputs[stage.agent]
                break
        delivery = stage_outputs.get("deliver")

        pipeline_warnings: list[str] = []
        for stage in self._pipeline.stages:
            res = stage_outputs.get(stage.agent)
            stage_warnings = getattr(res, "warnings", None) if res else None
            if stage_warnings:
                for w in stage_warnings:
                    pipeline_warnings.append(f"[{stage.agent}] {w}")

        output = {
            "task_id": task_id,
            "pipeline_type": self._pipeline.pipeline_type,
            "status": self._pipeline.terminal_status,
            "result": last_result.model_dump() if last_result else None,
            **self._publish_checkout(task_id),
        }
        if delivery is not None and delivery is not last_result:
            output["delivery"] = delivery.model_dump()
        elif delivery is not None:
            # Delivery ran last: keep the verifier/QA verdict visible too.
            for agent in ("verifier", "qa"):
                if stage_outputs.get(agent) is not None:
                    output["verification"] = stage_outputs[agent].model_dump()
                    break
        if pipeline_warnings:
            output["pipeline_warnings"] = pipeline_warnings
        if steering_applied:
            output["steering_notes_applied"] = steering_applied
        decisions = self._decisions(task_id)
        if decisions:
            output["autonomous_decisions"] = decisions
        output["cost_usd_total"] = round(self._spent_total(), 4)
        parts = self._db.get_parts(task_id)
        if parts:
            output["parts"] = {p: self._db.get_task(p)["status"] for p in parts}
            output["job_cost_usd_total"] = round(
                self._spent_total() + self._db.job_cost(task_id)["others_usd"], 4)
        usage = self._usage_by_stage()
        if usage:
            output["usage_by_stage"] = usage

        with open(output_path, "w") as f:
            json.dump(output, f, indent=2)
        logger.info(f"Output written to {output_path}")
        return output

    def _write_cancellation_output(self, task_id, reason, stage_outputs,
                                    steering_applied=None):
        """Write outputs/{task_id}.json for a user-cancelled task.

        Preserves whatever stage outputs were produced before the cancel so
        the audit trail isn't lost (e.g. PM ran, planner ran, then cancel).
        """
        os.makedirs(OUTPUTS_DIR, exist_ok=True)
        output_path = os.path.join(OUTPUTS_DIR, f"{task_id}.json")

        completed_stages = []
        for stage in self._pipeline.stages:
            res = stage_outputs.get(stage.agent)
            if res is None:
                continue
            try:
                completed_stages.append({
                    "agent": stage.agent,
                    "result": res.model_dump() if hasattr(res, "model_dump") else str(res),
                })
            except Exception:
                completed_stages.append({"agent": stage.agent, "result": None})

        payload = {
            "task_id": task_id,
            "pipeline_type": self._pipeline.pipeline_type,
            "status": "cancelled",
            "cancellation_reason": reason,
            "completed_stages": completed_stages,
            **self._publish_checkout(task_id),
        }
        if steering_applied:
            payload["steering_notes_applied"] = steering_applied

        try:
            with open(output_path, "w") as f:
                json.dump(payload, f, indent=2)
            logger.info(f"Cancellation output written to {output_path}")
        except Exception as e:
            logger.warning(f"Failed to write cancellation output for {task_id}: {e}")

    def _write_research_md(self, task_id, stage_outputs):
        from utils.workspace import resolve_task_workspace
        result = stage_outputs.get("research")
        if not result:
            return
        task = self._db.get_task(task_id) or {"task_id": task_id}
        workspace, is_external = resolve_task_workspace(task)
        if is_external:
            workspace = os.path.join(WORKSPACE_DIR, task_id)
        os.makedirs(workspace, exist_ok=True)
        md_path = os.path.join(workspace, "research.md")

        lines = [f"# Research: {task_id}\n"]
        if result.summary:
            lines += [f"## Summary\n", f"{result.summary}\n"]
        if result.insights:
            lines.append("## Insights\n")
            lines += [f"- {i}\n" for i in result.insights]
        if result.sources:
            lines.append("\n## Sources\n")
            lines += [f"- {s}\n" for s in result.sources]

        with open(md_path, "w") as f:
            f.writelines(lines)
        logger.info(f"Research MD written to {md_path}")
