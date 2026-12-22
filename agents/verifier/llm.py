from __future__ import annotations
"""
Verifier LLM — acceptance-criteria traceability + independent-oracle authoring.

A single structured call does two jobs:

1. **Traceability** — for each acceptance criterion, decide whether the built
   code + the QA tests actually satisfy it (``satisfied`` / ``partial`` /
   ``unmet``), citing the test or code that shows it.

2. **Independent oracle** — the QA tests were written by the same class of
   model that may have written the bug, so "tests pass" can mean "the model
   agrees with itself". For criteria that are cheaply checkable in isolation
   (numeric, pure-function, deterministic I/O), author a *fresh* property or
   golden-file test that exercises the real code independently. Skip criteria
   that need external services / non-determinism, recording why.

The agent executes the authored oracles and folds their pass/fail back into the
verdict — a failing oracle demotes its criterion to ``unmet`` even if
traceability thought it satisfied. When the two disagree, ``recheck_tests`` first
decides whether the test or the code is wrong: the oracles are written by a model
too, and a wrong one would send correct code back.
"""
import json
import logging

from utils.llm_client import call_llm
from utils.llm_parsing import parse_llm_json, format_steering_block
from utils.memory_recall import format_recall_block
from utils.model_router import model_for

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are the Verifier for an autonomous software team. Code has \
been built and QA has run tests. Your job is to decide whether the code actually \
satisfies the ACCEPTANCE CRITERIA — not merely whether the QA tests pass (those \
tests were written by another model and may share its blind spots).

Criteria starting with "Edge case:" come from the spec's edge cases (empty \
input, invalid data, boundaries, error states). Judge them like any other \
criterion: the code must handle that case the way the spec or task says, and an \
edge case the code ignores or crashes on is "unmet". They are usually the best \
candidates for an independent oracle — call the real code with exactly that \
input and assert the stated behaviour. Where the spec names the case but not \
the expected result, accept any sensible, documented handling (a clear error or \
a defined value) and only mark it "unmet" for a crash, a hang, or silently \
wrong output.

Do TWO things and return STRICT JSON.

1) TRACEABILITY — for every acceptance criterion, judge whether the code + the \
existing tests satisfy it. status is one of:
   - "satisfied": clear evidence (name the test or the code path).
   - "partial":   partially addressed / weakly tested.
   - "unmet":     no evidence it is implemented or tested.

2) INDEPENDENT ORACLES — for criteria that are deterministically checkable in \
isolation (numeric results, pure functions, parsing, data transforms), write a \
NEW self-contained test that imports and exercises the REAL implementation (never \
re-implement the logic; never assert on mocks). For criteria that need external services, network, randomness, or \
human judgement, set feasible=false and give a short skip_reason. Prefer the \
project's existing test framework/language; match the workspace's language. \
Each oracle becomes a file of its own in the workspace root and runs on its own WITH \
THE WORKSPACE ROOT AS ITS WORKING DIRECTORY. Python oracles are plain scripts run with \
python3: use bare assert statements with a message that shows the actual value, and no \
test framework, classes or main block. "common" is put at the top of every Python \
oracle, so write the imports and helpers that several of them need there, once. In other \
languages "content" is the whole file; also give "path" (unique file name) and \
"run_command" (exits 0 on pass; no cd, no absolute paths). \
"runtime" says which interpreter runs it: use only features that version has. Work \
out every expected value from the task description step by step before you write it.

The criteria are numbered. Refer to them by number and never repeat their text.

Return ONLY this JSON:
{
  "criteria": [
    {"id": <n>, "status": "satisfied|partial|unmet",
     "evidence": "<name of the test or code that shows it, or ''>",
     "reason": "<short; only when not satisfied>"}
  ],
  "common": "<code at the top of every Python oracle, or ''>",
  "oracles": [
    {"id": <n>, "content": "<test code>"},
    {"id": <n>, "skip_reason": "<why it can't be checked this way>"}
  ],
  "summary": "<1-2 sentence verdict rationale>"
}
Give every criterion one entry in "criteria" and one in "oracles". Do not wrap the \
JSON in prose."""


def _expand(parsed: dict, acceptance_criteria: list) -> dict:
    """The model's short answer in full: criteria by text, oracles as whole files.

    The model used to copy every criterion twice and repeat the same imports and
    setup in every file, which was about a third of what it wrote."""
    def text_of(entry):
        try:
            n = int(entry["id"])
            return acceptance_criteria[n - 1] if n >= 1 else None
        except (KeyError, IndexError, TypeError, ValueError):
            return None

    def known(key):
        found = [(text_of(e), e) for e in parsed.get(key) or [] if isinstance(e, dict)]
        return [(text, e) for text, e in found if text is not None]

    criteria = [{"criterion": text, "status": e.get("status", "partial"),
                 "evidence": e.get("evidence", ""), "reason": e.get("reason", "")}
                for text, e in known("criteria")]
    judged = {c["criterion"] for c in criteria}
    for text in acceptance_criteria:
        if text not in judged:
            logger.warning(f"verifier did not judge the criterion: {text[:100]}")
            criteria.append({"criterion": text, "status": "partial", "evidence": "",
                             "reason": "not judged by the verifier"})

    common = str(parsed.get("common") or "").strip()
    oracles = []
    for i, (text, e) in enumerate(known("oracles"), 1):
        body = str(e.get("content") or "").strip()
        if not body:
            oracles.append({"criterion": text, "feasible": False,
                            "skip_reason": e.get("skip_reason") or "no test written"})
            continue
        path = e.get("path") or f"verify_oracle_{i}.py"
        oracles.append({
            "criterion": text, "feasible": True, "path": path,
            # Python only: an import that a file doesn't use is an error in Go.
            "content": (f"{common}\n\n{body}\n" if common and path.endswith(".py")
                        else f"{body}\n"),
            "run_command": e.get("run_command")
                           or (f"python3 {path}" if path.endswith(".py") else ""),
        })
    return {"criteria": criteria, "oracles": oracles, "summary": parsed.get("summary", "")}


def verify(task: dict, acceptance_criteria: list, qa_summary: dict,
           plan_steps: list, workspace_files: dict,
           model: str | None = None, runtime: str = "") -> dict:
    """Single structured call → traceability + oracle specs. Raises on bad JSON."""
    context = {
        "task_description": task.get("description", ""),
        "acceptance_criteria": {n: c for n, c in enumerate(acceptance_criteria, 1)},
        "qa": qa_summary,
        "plan_steps": plan_steps,
        "source_files": workspace_files,
        "runtime": runtime or "unknown",
    }
    user_content = json.dumps(context)
    user_content += format_steering_block(task)
    user_content += format_recall_block(task)

    content = call_llm(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        model=model or model_for("verifier"),
        agent="verifier",
    )
    parsed = parse_llm_json(content, source="verifier")
    if not isinstance(parsed, dict):
        raise ValueError("verifier LLM did not return a JSON object")
    return _expand(parsed, acceptance_criteria)


RECHECK_PROMPT = """You check tests that failed. Another model wrote each test to \
check one requirement of a task, and its own review of the code found that \
requirement implemented. So either the code has a bug or the test is wrong. Decide \
which, from the TASK DESCRIPTION alone. The code's result is not evidence of what \
is right, and neither is the test's expected value.

For each test, work out from the description, step by step, what the correct \
result is for the exact input that failed. Then choose:
- "code_wrong": the description requires what the test expects. Also choose this \
when the code crashed or hung on valid input, or lacks a name the description \
requires.
- "test_wrong": the description requires something else than the test expects, or \
the test broke for its own reasons before it checked the code (a feature the \
"runtime" version lacks, a wrong import, a syntax error, bad setup).
- "unclear": the description doesn't settle it.

For "test_wrong", also return the whole corrected test file. It must check the same \
requirement as strictly as before, so don't remove or weaken a check that was right. \
Use an empty string only if the requirement can't be tested.

Return ONLY this JSON, one entry per test:
{"tests": [{"id": <id>, "working": "<how the description gives the correct result>",
            "verdict": "code_wrong|test_wrong|unclear", "fixed_content": "<file or ''>"}]}"""


def recheck_tests(task: dict, failures: list[dict], runtime: str = "",
                  model: str | None = None) -> dict:
    """Judge failed oracles against the task description → {id: entry}.

    Deliberately not shown the source code: it would invite the judge to accept
    whatever the code does."""
    content = call_llm(
        [
            {"role": "system", "content": RECHECK_PROMPT},
            {"role": "user", "content": json.dumps({
                "task_description": task.get("description", ""),
                "runtime": runtime or "unknown",
                "failed_tests": failures,
            }) + format_steering_block(task)},
        ],
        model=model or model_for("verifier"),
        agent="verifier",
    )
    parsed = parse_llm_json(content, source="verifier_recheck")
    entries = parsed.get("tests", []) if isinstance(parsed, dict) else []
    return {e["id"]: e for e in entries if isinstance(e, dict) and "id" in e}


DERIVE_PROMPT = """You turn a software task description into ACCEPTANCE CRITERIA \
for a verifier. The task went through a pipeline with no product-spec stage, so \
the description is the only statement of what was asked.

Extract every concrete, checkable requirement the description states or clearly \
implies: names/signatures it fixes, behaviours, edge cases it lists, complexity \
or performance bounds, and deliverables (e.g. "tests included"). One requirement \
per criterion, phrased as a verifiable statement. Do NOT invent requirements the \
description does not support. If it states nothing checkable, return an empty list.

Respond with STRICT JSON only: {"acceptance_criteria": ["...", "..."]}"""


def derive_acceptance_criteria(task: dict, model: str | None = None) -> list[str]:
    """Derive acceptance criteria from the task description (no PM spec)."""
    content = call_llm(
        [
            {"role": "system", "content": DERIVE_PROMPT},
            {"role": "user", "content": task.get("description", "")},
        ],
        model=model or model_for("verifier"),
        agent="verifier",
    )
    parsed = parse_llm_json(content, source="verifier_derive")
    criteria = parsed.get("acceptance_criteria", []) if isinstance(parsed, dict) else []
    return [str(c).strip() for c in criteria if str(c).strip()][:20]
