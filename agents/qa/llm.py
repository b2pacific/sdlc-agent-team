from __future__ import annotations
import json
import logging
import os
from utils.llm_client import (
    call_llm, run_with_tools, LlmAuthError, LlmUsageLimitError,
)
from utils.llm_parsing import parse_llm_json, format_steering_block
from utils.repo_instructions import format_repo_instructions
from utils.code_inventory import build_inventory, merge_inventories
from utils.stage_context import StageCancelledError
from config import CLAUDE_CODE_QA_LOOP_IDLE_TIMEOUT_SEC, CODE_ANALYSIS_TIMEOUT_SEC
from utils.model_router import model_for

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _llm_json(system_prompt: str, user_content: str, model: str,
              idle_timeout: int | None = None,
              hard_timeout: int | None = None) -> dict | list:
    content = call_llm(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        model=model,
        idle_timeout=idle_timeout,
        hard_timeout=hard_timeout,
        agent="qa",
    )
    try:
        return parse_llm_json(content, source="qa")
    except ValueError as e:
        logger.error(f"QA LLM returned invalid JSON: {e}")
        raise


def _list_workspace_files(workspace_path: str) -> list[str]:
    found = []
    try:
        for root, dirs, files in os.walk(workspace_path):
            dirs[:] = [d for d in dirs if not d.startswith(".")
                       and d not in ("node_modules", "__pycache__", "vendor")]
            for f in files:
                rel = os.path.relpath(os.path.join(root, f), workspace_path)
                found.append(rel)
    except OSError:
        pass
    return sorted(found)


def _parse_json(content: str) -> dict:
    return parse_llm_json(content, source="qa")


# ---------------------------------------------------------------------------
# Legacy — kept for backward compat
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """
You are an AI SDET (Software Development Engineer in Test). Given a task description, its execution plan, and the source files that were built, generate a comprehensive test suite.

Return STRICT JSON only — no markdown, no code fences, no explanation.

Schema:
{
  "task_id": "<task_id from input>",
  "test_strategy": "<brief description of testing approach>",
  "steps": [
    {
      "type": "create_file",
      "inputs": { "path": "<relative test file path>", "content": "<full test file content>" }
    },
    {
      "type": "run_command",
      "inputs": { "command": "<setup command, e.g. pip install pytest>" }
    },
    {
      "type": "test",
      "inputs": { "command": "<test command, e.g. pytest test_main.py -v --tb=short>" }
    }
  ]
}

Rules:
- Write tests that cover happy paths, edge cases, and error/boundary conditions.
- Use the appropriate test framework for the language (pytest for Python, jest/mocha for JS, JUnit for Java, etc.).
- Install any required test dependencies via run_command steps before test steps.
- Test commands must produce output that clearly indicates pass/fail.
- File paths are relative to the project workspace root.
- Place ALL test files directly at the workspace root (e.g. "AdditionTest.java", not "src/test/java/AdditionTest.java" or "tests/test_main.py"). Do NOT create subdirectories for tests.
- For Java, use plain javac/java compilation instead of Maven/Gradle so tests can live at the workspace root alongside source files.
- Do NOT re-test steps already verified by the builder (e.g. compilation). Focus on logic and behaviour.
- Return only valid JSON. No extra text.
"""


def generate_test_plan(task, plan, workspace_files, model: str | None = None):
    """Deprecated: use analyze_code + generate_test_cases + run_qa_loop instead."""
    context = {
        "task": task,
        "plan_steps": plan.get("steps", []),
        "source_files": workspace_files,
    }
    return _llm_json(SYSTEM_PROMPT, json.dumps(context), model or model_for("qa"))


# ---------------------------------------------------------------------------
# TestDesigner — Pre-Analysis (used by agents/test_designer/agent.py)
# ---------------------------------------------------------------------------

CODE_ANALYSIS_PROMPT = """
You are an expert code analyst. Given source files and a task description, produce a structured inventory of the codebase.

Return STRICT JSON only — no markdown, no code fences, no explanation.

Schema:
{
  "functions": [
    {
      "name": "<function name>",
      "file": "<file path>",
      "params": ["<param>"],
      "returns": "<return type or description>",
      "description": "<what it does>",
      "mock_risk": "<none|low|high> — high if the function calls external I/O, a database, a subprocess, an HTTP service, or has side-effects that downstream callers depend on; low if it is purely computational; none if it has no dependencies"
    }
  ],
  "classes": [
    {
      "name": "<class name>",
      "file": "<file path>",
      "methods": ["<method name>"],
      "description": "<what it does>",
      "mock_risk": "<none|low|high> — same criteria as functions",
      "test_only_risk": "<true|false> — true if any method appears to exist solely for test setup/teardown (e.g. destroy, reset, clearState) and has no production caller"
    }
  ],
  "dependencies": ["<external library or module>"],
  "edge_cases": ["<potential edge case or boundary condition>"],
  "error_paths": ["<error handling path or potential failure mode>"],
  "integration_points": ["<external system, API, file I/O, or database interaction>"],
  "mock_risk_surfaces": ["<function or method name where mocking is dangerous without fully understanding its side-effects — include anything that writes state, sends messages, or whose return value is consumed downstream>"],
  "test_only_candidates": ["<existing method names that appear to be used only in tests and not in production code — these are leakage signals>"]
}

Rules:
- List EVERY function and class found in the source files.
- For edge_cases, think about: null/empty inputs, boundary values, type mismatches, concurrency issues, resource limits.
- For error_paths, identify: try/except blocks, error returns, assertion failures, unhandled scenarios.
- For integration_points, identify: HTTP calls, database queries, file operations, message queues, subprocess calls.
- For mock_risk_surfaces, be conservative — when in doubt, flag it. A missed high-risk surface causes silent test failures later.
- For test_only_candidates, look for: methods named destroy/reset/clear/cleanup that are not called from production code, or methods whose only callers are in test files.
- Be thorough — missing items here means missing test coverage later.
- For each entry in "dependencies", record only the canonical package name (e.g. "requests", "com.google.guava:guava"). Do not assume version or API shape — the Reviewer/Debugger agents will verify those with resolve_dependency / read_dependency_source.
"""


def analyze_code(task: dict, workspace_files: dict, model: str | None = None) -> dict:
    """Inventory the workspace: Python by parsing, other languages by the model.

    The model call is short-leashed and optional. The inventory only guides test
    design, which also gets the source files, so a slow or failed call must not
    cost the stage.
    """
    inventory, rest = build_inventory(workspace_files)
    if not rest:
        return inventory
    context = {"task": task, "source_files": rest}
    try:
        analysis = _llm_json(CODE_ANALYSIS_PROMPT, json.dumps(context),
                             model or model_for("qa"),
                             hard_timeout=CODE_ANALYSIS_TIMEOUT_SEC)
    except (LlmUsageLimitError, LlmAuthError, StageCancelledError):
        raise
    except Exception as e:  # noqa: BLE001 — degrade to what parsing found
        logger.warning(f"Code analysis of {len(rest)} file(s) failed, "
                       f"continuing without it: {e}")
        return inventory
    if not isinstance(analysis, dict):
        return inventory
    return merge_inventories(inventory, analysis)


# ---------------------------------------------------------------------------
# TestDesigner — Structured Test Case Generation (used by agents/test_designer/agent.py)
# ---------------------------------------------------------------------------

TEST_CASES_PROMPT = """
You are an AI SDET designing a comprehensive test plan. Given a task description, its execution plan, source files, and a structured code analysis, generate detailed test cases.

Do NOT generate test code — only structured test case definitions.

Return STRICT JSON only — no markdown, no code fences, no explanation.

Schema — return a JSON array:
[
  {
    "case_id": "<unique identifier, e.g. TC-001>",
    "scenario": "<human-readable scenario description>",
    "category": "<unit|integration|edge_case|error_handling|boundary>",
    "target": "<function or class name being tested>",
    "preconditions": "<setup required before this test>",
    "inputs": "<specific input values or descriptions>",
    "expected_output": "<what the correct result should be>",
    "assertions": ["<specific assertion on OBSERVABLE behavior via the public API (return value, raised exception, public-method state) — never on private/internal attributes or data-structure wiring>"],
    "priority": "<critical|high|medium|low>",
    "mock_requirements": "<'none' if the function can be tested with real dependencies; otherwise: the exact package or object to mock, the reason mocking is necessary (slow/external/non-deterministic), and the side-effect that the mock removes>",
    "mock_fields_to_preserve": ["<field names from the mocked object whose side-effects this test's assertions still depend on — empty list if none>"],
    "chunk": "<logical group name, e.g. the module or feature area>"
  }
]

Rules — coverage:
- Cover ALL functions and classes from the code analysis.
- For each function: at minimum one happy path, one edge case, and one error handling test.
- critical priority: core business logic, security-sensitive paths.
- high priority: main API endpoints, data validation.
- medium priority: utility functions, formatting, logging.
- low priority: cosmetic, non-functional.
- Group related test cases under the same chunk name for batched execution.
- If past test cases are provided, avoid duplicating them but ensure no regressions.

Rules — test real behavior (not mocks):
- Before setting mock_requirements to anything other than "none", ask: "Can I test this with the real dependency?" If yes, use the real thing.
- A test that only asserts on a mock return value proves nothing. Assertions must describe what the code under test does with that value — the transformation, the side-effect, the decision made.
- Never assert on mock elements like stub IDs, mock object identities, or placeholder values. Test the output of the code under test, not the output of the mock.
- If the rationale for a mock cannot be stated clearly (slow / external / non-deterministic / requires network), set mock_requirements to "none" instead.

Rules — test behavior, not structure:
- Assert on observable behavior through the PUBLIC API: return values, raised exceptions, and state visible via public methods. Do NOT assert on private/internal attributes (names starting with `_`), internal data structures, or pointer/sentinel wiring (linked-list `prev`/`next`, `_head`/`_tail`, bucket arrays, node objects).
- Test the contract, not the implementation. An LRU cache is verified by get/put behavior and eviction order observed through the public API — not by inspecting its internal linked list. Implementation-coupled tests break on correct refactors and prove nothing about correctness.
- If a behavior is only observable by reading internals, that signals a missing public accessor — assert on the closest public behavior instead.

Rules — complete mocks:
- When a mock is required, mock_fields_to_preserve must list every field from the real response structure that the code under test consumes downstream — not just the fields the immediate assertion uses. Partial mocks cause silent integration failures.
- Name the exact package being mocked (e.g. "mock requests.Session") rather than vague descriptions.
- Do not assert specific method signatures or return shapes from memory — those must be verified against the real dependency source.

Rules — no test-only production methods:
- Assertions and preconditions may only use the code's real public API. Never design a test case that requires adding a new method (destroy, reset, clearState, etc.) to the implementation file just to enable test cleanup. If cleanup is needed, describe it as a test_utility step that lives in the test file only.
- If the code analysis lists test_only_candidates, do not add more such methods. Design around the existing public interface.
"""


def generate_test_cases(task: dict, plan: dict, workspace_files: dict,
                        code_analysis: dict, past_test_cases: list = None,
                        model: str | None = None) -> list:
    context = {
        "task": task,
        "plan_steps": plan.get("steps", []),
        "source_files": workspace_files,
        "code_analysis": code_analysis,
    }
    if past_test_cases:
        context["past_test_cases"] = past_test_cases
    recalled = task.get("recalled_memories") if isinstance(task, dict) else None
    if recalled:
        context["past_learnings"] = recalled
    return _llm_json(TEST_CASES_PROMPT, json.dumps(context), model or model_for("qa"))


# ---------------------------------------------------------------------------
# QA Agent — Tool-use loop (replaces generate_test_code / review_assertions /
# analyze_coverage blind one-shot calls)
# ---------------------------------------------------------------------------

_QA_PROMPT = """
You are a QA engineer with a local workspace and a set of tools. <<GIVEN>> Your job is to write test code, run it, read the results, fix any test-side failures, and report the verdict.

WORKFLOW:
1. Explore the workspace — understand the language, build system, and project structure. Read the implementation files you are about to test before writing a single line of test code.

2. <<WRITE>>
   Before saving, run the ANTI-PATTERN GATE on every test you write:
   - MOCK GATE: Are any assertions checking a mock return value, a mock object identity, or a stub ID? If yes, delete those assertions — test what the code under test does with that value, not the value itself.
   - SIDE-EFFECT GATE: Does any mock remove a side-effect that your own assertions depend on (e.g. you mocked a function that writes state your assertion then reads)? If yes, mock at a lower level — the slow/external part only, not the whole function.
   - PRODUCTION POLLUTION GATE: Are you about to add a helper method (destroy, reset, clearState, etc.) to an implementation file to enable test cleanup? Stop — put it in the test file or a test utility function. Never modify implementation files for test convenience.
   - WHITE-BOX GATE: Are any assertions reading private/internal state — underscore-prefixed attributes, internal nodes/pointers, sentinel wiring (`prev`/`next`/`_head`/`_tail`), or internal collections? If yes, rewrite them to assert on observable behavior through the public API. Test the contract, not the structure.

3. Install any needed test dependencies, then run the tests.

4. Read the output carefully. Check the actual exit code and pass/fail counts — do not assume the result.

5. If a test fails, decide WHO is wrong — the test's mechanics, the test's EXPECTATION, or the implementation. The SPEC (acceptance criteria + edge cases, when given) and the TASK are the authority; <<OTHER_TESTS>> another model's reading of them and can be wrong.
   - FIX the test (and re-run, up to 5 times) if the failure is caused by: wrong import path, wrong assertion syntax, a mock that obscures the behavior under test, missing test dependency, or syntax error.
   - FIX the test's EXPECTATION (not the code) if the test asserts something the spec/task contradicts or never asks for — e.g. it expects an exception where the spec says return an empty list, expects a value the spec defines differently, or pins a detail (exact message, ordering, rounding) the spec leaves open while the implementation does something the spec allows. Change the assertion to what the spec says (or drop the assertion if the spec is silent), re-run, and set "test_corrected" on that result to what you changed plus the spec/task text that justifies it, quoted. Correct code must never be sent back for a wrong test.
   - RECORD as a genuine failure (do NOT fix) if the implementation contradicts the spec/task: wrong value, unexpected panic/throw, violating a stated contract or edge case, incorrect output. These are bugs in the code under test, not in the tests.
   - Never weaken a test to make it pass: you may change an expectation only when you can quote spec/task text that says the implementation's behaviour is the required (or an allowed) one. If the spec backs the test, the code is wrong.
   - If you are sure a test's expectation contradicts the spec but cannot get the test itself working, report it with status "failed", "failure_cause": "test", and the quote in "spec_reference". Every other failure is "failure_cause": "implementation".
<<OLD_FAILURES>>   - Do NOT try the same fix twice. If a fix did not resolve the failure, re-read the error from scratch — there is a second root cause.

6. If a test fails because the implementation is incorrect — record it as a genuine failure. Do NOT modify the implementation.

7. VERIFICATION GATE — mandatory before emitting JSON:
   Run the full test suite one final time. Read the actual exit code and the pass/fail line from that run's output. The overall_status you report must match what this final run produced — not a cached result from an earlier iteration. Do not emit "passed" unless the last test command in this session exited 0 with zero failures.

8. Emit your final verdict as strict JSON.

TOOLS:
- read_workspace_file(path, start_line): Read any file in the workspace.
- write_workspace_file(path, content): Create or overwrite a file. Use this ONLY for test files.
- edit_workspace_file(path, old_text, new_text): Change part of an existing file. Use this ONLY for test files.
- run_workspace_command(command): Read-only commands — ls, find, cat, grep, head.
- run_command(command): Execute commands with side effects — package installs, builds, test runners.

CRITICAL CONSTRAINTS:
- You may ONLY write or modify test files. Never edit implementation source files.
- If you discover a bug in the code under test, record it in the results as a failing test. Do not attempt to fix it.
- Place test files at the workspace root unless the project structure requires otherwise (e.g. Maven expects src/test/java).
- The working directory for all commands is the workspace root. Use relative paths only.

When finished, respond with STRICT JSON only (no markdown, no code fences):

{
  "overall_status": "passed" | "failed" | "setup_failed",
  "test_strategy": "<framework and approach used, e.g. 'pytest with unittest.mock'>",
  "summary": "<N passed, M failed out of T tests>",
  "command": "<the command of the final full test run>",
  "passed": ["<<PASSED_ID>>"],
  "results": [
    {
      "test_id": "<<TEST_ID>>",
      "name": "<test name>",
      "status": "failed" | "error" | "skipped" | "passed",
      "error": "<the assertion or error, with expected and actual values, max 500 chars>",
      "failure_cause": "implementation" | "test",
      "spec_reference": "<quoted spec/task text, when failure_cause is test or test_corrected is set>",
      "test_corrected": "<what you changed in this test's expectation and why>"
    }
  ],
  "coverage_gaps": ["<function or behaviour that is still untested, and why>"]
}

Keep the report short. `results` is ONLY for cases that failed, errored or were skipped, and for passed cases whose expectation you corrected; leave out fields that don't apply. <<ACCOUNT>>

On setup failure (can't install deps or build the project):
{
  "overall_status": "setup_failed",
  "test_strategy": "<what was attempted>",
  "summary": "Setup failed: <reason>",
  "results": []
}
"""


def _fill(parts: dict) -> str:
    text = _QA_PROMPT
    for name, value in parts.items():
        text = text.replace(f"<<{name}>>", value)
    return text


# With test cases from the TestDesigner stage (qa_only).
QA_SYSTEM_PROMPT = _fill({
    "GIVEN": "You have been given structured test cases from a TestDesigner that describe what should be tested.",
    "WRITE": "Write test files that implement the provided test cases.",
    "OTHER_TESTS": "the test cases you were handed are",
    "OLD_FAILURES": "",
    "PASSED_ID": "<case_id of every test case whose tests all passed>",
    "TEST_ID": "<case_id from test_cases input>",
    "ACCOUNT": "Every other passed case goes in `passed` as just its case_id. Account for every test case you were given.",
})

# Without them (build pipelines): the coding agent has already tested its own work,
# so QA looks for what those tests miss instead of writing a second full set.
QA_GAPS_PROMPT = _fill({
    "GIVEN": "Another agent built the code for the TASK and usually wrote tests for it. Those tests share its misreadings: a requirement it misunderstood is wrong in the code and in the tests alike.",
    "WRITE": """Find what the existing tests don't prove, and test that.
   - Go through the TASK and SPEC one requirement at a time, including every limit, error and exception they state. For each, work out the correct result yourself from the text, then check whether an existing test asserts exactly that. An existing test that asserts something the text contradicts is a finding: write the correct test and report the failure.
   - Write tests, in ONE new file, only for requirements that no existing test proves: missing or weakly checked ones, exact boundaries, and above all combinations of requirements (one rule applied while another is in effect, state left behind by a failed or repeated call).
   - Take every expected value from the text, never from what the code returns.
   - Don't repeat what is already covered. Keep it compact: parametrize, no docstrings, no comments that restate the code. If everything is proven already, write nothing and just run the suite.
   - Batch your work: read all the files you need in one command.""",
    "OTHER_TESTS": "the existing tests are",
    "OLD_FAILURES": """   - When a test that existed before this task fails and you have run_on_original_code, run it there before you blame the change. If it fails there too and the task doesn't ask for it to be fixed, report it with status "failed", "failure_cause": "pre_existing" and, as test_id, the test's full id as the test runner prints it (e.g. tests/test_a.py::test_x). overall_status stays "failed"; such failures are checked and set aside afterwards.
""",
    "PASSED_ID": "<name of every test function you added that passed>",
    "TEST_ID": "<test function name>",
    "ACCOUNT": "Tests you added that passed go in `passed` by name only. A failure in an existing test belongs in `results` too.",
})


def _brief(case):
    """A test case without its empty fields."""
    if not isinstance(case, dict):
        return case
    return {k: v for k, v in case.items()
            if v not in ("", None, [], {}) and str(v).strip().lower() != "none"}


def _build_qa_context(task: dict, test_cases: list, code_analysis: dict,
                      workspace: str, spec: dict | None = None,
                      previous_report: dict | None = None) -> str:
    existing_files = _list_workspace_files(workspace)
    parts = [f"LOCAL WORKSPACE: {workspace}\n(Tool paths are relative to this directory: write 'foo.py', not 'workspace/<task>/foo.py' or the absolute path. Commands already run with this directory as cwd.)"]

    if existing_files:
        parts.append("\nWORKSPACE FILES (read relevant ones before writing tests):")
        for f in existing_files:
            parts.append(f"  {f}")
    else:
        parts.append("\nWORKSPACE FILES: (none)")

    parts.append(f"\nTASK: {task.get('description', '')}")

    spec = spec or {}
    if spec.get("acceptance_criteria") or spec.get("edge_cases"):
        parts.append("\nSPEC (the authority when a test and the code disagree):")
        for c in spec.get("acceptance_criteria") or []:
            parts.append(f"  - criterion: {c}")
        for e in spec.get("edge_cases") or []:
            parts.append(f"  - edge case: {e}")

    if previous_report:
        results = [r for r in previous_report.get("results") or [] if isinstance(r, dict)]
        parts.append(
            "\nRE-TEST ROUND: the code was changed after your previous report: "
            f"{previous_report.get('summary', '')}\n"
            "Your tests for the cases below should still be in the workspace. If they "
            "are, run them again and fix or extend them in place: do NOT write another "
            "test file for the same cases.")
        for cmd in list(dict.fromkeys(r["command"] for r in results if r.get("command")))[:5]:
            parts.append(f"  previous command: {cmd}")
        for r in results:
            if r.get("status") in ("failed", "error"):
                parts.append(f"  failed before: {r.get('test_id', '')} {r.get('name', '')}: "
                             f"{str(r.get('error', ''))[:300]}")

    if test_cases:
        parts.append(f"\nTEST CASES TO IMPLEMENT ({len(test_cases)} total):")
        parts.append(json.dumps([_brief(c) for c in test_cases], ensure_ascii=False))

    if code_analysis:
        fns = code_analysis.get("functions", [])
        classes = code_analysis.get("classes", [])
        deps = code_analysis.get("dependencies", [])
        if fns or classes:
            parts.append("\nCODE ANALYSIS SUMMARY:")
            if fns:
                parts.append(f"  Functions: {[f.get('name') for f in fns]}")
            if classes:
                parts.append(f"  Classes: {[c.get('name') for c in classes]}")
            if deps:
                parts.append(f"  Dependencies: {deps}")

    parts.append(format_repo_instructions(task, workspace))

    steering = format_steering_block(task)
    if steering:
        parts.append(steering)

    return "\n".join(parts)


def run_qa_loop(task: dict, test_cases: list, code_analysis: dict,
                workspace: str, runner,
                progress_callback=None, spec: dict | None = None,
                previous_report: dict | None = None) -> dict:
    user_content = _build_qa_context(task, test_cases, code_analysis, workspace,
                                     spec=spec, previous_report=previous_report)
    messages = [
        {"role": "system", "content": QA_SYSTEM_PROMPT if test_cases else QA_GAPS_PROMPT},
        {"role": "user", "content": user_content},
    ]
    raw = run_with_tools(
        messages, runner.definitions, runner,
        model=model_for("qa"),
        idle_timeout=CLAUDE_CODE_QA_LOOP_IDLE_TIMEOUT_SEC,
        agent="qa",
    )
    return _parse_json(raw)
