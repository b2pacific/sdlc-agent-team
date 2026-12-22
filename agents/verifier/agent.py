from __future__ import annotations
"""
Verifier — closes the "did we build the right thing?" gap (gap 5).

Runs after QA. Two layers:
- **Traceability**: maps each acceptance criterion to satisfying test/code.
- **Independent oracle**: generates fresh property/golden tests and RUNS them
  against the real implementation, breaking the LLM-checks-LLM circularity of
  QA self-authored tests. A failing oracle demotes its criterion to ``unmet``.

Verdict ``unmet`` is routed back to coding by the ``verifier_unmet`` predicate
(bounded by VERIFIER_MAX_RETRIES); on exhaustion the executor escalates (WS4).
"""
import logging
import os
import re

from utils.retry import retry
from utils.result_types import VerificationResult
from utils.model_router import model_for
from utils.step_executor import run_shell
from utils.workspace import read_task_files, resolve_task_workspace
from utils.workspace_tools import clip_output
from agents.verifier.llm import verify, derive_acceptance_criteria

logger = logging.getLogger(__name__)


class VerifierAgent:
    def __init__(self, db=None):
        self._db = db

    def run(self, task: dict, acceptance_criteria: list = None,
            qa_summary: dict = None, plan_steps: list = None,
            edge_cases: list = None) -> VerificationResult:
        task_id = task["task_id"]
        acceptance_criteria = [str(c).strip() for c in (acceptance_criteria or [])
                               if str(c).strip()]
        plan_steps = plan_steps or []
        qa_summary = qa_summary or {}

        # Pipelines without a PM stage (build_and_test, plan_and_build) have no
        # spec. Passing through there made the verifier a no-op on exactly the
        # unattended coding runs it exists to gate, so derive the criteria from
        # the task description instead.
        derived = False
        if not acceptance_criteria:
            try:
                acceptance_criteria = derive_acceptance_criteria(
                    task, model=model_for("verifier"),
                )
                derived = bool(acceptance_criteria)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[{task_id}] verifier: deriving criteria failed: {e}")
                acceptance_criteria = []
            if derived:
                logger.info(
                    f"[{task_id}] verifier: no spec — derived "
                    f"{len(acceptance_criteria)} criteria from the task description"
                )

        # The spec's edge cases are requirements too (empty input, bad data,
        # boundaries): check each as its own criterion so it gets the same
        # traceability judgement and independent oracle, and an unhandled one
        # sends the code back like any unmet criterion.
        edge = self._edge_case_criteria(edge_cases, acceptance_criteria)
        if edge:
            logger.info(f"[{task_id}] verifier: adding {len(edge)} spec edge case(s)")
            acceptance_criteria = acceptance_criteria + edge

        # Still nothing checkable → nothing to verify. Pass through rather than
        # block (e.g. a task whose description states no testable requirement).
        if not acceptance_criteria:
            logger.info(f"[{task_id}] verifier: no acceptance criteria — passing through")
            return VerificationResult(
                verdict="verified",
                summary="No acceptance criteria to verify.",
            )

        workspace, _ = resolve_task_workspace(task)
        # Include delivered test files: the verifier must SEE the QA-authored
        # test module to trace "tests are included" criteria. Without this the
        # verifier is structurally blind to tests and marks them "unmet" while its
        # own oracle for the same criterion passes. Tests written for this task
        # count as changed files, so they are always in.
        workspace_files = read_task_files(task, include_tests=True)

        logger.info(f"[{task_id}] verifier: checking {len(acceptance_criteria)} criteria")
        parsed = retry(lambda: verify(
            task, acceptance_criteria, qa_summary, plan_steps, workspace_files,
            model=model_for("verifier"),
        ))

        criteria = parsed.get("criteria", []) or []
        oracle_specs = parsed.get("oracles", []) or []

        oracles = self._run_oracles(task_id, workspace, oracle_specs)

        unmet = self._compute_unmet(criteria, oracles)
        verdict = "verified" if not unmet else "unmet"

        summary = parsed.get("summary", "")
        if derived:
            summary = "(criteria derived from the task description) " + summary
        summary = (
            f"{verdict.upper()}: {len(criteria)} criteria checked, "
            f"{len([o for o in oracles if o['executed']])} oracle(s) run, "
            f"{len(unmet)} unmet. {summary}"
        )
        logger.info(f"[{task_id}] verifier verdict={verdict} unmet={unmet}")

        return VerificationResult(
            verdict=verdict,
            criteria=criteria,
            oracles=oracles,
            unmet_criteria=unmet,
            summary=summary,
        )

    EDGE_PREFIX = "Edge case: "
    MAX_EDGE_CASES = 10

    @classmethod
    def _edge_case_criteria(cls, edge_cases, existing: list) -> list:
        """Spec edge cases as criteria, labelled so the verdict says which kind
        failed. Accepts strings or dicts (a model sometimes emits
        {"case": ..., "expected": ...}); skips blanks and ones already stated
        verbatim as acceptance criteria."""
        seen = {c.strip().lower() for c in existing}
        out = []
        for ec in edge_cases or []:
            if isinstance(ec, dict):
                text = " — ".join(str(v).strip() for v in ec.values() if str(v).strip())
            else:
                text = str(ec).strip()
            if not text or text.lower() in seen:
                continue
            seen.add(text.lower())
            out.append(cls.EDGE_PREFIX + text)
            if len(out) >= cls.MAX_EDGE_CASES:
                break
        return out

    # ------------------------------------------------------------------ oracles
    def _run_oracles(self, task_id: str, workspace: str, specs: list) -> list:
        """Write each feasible oracle test to the workspace and execute it."""
        results = []
        for i, spec in enumerate(specs):
            criterion = spec.get("criterion", "")
            if not spec.get("feasible"):
                results.append({
                    "criterion": criterion, "feasible": False, "executed": False,
                    "passed": None, "run_command": "",
                    "skip_reason": spec.get("skip_reason", "not feasible"),
                    "output": "",
                })
                continue

            path = spec.get("path") or f"verify_oracle_{i}.py"
            content = spec.get("content", "")
            run_command = spec.get("run_command", "")
            dest = self._safe_join(workspace, path)
            if dest is not None and os.path.exists(dest):
                # Never clobber a real file (the model sometimes reuses the name
                # of an existing test); the oracle is a throwaway probe.
                results.append({
                    "criterion": criterion, "feasible": True, "executed": False,
                    "passed": None, "run_command": run_command,
                    "skip_reason": f"oracle path {path!r} already exists; not overwritten",
                    "output": "",
                })
                continue
            if dest is None or not content or not run_command:
                results.append({
                    "criterion": criterion, "feasible": True, "executed": False,
                    "passed": None, "run_command": run_command,
                    "skip_reason": "unsafe path or missing content/command",
                    "output": "",
                })
                continue

            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "w", encoding="utf-8") as f:
                    f.write(content)
                run_command = self._normalize_oracle_command(run_command, workspace)
                try:
                    res = run_shell(run_command, cwd=workspace)
                finally:
                    # The oracle is the verifier's probe, not a deliverable:
                    # remove it so it is never committed or pushed.
                    try:
                        os.remove(dest)
                    except OSError:
                        pass
                results.append({
                    "criterion": criterion, "feasible": True, "executed": True,
                    "passed": res.ok, "run_command": res.command,
                    "skip_reason": "",
                    # Both streams: a test runner reports failures on stdout,
                    # which res.output hides as soon as stderr has a warning.
                    "output": clip_output(
                        "\n".join(s for s in (res.stdout, res.stderr) if s), 1500),
                })
                logger.info(
                    f"[{task_id}] oracle '{path}' → "
                    f"{'PASS' if res.ok else 'FAIL'} (criterion: {criterion[:60]})"
                )
                if not res.ok:
                    # Without the output a failing oracle is undiagnosable
                    # (an infra error looks exactly like a real defect).
                    logger.info(
                        f"[{task_id}] oracle '{path}' command={res.command[:200]!r} "
                        f"rc={res.returncode} output={(res.output or '')[-400:]!r}"
                    )
            except Exception as e:  # a broken oracle must not sink verification
                logger.warning(f"[{task_id}] oracle '{path}' errored: {e}")
                results.append({
                    "criterion": criterion, "feasible": True, "executed": False,
                    "passed": None, "run_command": run_command,
                    "skip_reason": f"execution error: {e}", "output": "",
                })
        return results

    @staticmethod
    def _compute_unmet(criteria: list, oracles: list) -> list:
        """Unmet = (LLM-judged unmet OR an executed oracle failed) AND no
        executed oracle for the criterion passed.

        Independent execution against the real implementation is strictly
        stronger evidence than an LLM reading files, so a criterion whose oracle
        PASSED is met regardless of the traceability judgment. This also makes it
        impossible for a criterion to be simultaneously oracle-PASS and unmet.
        """
        unmet = []
        for c in criteria:
            if c.get("status") == "unmet":
                unmet.append(c.get("criterion", ""))
        failed_oracle_criteria = {
            o["criterion"] for o in oracles
            if o.get("executed") and o.get("passed") is False
        }
        for crit in failed_oracle_criteria:
            if crit and crit not in unmet:
                unmet.append(crit)
        passed_oracle_criteria = {
            o["criterion"] for o in oracles
            if o.get("executed") and o.get("passed") is True
        }
        return [c for c in unmet if c not in passed_oracle_criteria]

    _LEADING_CD = re.compile(r"""^\s*cd\s+('[^']*'|"[^"]*"|[^\s;&|]+)\s*(&&|;)\s*""")

    @classmethod
    def _normalize_oracle_command(cls, command: str, workspace: str) -> str:
        """Drop leading ``cd <dir> &&`` hops that leave the workspace.

        Oracles are written into, and run from, the workspace root. A live eval
        showed the model prefixing ``cd '<project root>' &&``, which moved the
        command away from the oracle file ("file or directory not found") and
        failed every oracle. A ``cd`` into a subdirectory of the workspace is
        kept.
        """
        ws = os.path.realpath(workspace)
        while True:
            m = cls._LEADING_CD.match(command)
            if not m:
                return command
            target = m.group(1).strip("'\"")
            full = os.path.realpath(os.path.join(ws, os.path.expanduser(target)))
            if full != ws and full.startswith(ws + os.sep):
                return command  # legitimate hop into a workspace subdirectory
            command = command[m.end():]

    @staticmethod
    def _safe_join(workspace: str, rel_path: str) -> "str | None":
        """Resolve rel_path under workspace, rejecting traversal / absolute paths."""
        if os.path.isabs(rel_path) or ".." in rel_path.split(os.sep):
            return None
        dest = os.path.normpath(os.path.join(workspace, rel_path))
        ws = os.path.normpath(workspace)
        if not (dest == ws or dest.startswith(ws + os.sep)):
            return None
        return dest


def format_verifier_feedback(result: VerificationResult) -> str:
    """What the coding agent needs to fix an ``unmet`` verdict."""
    reasons = {c.get("criterion"): c.get("reason", "") for c in result.criteria
               if isinstance(c, dict)}
    lines = ["VERIFICATION FAILED: these requirements are not met."]
    for criterion in result.unmet_criteria[:8]:
        lines.append(f"\nUNMET: {criterion}")
        if reasons.get(criterion):
            lines.append(f"  reason: {reasons[criterion][:400]}")
        for o in result.oracles:
            if (o.get("criterion") == criterion and o.get("executed")
                    and o.get("passed") is False):
                lines.append("  independent test output: "
                             + clip_output((o.get("output") or "").strip(), 900))
    if len(result.unmet_criteria) > 8:
        lines.append(f"\n... and {len(result.unmet_criteria) - 8} more")
    lines.append("\nThe independent test may itself be wrong. The task description "
                 "decides: don't break correct code to satisfy a wrong test.")
    return "\n".join(lines)
