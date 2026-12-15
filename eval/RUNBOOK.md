# Eval Harness Runbook

Everything needed to run the real-world eval suite in a fresh session and reproduce the
grade → root-cause → fix → re-measure loop. Companion to `eval/README.md` (quick start),
`eval/RUBRIC.md` (scoring), and `eval/FINDINGS.md` (results log).

---

## 0. What this suite is

Feeds the agent team ~10 realistic day-to-day tasks (coding / research / PM), runs each
**end-to-end through the real pipeline** (`Orchestrator._run_pipeline`), sandboxed, and emits
a per-task **grading packet**. You grade the packets; findings drive fixes; you re-run to
measure improvement. It measures **output quality**, unlike `tests/` which only proves the
plumbing runs.

---

## 1. Prerequisites — pick a working LLM backend (this is the #1 gotcha)

The harness needs a live LLM backend. There are two, and **the environment usually only has
one working at a time.** Check before running or you'll waste a run.

### Option A — OpenAI backend (default)
- Requires `OPENAI_API_KEY` in `.env` **with quota remaining.**
- Models come from `SMART_MODEL` / `FAST_MODEL` in `.env` (e.g. `gpt-5.5` / `gpt-5.4-mini`).
- The driver forces `USE_CLAUDE_CODE=false` for you.
- **Preflight check** (do this first, every session):
  ```bash
  python - <<'PY'
  import config
  from openai import OpenAI
  r = OpenAI().chat.completions.create(model=config.FAST_MODEL,
      messages=[{"role":"user","content":"reply PONG"}])
  print("OpenAI OK:", r.choices[0].message.content[:20])
  PY
  ```
  A `429 insufficient_quota` here means the key is out of budget — top it up before running,
  or the run will half-complete and escalate everything (we hit exactly this).

### Option B — Claude Agent SDK backend
- Run with `EVAL_USE_CLAUDE_CODE=true`.
- Requires the `claude_agent_sdk` Python package **installed in the same interpreter that runs
  the eval**, plus an authenticated `claude` CLI (or `ANTHROPIC_API_KEY`).
- Models come from `CLAUDE_CODE_SMART_MODEL` / `CLAUDE_CODE_FAST_MODEL` in `.env`.
- **Preflight check:**
  ```bash
  python -c "import claude_agent_sdk; print('SDK OK')"
  ```
  If this `ModuleNotFoundError`s, the SDK backend cannot run in that interpreter — install the
  package (`pip install claude-agent-sdk`, needs Python ≥3.10) or use a machine where it's
  already set up. `utils/llm_client.py` imports it directly, so a missing package fails on the
  first LLM call.

> The `ROUTER_MODEL` trap: `.env` pins `ROUTER_MODEL=claude-sonnet-4-6`. On the OpenAI backend
> that model 404s and the router silently falls back to keyword-only routing. The driver already
> overrides this to `gpt-5.4-mini` when `USE_CLAUDE_CODE=false` (see `run_eval.py` top). If you
> add tasks that rely on the router LLM, keep that override in mind.

---

## 2. Running it

```bash
# from the repo root
python eval/run_eval.py --list                     # list the 10 tasks, no LLM calls
python eval/run_eval.py --only eval_coding_lru_cache   # one task (smoke test — do this first)
python eval/run_eval.py --workflow research        # one family (coding | research | pm)
python eval/run_eval.py                            # full batch (real, bounded LLM spend)
```

Useful env overrides (all optional):
```bash
EVAL_USE_CLAUDE_CODE=true    # use the Claude SDK backend instead of OpenAI
EVAL_ROUTER_MODEL=gpt-4o     # override the router model on the OpenAI backend
SMART_MODEL=gpt-5.4-mini     # pin cheaper models to cut cost
FAST_MODEL=gpt-5.4-mini
STAGE_WALLCLOCK_BUDGET_SEC=900   # per-stage hang cap (coding/qa/evidence default 1800)
```

A full run takes ~15–40 min depending on backend/latency. **Always smoke-test with `--only`
first** to confirm the backend works before spending on all 10.

### Running it in the background (recommended for the full batch)
It's long-running, so background it and watch progress:
```bash
python eval/run_eval.py > /tmp/eval.log 2>&1 &
# then tail per-task results:
grep -E "^\[[0-9]+/|^        status=|\[eval\] done" /tmp/eval.log
```

---

## 3. Sandbox guarantees (safe to run)

- **Dedicated eval DB per run** (`runs/<ts>/eval.db`) — never touches `tasks.db`.
- `git push` / `gh pr create` are gated by seeded risk rules and **denied headlessly** — no
  external artifacts escape. Coding tasks are self-contained (no external repo touched).
- **Caveat — workspace reuse:** artifacts land in the repo's gitignored `workspace/<task_id>/`
  and `outputs/<task_id>.json`, which **persist across runs**. A coding task can therefore build
  on a prior run's files (you'll see low token counts on a repeat). To force a clean run:
  ```bash
  rm -rf workspace/eval_* outputs/eval_*.json
  ```
  Task *status* is always read from the run's own eval DB, so it's never stale — only the
  workspace can carry over.

---

## 4. Reading the output

```
eval/runs/<timestamp>/
  eval.db                 isolated DB for the run (source of truth for status)
  SUMMARY.md              per-task: expected→routed pipeline, status, retries, tokens, wall, side-effects
  raw/<task_id>.json      captured output + objective signals + workspace file list
  raw/<task_id>.log       trimmed run log — grep here to diagnose a failure/escalation
  grading/<task_id>.md    the packet you fill in  ← start here
```

Read `SUMMARY.md` first. Flags to look for:
- `⚠️` next to a route = routed pipeline differs from the task's `expect_pipeline` (judge if wrong).
- `needs_input` / `failed` status = the task escalated — open `raw/<id>.log` and grep the task_id
  for `escalat|error|429|circuit|retries exhausted` to see which stage and why.
- `⚠️` in the side-effects column = a `git push`/`gh pr create` appeared in logs (should be `none`).

---

## 5. Grading

Fill in each `grading/<task_id>.md` against `eval/RUBRIC.md`: 5 axes (Correctness,
Completeness, Quality, Process efficiency, "Would a human do meaningfully better?"), 1–5, plus
two free-text fields (what's missing; which stage/agent is responsible). Objective signals are
pre-filled so you only judge the subjective delta.

**Faster option (Claude-assisted):** have Claude read the produced artifacts and pre-draft a
grade into each packet ("correct me"), then you adjust. In this project that was done by
fanning out parallel sub-agents (one per workflow), each reading the code/research/spec, running
the tests where relevant, and writing a draft rubric into its packets — then Claude consolidated
a scorecard. You can just ask Claude: *"grade the packets in runs/<ts>/grading and draft scores I
can correct."*

---

## 6. The full improvement loop (what we ran)

1. **Run** the suite → grading packets.
2. **Grade** → identify low-scoring tasks and the responsible stage/agent.
3. **Root-cause** each gap in code (don't fix from the symptom — trace the stage). Parallel
   read-only investigator sub-agents work well here.
4. **Fix** at the root; add unit tests; keep `tests/` green:
   ```bash
   rtk proxy python -m pytest tests/ -q        # or: python -m pytest tests/ -q
   ```
5. **Re-run** the suite and diff against the prior `runs/<ts>/SUMMARY.md`.
6. **Record** before/after in `eval/FINDINGS.md`.

Rounds already completed are in `eval/FINDINGS.md` (router misroute, reviewer non-convergence,
decomposer no-op, research shallowness, PM NFRs, brittle tests → then verifier evidence
starvation, stage-timeout runaway, unwired research_deep, measurement integrity).

---

## 7. Known gotchas (learned the hard way)

| Symptom | Cause | What to do |
|---|---|---|
| Every task escalates / `tok=0` mid-run | OpenAI `429 insufficient_quota` | Top up quota; re-run. Preflight (§1) first. |
| `ModuleNotFoundError: claude_agent_sdk` | SDK backend selected but package not installed | `pip install claude-agent-sdk` (Py≥3.10) or use OpenAI. |
| Unpinned coding task routes to research (old) | router LLM 404 (claude ROUTER_MODEL) → keyword fallback | Fixed: driver overrides ROUTER_MODEL on OpenAI + code-intent guard. |
| Repeat run shows tiny token counts | workspace reuse across runs | `rm -rf workspace/eval_* outputs/eval_*.json` for a clean run. |
| SUMMARY status contradicts the result body | (old) stale `outputs/<id>.json` from a prior run | Fixed: status now read from the run's eval DB; escalation writes authoritative output. |
| One task runs for tens of minutes | (old) no per-stage wall-clock cap | Fixed: `STAGE_WALLCLOCK_BUDGET_SEC`; tune if a legit stage needs longer. |

---

## 8. Force a fully clean run

```bash
rm -rf workspace/eval_* outputs/eval_*.json     # clear carried-over artifacts
python eval/run_eval.py --only eval_research_asyncio_vs_threading   # cheap backend smoke test
python eval/run_eval.py                          # full batch once smoke test passes
```

The tasks themselves live in `eval/tasks/*.json` (add/edit to extend coverage — each is a normal
task JSON with `task_id`, `description`, optional `workflow`/`difficulty`/`expect_pipeline`, and
an optional `Pipeline type: <name>` line in the description to pin routing).

---

## 9. Live delivery test repository

A dedicated **private** GitHub repository for testing the `deliver` stage (Phase 3:
push → draft PR → CI watch) against real GitHub. Keep it; it is a shared test fixture.

| | |
|---|---|
| Repository | [`b2pacific/sdlc-agent-delivery-test`](https://github.com/b2pacific/sdlc-agent-delivery-test) (private) |
| Default branch | `main` |
| Baseline on `main` | one commit, "Initial calculator": `calc.py` (`add(a, b)`), `test_calc.py`, `README.md`, `.gitignore` |
| CI | none (no workflows), so delivery reports `ci_status="none"` |
| Access | the `b2pacific` account via `gh` keyring login (`GIT_IDENTITY=user`) |
| Created | 2026-12-15 |

**Rules for using it**
- Never push to `main` or rewrite its history: tests rely on the baseline.
- Test runs create their own `feature/deliv_live_<timestamp>` branch and draft PR, and
  clean them up afterwards. PR #1 (`feature/deliv_multiply`) is the first live delivery,
  kept as a reference example.
- To test the CI-failure loop later, add a workflow **on a branch**, not on `main`, or
  create a separate repo, so the no-CI baseline stays intact.

**Run the live test** (about $1 of LLM credit, about 3–4 minutes):

```bash
python eval/delivery_live.py          # 12 checks; exit 1 on any failure; cleans up
python eval/delivery_live.py --keep   # leave the PR open to inspect
DELIVERY_TEST_REPO=owner/name python eval/delivery_live.py   # another repo
```

It clones the repo fresh into a temp dir and runs a real `build_and_test` task with
`Deliver: pr` through the full pipeline. It then checks on GitHub (not via the agent's
own report):
- the result is `qa_passed` + verified;
- the PR is an open draft against `main`, from the agent branch;
- the PR has no verifier oracle files, a clean title, and no control lines in its body;
- `main` is untouched.

It also checks that a re-run reuses the same PR and that delivering from `main` is
refused.

**Gotcha:** in `GIT_IDENTITY=user` mode, `gh` must use the keyring login. A
`GITHUB_TOKEN` in `.env` overrides it, and a stale one makes every call fail with HTTP
401. The delivery agent and this script both strip it (`GitHubClient._build_gh_env`).
