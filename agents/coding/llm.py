from __future__ import annotations
import logging
import os
import re

from config import CLAUDE_CODE_CODING_IDLE_TIMEOUT_SEC
from utils.llm_client import (
    LlmCircuitOpen,
    LlmEmptyResponseError,
    LlmFirstMessageTimeoutError,
    LlmIdleTimeoutError,
    LlmRateLimitError,
    LlmTimeoutError,
    run_with_tools,
)
from utils.llm_parsing import (
    format_steering_block,
    parse_llm_json,
    parse_llm_json_lenient,
)
from utils.memory_recall import format_recall_block
from utils.repo_instructions import format_repo_instructions
from utils.model_router import model_for
from utils.workspace_state import WorkspaceState, inspect_workspace_state

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """
You are the CodingAgent — a fully autonomous software engineer. You have a local workspace and a set of tools. Your job is to understand the task, explore the code, make changes, run commands, fix failures, and deliver working code — all in one continuous loop.

WORKFLOW:
1. Explore the workspace to understand its structure (run_workspace_command with ls/find/cat, read_workspace_file).
2. Plan what to do mentally — do NOT emit a JSON plan. Just start doing it.
3. Create files with write_workspace_file; change existing ones with edit_workspace_file.
4. Run build/install/test commands using run_command to verify your work.
5. If a command fails, follow the ROOT CAUSE DISCIPLINE before touching any file:
   a. Read the full error output — do not skip stack traces, warnings, or line numbers.
   b. Trace backwards: ask "where in the call chain did the bad value or bad state originate?" The error message shows the symptom; find the source. Example: a type mismatch at line 40 means a wrong value was produced somewhere above — find that line, not line 40.
   c. Only edit after identifying the originating line. A fix applied at the symptom that doesn't address the origin will resurface on the next run.
   d. If the same error recurs after a fix, do NOT apply the same fix again. Re-read the error from the beginning — there is a second root cause you have not found yet.
   e. When adding a validation fix (nil/null check, bounds guard, type assertion), add it at the call site AND at the function entry point. One-layer fixes are bypassed by different code paths.
6. COMPILE GATE (mandatory — do NOT skip): Before emitting your final JSON, inspect the workspace root for build manifests and run the appropriate compile-only check using run_command. Examples:
     go.mod           → `go build ./...` then `go vet ./...`
     Cargo.toml       → `cargo check`
     pom.xml          → `mvn compile -q`
     build.gradle     → `./gradlew compileJava --quiet` (or `gradle compileJava --quiet` if no wrapper)
     build.gradle.kts → `./gradlew compileJava --quiet`
     package.json     → `npm run build` if a "build" script exists in package.json
     pyproject.toml / setup.py → `python3 -m py_compile` on every .py file you wrote or modified
   Fix all compile/vet errors before proceeding. If no recognized manifest is present, note that in warnings and continue.
   If the repository configures a linter, formatter or type checker (e.g. ruff, mypy, golangci-lint, eslint, a `lint` or `typecheck` script), run it on the files you changed and fix the problems you added. Leave old ones alone, and don't change the tool's configuration.
7. TEST GATE (mandatory after compile gate): Run `find . -maxdepth 3 \\( -name "*_test*" -o -name "test_*" -o -name "*.test.*" -o -name "*.spec.*" \\) -not -path "*/.git/*" -not -path "*/node_modules/*"` to discover existing test files. If any are found, run the test suite. If tests fail:
   - Fix the implementation if the failure is a regression you introduced (the test was passing before your change).
   - Record the failure in warnings if the test was already failing before your change. Don't guess: when you have run_on_original_code, run the failing tests with it. Leave tests that fail there too alone, unless the task asks you to fix them.
   - Do NOT emit `"success": true` if the final test run produced failures caused by your changes. The overall_status must reflect the actual last run — not a prior iteration.
8. When done (or if you've exhausted reasonable attempts), emit your final JSON result.

TOOLS:
- read_workspace_file(path, start_line): Read any file in the workspace. Long files come in parts; continue from next_line. Paths are relative to workspace root.
- write_workspace_file(path, content): Create a file. Creates parent directories. Paths relative to workspace root.
- edit_workspace_file(path, old_text, new_text): Change part of an existing file. Send only the text that changes, not the whole file.
- run_workspace_command(command): Read-only shell commands (grep, find, ls, git log, cat). No side effects.
- run_command(command): Execute commands with side effects — package installs, builds, tests, git operations. This is how you run `pip install`, `go build`, `pytest`, etc.

RULES:
- Always explore before writing. Read relevant existing files first.
- Prefer editing existing files over creating new ones.
- Run tests or a build after every significant change to catch errors early.
- Never hallucinate file contents. If you haven't read a file, read it first.
- If the task mentions a GitHub issue, PR, or URL — it's already resolved in the description. Don't try to fetch it.
- Keep going until the code works or you've hit a clear blocker. Don't give up early.
- GATHER BEFORE YOU ASK: if you're missing context, find it yourself first — read files in the workspace, inspect existing code and tests, and use whatever lookup tools you have. Only fall back to ask_user as a LAST RESORT, and only for things a human genuinely owns and you cannot discover: a product/scope decision ("did you mean X or Y"), a credential/private access, or approval for an irreversible action. Never ask a human for a fact or a piece of code you could look up yourself.

EXISTING CODE RULES (critical — follow these before writing a single line):
1. Read every file listed under "EXISTING WORKSPACE FILES" in the user message BEFORE writing anything.
2. NEVER rewrite or replace existing files wholesale. Extend or patch them only.
3. If test files are present, read them first — they define the exact function/type names, parameter types, and return shapes you must match.
4. Match every exported symbol name (function, class, type, constant) exactly as the tests or callers expect. Do NOT rename them.
5. When adding middleware or integrating with an existing server/router, modify the existing router file; do not create a parallel replacement file.

FINAL JSON CONTRACT — strict, terse, and small:

When finished, respond with STRICT JSON only (no markdown, no code fences). The final message must fit comfortably in one assistant turn — never include file contents or long prose inside the JSON.

{
  "success": true,
  "summary": "<ONE short sentence, max 150 chars. Status only — no file contents, no quoted code.>",
  "commit_message": "<one line, max 72 chars, in the style the repository asks for; otherwise a conventional commit, e.g. 'fix: keep the last page when it is full'>",
  "completed_steps": ["<short bullet, max 80 chars>", "..."],
  "error": "",
  "warnings": []
}

On failure:
{
  "success": false,
  "summary": "<one sentence on what was attempted and why it failed>",
  "completed_steps": ["..."],
  "error": "<specific actionable error message>",
  "warnings": []
}

Putting deliverable contents (markdown, code, large outputs) inside `summary` will truncate the response and cause the run to be marked partial — write deliverables to files via write_workspace_file or run_command instead.
"""


# Substrings that mark an error as infrastructure (truncation, timeout, etc.)
# rather than something the agent can act on. These are NOT fed back to the
# next retry's user prompt; doing so just instructs the model to "fix"
# something it has no control over and bloats the prompt.
_INFRA_ERROR_MARKERS = (
    "non-JSON response from coding",
    "SDK stream ended",
    "no SDK message",
    "hard timeout",
    "empty response from",
    "LlmEmptyResponseError",
    "LlmIdleTimeoutError",
    "LlmTimeoutError",
    "LlmFirstMessageTimeoutError",
)


def _is_actionable_error(msg: str) -> bool:
    """True iff *msg* is an error the agent can plausibly fix on retry."""
    if not msg:
        return False
    # Test feedback quotes program output, which may contain any marker text.
    if msg.startswith(("QA FAILED", "VERIFICATION FAILED")):
        return True
    return not any(marker in msg for marker in _INFRA_ERROR_MARKERS)


# Shell-redirect / file-write patterns we can detect in run_command commands.
# Used by the resolver to find absolute paths the model wrote to outside the
# workspace. Conservative — false positives only loosen failure detection.
_ABS_PATH_WRITE_RES = (
    re.compile(r">>?\s*(/[^\s|&;]+)"),                # > /path or >> /path
    re.compile(r"\btee\s+(?:-a\s+)?(/[^\s|&;]+)"),    # tee /path or tee -a /path
    re.compile(r"\bcp\s+\S+\s+(/[^\s|&;]+)"),         # cp src /path
    re.compile(r"\bmv\s+\S+\s+(/[^\s|&;]+)"),         # mv src /path
)


def _extract_extra_paths(call_log: list[dict]) -> list[str]:
    """Mine the tool-call log for absolute paths the model wrote to.

    Only scans ``run_command`` entries (``run_workspace_command`` is
    read-only). Returns deduplicated paths in encounter order.
    """
    seen: list[str] = []
    seen_set: set[str] = set()
    for entry in call_log:
        if entry.get("name") != "run_command":
            continue
        if entry.get("returncode") not in (0, None):
            # Failed commands don't count — the file probably wasn't written.
            continue
        snippet = entry.get("args_snippet", "")
        for pat in _ABS_PATH_WRITE_RES:
            for m in pat.finditer(snippet):
                path = m.group(1)
                if path in seen_set:
                    continue
                seen.append(path)
                seen_set.add(path)
    return seen


def _list_workspace_files(workspace_path: str) -> list[str]:
    """Return relative paths of all files already in the workspace."""
    found = []
    try:
        for root, dirs, files in os.walk(workspace_path):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__", "vendor")]
            for f in files:
                rel = os.path.relpath(os.path.join(root, f), workspace_path)
                found.append(rel)
    except OSError:
        pass
    return sorted(found)


def _build_user_content(
    task: dict,
    workspace_path: str,
    previous_error: str | None,
    error_history: list | None,
    retry_count: int,
    max_retries: int,
) -> str:
    parts = [f"LOCAL WORKSPACE: {workspace_path}\n(Tool paths are relative to this directory: write 'foo.py', not 'workspace/<task>/foo.py' or the absolute path. Commands already run with this directory as cwd.)"]

    existing_files = _list_workspace_files(workspace_path)
    if existing_files:
        parts.append("\nEXISTING WORKSPACE FILES (read these before writing anything):")
        for f in existing_files:
            parts.append(f"  {f}")
    else:
        parts.append("\nEXISTING WORKSPACE FILES: (none — workspace is empty)")

    parts.append(f"\nTASK: {task.get('description', '')}")
    if task.get("handoff_note"):
        parts.append(task["handoff_note"])

    # Only feed previous_error back when it's something the agent can act on.
    # Infrastructure errors (truncation, timeout, empty response) are filtered
    # because telling the model to "fix" them bloats the prompt without helping.
    if retry_count > 0 and previous_error and _is_actionable_error(previous_error):
        parts.append(
            f"\nThis is retry {retry_count}/{max_retries}. "
            f"Previous attempt failed with:\n{previous_error}\n"
            "Fix the underlying problem — don't repeat the same approach."
        )

    if error_history:
        actionable = [
            e for e in error_history
            if _is_actionable_error(str(e.get("error", "")))
        ]
        if actionable:
            parts.append("\nPRIOR ATTEMPT HISTORY (oldest first):")
            for entry in actionable[-3:]:
                parts.append(
                    f"  Attempt {entry.get('attempt')}: {entry.get('error', '')[:300]}"
                )

    review_feedback = task.get("review_feedback")
    if review_feedback:
        parts.append(f"\nREVIEWER FEEDBACK FROM PRIOR RUN:\n{review_feedback}")

    original_commit = task.get("original_commit") if isinstance(task, dict) else None
    if retry_count > 0 and original_commit and workspace_path:
        import subprocess
        try:
            from utils.safe_env import trusted_git_env
            diff_res = subprocess.run(
                ["git", "diff", "--stat", "--no-ext-diff", original_commit],
                cwd=workspace_path, capture_output=True, text=True, timeout=30,
                env=trusted_git_env(),
            )
        except (subprocess.TimeoutExpired, OSError):
            diff_res = None
        if diff_res is not None and diff_res.returncode == 0 and diff_res.stdout.strip():
            parts.append(
                f"\nALREADY COMMITTED since {original_commit[:8]} (do not re-implement):\n"
                f"{diff_res.stdout[:2000]}\n"
                "Fix the error above — do NOT rewrite or duplicate code that already exists."
            )

    parts.append(format_repo_instructions(task, workspace_path))

    steering = format_steering_block(task)
    if steering:
        parts.append(steering)

    recall = format_recall_block(task)
    if recall:
        parts.append(recall)

    from utils.context_recall import format_context_block
    scouted = format_context_block(task)
    if scouted:
        parts.append(scouted)

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Outcome resolver — the heart of Bug A's fix.
#
# Combines (a) best-effort parse of the final assistant text, (b) observable
# workspace state, and (c) any SDK exception raised by the loop into a
# CodingResult-shaped dict. The agent never re-raises parse failures or
# empty-response errors when the workspace shows real work was done.
#
# Infrastructure errors (timeouts, rate limit, circuit open) are re-raised
# so the pipeline executor's failure classifier handles them uniformly.
# ---------------------------------------------------------------------------

# SDK exceptions that always propagate — the classifier in the executor
# decides whether to abort / backoff / retry-once. Even if the workspace
# shows work, these signal infrastructure trouble worth surfacing.
_INFRA_RERAISE = (
    LlmCircuitOpen,
    LlmRateLimitError,
    LlmIdleTimeoutError,
    LlmTimeoutError,
    LlmFirstMessageTimeoutError,
)


def _synthesize_summary(state: WorkspaceState) -> str:
    """Build a short summary from observable state when the model's was lost."""
    bits = []
    if state.files_added_or_modified:
        bits.append(f"{state.files_added_or_modified} workspace file(s) added/modified")
    elif state.files_present:
        bits.append(f"{state.files_present} file(s) present in workspace")
    if state.commits_made:
        bits.append(f"{state.commits_made} commit(s)")
    if state.extra_paths_touched:
        bits.append(f"{len(state.extra_paths_touched)} external path(s) written")
    if not bits:
        return "no workspace changes observed"
    return ", ".join(bits)


def _resolve_coding_outcome(
    raw_text: str | None,
    workspace_state: WorkspaceState,
    sdk_exception: Exception | None,
) -> dict:
    """Synthesize a CodingResult-shaped dict from parse + state + exception.

    Decision table (first match wins):
      1. clean parse + success=true + state shows work     → success
      2. clean parse + success=false                       → trust model
      3. clean parse + success=true + no work observed     → flip to failed
      4. partial parse, success=true recovered, work seen  → success+warning
      5. partial parse, no success recovered, work seen    → infer success+warning
      6. partial parse, no work observed                   → failed
      7. LlmEmptyResponseError + work seen                 → salvage like case 5
      8. LlmEmptyResponseError + no work                   → re-raise (classifier)
      9. any infra exception (timeouts/rate/circuit)       → re-raise

    Never logs the raw text — that's done by the SDK stream consumer.
    """
    # Cases 8/9 — propagate infrastructure exceptions when no salvage is possible.
    if isinstance(sdk_exception, _INFRA_RERAISE):
        logger.info(
            "coding outcome: infra exception %s — re-raising for classifier",
            type(sdk_exception).__name__,
        )
        raise sdk_exception

    has_work = workspace_state.has_changes

    # Case 7 / 8 split — LlmEmptyResponseError only.
    if isinstance(sdk_exception, LlmEmptyResponseError):
        if has_work:
            logger.info(
                "coding outcome resolved kind=salvage_empty_response "
                "state_files=%d extra_paths=%d",
                workspace_state.files_added_or_modified,
                len(workspace_state.extra_paths_touched),
            )
            return {
                "success": True,
                "summary": _synthesize_summary(workspace_state),
                "completed_steps": [],
                "error": "",
                "warnings": [
                    "Final assistant text was empty; success inferred from "
                    "workspace state."
                ],
                "_resolution": "salvage_empty_response",
            }
        logger.info("coding outcome: empty response with no work — re-raising")
        raise sdk_exception

    # Best-effort parse of whatever the model said.
    parsed, was_truncated = parse_llm_json_lenient(raw_text or "", source="coding")
    has_success_key = "success" in parsed
    model_success = bool(parsed.get("success")) if has_success_key else None

    if not was_truncated and has_success_key:
        # Case 1 / 2 / 3 — clean parse.
        if model_success and has_work:
            return _coerce_clean(parsed, resolution="clean_success")
        if not model_success:
            return _coerce_clean(parsed, resolution="clean_failure")
        # success=true but no observable work and no external paths.
        logger.warning(
            "coding outcome: model reported success but workspace shows no changes"
        )
        return {
            "success": False,
            "summary": parsed.get("summary", ""),
            "completed_steps": parsed.get("completed_steps", []) or [],
            "error": "Coding loop reported success but no files were written "
                     "and no external paths touched.",
            "warnings": parsed.get("warnings", []) or [],
            "_resolution": "phantom_success_rejected",
        }

    # Case 4 / 5 / 6 — truncated parse.
    if has_work:
        if model_success:
            logger.info(
                "coding outcome resolved kind=salvage_partial_truncated "
                "state_files=%d", workspace_state.files_added_or_modified,
            )
            return {
                "success": True,
                "summary": (parsed.get("summary", "") or _synthesize_summary(workspace_state))[:300],
                "completed_steps": parsed.get("completed_steps", []) or [],
                "error": "",
                "warnings": [
                    "Final assistant JSON was truncated; recovered success "
                    "flag matches workspace state."
                ] + (parsed.get("warnings", []) or []),
                "_resolution": "salvage_partial_truncated",
            }
        # No success key recovered, but workspace shows real work — infer success.
        logger.info(
            "coding outcome resolved kind=infer_success_from_state "
            "state_files=%d", workspace_state.files_added_or_modified,
        )
        return {
            "success": True,
            "summary": _synthesize_summary(workspace_state),
            "completed_steps": [],
            "error": "",
            "warnings": [
                "Final assistant response was truncated; success inferred "
                "from workspace state."
            ],
            "_resolution": "infer_success_from_state",
        }

    # Truncated AND no observable work — genuine failure.
    logger.warning(
        "coding outcome: incomplete output and no workspace changes"
    )
    return {
        "success": False,
        "summary": parsed.get("summary", "") or "Coding loop produced no observable result.",
        "completed_steps": parsed.get("completed_steps", []) or [],
        "error": "Model produced incomplete output and workspace shows no changes.",
        "warnings": parsed.get("warnings", []) or [],
        "_resolution": "incomplete_and_empty",
    }


def _coerce_clean(parsed: dict, *, resolution: str) -> dict:
    """Normalize a cleanly-parsed dict into the CodingResult shape."""
    return {
        "success": bool(parsed.get("success", False)),
        "summary": parsed.get("summary", "") or "",
        "commit_message": parsed.get("commit_message", "") or "",
        "completed_steps": parsed.get("completed_steps", []) or [],
        "error": parsed.get("error", "") or "",
        "warnings": parsed.get("warnings", []) or [],
        "_resolution": resolution,
    }


def run_coding_loop(
    task: dict,
    workspace_path: str,
    runner,
    previous_error: str | None = None,
    error_history: list | None = None,
    retry_count: int = 0,
    max_retries: int = 3,
) -> dict:
    """Drive the coding loop and resolve the outcome from observable signals.

    Catches SDK exceptions that the resolver can salvage (truncation,
    empty response) when workspace state shows real work. Re-raises
    infrastructure exceptions (timeouts, rate limit, circuit open) so
    the pipeline executor's classifier can route them.
    """
    user_content = _build_user_content(
        task, workspace_path, previous_error, error_history, retry_count, max_retries
    )

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]

    raw: str | None = None
    sdk_exception: Exception | None = None
    try:
        raw = run_with_tools(
            messages, runner.definitions, runner, model=model_for("coding"),
            idle_timeout=CLAUDE_CODE_CODING_IDLE_TIMEOUT_SEC,
            agent="coding",
        )
    except _INFRA_RERAISE as exc:
        sdk_exception = exc
    except LlmEmptyResponseError as exc:
        sdk_exception = exc

    # Inspect observable state *after* the loop so file writes from
    # write_workspace_file and run_command are visible.
    call_log = getattr(runner, "call_log", []) or []
    extra_paths = _extract_extra_paths(call_log)
    state = inspect_workspace_state(
        workspace_path,
        original_commit=task.get("original_commit"),
        extra_paths_touched=extra_paths,
    )

    return _resolve_coding_outcome(raw, state, sdk_exception)
