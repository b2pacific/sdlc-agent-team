from __future__ import annotations
import logging
import os

from config import WORKSPACE_DIR
from utils.result_types import CodingResult
from utils.workspace import resolve_task_workspace, pick_branch_name
from utils.workspace_tools import WorkspaceToolRunner
from utils.tool_runner import tool_runner
from agents.coding.llm import run_coding_loop
from agents.coding.git_manager import (
    commit_changes,
    capture_repo_state,
    create_agent_branch,
    ensure_workspace_repo,
    has_commit,
    merge_workspace,
    stash_preexisting_changes,
    unresolved_clashes,
)

logger = logging.getLogger(__name__)


class CodingAgent:
    def __init__(self, db=None):
        self._db = db

    def run(
        self,
        task: dict,
        context=None,
        previous_error: str | None = None,
        retry_count: int = 0,
        max_retries: int = 3,
        db=None,
        error_history: list | None = None,
    ) -> CodingResult:
        if db is not None:
            self._db = db

        task_id = task["task_id"]
        logger.info(f"CodingAgent starting {task_id} (retry={retry_count})")

        warnings: list[str] = []

        workspace, is_external = resolve_task_workspace(task)
        if not is_external:
            os.makedirs(workspace, exist_ok=True)
            # Give the workspace its own repo so commits land here, never in
            # the orchestrator's checkout that contains it.
            baseline = ensure_workspace_repo(workspace)
            # Unknown commit: a new workspace, or one wiped after a failed attempt.
            start = task.get("original_commit")
            if baseline and not (start and has_commit(workspace, start)):
                try:
                    self._merge_dependencies(task, workspace, warnings)
                except (RuntimeError, OSError) as e:
                    logger.error(f"{task_id}: {e}")
                    return CodingResult(success=False, error=str(e), warnings=warnings)
                task["original_commit"] = capture_repo_state(workspace)[1]
                if self._db:
                    self._db.update_task_fields(task_id, original_commit=task["original_commit"])
        else:
            try:
                self._ensure_agent_branch(task, workspace, warnings)
            except RuntimeError as e:
                logger.error(f"{task_id}: aborting before branch creation: {e}")
                return CodingResult(success=False, error=str(e), warnings=warnings)

        runner = WorkspaceToolRunner(workspace, base_runner=tool_runner)

        # The loop's resolver decides success from parse + workspace state.
        # Infrastructure exceptions propagate up so the executor classifier
        # routes them; every other failure shape is returned as a
        # CodingResult(success=False, ...).
        raw = run_coding_loop(
            task=task,
            workspace_path=workspace,
            runner=runner,
            previous_error=previous_error,
            error_history=error_history,
            retry_count=retry_count,
            max_retries=max_retries,
        )

        success = raw.get("success", False)
        if success:
            clashes = unresolved_clashes(workspace)
            if clashes:
                return CodingResult(
                    success=False,
                    summary="Merge conflicts were left unresolved.",
                    completed_steps=raw.get("completed_steps", []),
                    error="UNRESOLVED CONFLICTS: keep what both sides need and remove the "
                          "<<<<<<< / ======= / >>>>>>> markers in: " + ", ".join(clashes),
                    warnings=warnings + (raw.get("warnings", []) or []),
                )
            from utils.build_check import run_build_check
            passed, compile_out = run_build_check(
                workspace,
                original_commit=task.get("original_commit"),
            )
            if not passed:
                logger.warning(
                    f"{task_id}: compile gate failed — blocking commit\n{compile_out[:500]}"
                )
                return CodingResult(
                    success=False,
                    summary="Compile check failed after coding loop.",
                    completed_steps=raw.get("completed_steps", []),
                    error="COMPILE GATE FAILED — fix these errors before retrying:\n"
                          + compile_out[:2000],
                    warnings=warnings + (raw.get("warnings", []) or []),
                )

        if success:
            try:
                commit_changes(task_id, workspace, branch_name=task.get("agent_branch"),
                               task_description=task.get("description", ""),
                               message=raw.get("commit_message", ""))
            except Exception as e:
                logger.warning(f"{task_id}: commit failed (non-fatal): {e}")
                warnings.append(f"git commit failed: {e}")

        return CodingResult(
            success=success,
            summary=raw.get("summary", ""),
            completed_steps=raw.get("completed_steps", []),
            error=raw.get("error", ""),
            warnings=warnings + (raw.get("warnings", []) or []),
        )

    def _ensure_agent_branch(self, task: dict, workspace: str, warnings: list[str]):
        if task.get("agent_branch"):
            return

        original_branch, original_commit = capture_repo_state(workspace)
        if original_commit is None:
            logger.warning(
                f"{task['task_id']}: could not capture HEAD; proceeding without agent branch"
            )
            return

        stash_msg = stash_preexisting_changes(workspace, task["task_id"])
        if stash_msg:
            warnings.append(stash_msg)

        base_name = pick_branch_name(task.get("description", ""), task["task_id"])
        try:
            agent_branch = create_agent_branch(workspace, base_name)
        except Exception as e:
            logger.error(f"{task['task_id']}: failed to create agent branch: {e}")
            return

        if self._db:
            self._db.update_task_fields(
                task["task_id"],
                original_branch=original_branch,
                original_commit=original_commit,
                agent_branch=agent_branch,
            )
        task["original_branch"] = original_branch
        task["original_commit"] = original_commit
        task["agent_branch"] = agent_branch

    def _merge_dependencies(self, task: dict, workspace: str, warnings: list[str]):
        """Bring in the finished work of the tasks this one depends on, and leave a
        note for the prompt (``task["handoff_note"]``)."""
        lines, clashes = [], []
        for i, dep_id in enumerate(self._db.get_dependencies(task["task_id"]) if self._db else []):
            dep = self._db.get_task(dep_id) or {"task_id": dep_id}
            source, is_external = resolve_task_workspace(dep)
            if is_external:
                warnings.append(f"The work of {dep_id} is in {source} and was not copied here.")
                continue
            if not os.path.isdir(source):  # e.g. research: no files
                continue
            clashes += merge_workspace(source, workspace, i, dep_id)
            lines.append(f"- {dep_id}: {(dep.get('description') or '')[:200]}")
            logger.info(f"{task['task_id']}: merged the work of {dep_id}")
        if lines:
            task["handoff_note"] = (
                "\nFINISHED WORK ALREADY IN THIS WORKSPACE (build on it, don't redo it):\n"
                + "\n".join(lines))
        if clashes:
            task["handoff_note"] += (
                "\nThese files were changed differently by more than one of them. Resolve them "
                "first: keep what each side needs and remove any <<<<<<< / ======= / >>>>>>> "
                "markers: " + ", ".join(dict.fromkeys(clashes)))
