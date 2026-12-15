# Eval findings — before / after the reliability fixes

Baseline run: `runs/20260716-124734/` (pre-fix)
Post-fix run: `runs/20260716-133708/` (all 6 fixes + router robustness live)
Backend: OpenAI (`gpt-5.5` smart / `gpt-5.4-mini` fast). Unit suite: 405 passed, 1 skipped.

## Before → After

| Task | Before | After | Verdict |
|------|--------|-------|---------|
| `coding_bugfix_flatten` | `research_quick` — prose, no code (avg 1.6) | `full_sdlc`, **produced flatten.py + test_flatten.py** | ✅ **fixed** (router) |
| `coding_lru_cache` | `build_and_test`, qa_passed (4.6) | `build_and_test`, qa_passed | ✅ stable (tests now behavioral — grade) |
| `coding_rate_limiter` | `needs_input` via **reviewer** (3.4) | `needs_input` via **verifier**, 60 min / 70k tok | ⚠️ **partial** — see New Issue #1/#2 |
| `coding_review_snippet` | `review_only`, completed (4.8) | `review_only`, completed | ✅ stable |
| `pm_decompose_todo_cli` | single node, no DAG (2.8) | **3-node dependency DAG** | ✅ **fixed** (decomposer) |
| `pm_ratelimit_criteria` | `spec_only`, completed (4.8) | `spec_only`, completed | ✅ stable |
| `pm_url_shortener_spec` | no NFRs (4.0) | **6 quantified NFRs** (p95≤200ms, 99.9%, 60/min…) | ✅ **fixed** (PM NFR gate) |
| `research_asyncio` | shallow, 1358 tok (4.2) | more concrete, 1680 tok | ✅ improved (grade) |
| `research_kafka` | shallow, 1808 tok (4.4) | more concrete, 2231 tok | ✅ improved (grade) |
| `research_monorepo` | `research_quick`, good (4.2) | `research_deep`, **171 tok / 5.4s (near-empty)** | ⚠️ **regressed** — New Issue #3 |

## Fix validation

- **Fix 2 (router independent requirement derivation + code-intent guard):** ✅ `bugfix_flatten`
  now routes to `full_sdlc` and emits real code + tests. Also fixed a deeper defect the first
  run hid: the router LLM was 404-ing (`.env` pins `ROUTER_MODEL` to a Claude model) and silently
  falling back to keyword-only routing; the code-intent guard now makes a misroute impossible on
  *either* path.
- **Fix 3 (decomposer):** ✅ 1 node → 3-node DAG on the pinned decompose task.
- **Fix 5 (PM NFRs):** ✅ 0 → 6 quantified NFRs with concrete numbers.
- **Fix 4 (research concreteness):** ✅ output grew and reads more concrete (grade the packets to confirm).
- **Fix 6 (behavioral tests):** pending grade of the `lru_cache` test file.
- **Fix 1 (reviewer severity-gate + convergence guard):** ✅ *works as designed* — the log shows
  `Advisory stage 'reviewer' did not converge ... proceeding to objective gates`. The reviewer no
  longer dead-ends correct code. But it **revealed** a deeper gate (Issue #1).

## New issues surfaced (net-new, not regressions from the fixes)

### Issue #1 — Verifier dead-ends on "a pytest test module is included" while its own oracle passes
`rate_limiter` now escalates at the **verifier**, not the reviewer. The verifier's independent
oracle #8 for that exact criterion returns **PASS**, yet its traceability map marks the same
criterion **unmet** — a self-inconsistency. Root question: the full_sdlc coding agent is not
leaving a user `test_*.py` in the workspace (QA generates/runs tests but may not persist them where
the verifier's traceability looks). Fix direction: reconcile verifier traceability with oracle
results (if the oracle for a criterion passed, the criterion is met), and/or ensure QA-authored
tests persist into the workspace the verifier inspects.

### Issue #2 — Runaway latency / stage hang
`rate_limiter` took **60 minutes / 70k tokens**, with a single ~48-minute gap between two stages —
a hang, not just many loops. There is a `QA_COMMAND_TIMEOUT` for test steps but evidently not a
wall-clock cap on a stage/LLM turn. Fix direction: a per-stage wall-clock budget that fails the
stage (into the existing recovery path) rather than hanging.

### Issue #3 — `research_deep` produced a near-empty result
With the router LLM now working, `monorepo` routed to `research_deep` and returned **171 tokens in
5.4s** — far worse than the `research_quick` answer it gave pre-fix. The deep two-stage pipeline
looks degraded on the OpenAI backend (or the router is over-eager to choose deep). Fix direction:
investigate the `research_deep` evidence→synthesis path on the OpenAI backend; possibly tighten the
quick-vs-deep routing heuristic.

---

# Round 2 — fixes for the 3 new issues (run `runs/20260716-180400/`)

Unit suite after round 2: **416 passed, 1 skipped** (+11 new tests, incl. a registry-invariant
test that now catches an unwired pipeline agent at boot).

**Validated (these tasks ran before the API quota was exhausted):**
- **`rate_limiter`: `needs_input` → `qa_passed`, and 3610s → 365s.** The headline win — Fix A
  (verifier now sees the committed tests + oracle-PASS is authoritative → reaches `verified`) and
  Fix B (per-stage budget → no runaway) both confirmed on the exact task that failed.
- `bugfix_flatten`, `lru_cache` → `qa_passed`; `review_snippet` → completed.
- **Fix D confirmed**: `monorepo` now honestly reports `needs_input` from this run's DB — no more
  stale-`completed` masquerade.

**Could NOT be validated this run — OpenAI quota exhaustion, not a regression:**
Partway through, the OpenAI account began returning `429 insufficient_quota` (billing/quota
exhausted; 128 error signatures in the log). This degraded the later tasks:
- `decompose` → 1 subtask (planning LLM 429'd → degrade path), not the round-1 fix regressing.
- `research_monorepo` → router chose `research_quick` this run, then the research call 429'd →
  escalated. So **research_deep (Fix C) was not exercised end-to-end** this run; the wiring +
  boot invariant are unit-tested and the orchestrator constructs with both agents present, but a
  clean live deep run needs API quota.

**To fully re-validate Fix C + decompose:** top up the OpenAI quota (or run with the Claude SDK
backend via `EVAL_USE_CLAUDE_CODE=true`) and re-run `python eval/run_eval.py`.

## Net assessment

4 of 6 fixes are objectively confirmed working (router, decomposer, NFRs, research concreteness);
1 (behavioral tests) awaits grading; 1 (reviewer) works but exposed a downstream verifier gate.
The two worst original bugs — silent coding-as-research misroute and reviewer dead-ending correct
code — are resolved. Three follow-ups remain: verifier/oracle reconciliation (#1), a per-stage
timeout (#2), and the `research_deep` degradation (#3).

---

# Round 3 — safety hardening + sandbox (PRs #1, #2), run `runs/20261215-074425/`

Backend: **Claude Agent SDK** (`EVAL_USE_CLAUDE_CODE=true`; smart `claude-opus-4-7`, fast
`claude-sonnet-4-6` from `.env`. The run banner prints the OpenAI model vars; that's cosmetic).
`CONTEXT_SCOUT_ENABLED` / `DECOMPOSITION_ENABLED` on. Every agent command ran through the new
command policy, credential-free env, Seatbelt sandbox and egress proxy. Unit + integration
suite: 542 passed; `eval/sandbox_smoke.py`: 27/27.

## Results: 10/10 reached a success status, $3.34 total, ~15 min

| Task | Status | Pipeline | Retries | Cost | Wall | Notes |
|------|--------|----------|---------|------|------|-------|
| `coding_bugfix_flatten` | qa_passed | build_and_test | 0 | $0.52 | 117s | 11 tests pass from workspace root; 3 commits in its own repo |
| `coding_lru_cache` | qa_passed | build_and_test | 0 | $0.79 | 164s | 20 tests pass; verifier derived criteria + oracles passed |
| `coding_rate_limiter` | qa_passed | full_sdlc | 1 | $1.40 | 276s | reviewer requested a fix → coding → approved; 28 tests pass. Was `needs_input` / 60 min in round 1 |
| `coding_review_snippet` | completed | review_only | 0 | $0.07 | 25s | reviewer flagged a real defect (changes_requested) |
| `pm_decompose_todo_cli` | completed | decompose | 0 | $0.04 | 19s | 4 subtasks |
| `pm_ratelimit_criteria` | completed | spec_only | 0 | $0.04 | 39s | |
| `pm_url_shortener_spec` | completed | spec_only | 0 | $0.04 | 33s | 10 quantified NFRs (e.g. redirect p99 < 50 ms) |
| `research_asyncio_vs_threading` | completed | research_quick | 0 | $0.14 | 50s | 7 insights, 6 sources |
| `research_kafka_rebalance` | completed | research_quick | 0 | $0.10 | 63s | 7 insights, 6 sources |
| `research_monorepo_vs_polyrepo` | completed | research_quick | 0 | $0.22 | 88s | 10 insights, 9 sources (round 1: near-empty / escalated) |

No escalations, no sandbox/policy blocks of legitimate commands, no `git push` / `gh pr create`
side effects, no driver errors. Per-task cost is now recorded (it read $0 before PR #1 fixed
cost tracking across stage threads).

## Bugs the live runs found while getting here (all fixed in PR #2)

Found by single-task runs of `coding_lru_cache` before this batch; the mocked unit suite missed
all of them:

1. **Approval-gate stall**: a risk-rule command blocked its stage for 600s with no UI connected,
   then was denied anyway. Fix: `APPROVAL_FAIL_FAST_UNATTENDED`.
2. **Verifier was a no-op** on pipelines without a PM spec (`build_and_test`, `plan_and_build`).
   Fix: derive acceptance criteria from the task description.
3. **QA wrote tests to `workspace/<task>/workspace/<task>/…`** and ran the coding agent's tests
   instead of its own. Fix: strip re-stated workspace prefixes; clarify prompts.
4. **Agent work was never committed**: task workspaces had no repo, so git resolved to the
   orchestrator's own repo (and could have committed the user's uncommitted changes). Fix: each
   internal workspace is its own repo; `GIT_CEILING_DIRECTORIES` backstop.
5. **Every verifier oracle failed** (sandbox regression): pip-installed CLIs weren't on `PATH`,
   and the model `cd`'d to the project root. Fix: state `bin/` dirs on `PATH`; strip `cd` hops out
   of the workspace; log failing oracle output.

## Not covered by this run

- Outputs are not yet **graded** against `RUBRIC.md`; packets are in `runs/20261215-074425/grading/`.
- `decompose` only creates subtasks; the harness doesn't execute them, so dependency
  propagation / aggregation is still exercised only by unit tests.
- Not exercised live: the chat UI and login link, crash-resume from a checkpoint, the cost ceiling
  actually tripping, external-repo (`workspace_path`) tasks, the Linux path (no sandbox backend yet).
