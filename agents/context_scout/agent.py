from __future__ import annotations
import logging
import os

from config import BASE_DIR, CONTEXT_SCOUT_MAX_TURNS
from utils.result_types import ContextBundle, LocatedRepo
from utils.tool_runner import ToolRunner
from utils.capabilities import CAPABILITY_MATRIX
from utils.llm_client import run_with_tools
from utils.llm_parsing import parse_llm_json
from utils.model_router import model_for
from agents.context_scout.llm import SCOUT_SYSTEM_PROMPT

logger = logging.getLogger(__name__)


class ContextScoutAgent:
    """Pre-flight context gatherer (Workstream D).

    Runs a bounded reactive tool loop to collect the repos / files / docs a task
    needs before the pipeline commits, and — when it confidently locates the
    target repo — sets ``workspace_path`` on the task so the rest of the pipeline
    operates inside the real code.

    Never blocks the pipeline: any failure degrades to an (near-)empty bundle
    with the reason recorded in ``warnings`` / ``open_questions``.
    """

    def __init__(self, db=None):
        self._db = db

    def run(self, task: dict, context=None, db=None) -> ContextBundle:
        if db is not None:
            self._db = db
        task_id = task.get("task_id", "unknown")
        description = task.get("description", "")
        logger.info(f"[context_scout] starting {task_id}")

        runner = ToolRunner(allowed_tools=CAPABILITY_MATRIX["context_scout"].tools())
        messages = [
            {"role": "system", "content": SCOUT_SYSTEM_PROMPT},
            {"role": "user", "content": (
                f"Task: {description}\n\n{self._workspace_note(task)}")},
        ]

        try:
            raw = run_with_tools(
                messages,
                runner.definitions,
                runner,
                model=model_for("context_scout"),
                agent="context_scout",
                opts_override={"max_turns": CONTEXT_SCOUT_MAX_TURNS},
            )
        except Exception as e:
            logger.warning(f"[context_scout] tool loop failed for {task_id}: {e}")
            return ContextBundle(
                summary="Context scout could not complete; proceeding without extra context.",
                warnings=[f"scout failed: {e}"],
            )

        bundle = self._parse(raw)

        # Confidently located a single target repo → set workspace_path so the
        # downstream pipeline runs inside it. Guarded: must exist, be a git repo,
        # and live outside the agents' own tree; never overwrite an explicit one.
        chosen = self._choose_workspace(bundle)
        if chosen and not task.get("workspace_path") and self._db is not None:
            try:
                self._db.update_task_fields(task_id, workspace_path=chosen)
                task["workspace_path"] = chosen  # visible to this run immediately
                bundle.workspace_path = chosen
                logger.info(f"[context_scout] {task_id} workspace_path -> {chosen}")
            except Exception as e:
                logger.warning(f"[context_scout] failed to set workspace_path: {e}")
                bundle.warnings.append(f"could not set workspace_path: {e}")

        logger.info(
            f"[context_scout] done {task_id}: {len(bundle.located_repos)} repo(s), "
            f"{len(bundle.key_files)} file(s), {len(bundle.open_questions)} open question(s)"
        )
        return bundle

    # ------------------------------------------------------------------
    @staticmethod
    def _workspace_note(task: dict) -> str:
        """Tell the scout where the work happens, so it doesn't go looking."""
        own = (f"Never look inside {BASE_DIR}: it is this agent system's own code, "
               f"not the target of any task.")
        workspace = task.get("workspace_path")
        if workspace:
            return (f"Workspace: the team already works in {workspace}. Don't search for "
                    f"the target repo and don't read its files: the coding agent does that. "
                    f"Only gather what is outside it (docs, issues, other repos), and only "
                    f"if the task needs it. {own}")
        return (f"Workspace: none is set. If the task names no existing repo or project, "
                f"the team starts in an empty folder and there is nothing to locate. {own}")

    def _parse(self, raw: str) -> ContextBundle:
        try:
            meta = parse_llm_json(raw, source="context_scout")
        except ValueError:
            return ContextBundle(
                summary=(raw or "")[:500],
                warnings=["scout output was not valid JSON"],
            )

        repos = []
        for r in meta.get("located_repos") or []:
            if isinstance(r, dict):
                repos.append(LocatedRepo(
                    name=str(r.get("name", "")),
                    path=str(r.get("path", "")),
                    source=str(r.get("source", "")),
                ))
        return ContextBundle(
            summary=str(meta.get("summary", "")),
            located_repos=repos,
            key_files=[str(f) for f in (meta.get("key_files") or [])],
            external_docs=[str(d) for d in (meta.get("external_docs") or [])],
            open_questions=[str(q) for q in (meta.get("open_questions") or [])],
            workspace_path=meta.get("workspace_path") or None,
        )

    def _choose_workspace(self, bundle: ContextBundle) -> str | None:
        """Pick a workspace_path only when a single valid git repo is the target."""
        candidate = bundle.workspace_path
        if not candidate and len(bundle.located_repos) == 1:
            candidate = bundle.located_repos[0].path
        if not candidate:
            return None
        candidate = os.path.expanduser(str(candidate))
        if not os.path.isabs(candidate) or not os.path.isdir(candidate):
            return None
        if not os.path.isdir(os.path.join(candidate, ".git")):
            return None
        real = os.path.realpath(candidate)
        base_real = os.path.realpath(BASE_DIR)
        if real == base_real or real.startswith(base_real + os.sep):
            return None  # never target the agents' own tree
        return real
