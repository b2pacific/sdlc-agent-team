from __future__ import annotations
import logging
import re
from graphlib import CycleError, TopologicalSorter

from config import MAX_DECOMPOSITION_DEPTH, MAX_SUBTASKS
from utils.result_types import DecompositionResult, SubTaskSpec
from utils.llm_client import call_llm
from utils.llm_parsing import parse_llm_json
from utils.model_router import model_for
from agents.decomposer.llm import DECOMPOSER_SYSTEM_PROMPT

logger = logging.getLogger(__name__)

_SUBID_RE = re.compile(r"[^a-z0-9._-]+")

# Phrases that mark an EXPLICIT request to decompose. When present, a single-node
# result is a false-negative gate and we re-prompt once (the decompose pin /
# request is a contract, not a suggestion).
_DECOMPOSE_INTENT = (
    "pipeline type: decompose", "break into sub", "break it into",
    "break this into", "dependency-ordered", "dependency ordered",
    "split into steps", "split this into", "split it into", "into sub-tasks",
    "into subtasks", "decompose this", "decompose the",
)


def _wants_decomposition(description: str) -> bool:
    d = (description or "").lower()
    return any(p in d for p in _DECOMPOSE_INTENT)


_BUILD_LINE = "Pipeline type: plan_and_build"


def _is_code(hint: str) -> bool:
    """Parts that write or test code. An unknown pipeline name counts as code."""
    from orchestrator.router import PIPELINE_TEMPLATES
    template = PIPELINE_TEMPLATES.get(hint)
    return template is None or any(
        s.agent in ("coding", "qa", "test_designer") for s in template.stages)


def _norm_sub_id(raw: str, fallback: str) -> str:
    s = _SUBID_RE.sub("-", (raw or "").strip().lower()).strip("-")
    return s or fallback


class DecomposerAgent:
    """Splits one task into a dependency DAG of sub-tasks (Workstream E).

    Materialises the sub-tasks as real DB tasks with `depends_on` edges; the
    orchestrator's normal dependency-gated dispatch then runs them. The split task
    depends on all of them and afterwards joins and checks their work. Code parts
    only code: checking happens once, on the combined result. Depth- and
    fan-out-bounded, idempotent on restart.
    """

    def __init__(self, db=None):
        self._db = db

    def run(self, task: dict, context=None, db=None) -> DecompositionResult:
        if db is not None:
            self._db = db
        parent_id = task["task_id"]
        description = task.get("description", "")

        parts = self._db.get_parts(parent_id) if self._db is not None else []
        if parts:   # already split: a second plan would build everything twice
            return DecompositionResult(
                should_decompose=True, spawned_task_ids=parts,
                needs_build=any(_BUILD_LINE in self._db.get_task(p)["description"]
                                for p in parts))

        depth = 0
        if self._db is not None:
            try:
                depth = int(self._db.get_task_metadata(parent_id).get("depth", 0) or 0)
            except Exception:
                depth = 0

        try:
            result = self._plan(description)
            # Honor an explicit decomposition request: a single-node result to an
            # explicit "split this" is a false-negative gate — re-prompt once with
            # a stronger instruction before accepting it. (Skip near the depth cap,
            # where the backstop below will collapse anyway.)
            non_empty = [s for s in result.subtasks if s.description.strip()]
            if (_wants_decomposition(description)
                    and len(non_empty) <= 1
                    and depth < MAX_DECOMPOSITION_DEPTH):
                logger.info(
                    f"[decomposer] {parent_id}: explicit decomposition requested but "
                    f"got a single node — re-prompting once"
                )
                retried = self._plan(description, insist=True)
                if len([s for s in retried.subtasks if s.description.strip()]) >= 2:
                    result = retried
        except Exception as e:
            logger.warning(f"[decomposer] planning failed for {parent_id}: {e}")
            # Degrade to a single passthrough sub-task so the work still happens.
            result = DecompositionResult(
                should_decompose=False,
                subtasks=[SubTaskSpec(sub_id="1", description=description,
                                      pipeline_hint="full_sdlc")],
                summary=f"decomposition failed ({e}); running as a single task",
                warnings=[f"planning failed: {e}"],
            )

        # Depth backstop: at/over the cap we must not split further — collapse to
        # a single passthrough sub-task with a concrete hint so no child can
        # re-enter decomposition.
        if depth >= MAX_DECOMPOSITION_DEPTH and len(result.subtasks) != 1:
            logger.info(
                f"[decomposer] {parent_id} at depth {depth} >= "
                f"{MAX_DECOMPOSITION_DEPTH} — collapsing to a single task"
            )
            result.warnings.append(
                f"max decomposition depth {MAX_DECOMPOSITION_DEPTH} reached — not split"
            )
            result.should_decompose = False
            hint = (result.subtasks[0].pipeline_hint if result.subtasks else "full_sdlc") or "full_sdlc"
            result.subtasks = [SubTaskSpec(sub_id="1", description=description, pipeline_hint=hint)]
            result.aggregation = None

        # Normalise + de-dupe sub_ids, then cap fan-out.
        result.subtasks = self._sanitize(result.subtasks)
        if len(result.subtasks) > MAX_SUBTASKS:
            dropped = len(result.subtasks) - MAX_SUBTASKS
            logger.warning(f"[decomposer] {parent_id} produced too many sub-tasks; "
                           f"dropping {dropped} beyond MAX_SUBTASKS={MAX_SUBTASKS}")
            result.warnings.append(
                f"fan-out capped at {MAX_SUBTASKS}; dropped {dropped} sub-task(s)"
            )
            result.subtasks = result.subtasks[:MAX_SUBTASKS]

        if not result.subtasks:
            result.subtasks = [SubTaskSpec(sub_id="1", description=description,
                                           pipeline_hint="full_sdlc")]
            result.should_decompose = False

        result.needs_build = any(_is_code(s.pipeline_hint) for s in result.subtasks)
        if result.needs_build and len(result.subtasks) == 1:
            return result       # nothing to split: the task builds it itself

        result.spawned_task_ids = self._materialize(parent_id, depth, result)
        logger.info(
            f"[decomposer] {parent_id}: spawned {len(result.spawned_task_ids)} task(s) "
            f"(decompose={result.should_decompose})"
        )
        return result

    # ------------------------------------------------------------------
    def _plan(self, description: str, insist: bool = False) -> DecompositionResult:
        user = f"Task: {description}"
        if insist:
            user += (
                "\n\nThis task was EXPLICITLY submitted for decomposition and names "
                "multiple distinct deliverables. You MUST split it into 2 or more "
                "dependency-ordered sub-tasks — a single-node result is not acceptable "
                "here. Identify each independently-buildable component (e.g. persistence "
                "layer, core logic, interface, tests) and return the DAG."
            )
        raw = call_llm(
            [
                {"role": "system", "content": DECOMPOSER_SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ],
            model=model_for("decomposer"),
            agent="decomposer",
        )
        meta = parse_llm_json(raw, source="decomposer")
        subs = []
        for i, s in enumerate(meta.get("subtasks") or []):
            if not isinstance(s, dict):
                continue
            subs.append(SubTaskSpec(
                sub_id=str(s.get("sub_id") or (i + 1)),
                description=str(s.get("description", "")),
                depends_on=[str(d) for d in (s.get("depends_on") or [])],
                pipeline_hint=str(s.get("pipeline_hint", "")),
            ))
        return DecompositionResult(
            should_decompose=bool(meta.get("should_decompose", False)),
            subtasks=subs,
            aggregation=meta.get("aggregation") or None,
            aggregation_pipeline_hint=str(meta.get("aggregation_pipeline_hint", "research_quick")),
            summary=str(meta.get("summary", "")),
        )

    def _sanitize(self, subs: list[SubTaskSpec]) -> list[SubTaskSpec]:
        """Normalise ids, drop empties/dupes, and prune dangling depends_on."""
        seen: set[str] = set()
        out: list[SubTaskSpec] = []
        for i, s in enumerate(subs):
            if not s.description.strip():
                continue
            sid = _norm_sub_id(s.sub_id, f"{i + 1}")
            while sid in seen:
                sid = f"{sid}-{i + 1}"
            seen.add(sid)
            out.append(SubTaskSpec(
                sub_id=sid,
                description=s.description,
                depends_on=[_norm_sub_id(d, "") for d in s.depends_on],
                pipeline_hint=s.pipeline_hint or "full_sdlc",
            ))
        valid = {s.sub_id for s in out}
        for s in out:
            s.depends_on = [d for d in s.depends_on if d and d in valid and d != s.sub_id]
        # Dependencies first: a task can only depend on one that already exists.
        by_id = {s.sub_id: s for s in out}
        try:
            return [by_id[i] for i in TopologicalSorter(
                {s.sub_id: s.depends_on for s in out}).static_order()]
        except CycleError:
            earlier: set[str] = set()
            for s in out:
                s.depends_on = [d for d in s.depends_on if d in earlier]
                earlier.add(s.sub_id)
            return out

    def _materialize(self, parent_id: str, depth: int, result: DecompositionResult) -> list[str]:
        if self._db is None:
            return []
        child_depth = depth + 1
        spawned: list[str] = []
        workspace_path = (self._db.get_task(parent_id) or {}).get("workspace_path")
        root = self._db.get_task_metadata(parent_id).get("root_task_id") or parent_id
        metadata = {"parent_task_id": parent_id, "root_task_id": root, "depth": child_depth}
        inherited = self._db.get_dependencies(parent_id)    # work the task itself builds on

        def _full_id(sub_id: str) -> str:
            return f"{parent_id}__{sub_id}"

        for s in result.subtasks:
            cid = _full_id(s.sub_id)
            if self._db.task_exists(cid):
                spawned.append(cid)
                continue
            head = _BUILD_LINE if _is_code(s.pipeline_hint) else f"Pipeline type: {s.pipeline_hint}"
            desc = f"{head}\n\n{s.description}"
            deps = inherited + [_full_id(d) for d in s.depends_on]
            # shortcut: sub-tasks in an existing project share its one checkout, so they
            # run one by one, each on top of the last; give each a clone to run in parallel.
            if workspace_path and spawned and spawned[-1] not in deps:
                deps.append(spawned[-1])
            try:
                self._db.create_task(
                    task_id=cid,
                    description=desc,
                    depends_on=deps,
                    workspace_path=workspace_path,
                    metadata=metadata,
                )
                spawned.append(cid)
            except Exception as e:
                logger.warning(f"[decomposer] failed to create sub-task {cid}: {e}")
                result.warnings.append(f"could not create sub-task {s.sub_id}: {e}")

        # Code is joined by the split task itself; anything else needs its own step.
        if result.aggregation and len(result.subtasks) >= 2 and not result.needs_build:
            agg_id = f"{parent_id}__aggregate"
            if self._db.task_exists(agg_id):
                spawned.append(agg_id)  # idempotent on rerun
            else:
                hint = result.aggregation_pipeline_hint or "research_quick"
                desc = (
                    f"Pipeline type: {hint}\n\n{result.aggregation}\n\n"
                    f"(This assembles the results of the sub-tasks of {parent_id}.)"
                )
                try:
                    self._db.create_task(
                        task_id=agg_id,
                        description=desc,
                        depends_on=list(spawned),
                        workspace_path=workspace_path,
                        metadata={**metadata, "aggregation": True},
                    )
                    spawned.append(agg_id)
                except Exception as e:
                    logger.warning(f"[decomposer] failed to create aggregation task: {e}")
                    result.warnings.append(f"could not create aggregation task: {e}")

        self._db.add_dependencies(parent_id, spawned)
        return spawned
