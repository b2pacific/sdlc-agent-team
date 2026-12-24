import contextlib
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from config import (
    TASKS_DIR, WORKSPACE_DIR, TASK_PICKUP_INTERVAL, WORKER_THREADS,
    REFLECTION_INTERVAL, SCHEDULER_ENABLED, MONITOR_CHECK_INTERVAL, KNOWLEDGE_DIR,
    MEMORY_SUCCESS_BOOST, MEMORY_FAILURE_DECAY,
    AUDIT_ANALYSIS_INTERVAL, AUDIT_RULE_APPROVAL_THRESHOLD, AUDIT_MIN_TRIGGER_COUNT,
    COMPARISON_ENABLED, SELF_MONITOR_INTERVAL, TASK_STALE_TIMEOUT,
)
from db.manager import DatabaseManager, is_valid_task_id
from utils.result_types import ResearchNeeded
from utils.capabilities import can_trigger_research
from utils.contracts import filter_context
from agents.pm.agent import PMAgent
from agents.coding.agent import CodingAgent
from agents.reviewer.agent import ReviewerAgent
from agents.evidence_collector.agent import EvidenceCollectorAgent
from agents.review_synthesizer.agent import ReviewSynthesizerAgent
from agents.research_investigator.agent import ResearchInvestigatorAgent
from agents.research_synthesizer.agent import ResearchSynthesizerAgent
from agents.qa.agent import QAAgent
from agents.verifier.agent import VerifierAgent
from agents.delivery.agent import DeliveryAgent
from agents.context_scout.agent import ContextScoutAgent
from agents.decomposer.agent import DecomposerAgent
from agents.test_designer.agent import TestDesignerAgent
from utils.llm_client import current_agent, get_stage_usage, reset_task_cost
from agents.research.agent import ResearchAgent
from agents.memory.agent import MemoryAgent
from agents.reflection.agent import ReflectionAgent
from agents.scheduler.agent import SchedulerAgent
from agents.productivity.agent import ProductivityAgent
from agents.content.agent import ContentAgent
from agents.monitor.agent import MonitorAgent
from agents.self_monitor.agent import SelfMonitorAgent
from agents.knowledge.agent import KnowledgeAgent
from agents.synthesis.agent import SynthesisAgent
from agents.reference.agent import ReferenceAgent
from agents.comparator.agent import ComparatorAgent
from orchestrator.router import route_task, PipelineMismatch
from utils.task_status import TaskStatus, SUCCESS_TERMINAL_STATUSES
from orchestrator.pipeline_validator import validate_pipeline
from orchestrator.pipeline_executor import PipelineExecutor

logger = logging.getLogger(__name__)


class Orchestrator:
    def __init__(self, db: DatabaseManager, on_task_status_change=None):
        self.db = db
        self._on_task_status_change = on_task_status_change  # (task_id, status, result) -> None

        # Agent instances — accessible both by name (dict) and attribute
        self._pm = PMAgent()
        self._coding = CodingAgent(db)
        self._reviewer = ReviewerAgent()
        self._evidence_collector = EvidenceCollectorAgent()
        self._review_synthesizer = ReviewSynthesizerAgent()
        self._research_investigator = ResearchInvestigatorAgent()
        self._research_synthesizer = ResearchSynthesizerAgent()
        self._qa = QAAgent(db)
        self._verifier = VerifierAgent(db)
        self._deliver = DeliveryAgent(db)
        self._context_scout = ContextScoutAgent(db)
        self._decomposer = DecomposerAgent(db)
        self._test_designer = TestDesignerAgent(db)
        self._research = ResearchAgent(db)
        self._memory = MemoryAgent(db)
        self._reflection = ReflectionAgent(db, self._memory)
        self._scheduler = SchedulerAgent(db)
        self._productivity = ProductivityAgent(db=db)
        self._content = ContentAgent(db=db, memory_agent=self._memory)
        self._monitor = MonitorAgent(db)
        self._self_monitor = SelfMonitorAgent(db)
        self._knowledge = KnowledgeAgent(db)
        self._reference = ReferenceAgent(db)
        self._comparator = ComparatorAgent(db)
        self._synthesis = SynthesisAgent(
            db=db,
            memory_agent=self._memory,
            productivity_agent=self._productivity,
        )

        self._agents = {
            "pm": self._pm,
            "coding": self._coding,
            "reviewer": self._reviewer,
            "evidence_collector": self._evidence_collector,
            "review_synthesizer": self._review_synthesizer,
            "research_investigator": self._research_investigator,
            "research_synthesizer": self._research_synthesizer,
            "qa": self._qa,
            "verifier": self._verifier,
            "deliver": self._deliver,
            "context_scout": self._context_scout,
            "decomposer": self._decomposer,
            "test_designer": self._test_designer,
            "research": self._research,
            "memory": self._memory,
            "reflection": self._reflection,
            "scheduler": self._scheduler,
            "productivity": self._productivity,
            "content": self._content,
            "monitor": self._monitor,
            "knowledge": self._knowledge,
            # knowledge_ingest / knowledge_query are the same agent instance;
            # the action is encoded in the registry resolve_inputs kwargs
            "knowledge_ingest": self._knowledge,
            "knowledge_query": self._knowledge,
            "synthesis": self._synthesis,
            # Comparison harness
            "reference_agent": self._reference,
            "comparator": self._comparator,
        }

        # Fail-fast invariant: every agent any pipeline template can route to
        # MUST be instantiated here. Two registries (CAPABILITY_MATRIX = what an
        # agent may do; self._agents = what can actually run) drifted silently
        # once — research_deep was routed to uninstantiated agents and every deep
        # task crashed KeyError at runtime. Assert them in sync at boot so a
        # registered-but-unwired agent is a startup crash a smoke test catches,
        # not a per-task production failure.
        from orchestrator.router import PIPELINE_TEMPLATES
        _template_agents = {
            s.agent for defn in PIPELINE_TEMPLATES.values() for s in defn.stages
        }
        _missing = _template_agents - set(self._agents)
        if _missing:
            raise RuntimeError(
                f"Pipeline templates reference agents with no instance in "
                f"self._agents: {sorted(_missing)}. Instantiate them in "
                f"Orchestrator.__init__."
            )

        self._active: set = set()
        self._active_lock = threading.Lock()
        self._slow_warned: set = set()
        self._skipped_files: set = set()
        self._pool = ThreadPoolExecutor(max_workers=WORKER_THREADS)
        self._tasks_since_reflection = 0
        self._reflections_since_audit = 0
        self._reflection_lock = threading.Lock()
        self._last_monitor_check: float = 0.0
        self._monitor_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="monitor")
        self._monitor_future = None
        self._last_self_monitor_check: float = 0.0
        self._last_pr_check: float = 0.0
        self._last_clean_up: float = 0.0
        self._pr_future = None

    def start(self):
        stale = self.db.reset_stale_tasks(wipe_workspace_fn=self._wipe_workspace)
        if stale:
            logger.warning("Recovered %d stale task(s) from previous run: %s", len(stale), stale)
        expired = self.db.expire_stale_approvals()
        if expired:
            logger.warning("Expired %d approval request(s) left by the previous run", expired)
        self.db.ensure_system_monitor()  # reserved row self-monitor alerts hang off
        from utils import sandbox
        sandbox.log_startup_status()
        logger.info("Orchestrator started")
        _sweep_counter = 0
        try:
            while True:
                steps = [self._ingest_task_files, self._check_schedules,
                         self._check_monitors, self._check_self_health,
                         self._check_pull_requests, self._clean_up,
                         self._dispatch_ready_tasks]
                _sweep_counter += 1
                if _sweep_counter % 12 == 0:   # every ~60s at 5s interval
                    steps += [self._sweep_orphaned_tasks, self._expire_unanswered_escalations]
                for step in steps:
                    try:
                        step()
                    except Exception as e:      # keep running; the next cycle tries again
                        logger.error(f"{step.__name__} failed: {e}", exc_info=True)
                time.sleep(TASK_PICKUP_INTERVAL)
        except KeyboardInterrupt:
            logger.info("Orchestrator shutting down...")
            self._pool.shutdown(wait=True)
            self._monitor_pool.shutdown(wait=False, cancel_futures=True)

    # -------------------------------------------------------------------------
    # Task ingestion
    # -------------------------------------------------------------------------

    def _ingest_task_files(self):
        for fname in os.listdir(TASKS_DIR):
            if not fname.endswith(".json"):
                continue
            fpath = os.path.join(TASKS_DIR, fname)
            if not os.path.isfile(fpath):
                continue

            try:
                self._ingest_task_file(fname, fpath)
            except Exception as e:      # one bad file must not stop the others
                self._skip_file(fname, fpath, str(e))

    def _skip_file(self, fname: str, fpath: str, why: str):
        """Report a file that can't be used, once until it is edited. The folder is
        read every few seconds."""
        try:
            version = (fname, os.path.getmtime(fpath), why)
        except OSError:
            return
        if version not in self._skipped_files:
            self._skipped_files.add(version)
            logger.warning(f"Skipping task file {fname}: {why}")

    def _ingest_task_file(self, fname: str, fpath: str):
        with open(fpath) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("it must contain one JSON object")

        task_id = data.get("task_id")
        description = data.get("description")
        if not task_id or not description:
            raise ValueError("task_id and description are required")
        if not is_valid_task_id(task_id):
            raise ValueError(
                f"task_id {task_id!r} must use only letters, digits, '.', '_' or '-' "
                f"and start with a letter or digit"
            )
        depends_on = data.get("depends_on") or []
        if not isinstance(depends_on, list) or not all(isinstance(d, str) for d in depends_on):
            raise ValueError("depends_on must be a list of task ids")

        if self.db.task_exists(task_id):
            return

        # Detect schedule JSON — route to scheduler instead of task pipeline
        if "schedule" in data:
            if self.db.get_schedule(task_id):       # active, finished or deleted
                return
            sched = data["schedule"]
            if not isinstance(sched, dict):
                raise ValueError("schedule must be a JSON object")
            template = {k: data[k] for k in ("description", "depends_on", "spec",
                                             "workspace_path", "deliver") if k in data}
            result = self._scheduler.run(
                action="create",
                schedule_id=task_id,
                description=description,
                schedule_type=sched.get("type", "once"),
                task_template={**template, **(sched.get("task_template") or {})},
                cron_expression=sched.get("cron"),
                run_at=sched.get("run_at"),
                interval_seconds=sched.get("interval_seconds"),
                max_runs=sched.get("max_runs"),
            )
            if result.action == "error":
                raise ValueError(result.message)
            logger.info(f"Ingested schedule: {task_id}")
            return

        # Files are read in no particular order. Creating a task before the ones it
        # depends on fails, and would leave it without its dependencies.
        waiting = [d for d in depends_on if not self.db.task_exists(d)]
        if waiting:
            self._skip_file(fname, fpath, f"waiting for the task(s) it depends on: "
                                          f"{', '.join(waiting)}")
            return

        workspace_path = data.get("workspace_path")
        metadata = None
        if "deliver" in data:  # Phase 3 opt-in: push + draft PR + CI watch
            metadata = {"deliver": bool(data["deliver"])}
        with self.db.transact():
            self.db.create_task(
                task_id=task_id,
                description=description,
                depends_on=depends_on,
                spec=data.get("spec"),
                workspace_path=workspace_path,
                metadata=metadata,
            )
        logger.info(f"Ingested task: {task_id}")

        # Comparison harness: spawn reference + comparator tasks when enabled
        if COMPARISON_ENABLED and data.get("compare"):
            self._spawn_comparison_tasks(task_id, description, workspace_path)

    # -------------------------------------------------------------------------
    # Comparison harness
    # -------------------------------------------------------------------------

    def _spawn_comparison_tasks(
        self, base_task_id: str, description: str, workspace_path=None
    ) -> None:
        """Create reference_agent + comparator tasks for a task that has compare=True.

        reference_agent runs in parallel with the main task, independently solving
        the same problem. comparator runs after both complete and diffs the outputs.
        """
        ref_task_id = f"{base_task_id}_ref"
        cmp_task_id = f"{base_task_id}_cmp"

        if self.db.task_exists(ref_task_id) or self.db.task_exists(cmp_task_id):
            return  # already spawned (e.g. on restart)

        # Reference task: same description + pipeline hint so the router sends it
        # directly to the reference_agent pipeline without an LLM call.
        ref_description = f"Pipeline type: reference_agent\n\n{description}"
        self.db.create_task(
            task_id=ref_task_id,
            description=ref_description,
            workspace_path=workspace_path,
            metadata={"base_task_id": base_task_id},
        )

        # Comparator task: runs after both the main task and reference task complete.
        cmp_description = f"Pipeline type: comparator\n\nCompare outputs for task {base_task_id}"
        self.db.create_task(
            task_id=cmp_task_id,
            description=cmp_description,
            depends_on=[base_task_id, ref_task_id],
            metadata={"base_task_id": base_task_id, "ref_task_id": ref_task_id},
        )
        logger.info(
            f"Comparison harness spawned for {base_task_id}: "
            f"{ref_task_id} (reference) + {cmp_task_id} (comparator)"
        )

    # -------------------------------------------------------------------------
    # Dispatching
    # -------------------------------------------------------------------------

    def _dispatch_ready_tasks(self):
        from utils import usage_pause
        if usage_pause.is_paused():
            # LLM usage limit: dispatching would only fail tasks. Wait for reset.
            if not getattr(self, "_pause_logged", False):
                self._pause_logged = True
                st = usage_pause.status()
                logger.warning(f"Dispatch paused (LLM usage limit) until "
                               f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(st['until']))}")
            return
        self._pause_logged = False
        pending = self.db.get_tasks_by_status("pending")
        for task in pending:
            task_id = task["task_id"]
            failed_deps = self.db.get_failed_dependencies(task_id)
            if failed_deps:
                self._fail_blocked_task(task_id, failed_deps)
                continue
            if not self.db.deps_satisfied(task_id):
                continue
            with self._active_lock:
                if task_id in self._active:
                    continue
                self._active.add(task_id)
            self._pool.submit(self._run_pipeline, task_id)

    def _fail_blocked_task(self, task_id: str, failed_deps: list[dict]) -> None:
        """Fail a pending task whose dependency failed or was cancelled.

        Running it would build on broken or missing work. Failing it here also
        propagates transitively: its own dependents see a failed dependency on
        the next dispatch cycle.
        """
        with self._active_lock:
            if task_id in self._active:
                return
        detail = ", ".join(f"{d['task_id']} ({d['status']})" for d in failed_deps)
        error = f"dependency_failed: upstream task(s) did not succeed: {detail}"
        logger.warning(f"[{task_id}] {error} — failing without running")
        self.db.update_task_fields(task_id, status="failed", last_error=error)
        from config import OUTPUTS_DIR
        try:
            os.makedirs(OUTPUTS_DIR, exist_ok=True)
            with open(os.path.join(OUTPUTS_DIR, f"{task_id}.json"), "w") as f:
                json.dump({
                    "task_id": task_id,
                    "status": "failed",
                    "error": error,
                    "failed_dependencies": failed_deps,
                }, f, indent=2)
        except OSError as e:
            logger.warning(f"[{task_id}] could not write output: {e}")
        if self._on_task_status_change:
            try:
                self._on_task_status_change(task_id, "failed", {"message": error})
            except Exception as cb_err:
                logger.debug(f"on_status_change callback failed for {task_id}: {cb_err}")

    # -------------------------------------------------------------------------
    # Main pipeline — dynamic routing
    # -------------------------------------------------------------------------

    def _sweep_orphaned_tasks(self):
        """Detect and reset tasks that have been in-progress beyond the stale timeout."""
        orphans = self.db.get_orphaned_tasks(TASK_STALE_TIMEOUT)
        if not orphans:
            return
        # A task still owned by a worker thread in this process is slow, not
        # orphaned: resetting it would flip a live pipeline back to pending.
        # Wedged stages are bounded by the per-stage wall-clock budget instead.
        with self._active_lock:
            active = set(self._active)
        dead = [t for t in orphans if t not in active]
        for t in orphans:
            if t in active and t not in self._slow_warned:
                self._slow_warned.add(t)
                logger.warning(
                    "Task %s has been running longer than %ss — still owned by a "
                    "worker, leaving it alone", t, TASK_STALE_TIMEOUT,
                )
        if dead:
            logger.warning("Orphan sweep: resetting %d task(s): %s", len(dead), dead)
            self.db.reset_stale_tasks(
                wipe_workspace_fn=self._wipe_workspace, task_ids=dead,
            )

    def _expire_unanswered_escalations(self):
        """Unattended mode: a human-owned question can't wait forever.

        After NEEDS_INPUT_TIMEOUT_HOURS a task parked in ``needs_input`` is
        failed with a report naming the unanswered question (and its
        dependents fail via dependency propagation), so an unattended batch
        finishes instead of stalling. Other levels keep waiting.
        """
        from config import NEEDS_INPUT_TIMEOUT_HOURS
        from datetime import datetime, timedelta, timezone
        from utils import decider, notify
        if decider.autonomy_level() != "unattended" or NEEDS_INPUT_TIMEOUT_HOURS <= 0:
            return
        cutoff = datetime.now(timezone.utc) - timedelta(hours=NEEDS_INPUT_TIMEOUT_HOURS)
        for task in self.db.get_tasks_by_status("needs_input"):
            try:
                parked = datetime.fromisoformat(task.get("updated_at") or "")
            except ValueError:
                continue
            if parked.tzinfo is None:
                parked = parked.replace(tzinfo=timezone.utc)
            if parked > cutoff:
                continue
            task_id = task["task_id"]
            try:
                ctx = json.loads(task.get("escalation_context") or "{}")
            except json.JSONDecodeError:
                ctx = {}
            question = ctx.get("question", "(unknown question)")
            error = (f"needs_input timed out after {NEEDS_INPUT_TIMEOUT_HOURS:g}h "
                     f"with no human answer. Open question: {question}")
            logger.warning(f"[{task_id}] {error}")
            self.db.update_task_fields(task_id, status="failed", last_error=error,
                                       resume_from=None)
            for appr in self.db.get_pending_clarifications():
                if appr.get("task_id") == task_id:
                    self.db.update_approval_status(appr["id"], "expired")
            from config import OUTPUTS_DIR
            try:
                os.makedirs(OUTPUTS_DIR, exist_ok=True)
                with open(os.path.join(OUTPUTS_DIR, f"{task_id}.json"), "w") as f:
                    json.dump({
                        "task_id": task_id, "status": "failed", "error": error,
                        "open_question": question,
                        "stuck_stage": ctx.get("stuck_stage"),
                        "autonomous_decisions": decider.decisions_for(self.db, task_id),
                    }, f, indent=2)
            except OSError as e:
                logger.warning(f"[{task_id}] could not write output: {e}")
            notify.human_needed(task_id, question, reason="timed out waiting for you")
            if self._on_task_status_change:
                try:
                    self._on_task_status_change(task_id, "failed", {"message": error})
                except Exception as cb_err:
                    logger.debug(f"on_status_change callback failed for {task_id}: {cb_err}")

    def _run_pipeline(self, task_id: str):
        logger.info(f"Pipeline start: {task_id}")
        self.db.set_dispatched_at(task_id)
        try:
            task = self.db.get_task(task_id)

            # Resume-from-stage (WS4): an escalated task that was answered comes
            # back with resume_from set. Reuse the pipeline we already persisted
            # rather than re-routing (avoids re-running upstream stages and a
            # possible different route), and tell the executor where to resume.
            resume_from = task.get("resume_from")
            pipeline_def = None
            if resume_from:
                persisted = self.db.get_pipeline(task_id)
                if persisted:
                    try:
                        from utils.result_types import PipelineDefinition
                        pipeline_def = PipelineDefinition.model_validate_json(
                            persisted["stages_json"]
                        )
                        logger.info(
                            f"Task {task_id} resuming '{pipeline_def.pipeline_type}' "
                            f"from stage '{resume_from}' (persisted pipeline reused)"
                        )
                    except Exception as e:
                        logger.warning(
                            f"[{task_id}] could not rebuild persisted pipeline "
                            f"({e}) — re-routing from scratch"
                        )
                        resume_from = None

            if pipeline_def is None:
                # Route: determine which agents are needed
                resume_from = None
                with self._charged_to(task_id, "router"):
                    pipeline_def = route_task(task)
                validate_pipeline(pipeline_def)
                self.db.save_pipeline(
                    task_id,
                    pipeline_def.pipeline_type,
                    pipeline_def.model_dump_json(),
                )
                logger.info(
                    f"Task {task_id} routed to '{pipeline_def.pipeline_type}' "
                    f"({' -> '.join(s.agent for s in pipeline_def.stages)})"
                )

            # Execute the pipeline
            executor = PipelineExecutor(
                pipeline=pipeline_def,
                agents=self._agents,
                db=self.db,
                run_with_research=self._run_with_research,
                validate_output=self._validate_output,
                wipe_workspace=self._wipe_workspace,
                memory_agent=self._memory,
                reflection_agent=self._reflection,
                on_status_change=self._on_task_status_change,
            )
            executor.execute(task_id, resume_from=resume_from)

        except PipelineMismatch as e:
            logger.error(f"Pipeline routing failed for {task_id}: {e}")
            self.db.update_task_fields(task_id, status="failed", last_error=str(e))
            from config import OUTPUTS_DIR
            os.makedirs(OUTPUTS_DIR, exist_ok=True)
            output_path = os.path.join(OUTPUTS_DIR, f"{task_id}.json")
            with open(output_path, "w") as _f:
                json.dump({
                    "task_id": task_id,
                    "status": "failed",
                    "error": str(e),
                    "pipeline_type": e.pipeline_type,
                    "requires_needed": sorted(e.needed),
                    "requires_provided": sorted(e.provided),
                    "requires_missing": sorted(e.missing),
                }, _f, indent=2)
            if self._on_task_status_change:
                try:
                    self._on_task_status_change(task_id, "failed")
                except Exception as cb_err:
                    logger.debug(f"on_status_change callback failed for {task_id}: {cb_err}")

        except Exception as e:
            from utils import usage_pause
            if usage_pause.is_paused():
                # Routing (or setup) hit the usage limit: try again after reset.
                logger.warning(f"[{task_id}] LLM usage limit before the pipeline "
                               f"started — re-queued: {e}")
                self.db.update_task_fields(task_id, status="pending", dispatched_at=None)
                return
            logger.error(f"Pipeline error for {task_id}: {e}", exc_info=True)
            self.db.update_task_fields(task_id, status="failed", last_error=str(e))
            if self._on_task_status_change:
                try:
                    self._on_task_status_change(task_id, "failed")
                except Exception as cb_err:
                    logger.debug(f"on_status_change callback failed for {task_id}: {cb_err}")
        finally:
            self._stop_sandbox_processes(task_id)
            # Post-pipeline: extract memories and optionally run reflection
            self._post_pipeline(task_id)
            with self._active_lock:
                self._active.discard(task_id)
            self._slow_warned.discard(task_id)
            logger.info(f"Pipeline end: {task_id}")

    # -------------------------------------------------------------------------
    # Scheduler
    # -------------------------------------------------------------------------

    def _check_schedules(self):
        if not SCHEDULER_ENABLED:
            return
        try:
            self._scheduler.run(action="check_and_trigger")
        except Exception as e:
            logger.warning(f"Scheduler check failed: {e}")

    # -------------------------------------------------------------------------
    # Monitor
    # -------------------------------------------------------------------------

    def _check_monitors(self):
        """Start a monitor sweep in the background when one is due.

        A sweep fetches every due URL/feed (10 s timeout each) and may call the
        LLM for custom_query monitors; run inline it would hold up task
        dispatch for that long. It gets its own single thread so it never
        takes a task worker, and a sweep still running is never doubled.
        """
        if time.time() - self._last_monitor_check < MONITOR_CHECK_INTERVAL:
            return
        if self._monitor_future is not None and not self._monitor_future.done():
            return
        self._last_monitor_check = time.time()
        self._monitor_future = self._monitor_pool.submit(self._run_monitor_sweep)

    def _check_pull_requests(self):
        """Look for comments and conflicts on the PRs the team opened, in the background."""
        import config
        from utils import usage_pause
        if (not config.PR_FOLLOWUP_ENABLED or usage_pause.is_paused()
                or time.time() - self._last_pr_check < config.PR_FOLLOWUP_INTERVAL
                or (self._pr_future is not None and not self._pr_future.done())):
            return
        self._last_pr_check = time.time()
        self._pr_future = self._monitor_pool.submit(self._run_pr_sweep)

    def _is_active(self, task_id: str) -> bool:
        with self._active_lock:
            return task_id in self._active

    def _clean_up(self):
        """Once a day, and at the start. On the same single thread as the PR check, so a
        task can't get a follow-up round while its clone is being deleted."""
        import config
        if config.CLEANUP_AFTER_DAYS <= 0 or time.time() - self._last_clean_up < 86400:
            return
        self._last_clean_up = time.time()
        self._monitor_pool.submit(self._run_clean_up)

    def _run_clean_up(self):
        from utils import cleanup
        try:
            cleanup.run(self.db, self._is_active)
        except Exception as e:
            logger.warning(f"Clean-up failed: {e}", exc_info=True)

    def _run_pr_sweep(self):
        from agents.delivery.followup import PRFollowup
        try:
            return PRFollowup(self.db, charge=self._charged_to).sweep(self._is_active)
        except Exception as e:
            logger.warning(f"Pull request check failed: {e}", exc_info=True)
            return []

    def _run_monitor_sweep(self):
        try:
            result = self._monitor.run(action="check_all")
            if result.alerts_fired > 0:
                logger.info(f"Monitor: {result.alerts_fired} alert(s) fired")
                self._push_monitor_alerts(result.alerts)
        except Exception as e:
            logger.warning(f"Monitor check failed: {e}")

    def _check_self_health(self):
        if time.time() - self._last_self_monitor_check < SELF_MONITOR_INTERVAL:
            return
        self._last_self_monitor_check = time.time()
        try:
            result = self._self_monitor.run()
            if result.alerts_fired > 0:
                logger.info(f"Self-monitor: {result.alerts_fired} health alert(s) fired")
                self._push_monitor_alerts(result.alerts)
        except Exception as e:
            logger.warning(f"Self-monitor check failed: {e}")

    def _push_monitor_alerts(self, alerts):
        """Show alerts in open chat pages if the chat server is running."""
        try:
            from chat.server import notify_monitor_alert
            for alert in alerts:
                notify_monitor_alert(
                    alert_id=alert.alert_id,
                    monitor_name=alert.monitor_name,
                    content=alert.content,
                    severity=alert.severity,
                    fired_at=alert.fired_at,
                )
        except ImportError:
            pass  # Chat server not running
        except Exception as e:
            logger.debug(f"Monitor alert push failed: {e}")

    # -------------------------------------------------------------------------
    # Post-pipeline: memory extraction + reflection
    # -------------------------------------------------------------------------

    def _stop_sandbox_processes(self, task_id: str):
        """A server one task's tests left running must not answer the next
        task's tests (or hold its port)."""
        try:
            from utils import sandbox
            from utils.workspace import resolve_task_workspace
            workspace, _ = resolve_task_workspace(self.db.get_task(task_id) or {"task_id": task_id})
            sandbox.stop_processes(workspace)
        except Exception as e:
            logger.debug(f"[{task_id}] could not stop sandbox processes: {e}")

    @contextlib.contextmanager
    def _charged_to(self, task_id: str, name: str):
        """Add the LLM calls made in this block to the task's saved cost.

        The executor counts only its own stages, so the routing call before it and
        the memory call after it were missing from every task's cost.
        """
        reset_task_cost()
        token = current_agent.set(name)
        try:
            yield
        finally:
            current_agent.reset(token)
            try:
                spent = get_stage_usage()
                if spent:
                    meta = self.db.get_task_metadata(task_id) or {}
                    saved = meta.setdefault("usage_by_stage", {})
                    for agent, totals in spent.items():
                        row = saved.setdefault(agent, {})
                        for key, value in totals.items():
                            row[key] = round(row.get(key, 0) + value, 6)
                    meta["cost_usd_total"] = round(
                        float(meta.get("cost_usd_total") or 0.0)
                        + sum(t["cost_usd"] for t in spent.values()), 6)
                    self.db.set_task_metadata(task_id, meta)
            except Exception as e:  # noqa: BLE001 — bookkeeping only
                logger.debug(f"[{task_id}] could not save the {name} cost: {e}")

    def _post_pipeline(self, task_id: str):
        try:
            task = self.db.get_task(task_id)
            if task is None:
                return
            # Paused (needs_input) or re-queued by the tech-lead decider
            # (pending): the run is not over, so there is nothing to learn yet.
            if task.get("status") in (TaskStatus.PENDING, TaskStatus.NEEDS_INPUT):
                return

            # Extract memories from this pipeline run
            try:
                with self._charged_to(task_id, "memory"):
                    self._memory.run(
                        action="store",
                        task=task,
                        pipeline_result={"status": task.get("status", "")},
                        stage_outputs={},
                    )
            except Exception as e:
                logger.warning(f"Memory extraction failed for {task_id}: {e}")

            # Update relevance scores for memories accessed during this task
            try:
                accessed_ids = self.db.get_memories_accessed_for_task(task_id)
                task_status = task.get("status", "")
                if accessed_ids:
                    delta = 0.0
                    if task_status in SUCCESS_TERMINAL_STATUSES:
                        delta = MEMORY_SUCCESS_BOOST
                    elif task_status in (TaskStatus.FAILED, TaskStatus.QA_EXHAUSTED):
                        delta = MEMORY_FAILURE_DECAY
                    if delta != 0.0:
                        for mid in accessed_ids:
                            self.db.update_memory_relevance(mid, delta)
                        logger.info(
                            f"Updated relevance for {len(accessed_ids)} memories "
                            f"(delta={delta:+.2f}) for {task_id}"
                        )
            except Exception as e:
                logger.warning(f"Memory relevance update failed for {task_id}: {e}")

            # Reflection: always on failure, periodically otherwise
            run_reflection = False
            run_audit = False
            with self._reflection_lock:
                self._tasks_since_reflection += 1
                if task.get("status") in (TaskStatus.FAILED, TaskStatus.QA_EXHAUSTED):
                    run_reflection = True
                    self._tasks_since_reflection = 0
                elif self._tasks_since_reflection >= REFLECTION_INTERVAL:
                    run_reflection = True
                    self._tasks_since_reflection = 0

                if run_reflection:
                    self._reflections_since_audit += 1
                    if self._reflections_since_audit >= AUDIT_ANALYSIS_INTERVAL:
                        run_audit = True
                        self._reflections_since_audit = 0

            if run_reflection:
                try:
                    if task.get("status") in (TaskStatus.FAILED, TaskStatus.QA_EXHAUSTED):
                        self._reflection.run(task_ids=[task_id])
                    else:
                        self._reflection.run()
                except Exception as e:
                    logger.warning(f"Reflection failed for {task_id}: {e}")

            # Audit loop: periodically analyze violation patterns
            if run_audit:
                try:
                    self._analyze_audit_patterns()
                except Exception as e:
                    logger.warning(f"Audit analysis failed: {e}")

        except Exception as e:
            logger.warning(f"Post-pipeline hook failed for {task_id}: {e}")

    # -------------------------------------------------------------------------
    # Audit loop — analyse violation patterns and auto-tune risk rules
    # -------------------------------------------------------------------------

    def _analyze_audit_patterns(self):
        """Report risk rules that humans almost always approve.

        This used to *disable* such rules automatically, which meant that
        approving, say, force-push four times out of five switched that gate off
        for every future task with no human decision. Safety rules are now only
        ever changed by a person: the loop logs a recommendation and records it
        in the audit log, and protected rules are never even suggested.
        """
        from utils.command_policy import PROTECTED_RULE_PATTERNS
        rule_stats = self.db.get_approval_rate_by_rule(since_days=30)
        for stat in rule_stats:
            tc = stat["trigger_count"]
            ac = stat["approved_count"]
            if tc < AUDIT_MIN_TRIGGER_COUNT:
                continue
            if stat["pattern"] in PROTECTED_RULE_PATTERNS:
                continue
            approval_rate = ac / tc
            if approval_rate > AUDIT_RULE_APPROVAL_THRESHOLD:
                detail = (
                    f"rule_id={stat['rule_id']} "
                    f"pattern={stat['pattern']!r} "
                    f"approval_rate={approval_rate:.2f} ({ac}/{tc}) — consider an "
                    f"auto_approve approval policy for this rule"
                )
                self.db.log_capability_use(
                    "system", "audit_loop", "recommend_rule_relaxation",
                    detail=detail, violation=False,
                )
                logger.info(f"Audit loop recommendation (not applied): {detail}")

        violation_stats = self.db.get_violation_stats(since_days=30)
        if violation_stats:
            top = violation_stats[:5]
            summary = "; ".join(
                f"{s['agent_type']}/{s['action']}: "
                f"{s['violations']}/{s['total']}"
                for s in top
            )
            logger.info(f"Audit analysis top violations: {summary}")

    # -------------------------------------------------------------------------
    # Role enforcement helpers
    # -------------------------------------------------------------------------

    def _validate_output(self, agent_type: str, result, expected_cls, task_id: str):
        if isinstance(result, ResearchNeeded):
            if not can_trigger_research(agent_type):
                detail = f"returned ResearchNeeded (query={result.query[:80]!r})"
                self.db.log_capability_use(
                    task_id, agent_type, "trigger_research", detail, violation=True
                )
                raise PermissionError(
                    f"[capability] '{agent_type}' is not permitted to trigger research"
                )
            return result

        if not isinstance(result, expected_cls):
            detail = f"expected {expected_cls.__name__}, got {type(result).__name__}"
            self.db.log_capability_use(
                task_id, agent_type, "wrong_output_type", detail, violation=True
            )
            raise TypeError(
                f"[capability] '{agent_type}' returned {type(result).__name__}, "
                f"expected {expected_cls.__name__}"
            )

        self.db.log_capability_use(
            task_id, agent_type, "output", expected_cls.__name__, violation=False
        )
        return result

    def _filter_agent_context(self, agent_type: str, context: dict, task_id: str) -> dict:
        filtered, blocked = filter_context(agent_type, context)
        for key in blocked:
            self.db.log_capability_use(
                task_id, agent_type, "context_blocked", f"key={key!r}", violation=True
            )
        return filtered

    # -------------------------------------------------------------------------
    # Research wrapper
    # -------------------------------------------------------------------------

    def _run_with_research(self, agent_fn, *args, agent_type: str = "unknown", **kwargs):
        task_id = args[0].get("task_id", "unknown") if args else "unknown"
        context = kwargs.pop("context", {})
        context = self._filter_agent_context(agent_type, context, task_id)

        max_research_loops = 3
        loops = 0

        while loops < max_research_loops:
            result = agent_fn(*args, context=context, **kwargs)

            if isinstance(result, ResearchNeeded):
                if not can_trigger_research(agent_type):
                    detail = f"returned ResearchNeeded (query={result.query[:80]!r})"
                    self.db.log_capability_use(
                        task_id, agent_type, "trigger_research", detail, violation=True
                    )
                    raise PermissionError(
                        f"[capability] '{agent_type}' is not permitted to trigger research"
                    )

                loops += 1
                logger.info(f"Research needed for {task_id} ({agent_type}): {result.query[:80]}")
                self.db.log_capability_use(
                    task_id, agent_type, "trigger_research", result.query[:200]
                )

                research = self._research.run(
                    result.query, task_id=task_id, task_context=result.context
                )
                self.db.save_research(
                    result.query,
                    research.insights,
                    research.sources,
                    agent_fn.__qualname__,
                    task_id,
                )
                context = self._filter_agent_context(
                    agent_type, {**context, "research": research}, task_id
                )
                continue

            return result

        return agent_fn(*args, context=context, **kwargs)

    # -------------------------------------------------------------------------
    # Workspace management
    # -------------------------------------------------------------------------

    def _wipe_workspace(self, task_id: str):
        """Reset a task's workspace before a retry.

        Internal tasks: wipe the per-task subdir (current behavior).
        External tasks (workspace_path set on the task row): never delete
        the user's repo. Instead, stash any uncommitted work to a named
        stash and hard-reset to the agent branch's starting commit.
        """
        from utils.workspace import remove_tree, resolve_task_workspace
        from agents.coding.git_manager import stash_and_reset, unstash_preexisting_changes

        task = self.db.get_task(task_id) or {"task_id": task_id}
        workspace, is_external = resolve_task_workspace(task)

        if is_external:
            # Pop the pre-existing stash BEFORE stash_and_reset creates a new
            # retry stash — otherwise the original changes are buried.
            unstash_preexisting_changes(workspace, task_id)
            stash_and_reset(
                workspace,
                self.db.get_task_metadata(task_id).get("start_commit")
                or task.get("original_commit"),
                task.get("retry_count", 0),
            )
            logger.debug(f"Reset external workspace for {task_id} ({workspace})")
            return

        # Last line of defence for rows created before task ids were validated:
        # only ever delete a direct child of WORKSPACE_DIR.
        from config import WORKSPACE_DIR
        if os.path.dirname(os.path.realpath(workspace)) != os.path.realpath(WORKSPACE_DIR):
            logger.error(f"Refusing to wipe {workspace!r}: not a task folder inside {WORKSPACE_DIR}")
            return
        if os.path.exists(workspace):
            remove_tree(workspace)
            logger.debug(f"Wiped workspace for {task_id}")
        from utils import sandbox
        sandbox.remove_state(workspace)
