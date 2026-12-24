from __future__ import annotations
import math
import re
import sqlite3
import json
import threading
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from config import DB_PATH, DB_POOL_SIZE, DB_POOL_ACQUIRE_TIMEOUT
from db.pool import ConnectionPool

logger = logging.getLogger(__name__)

from utils.task_status import TERMINAL_STATUSES, IN_PROGRESS_STATUSES

_TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")


def is_valid_task_id(task_id) -> bool:
    return isinstance(task_id, str) and _TASK_ID_RE.fullmatch(task_id) is not None


def _runtime_success_statuses() -> frozenset[str]:
    """Success terminal statuses derived from PIPELINE_TEMPLATES at call time."""
    try:
        from orchestrator.router import SUCCESS_TERMINAL_STATUSES as _router_success
        return _router_success
    except ImportError:
        pass
    from utils.task_status import SUCCESS_TERMINAL_STATUSES
    return SUCCESS_TERMINAL_STATUSES


def _runtime_terminal_statuses() -> frozenset[str]:
    """Return terminal statuses derived from PIPELINE_TEMPLATES at call time.

    Falls back to the static set from utils/task_status when the router is
    unavailable (early startup, unit tests without orchestrator).
    Ensures every new pipeline template automatically unblocks dependents.
    """
    try:
        from orchestrator.router import TERMINAL_STATUSES as _router_terminals
        return _router_terminals
    except ImportError:
        pass
    return TERMINAL_STATUSES


def _runtime_in_progress_statuses() -> frozenset[str]:
    """Return in-progress statuses derived from the agent registry at call time.

    Falls back to the static ``IN_PROGRESS_STATUSES`` set from task_status when
    the registry is unavailable (early startup, unit tests without orchestrator).
    This ensures new agents auto-participate in the orphan sweep without requiring
    a manual update to utils/task_status.
    """
    try:
        from orchestrator.agent_registry import registry as _registry
        statuses = _registry.in_progress_statuses()
        if statuses:
            return statuses
    except ImportError:
        pass
    return IN_PROGRESS_STATUSES


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class DatabaseManager:
    def __init__(self, db_path: str = DB_PATH, pool: Optional[ConnectionPool] = None):
        self._db_path = db_path
        self._pool = pool or ConnectionPool(
            db_path,
            pool_size=DB_POOL_SIZE,
            acquire_timeout=DB_POOL_ACQUIRE_TIMEOUT,
        )
        # _local.conn  — per-thread autocommit connection (regular reads/writes)
        # _local.ambient_conn — set by transact() while a transaction is active
        self._local = threading.local()

    def _thread_conn(self) -> sqlite3.Connection:
        """Per-thread autocommit connection for non-transactional use."""
        if not hasattr(self._local, "conn") or self._local.conn is None:
            conn = sqlite3.connect(
                self._db_path,
                check_same_thread=False,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            self._local.conn = conn
        return self._local.conn

    def _execute(self, sql: str, params=()) -> sqlite3.Cursor:
        ambient = getattr(self._local, "ambient_conn", None)
        if ambient is not None:
            return ambient.execute(sql, params)
        return self._thread_conn().execute(sql, params)

    def _commit(self):
        # With isolation_level=None (autocommit), every statement outside a
        # BEGIN is immediately durable. Under transact() the pool connection
        # owns the COMMIT. Nothing to do here in either case.
        pass

    @contextmanager
    def transact(self):
        """
        Begin an IMMEDIATE transaction on the current thread. All
        DatabaseManager method calls within this block share one connection
        and one transaction — committed on clean exit, rolled back on any
        exception.

        Not reentrant: nested transact() calls raise RuntimeError.
        """
        if getattr(self._local, "ambient_conn", None) is not None:
            raise RuntimeError("transact() is not reentrant on the same thread")
        with self._pool.transact() as conn:
            self._local.ambient_conn = conn
            try:
                yield
            finally:
                self._local.ambient_conn = None

    # -------------------------------------------------------------------------
    # Tasks
    # -------------------------------------------------------------------------

    def create_task(self, task_id: str, description: str,
                    depends_on: Optional[list] = None,
                    spec: Optional[dict] = None,
                    workspace_path: Optional[str] = None,
                    metadata: Optional[dict] = None) -> dict:
        # task_id becomes a folder name (workspace/<task_id>, wiped with
        # rmtree on retry) and a file name (outputs/<task_id>.json). An id such
        # as ".." or "C:\\Users\\me" would point those at the project root or
        # the home folder, so only plain slug ids are accepted.
        if not is_valid_task_id(task_id):
            raise ValueError(
                f"Invalid task_id {task_id!r}: use letters, digits, '.', '_' or '-', "
                f"starting with a letter or digit (max 200 characters)."
            )
        # If the caller didn't supply an explicit workspace_path, scan the
        # description for an absolute path that points to a real git repo.
        # Lets a user write "fix the parser bug in /Users/me/code/foo" and
        # have the pipeline operate inside that real repo instead of the
        # default per-task subdir under WORKSPACE_DIR.
        if workspace_path is None:
            from utils.workspace import detect_external_workspace
            workspace_path = detect_external_workspace(description)

        # Check first: failing on the foreign key below would leave a task that
        # runs without waiting for anything.
        unknown = [d for d in depends_on or [] if not self.task_exists(d)]
        if unknown:
            raise ValueError(f"Task {task_id} depends on unknown task(s): {', '.join(unknown)}")

        now = _now()
        spec_json = json.dumps(spec) if spec else None
        metadata_json = json.dumps(metadata) if metadata else None
        self._execute(
            "INSERT OR IGNORE INTO tasks "
            "(task_id, description, status, spec_json, workspace_path, metadata_json, created_at, updated_at) "
            "VALUES (?, ?, 'pending', ?, ?, ?, ?, ?)",
            (task_id, description, spec_json, workspace_path, metadata_json, now, now),
        )
        if depends_on:
            for dep in depends_on:
                self._execute(
                    "INSERT OR IGNORE INTO task_deps (task_id, depends_on) VALUES (?, ?)",
                    (task_id, dep),
                )
        self._commit()
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if row is None:
            return None
        t = dict(row)
        if t.get("spec_json"):
            try:
                t["spec_json"] = json.loads(t["spec_json"])
            except (json.JSONDecodeError, TypeError):
                pass
        if t.get("metadata_json"):
            try:
                t["metadata_json"] = json.loads(t["metadata_json"])
            except (json.JSONDecodeError, TypeError):
                pass
        return t

    def get_task_metadata(self, task_id: str) -> dict:
        """Return the task's metadata dict (empty dict if unset/missing)."""
        row = self._execute(
            "SELECT metadata_json FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if row is None or not row["metadata_json"]:
            return {}
        try:
            data = json.loads(row["metadata_json"])
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, TypeError):
            return {}

    def set_task_metadata(self, task_id: str, metadata: dict) -> None:
        """Overwrite the task's metadata blob (caller is responsible for
        merging if it wants additive semantics)."""
        self._execute(
            "UPDATE tasks SET metadata_json = ?, updated_at = ? WHERE task_id = ?",
            (json.dumps(metadata or {}), _now(), task_id),
        )
        self._commit()

    def get_tasks_by_status(self, status: str) -> list:
        rows = self._execute(
            "SELECT * FROM tasks WHERE status = ?", (status,)
        ).fetchall()
        return [dict(r) for r in rows]

    def get_tasks_with_open_pr(self, key: str, statuses: list[str]) -> list[str]:
        """Ids of tasks in *statuses* whose metadata[*key*] says their PR is open."""
        rows = self._execute(
            "SELECT task_id FROM tasks WHERE json_extract(metadata_json, ?) = 1 "
            f"AND status IN ({','.join('?' * len(statuses))}) ORDER BY id",
            (f"$.{key}.open", *statuses),
        ).fetchall()
        return [r["task_id"] for r in rows]

    def get_tasks_not_in(self, statuses: list[str]) -> list[dict]:
        rows = self._execute(
            f"SELECT task_id FROM tasks WHERE status NOT IN ({','.join('?' * len(statuses))})",
            tuple(statuses)).fetchall()
        return [self.get_task(r["task_id"]) for r in rows]

    def has_unfinished_dependents(self, task_id: str, finished: list[str]) -> bool:
        return any(t["task_id"] != task_id and task_id in self.get_dependencies(t["task_id"])
                   for t in self.get_tasks_not_in(finished))

    def forget_checkout(self, task_id: str, source: str, metadata: dict) -> None:
        """Point a finished task back at the user's repository. Leaves updated_at alone:
        this isn't activity on the task."""
        self._execute(
            "UPDATE tasks SET workspace_path = ?, agent_branch = NULL, original_commit = NULL, "
            "metadata_json = ? WHERE task_id = ?", (source, json.dumps(metadata), task_id))
        self._commit()

    def update_task_status(self, task_id: str, status: str):
        self._execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?",
            (status, _now(), task_id),
        )
        self._commit()
        logger.info(f"Task {task_id} → {status}")

    def update_task_spec(self, task_id: str, spec: dict):
        self._execute(
            "UPDATE tasks SET spec_json = ?, updated_at = ? WHERE task_id = ?",
            (json.dumps(spec), _now(), task_id),
        )
        self._commit()

    def update_task_fields(self, task_id: str, **kwargs):
        allowed = {
            "last_error", "last_failed_step", "review_feedback", "status",
            "workspace_path", "original_branch", "original_commit", "agent_branch",
            "description", "dispatched_at", "escalation_context", "resume_from",
            "checkpoint_stage",
        }
        updates = {k: v for k, v in kwargs.items() if k in allowed}
        if not updates:
            return
        updates["updated_at"] = _now()
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [task_id]
        self._execute(f"UPDATE tasks SET {set_clause} WHERE task_id = ?", values)
        self._commit()

    def requeue_task_for_review(self, task_id: str, additional_context: str = "",
                                pin_pipeline: str = "review_deep") -> bool:
        """Reset a completed task back to pending for a deeper re-review.

        Used by chat.escalate_review when the user pushes back on a review.
        - Pins pipeline to `pin_pipeline` (prepends a "Pipeline type:" hint
          to the description if not already present).
        - Carries the user's pushback in `review_feedback` so the Planner
          can surface it as a new question to answer.
        - Resets `dispatched_at` to NULL so the orchestrator picks it up.
        - Leaves prior review/evidence rows untouched — `resolve_inputs`
          fetches the most recent ones automatically.
        """
        task = self.get_task(task_id)
        if not task:
            return False

        description = task.get("description") or ""
        if pin_pipeline and f"pipeline type: {pin_pipeline}" not in description.lower() \
                and f"pipeline: {pin_pipeline}" not in description.lower():
            description = f"Pipeline type: {pin_pipeline}\n\n" + description

        feedback = (task.get("review_feedback") or "").strip()
        if additional_context:
            stamped = f"[escalation] {additional_context}"
            feedback = f"{feedback}\n{stamped}".strip() if feedback else stamped

        self.update_task_fields(
            task_id,
            status="pending",
            dispatched_at=None,
            description=description,
            review_feedback=feedback or None,
        )
        self._execute(
            "UPDATE tasks SET retry_count=0, debug_count=0, updated_at=? WHERE task_id=?",
            (_now(), task_id),
        )
        self._commit()
        return True

    def increment_retry(self, task_id: str):
        self._execute(
            "UPDATE tasks SET retry_count = retry_count + 1, updated_at = ? WHERE task_id = ?",
            (_now(), task_id),
        )
        self._commit()

    def increment_debug(self, task_id: str):
        self._execute(
            "UPDATE tasks SET debug_count = debug_count + 1, updated_at = ? WHERE task_id = ?",
            (_now(), task_id),
        )
        self._commit()

    def deps_satisfied(self, task_id: str) -> bool:
        """True when every dependency finished *successfully*.

        A dependency that failed or was cancelled never satisfies its
        dependents; the orchestrator fails them via ``get_failed_dependencies``.
        """
        successes = tuple(_runtime_success_statuses())
        placeholders = ",".join("?" * len(successes))
        row = self._execute(
            f"""
            SELECT COUNT(*) AS cnt FROM task_deps td
            LEFT JOIN tasks t ON t.task_id = td.depends_on
            WHERE td.task_id = ?
              AND (t.task_id IS NULL OR t.status NOT IN ({placeholders}))
            """,
            (task_id, *successes),
        ).fetchone()
        return row["cnt"] == 0

    def get_dependencies(self, task_id: str) -> list[str]:
        """Ids of the tasks *task_id* waits for, in the order they were given."""
        rows = self._execute(
            "SELECT depends_on FROM task_deps WHERE task_id = ? ORDER BY rowid", (task_id,)
        ).fetchall()
        return [r["depends_on"] for r in rows]

    def add_dependencies(self, task_id: str, depends_on: list[str]) -> None:
        for dep in depends_on:
            self._execute("INSERT OR IGNORE INTO task_deps (task_id, depends_on) VALUES (?, ?)",
                          (task_id, dep))
        self._commit()

    def get_parts(self, task_id: str) -> list[str]:
        """Ids of the sub-tasks *task_id* was split into, in the order they were created."""
        rows = self._execute(
            "SELECT task_id FROM tasks WHERE json_extract(metadata_json, '$.parent_task_id') = ? "
            "ORDER BY id", (task_id,)
        ).fetchall()
        return [r["task_id"] for r in rows]

    def job_cost(self, task_id: str) -> dict:
        """Saved spend of the whole job *task_id* belongs to: the task that was split and
        all its parts. A task that was never split is a job of its own.

        ``others_usd`` leaves out *task_id* itself; ``baseline_usd`` is the spend a human
        already approved; ``runnable`` counts the job's tasks that may run right now."""
        root = self.get_task_metadata(task_id).get("root_task_id") or task_id
        rows = self._execute(
            "SELECT task_id, status, metadata_json FROM tasks WHERE task_id = ? "
            "OR json_extract(metadata_json, '$.root_task_id') = ?", (root, root)
        ).fetchall()
        others = baseline = 0.0
        runnable = 0
        from utils.task_status import FAILURE_TERMINAL_STATUSES
        idle = {*_runtime_success_statuses(), *FAILURE_TERMINAL_STATUSES, "needs_input"}
        for r in rows:
            meta = json.loads(r["metadata_json"] or "{}")
            if r["task_id"] != task_id:
                others += float(meta.get("cost_usd_total") or 0.0)
            if r["task_id"] == root:
                baseline = float(meta.get("cost_baseline_usd") or 0.0)
            if r["status"] not in idle and self.deps_satisfied(r["task_id"]):
                runnable += 1
        return {"root": root, "others_usd": others, "baseline_usd": baseline,
                "runnable": max(runnable, 1)}

    def get_failed_dependencies(self, task_id: str) -> list[dict]:
        """Dependencies of *task_id* that ended in a failure status."""
        from utils.task_status import FAILURE_TERMINAL_STATUSES
        failures = tuple(FAILURE_TERMINAL_STATUSES)
        placeholders = ",".join("?" * len(failures))
        rows = self._execute(
            f"""
            SELECT t.task_id AS task_id, t.status AS status FROM task_deps td
            JOIN tasks t ON t.task_id = td.depends_on
            WHERE td.task_id = ? AND t.status IN ({placeholders})
            """,
            (task_id, *failures),
        ).fetchall()
        return [dict(r) for r in rows]

    def task_exists(self, task_id: str) -> bool:
        row = self._execute(
            "SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        return row is not None

    def set_dispatched_at(self, task_id: str):
        """Stamp the moment a task is claimed by a pipeline worker."""
        self._execute(
            "UPDATE tasks SET dispatched_at=?, updated_at=? WHERE task_id=?",
            (_now(), _now(), task_id),
        )
        self._commit()

    # Stage a crash-recovered task resumes at, keyed by the stage it was in.
    # Only stages whose inputs can be rebuilt from DB-persisted artifacts are
    # listed; qa steps back to test_designer (whose output QA needs and which
    # is only persisted once QA writes its report). Anything else restarts.
    _CRASH_RESUME_TARGET = {
        "coding": "coding",
        "reviewer": "reviewer",
        "test_designer": "test_designer",
        "qa": "test_designer",
        "verifier": "verifier",
    }

    def reset_stale_tasks(self, wipe_workspace_fn=None,
                          task_ids: list[str] | None = None) -> list[str]:
        """
        Reset mid-flight tasks back to pending (crash recovery).

        With ``task_ids=None`` (startup) every in-progress task is reset. The
        periodic orphan sweep passes an explicit list so tasks that are still
        running in this process are never touched.

        Preserves last_error and last_failed_step, and the workspace. When the
        task's ``checkpoint_stage`` maps to a resumable stage, ``resume_from``
        is set so the orchestrator reuses the persisted pipeline and resumes
        there instead of re-running every stage.

        Returns the list of task_ids that were reset.
        """
        in_progress = _runtime_in_progress_statuses()
        placeholders = ",".join("?" * len(in_progress))
        sql = (
            f"SELECT task_id, checkpoint_stage, resume_from FROM tasks "
            f"WHERE status IN ({placeholders})"
        )
        params: tuple = tuple(in_progress)
        if task_ids is not None:
            if not task_ids:
                return []
            sql += f" AND task_id IN ({','.join('?' * len(task_ids))})"
            params += tuple(task_ids)
        rows = self._execute(sql, params).fetchall()
        reset_ids = [r["task_id"] for r in rows]
        for r in rows:
            resume_from = r["resume_from"] or self._CRASH_RESUME_TARGET.get(
                r["checkpoint_stage"] or ""
            )
            self._execute(
                "UPDATE tasks SET status='pending', dispatched_at=NULL, "
                "retry_count=0, debug_count=0, resume_from=?, updated_at=? "
                "WHERE task_id=?",
                (resume_from, _now(), r["task_id"]),
            )
        if reset_ids:
            self._commit()
            logger.info(
                "Crash recovery: reset %d stale task(s) to pending (workspace preserved): %s",
                len(reset_ids), reset_ids,
            )
        return reset_ids

    def get_orphaned_tasks(self, stale_seconds: int) -> list[str]:
        """
        Return task_ids that have been in an in-progress status longer than
        stale_seconds. Used by the periodic orphan sweep to detect tasks
        whose pipeline thread died without reaching its finally block.
        """
        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=stale_seconds)
        ).isoformat()
        in_progress = _runtime_in_progress_statuses()
        placeholders = ",".join("?" * len(in_progress))
        rows = self._execute(
            f"SELECT task_id FROM tasks "
            f"WHERE status IN ({placeholders}) AND dispatched_at < ?",
            (*tuple(in_progress), cutoff),
        ).fetchall()
        return [r["task_id"] for r in rows]

    # -------------------------------------------------------------------------
    # Plans
    # -------------------------------------------------------------------------

    def create_plan(self, task_id: str, steps: list) -> int:
        now = _now()
        cur = self._execute(
            "INSERT INTO plans (task_id, steps_json, created_at) VALUES (?, ?, ?)",
            (task_id, json.dumps(steps), now),
        )
        self._commit()
        return cur.lastrowid

    def get_latest_plan(self, task_id: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM plans WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is None:
            return None
        p = dict(row)
        p["steps"] = json.loads(p["steps_json"])
        return p

    def get_plans_for_task(self, task_id: str) -> list:
        rows = self._execute(
            "SELECT * FROM plans WHERE task_id = ? ORDER BY id",
            (task_id,),
        ).fetchall()
        result = []
        for row in rows:
            p = dict(row)
            p["steps"] = json.loads(p["steps_json"])
            result.append(p)
        return result

    # -------------------------------------------------------------------------
    # Builds
    # -------------------------------------------------------------------------

    def create_build(self, task_id: str, plan_id: int) -> int:
        cur = self._execute(
            "INSERT INTO builds (task_id, plan_id, created_at) VALUES (?, ?, ?)",
            (task_id, plan_id, _now()),
        )
        self._commit()
        return cur.lastrowid

    def update_build(self, build_id: int, **kwargs):
        allowed = {"status", "completed_steps_json", "current_step", "error", "failed_step"}
        updates = {k: v for k, v in kwargs.items() if k in allowed}
        if not updates:
            return
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [build_id]
        self._execute(f"UPDATE builds SET {set_clause} WHERE id = ?", values)
        self._commit()

    def get_latest_build(self, task_id: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM builds WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        return dict(row) if row else None

    # -------------------------------------------------------------------------
    # Reviews
    # -------------------------------------------------------------------------

    def create_review(self, task_id: str, build_id: Optional[int], verdict: str,
                      summary: str, findings: list,
                      extras: Optional[dict] = None) -> int:
        """Persist a review row.

        `build_id` is None for build-less reviews (review_only / review_deep
        pipelines). The reviews schema was migrated to make `build_id`
        nullable and drop the FK constraint that previously made the
        build-less write path silently impossible. `extras` carries the
        deep-review fields (evidence, comparison_tables, review_type, etc.)
        as a single JSON blob — schema-light, forward compatible.
        """
        cur = self._execute(
            "INSERT INTO reviews "
            "(task_id, build_id, verdict, summary, findings_json, extras_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task_id, build_id, verdict, summary,
             json.dumps(findings),
             json.dumps(extras) if extras else None,
             _now()),
        )
        self._commit()
        return cur.lastrowid

    def get_latest_review(self, task_id: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM reviews WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is None:
            return None
        r = dict(row)
        r["findings"] = json.loads(r["findings_json"] or "[]")
        r["extras"] = json.loads(r["extras_json"] or "{}") if r.get("extras_json") else {}
        return r

    def get_latest_evidence_bundle(self, task_id: str) -> Optional[dict]:
        """Fetch the most recent EvidenceBundle for a task.

        The Evidence Collector saves its output via save_agent_result
        (agent='evidence_collector'). This convenience wrapper unwraps the
        agent_results row so the Synthesizer (and chat escalate_review) can
        pull it without knowing the storage layout.
        """
        return self.get_agent_result(task_id, "evidence_collector")

    # -------------------------------------------------------------------------
    # QA Reports
    # -------------------------------------------------------------------------

    def create_qa_report(self, task_id: str, build_id: "Optional[int]", overall_status: str,
                         test_strategy: str, summary: str, results: list,
                         test_cases: list = None, code_analysis: dict = None,
                         assertion_review: dict = None, chunk_results: list = None,
                         coverage: dict = None) -> int:
        cur = self._execute(
            "INSERT INTO qa_reports "
            "(task_id, build_id, overall_status, test_strategy, summary, results_json, "
            "test_cases_json, code_analysis_json, assertion_review_json, "
            "chunk_results_json, coverage_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, build_id, overall_status, test_strategy, summary,
             json.dumps(results),
             json.dumps(test_cases) if test_cases else None,
             json.dumps(code_analysis) if code_analysis else None,
             json.dumps(assertion_review) if assertion_review else None,
             json.dumps(chunk_results) if chunk_results else None,
             json.dumps(coverage) if coverage else None,
             _now()),
        )
        self._commit()
        return cur.lastrowid

    def save_test_cases(self, qa_report_id: int, task_id: str, test_cases: list):
        now = _now()
        for tc in test_cases:
            self._execute(
                "INSERT INTO test_cases "
                "(qa_report_id, task_id, case_id, scenario, category, target, "
                "priority, case_json, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (qa_report_id, task_id,
                 tc.get("case_id", ""),
                 tc.get("scenario", ""),
                 tc.get("category", ""),
                 tc.get("target", ""),
                 tc.get("priority", "medium"),
                 json.dumps(tc),
                 "completed",
                 now),
            )
        self._commit()

    def find_similar_test_cases(self, targets: list, limit: int = 10) -> list:
        if not targets:
            return []
        placeholders = ",".join("?" for _ in targets)
        rows = self._execute(
            f"SELECT case_json FROM test_cases WHERE target IN ({placeholders}) "
            f"ORDER BY id DESC LIMIT ?",
            (*targets, limit),
        ).fetchall()
        return [json.loads(r["case_json"]) for r in rows]

    def get_latest_qa_report(self, task_id: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM qa_reports WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is None:
            return None
        r = dict(row)
        r["results"] = json.loads(r["results_json"] or "[]")
        return r

    # -------------------------------------------------------------------------
    # Debug Reports
    # -------------------------------------------------------------------------

    # -------------------------------------------------------------------------
    # Generic agent results (productivity, content, etc.)
    # -------------------------------------------------------------------------

    def save_agent_result(self, task_id: str, agent: str, result: dict) -> int:
        cur = self._execute(
            "INSERT INTO agent_results (task_id, agent, result_json, created_at) VALUES (?, ?, ?, ?)",
            (task_id, agent, json.dumps(result), _now()),
        )
        self._commit()
        return cur.lastrowid

    def get_agent_result(self, task_id: str, agent: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM agent_results WHERE task_id = ? AND agent = ? ORDER BY id DESC LIMIT 1",
            (task_id, agent),
        ).fetchone()
        if row is None:
            return None
        r = dict(row)
        r["result"] = json.loads(r["result_json"] or "{}")
        return r

    # -------------------------------------------------------------------------
    # Research
    # -------------------------------------------------------------------------

    def save_research(self, query: str, insights: list, sources: list,
                      requested_by: str, task_id: str) -> int:
        now = _now()
        cur = self._execute(
            "INSERT INTO research "
            "(query, insights_json, sources_json, requested_by, task_id, created_at, cached_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (query, json.dumps(insights), json.dumps(sources),
             requested_by, task_id, now, now),
        )
        self._commit()
        return cur.lastrowid

    def find_research(self, query: str, max_age: Optional[int] = None) -> Optional[dict]:
        """Return the newest cached result for *query*, or None if stale / absent.

        Args:
            query:   Exact query string to look up.
            max_age: Maximum age in seconds.  None means "never expire".
        """
        row = self._execute(
            "SELECT * FROM research WHERE query = ? ORDER BY id DESC LIMIT 1",
            (query,),
        ).fetchone()
        if row is None:
            return None
        r = dict(row)
        if max_age is not None:
            cached_at_str = r.get("cached_at") or r.get("created_at")
            if cached_at_str:
                try:
                    cached_at = datetime.fromisoformat(cached_at_str)
                    if cached_at.tzinfo is None:  # SQLite datetime('now') is UTC
                        cached_at = cached_at.replace(tzinfo=timezone.utc)
                    age = (datetime.now(timezone.utc) - cached_at).total_seconds()
                    if age > max_age:
                        return None
                except ValueError:
                    pass  # unparseable timestamp — treat as fresh
        r["insights"] = json.loads(r["insights_json"] or "[]")
        r["sources"] = json.loads(r["sources_json"] or "[]")
        return r

    # -------------------------------------------------------------------------
    # Pipelines
    # -------------------------------------------------------------------------

    def save_pipeline(self, task_id: str, pipeline_type: str, stages_json: str) -> int:
        cur = self._execute(
            "INSERT INTO pipelines (task_id, pipeline_type, stages_json, created_at) "
            "VALUES (?, ?, ?, ?)",
            (task_id, pipeline_type, stages_json, _now()),
        )
        self._commit()
        return cur.lastrowid

    def get_pipeline(self, task_id: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM pipelines WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is None:
            return None
        p = dict(row)
        p["stages"] = json.loads(p["stages_json"])
        return p

    # -------------------------------------------------------------------------
    # Comparisons
    # -------------------------------------------------------------------------

    def save_comparison(self, base_task_id: str, ref_task_id: str,
                        pipeline_type: str, comparison: dict) -> int:
        cur = self._execute(
            "INSERT INTO comparisons "
            "(base_task_id, ref_task_id, pipeline_type, comparison_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (base_task_id, ref_task_id, pipeline_type, json.dumps(comparison), _now()),
        )
        self._commit()
        return cur.lastrowid

    def get_comparison(self, base_task_id: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM comparisons WHERE base_task_id = ? ORDER BY id DESC LIMIT 1",
            (base_task_id,),
        ).fetchone()
        if row is None:
            return None
        r = dict(row)
        r["comparison"] = json.loads(r["comparison_json"] or "{}")
        return r

    # -------------------------------------------------------------------------
    # Audit Log
    # -------------------------------------------------------------------------

    def log_capability_use(self, task_id: str, agent_type: str, action: str,
                           detail: str = "", violation: bool = False) -> int:
        cur = self._execute(
            "INSERT INTO audit_log (task_id, agent_type, action, detail, violation, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, agent_type, action, detail, int(violation), _now()),
        )
        self._commit()
        return cur.lastrowid

    def get_violation_stats(self, since_days: int = 30) -> list:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=since_days)).isoformat()
        rows = self._execute(
            "SELECT agent_type, action, COUNT(*) AS total, "
            "SUM(violation) AS violations "
            "FROM audit_log WHERE created_at >= ? "
            "GROUP BY agent_type, action ORDER BY violations DESC",
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_approval_rate_by_rule(self, since_days: int = 30) -> list:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=since_days)).isoformat()
        rows = self._execute(
            "SELECT rr.rule_id, rr.pattern, rr.description, "
            "COUNT(a.id) AS trigger_count, "
            "SUM(CASE WHEN a.status = 'approved' THEN 1 ELSE 0 END) AS approved_count "
            "FROM risk_rules rr "
            "LEFT JOIN approvals a ON a.description LIKE '%' || rr.description || '%' "
            "AND a.created_at >= ? "
            "WHERE rr.enabled = 1 "
            "GROUP BY rr.rule_id HAVING trigger_count > 0 "
            "ORDER BY trigger_count DESC",
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    def disable_risk_rule(self, rule_id: int):
        self._execute(
            "UPDATE risk_rules SET enabled = 0 WHERE rule_id = ?", (rule_id,)
        )
        self._commit()

    # -------------------------------------------------------------------------
    # Memories
    # -------------------------------------------------------------------------

    def store_memory(self, memory_type: str, category: str, content: str,
                     tags: list, source_task_id: str = "",
                     relevance_score: float = 0.0, repo: str | None = None) -> int:
        now = _now()
        cur = self._execute(
            "INSERT INTO memories "
            "(memory_type, category, content, tags_json, source_task_id, "
            "relevance_score, repo, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (memory_type, category, content, json.dumps(tags),
             source_task_id or None, relevance_score, repo, now, now),
        )
        self._commit()
        return cur.lastrowid

    def query_memories(self, keywords: list, memory_type: str = None,
                       category: str = None, limit: int = 10,
                       min_score: float = 0.0, repo: str | None = None) -> list:
        """With *repo*, only memories about that project or about none in particular."""
        from config import MEMORY_DECAY_LAMBDA, MEMORY_QUERY_FETCH_MULTIPLIER

        conditions = []
        params = []

        if keywords:
            keyword_clauses = " OR ".join("content LIKE ?" for _ in keywords)
            conditions.append(f"({keyword_clauses})")
            params.extend(f"%{kw}%" for kw in keywords)

        if memory_type:
            conditions.append("memory_type = ?")
            params.append(memory_type)

        if category:
            conditions.append("category = ?")
            params.append(category)

        if repo is not None:
            conditions.append("(repo IS NULL OR repo = ?)")
            params.append(repo)

        if min_score > 0.0:
            conditions.append("relevance_score >= ?")
            params.append(min_score)

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        fetch_limit = limit * MEMORY_QUERY_FETCH_MULTIPLIER
        params.append(fetch_limit)

        rows = self._execute(
            f"SELECT * FROM memories {where} "
            "ORDER BY relevance_score DESC, access_count DESC LIMIT ?",
            params,
        ).fetchall()

        result = [dict(r) for r in rows]

        # Apply temporal decay: effective_score = relevance_score * exp(-lambda * age_days)
        now = datetime.now(timezone.utc)
        for r in result:
            try:
                created = datetime.fromisoformat(r["created_at"])
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                age_days = (now - created).total_seconds() / 86400.0
                r["effective_score"] = r["relevance_score"] * math.exp(
                    -MEMORY_DECAY_LAMBDA * age_days
                )
            except Exception:
                r["effective_score"] = r["relevance_score"]

        result.sort(key=lambda r: (-r["effective_score"], -r["access_count"]))
        result = result[:limit]

        if result:
            ids = ",".join("?" * len(result))
            row_ids = [r["id"] for r in result]
            self._execute(
                f"UPDATE memories SET access_count = access_count + 1 "
                f"WHERE id IN ({ids})",
                row_ids,
            )
            self._commit()

        return result

    def get_memories_by_task(self, task_id: str) -> list:
        rows = self._execute(
            "SELECT * FROM memories WHERE source_task_id = ? ORDER BY id",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_memory_count(self) -> int:
        row = self._execute("SELECT COUNT(*) AS cnt FROM memories").fetchone()
        return row["cnt"] if row else 0

    # -------------------------------------------------------------------------
    # Memory access tracking & relevance
    # -------------------------------------------------------------------------

    def log_memory_access(self, memory_id: int, task_id: str,
                          agent_type: str) -> int:
        cur = self._execute(
            "INSERT INTO memory_access_log "
            "(memory_id, task_id, agent_type, created_at) VALUES (?, ?, ?, ?)",
            (memory_id, task_id, agent_type, _now()),
        )
        self._commit()
        return cur.lastrowid

    def get_memories_accessed_for_task(self, task_id: str) -> list:
        rows = self._execute(
            "SELECT DISTINCT memory_id FROM memory_access_log WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        return [r["memory_id"] for r in rows]

    def update_memory_relevance(self, memory_id: int, delta: float):
        self._execute(
            "UPDATE memories "
            "SET relevance_score = MAX(0.0, MIN(1.0, relevance_score + ?)), "
            "    updated_at = ? "
            "WHERE id = ?",
            (delta, _now(), memory_id),
        )
        self._commit()

    # -------------------------------------------------------------------------
    # Reflection batch-fetch helpers
    # -------------------------------------------------------------------------

    def get_builds_for_task(self, task_id: str) -> list:
        rows = self._execute(
            "SELECT * FROM builds WHERE task_id = ? ORDER BY id",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_reviews_for_task(self, task_id: str) -> list:
        rows = self._execute(
            "SELECT * FROM reviews WHERE task_id = ? ORDER BY id",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_qa_reports_for_task(self, task_id: str) -> list:
        rows = self._execute(
            "SELECT * FROM qa_reports WHERE task_id = ? ORDER BY id",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------------------------
    # Scheduled tasks
    # -------------------------------------------------------------------------

    def create_schedule(self, schedule_id: str, description: str,
                        schedule_type: str, task_template: dict,
                        cron_expression: str = None, run_at: str = None,
                        interval_seconds: int = None,
                        max_runs: int = None) -> dict:
        from utils.cron import next_cron_time, to_utc
        now = _now()
        now_dt = datetime.now(timezone.utc)

        if schedule_type == "once":
            if not run_at:
                raise ValueError("A one-time schedule needs run_at")
            next_run = to_utc(run_at)
        elif schedule_type == "delayed":
            secs = interval_seconds or 0
            next_run = (now_dt + timedelta(seconds=secs)).isoformat()
        elif schedule_type == "recurring":
            if cron_expression:
                next_run = next_cron_time(cron_expression).isoformat()
            elif interval_seconds:
                next_run = (now_dt + timedelta(seconds=interval_seconds)).isoformat()
            else:
                raise ValueError("A recurring schedule needs a cron expression or an interval")
        else:
            raise ValueError(f"Unknown schedule type: {schedule_type!r}")

        # A deleted or finished schedule keeps its row; its id may be used again.
        self._execute("DELETE FROM scheduled_tasks WHERE schedule_id = ? AND enabled = 0",
                      (schedule_id,))
        self._execute(
            "INSERT INTO scheduled_tasks "
            "(schedule_id, description, schedule_type, cron_expression, run_at, "
            "interval_seconds, task_template, max_runs, next_run_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (schedule_id, description, schedule_type, cron_expression, run_at,
             interval_seconds, json.dumps(task_template), max_runs,
             next_run, now, now),
        )
        self._commit()
        return self.get_schedule(schedule_id)

    def get_due_schedules(self) -> list:
        now = _now()
        rows = self._execute(
            "SELECT * FROM scheduled_tasks WHERE enabled = 1 AND next_run_at <= ?",
            (now,),
        ).fetchall()
        return [dict(r) for r in rows]

    def update_schedule_after_run(self, schedule_id: str,
                                  next_run_at: str = None):
        now = _now()
        self._execute(
            "UPDATE scheduled_tasks SET last_run_at = ?, run_count = run_count + 1, "
            "next_run_at = ?, updated_at = ? WHERE schedule_id = ?",
            (now, next_run_at, now, schedule_id),
        )
        # Disable if max_runs reached, or if it was the only run
        row = self._execute(
            "SELECT run_count, max_runs FROM scheduled_tasks WHERE schedule_id = ?",
            (schedule_id,),
        ).fetchone()
        if row and (next_run_at is None or (
                row["max_runs"] is not None and row["run_count"] >= row["max_runs"])):
            self._execute(
                "UPDATE scheduled_tasks SET enabled = 0, updated_at = ? "
                "WHERE schedule_id = ?",
                (now, schedule_id),
            )
        self._commit()

    def get_schedule(self, schedule_id: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM scheduled_tasks WHERE schedule_id = ?",
            (schedule_id,),
        ).fetchone()
        return dict(row) if row else None

    def delete_schedule(self, schedule_id: str):
        # Keep the row: the schedule's file may still be in tasks/, and must not
        # create it again.
        self._execute(
            "UPDATE scheduled_tasks SET enabled = 0, updated_at = ? WHERE schedule_id = ?",
            (_now(), schedule_id),
        )
        self._commit()

    def list_schedules(self, enabled_only: bool = True) -> list:
        if enabled_only:
            rows = self._execute(
                "SELECT * FROM scheduled_tasks WHERE enabled = 1 ORDER BY next_run_at"
            ).fetchall()
        else:
            rows = self._execute(
                "SELECT * FROM scheduled_tasks ORDER BY next_run_at"
            ).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------------------------
    # Risk Rules
    # -------------------------------------------------------------------------

    def get_risk_rules(self) -> list:
        rows = self._execute(
            "SELECT * FROM risk_rules WHERE enabled = 1 ORDER BY rule_id"
        ).fetchall()
        return [dict(r) for r in rows]

    def add_risk_rule(self, condition_type: str, pattern: str,
                      description: str, created_by: str = "system") -> int:
        cur = self._execute(
            "INSERT INTO risk_rules (condition_type, pattern, description, created_by) "
            "VALUES (?, ?, ?, ?)",
            (condition_type, pattern, description, created_by),
        )
        self._commit()
        return cur.lastrowid

    def risk_rule_patterns(self) -> set:
        """Every stored pattern, enabled or not (so seeding never re-adds a
        default rule the user disabled)."""
        rows = self._execute("SELECT pattern FROM risk_rules").fetchall()
        return {r["pattern"] for r in rows}

    # -------------------------------------------------------------------------
    # Workspace Files
    # -------------------------------------------------------------------------

    def record_workspace_file(self, task_id: str, file_path: str,
                              created_by_agent: bool):
        import os as _os
        self._execute(
            "INSERT OR IGNORE INTO workspace_files (task_id, file_path, created_by_agent) "
            "VALUES (?, ?, ?)",
            (task_id, _os.path.normpath(file_path), int(created_by_agent)),
        )
        self._commit()

    def file_is_preexisting(self, task_id: str, file_path: str) -> bool:
        import os as _os
        row = self._execute(
            "SELECT created_by_agent FROM workspace_files "
            "WHERE task_id = ? AND file_path = ?",
            (task_id, _os.path.normpath(file_path)),
        ).fetchone()
        if row is None:
            return False
        return row["created_by_agent"] == 0

    def get_preexisting_files(self, task_id: str) -> set:
        rows = self._execute(
            "SELECT file_path FROM workspace_files "
            "WHERE task_id = ? AND created_by_agent = 0",
            (task_id,),
        ).fetchall()
        return {r["file_path"] for r in rows}

    # -------------------------------------------------------------------------
    # Recon Cache
    # -------------------------------------------------------------------------

    def store_recon_cache(self, task_id: str, commit_sha: str, recon: dict) -> None:
        self._execute(
            "INSERT OR REPLACE INTO recon_cache (task_id, commit_sha, recon_json) "
            "VALUES (?, ?, ?)",
            (task_id, commit_sha, json.dumps(recon)),
        )
        self._commit()

    def load_recon_cache(self, task_id: str, commit_sha: str) -> Optional[dict]:
        row = self._execute(
            "SELECT recon_json FROM recon_cache WHERE task_id = ? AND commit_sha = ?",
            (task_id, commit_sha),
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["recon_json"])

    # -------------------------------------------------------------------------
    # Conversations
    # -------------------------------------------------------------------------

    def add_conversation_message(self, session_id: str, role: str, content: str,
                                  task_id: str = None, metadata: dict = None) -> int:
        cur = self._execute(
            "INSERT INTO conversations "
            "(session_id, role, content, task_id, metadata_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, role, content, task_id,
             json.dumps(metadata) if metadata else None, _now()),
        )
        self._commit()
        return cur.lastrowid

    def get_conversation_history(self, session_id: str, limit: int = 50) -> list:
        rows = self._execute(
            "SELECT * FROM conversations WHERE session_id = ? "
            "ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        result = [dict(r) for r in rows]
        result.reverse()
        for r in result:
            if r.get("metadata_json"):
                try:
                    r["metadata"] = json.loads(r["metadata_json"])
                except Exception:
                    r["metadata"] = {}
        return result

    def list_sessions(self) -> list:
        rows = self._execute(
            "SELECT DISTINCT session_id, MAX(created_at) AS last_at "
            "FROM conversations GROUP BY session_id ORDER BY last_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------------------------
    # Approvals
    # -------------------------------------------------------------------------

    def create_approval(self, task_id: str, agent: str, action_type: str,
                        description: str, payload: dict = None) -> int:
        cur = self._execute(
            "INSERT INTO approvals "
            "(task_id, agent, action_type, description, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, agent, action_type, description,
             json.dumps(payload) if payload else None, _now()),
        )
        self._commit()
        return cur.lastrowid

    def get_approval(self, approval_id: int) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM approvals WHERE id = ?", (approval_id,)
        ).fetchone()
        if row is None:
            return None
        r = dict(row)
        if r.get("payload_json"):
            try:
                r["payload"] = json.loads(r["payload_json"])
            except Exception:
                r["payload"] = {}
        return r

    def update_approval_status(self, approval_id: int, status: str):
        self._execute(
            "UPDATE approvals SET status = ?, responded_at = ? WHERE id = ?",
            (status, _now(), approval_id),
        )
        self._commit()

    def get_pending_approvals(self) -> list:
        rows = self._execute(
            "SELECT * FROM approvals WHERE status = 'pending' AND action_type != 'clarification' ORDER BY created_at"
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            if d.get("payload_json"):
                try:
                    d["payload"] = json.loads(d["payload_json"])
                except Exception:
                    d["payload"] = {}
            result.append(d)
        return result

    def expire_stale_approvals(self) -> int:
        """Mark approvals left pending by a previous run as expired.

        The stage waiting on an approval lives in memory; after a restart
        nothing waits any more, so an Approve click would do nothing.
        Clarifications are kept: escalated tasks resume from the DB.
        """
        cur = self._execute(
            "UPDATE approvals SET status = 'expired', responded_at = ? "
            "WHERE status = 'pending' AND action_type != 'clarification'",
            (_now(),),
        )
        self._commit()
        return cur.rowcount

    def save_clarification_answer(self, approval_id: int, answer: str) -> None:
        self._execute(
            "UPDATE approvals SET answer = ? WHERE id = ?", (answer, approval_id)
        )
        self._commit()

    def get_pending_clarifications(self) -> list:
        rows = self._execute(
            "SELECT * FROM approvals WHERE action_type = 'clarification' AND status = 'pending' ORDER BY created_at"
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            if d.get("payload_json"):
                try:
                    d["payload"] = json.loads(d["payload_json"])
                except Exception:
                    d["payload"] = {}
            result.append(d)
        return result

    # -------------------------------------------------------------------------
    # Task steering inbox
    # -------------------------------------------------------------------------

    _VALID_INBOX_KINDS = ("note", "context", "cancel")
    _VALID_INBOX_SOURCES = ("user", "chat_agent", "decider")

    def add_inbox_message(self, task_id: str, kind: str, content: str,
                          source: str = "user", priority: int = 0) -> int:
        if kind not in self._VALID_INBOX_KINDS:
            raise ValueError(
                f"inbox kind must be one of {self._VALID_INBOX_KINDS}, got {kind!r}"
            )
        if source not in self._VALID_INBOX_SOURCES:
            raise ValueError(
                f"inbox source must be one of {self._VALID_INBOX_SOURCES}, got {source!r}"
            )
        cur = self._execute(
            "INSERT INTO task_inbox "
            "(task_id, kind, content, source, priority, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, kind, content, source, int(priority), _now()),
        )
        self._commit()
        return cur.lastrowid

    def drain_inbox(self, task_id: str, stage_idx: int, agent: str) -> list[dict]:
        """Atomically consume all pending inbox messages for a task.

        Returns the messages (in priority DESC, id ASC order) and marks them
        consumed in the same transaction. Idempotent on repeated calls — a
        drained row stays drained.
        """
        with self.transact():
            rows = self._execute(
                "SELECT * FROM task_inbox "
                "WHERE task_id = ? AND consumed_at IS NULL "
                "ORDER BY priority DESC, id ASC",
                (task_id,),
            ).fetchall()
            if not rows:
                return []
            ids = [r["id"] for r in rows]
            placeholders = ",".join("?" * len(ids))
            self._execute(
                f"UPDATE task_inbox "
                f"SET consumed_at = ?, consumed_by_stage = ?, consumed_by_agent = ? "
                f"WHERE id IN ({placeholders})",
                (_now(), int(stage_idx), agent, *ids),
            )
            return [dict(r) for r in rows]

    def peek_cancel(self, task_id: str) -> bool:
        """True if a pending (unconsumed) 'cancel' message exists for the task."""
        row = self._execute(
            "SELECT 1 FROM task_inbox "
            "WHERE task_id = ? AND kind = 'cancel' AND consumed_at IS NULL LIMIT 1",
            (task_id,),
        ).fetchone()
        return row is not None

    def list_pending_inbox(self, task_id: str) -> list[dict]:
        """List unconsumed inbox messages without draining them (UI rehydrate)."""
        rows = self._execute(
            "SELECT * FROM task_inbox "
            "WHERE task_id = ? AND consumed_at IS NULL "
            "ORDER BY priority DESC, id ASC",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_recent_inbox(self, task_id: str, limit: int = 50) -> list[dict]:
        """List recent inbox messages (consumed or not) for UI thread display."""
        rows = self._execute(
            "SELECT * FROM task_inbox WHERE task_id = ? "
            "ORDER BY id DESC LIMIT ?",
            (task_id, int(limit)),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    # -------------------------------------------------------------------------
    # Approval Policies
    # -------------------------------------------------------------------------

    def get_approval_policy(self, action_type: str, agent: str, command: str) -> str:
        """Return the policy string for the best-matching row, or 'require_human'."""
        rows = self._execute(
            "SELECT policy, priority FROM approval_policies "
            "WHERE enabled = 1 "
            "  AND (action_type IS NULL OR action_type = ?) "
            "  AND (agent_pattern IS NULL OR ? LIKE agent_pattern) "
            "  AND (command_pattern IS NULL OR ? LIKE command_pattern) "
            "ORDER BY priority DESC LIMIT 1",
            (action_type, agent, command),
        ).fetchone()
        if rows is None:
            return "require_human"
        return rows["policy"]

    def upsert_approval_policy(self, action_type: str = None, agent_pattern: str = None,
                               command_pattern: str = None, policy: str = "require_human",
                               priority: int = 0, description: str = None) -> int:
        cur = self._execute(
            "INSERT INTO approval_policies "
            "(action_type, agent_pattern, command_pattern, policy, priority, description) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (action_type, agent_pattern, command_pattern, policy, priority, description),
        )
        self._commit()
        return cur.lastrowid

    # -------------------------------------------------------------------------
    # User Feeds
    # -------------------------------------------------------------------------

    def add_feed(self, feed_url: str, label: str = None, category: str = "general") -> int:
        cur = self._execute(
            "INSERT OR IGNORE INTO user_feeds (feed_url, label, category, created_at) "
            "VALUES (?, ?, ?, ?)",
            (feed_url, label, category, _now()),
        )
        self._commit()
        return cur.lastrowid

    def get_feeds(self, enabled_only: bool = True) -> list:
        if enabled_only:
            rows = self._execute(
                "SELECT * FROM user_feeds WHERE enabled = 1 ORDER BY id"
            ).fetchall()
        else:
            rows = self._execute(
                "SELECT * FROM user_feeds ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]

    def disable_feed(self, feed_url: str):
        self._execute(
            "UPDATE user_feeds SET enabled = 0 WHERE feed_url = ?", (feed_url,)
        )
        self._commit()

    # -------------------------------------------------------------------------
    # Tasks — time-window query (for synthesis)
    # -------------------------------------------------------------------------

    def get_tasks_since(self, hours: int = 24) -> list:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        rows = self._execute(
            "SELECT * FROM tasks WHERE updated_at >= ? ORDER BY updated_at DESC",
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------------------------
    # Briefings
    # -------------------------------------------------------------------------

    def save_briefing(self, briefing_id: str, sections: list, summary: str) -> str:
        self._execute(
            "INSERT INTO briefings (id, sections_json, summary, created_at) VALUES (?, ?, ?, ?)",
            (briefing_id, json.dumps(sections), summary, _now()),
        )
        self._commit()
        return briefing_id

    def get_briefing(self, briefing_id: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM briefings WHERE id = ?", (briefing_id,)
        ).fetchone()
        if row is None:
            return None
        b = dict(row)
        b["sections"] = json.loads(b["sections_json"])
        return b

    # -------------------------------------------------------------------------
    # Knowledge — documents
    # -------------------------------------------------------------------------

    def create_knowledge_document(self, doc_id: str, title: str, source_type: str,
                                   source_path: str, content_hash: str,
                                   metadata: dict = None) -> dict:
        self._execute(
            "INSERT INTO knowledge_documents "
            "(id, title, source_type, source_path, content_hash, metadata_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (doc_id, title, source_type, source_path, content_hash,
             json.dumps(metadata or {}), _now()),
        )
        self._commit()
        return self.get_knowledge_document(doc_id)

    def get_knowledge_document(self, doc_id: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM knowledge_documents WHERE id = ?", (doc_id,)
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["metadata"] = json.loads(d.get("metadata_json") or "{}")
        return d

    def find_knowledge_document_by_hash(self, content_hash: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM knowledge_documents WHERE content_hash = ?", (content_hash,)
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["metadata"] = json.loads(d.get("metadata_json") or "{}")
        return d

    def list_knowledge_documents(self) -> list:
        rows = self._execute(
            "SELECT * FROM knowledge_documents ORDER BY created_at DESC"
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["metadata"] = json.loads(d.get("metadata_json") or "{}")
            result.append(d)
        return result

    def delete_knowledge_document(self, doc_id: str):
        self._execute("DELETE FROM knowledge_documents WHERE id = ?", (doc_id,))
        self._commit()

    # -------------------------------------------------------------------------
    # Knowledge — chunks
    # -------------------------------------------------------------------------

    def create_knowledge_chunk(self, chunk_id: str, doc_id: str, content: str,
                                embedding: list, chunk_index: int,
                                token_count: int = 0):
        self._execute(
            "INSERT INTO knowledge_chunks "
            "(id, doc_id, content, embedding_json, chunk_index, token_count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (chunk_id, doc_id, content, json.dumps(embedding), chunk_index, token_count),
        )
        self._commit()

    def get_all_knowledge_chunks(self) -> list:
        """Return all chunks with embeddings for similarity search."""
        rows = self._execute(
            "SELECT id, doc_id, content, embedding_json, chunk_index FROM knowledge_chunks"
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["embedding"] = json.loads(d.pop("embedding_json"))
            result.append(d)
        return result

    def get_chunks_for_document(self, doc_id: str) -> list:
        rows = self._execute(
            "SELECT id, doc_id, content, chunk_index FROM knowledge_chunks "
            "WHERE doc_id = ? ORDER BY chunk_index",
            (doc_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------------------------
    # Monitors
    # -------------------------------------------------------------------------

    def create_monitor(self, monitor_id: str, name: str, source_type: str,
                       config: dict, condition_prompt: str = "",
                       check_interval_seconds: int = 3600) -> dict:
        self._execute(
            "INSERT INTO monitors "
            "(id, name, source_type, config_json, condition_prompt, "
            "check_interval_seconds, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (monitor_id, name, source_type, json.dumps(config),
             condition_prompt, check_interval_seconds, _now()),
        )
        self._commit()
        return self.get_monitor(monitor_id)

    def get_monitor(self, monitor_id: str) -> Optional[dict]:
        row = self._execute(
            "SELECT * FROM monitors WHERE id = ?", (monitor_id,)
        ).fetchone()
        if row is None:
            return None
        m = dict(row)
        m["config"] = json.loads(m.get("config_json") or "{}")
        if m.get("last_state_json"):
            try:
                m["last_state"] = json.loads(m["last_state_json"])
            except Exception:
                m["last_state"] = None
        return m

    def ensure_system_monitor(self) -> None:
        """Idempotently create the reserved monitor row that self-monitor alerts
        hang off. ``enabled=0`` so the MonitorAgent's due-sweep never picks it up
        (``get_due_monitors`` filters ``enabled = 1``)."""
        from config import SELF_MONITOR_ID
        self._execute(
            "INSERT OR IGNORE INTO monitors "
            "(id, name, source_type, config_json, condition_prompt, "
            " check_interval_seconds, enabled, created_at) "
            "VALUES (?, ?, ?, '{}', '', 0, 0, ?)",
            (SELF_MONITOR_ID, "System Health", "self", _now()),
        )
        self._commit()

    def get_recent_terminal_tasks(self, limit: int = 20) -> list:
        """Most-recently-finished tasks (any terminal status), newest first.

        Used by the self-monitor to score a rolling success rate over a bounded
        window rather than a time window, so low task volume doesn't produce a
        noisy denominator. Reflection uses it too, so it returns whole rows
        (description, errors), not just the status.
        """
        placeholders = ",".join("?" * len(TERMINAL_STATUSES))
        rows = self._execute(
            f"SELECT * FROM tasks "
            f"WHERE status IN ({placeholders}) "
            f"ORDER BY updated_at DESC LIMIT ?",
            (*tuple(TERMINAL_STATUSES), limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def has_open_self_alert(self, kind: str) -> bool:
        """True if an unseen self-alert of this ``kind`` is already outstanding.

        Self-alert content is prefixed with ``[kind]`` so we can dedupe without a
        schema change — avoids re-firing the same degradation every sweep until
        the operator acknowledges it (marks it seen).
        """
        from config import SELF_MONITOR_ID
        row = self._execute(
            "SELECT 1 FROM monitor_alerts "
            "WHERE monitor_id = ? AND seen_at IS NULL AND content LIKE ? LIMIT 1",
            (SELF_MONITOR_ID, f"[{kind}]%"),
        ).fetchone()
        return row is not None

    def list_monitors(self, enabled_only: bool = False) -> list:
        if enabled_only:
            rows = self._execute(
                "SELECT * FROM monitors WHERE enabled = 1 ORDER BY created_at"
            ).fetchall()
        else:
            rows = self._execute(
                "SELECT * FROM monitors ORDER BY created_at"
            ).fetchall()
        result = []
        for r in rows:
            m = dict(r)
            m["config"] = json.loads(m.get("config_json") or "{}")
            result.append(m)
        return result

    def get_due_monitors(self) -> list:
        now = _now()
        rows = self._execute(
            "SELECT * FROM monitors WHERE enabled = 1 AND "
            "(last_checked_at IS NULL OR "
            " datetime(last_checked_at, '+' || check_interval_seconds || ' seconds') "
            "   <= datetime(?))",
            (now,),
        ).fetchall()
        result = []
        for r in rows:
            m = dict(r)
            m["config"] = json.loads(m.get("config_json") or "{}")
            if m.get("last_state_json"):
                try:
                    m["last_state"] = json.loads(m["last_state_json"])
                except Exception:
                    m["last_state"] = None
            else:
                m["last_state"] = None
            result.append(m)
        return result

    def update_monitor_state(self, monitor_id: str, last_state: dict):
        self._execute(
            "UPDATE monitors SET last_checked_at = ?, last_state_json = ? WHERE id = ?",
            (_now(), json.dumps(last_state), monitor_id),
        )
        self._commit()

    def disable_monitor(self, monitor_id: str):
        self._execute(
            "UPDATE monitors SET enabled = 0 WHERE id = ?", (monitor_id,)
        )
        self._commit()

    # -------------------------------------------------------------------------
    # Monitor alerts
    # -------------------------------------------------------------------------

    def create_monitor_alert(self, alert_id: str, monitor_id: str, content: str,
                              severity: str = "info") -> dict:
        fired_at = _now()
        self._execute(
            "INSERT INTO monitor_alerts (id, monitor_id, content, severity, fired_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (alert_id, monitor_id, content, severity, fired_at),
        )
        self._commit()
        return {"id": alert_id, "monitor_id": monitor_id, "content": content,
                "severity": severity, "fired_at": fired_at, "seen_at": None}

    def get_unseen_alerts(self, limit: int = 50) -> list:
        rows = self._execute(
            "SELECT a.*, m.name AS monitor_name FROM monitor_alerts a "
            "JOIN monitors m ON m.id = a.monitor_id "
            "WHERE a.seen_at IS NULL ORDER BY a.fired_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_alerts_seen(self, alert_ids: list, briefing_id: str = None):
        if not alert_ids:
            return
        now = _now()
        placeholders = ",".join("?" * len(alert_ids))
        params = [now]
        if briefing_id:
            params.append(briefing_id)
        params.extend(alert_ids)
        self._execute(
            f"UPDATE monitor_alerts SET seen_at = ?"
            f"{', briefing_id = ?' if briefing_id else ''} "
            f"WHERE id IN ({placeholders})",
            params,
        )
        self._commit()

    def list_alerts(self, monitor_id: str = None, unseen_only: bool = False,
                    limit: int = 50) -> list:
        conditions = []
        params = []
        if monitor_id:
            conditions.append("a.monitor_id = ?")
            params.append(monitor_id)
        if unseen_only:
            conditions.append("a.seen_at IS NULL")
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)
        rows = self._execute(
            f"SELECT a.*, m.name AS monitor_name FROM monitor_alerts a "
            f"JOIN monitors m ON m.id = a.monitor_id "
            f"{where} ORDER BY a.fired_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]
