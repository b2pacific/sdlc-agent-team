# Real-world eval harness

Measures the **quality of what the agent team produces** on realistic, everyday
tasks — the complement to the pytest suite (which only proves the plumbing runs).
Runs each task end-to-end through the real pipeline, then hands you a **grading
packet** per task. You grade; Claude turns your grades into a gap→agent roadmap.

## Why this exists

`tests/` answers *"does the pipeline route, retry, and not crash?"* (mechanical,
pass/fail). This harness answers *"is the work good — as good as a competent human
would produce, and if not, what's missing and which agent should fix it?"*. It is
the broad-coverage successor to `docs/BENCHMARK_FINDINGS.md`, which only covered
coding katas with objective pass/fail.

## What it covers

10 curated tasks across the workflows you actually use day-to-day:

- **Coding / SDLC** — rate limiter + tests, LRU cache + tests, a bug-fix, a code review.
- **Research & knowledge** — asyncio vs threading, Kafka rebalancing, monorepo vs polyrepo.
- **PM / planning** — a product spec, acceptance criteria, and a task decomposition.

See `tasks/*.json` (each tagged with `workflow`, `difficulty`, `expect_pipeline`).

## Sandbox guarantees (no real side effects)

- Runs against a **dedicated eval DB** per run (`runs/<ts>/eval.db`) — never touches
  `tasks.db`.
- `git push` / `gh pr create` are gated by the seeded risk rules and denied in this
  headless run; coding tasks are self-contained, so no external repo is touched.
- Backend defaults to **OpenAI** (`USE_CLAUDE_CODE=false`) because the Claude Agent
  SDK isn't importable in every environment. Where it is installed, run with
  `EVAL_USE_CLAUDE_CODE=true` to exercise the Claude backend instead.

## Run it

```bash
python eval/run_eval.py --list                 # list the tasks
python eval/run_eval.py --only <task_id>        # one task (good for a smoke test)
python eval/run_eval.py --workflow research     # one family
python eval/run_eval.py                         # full batch (real, bounded LLM spend)
```

Cost is bounded by the governor (`TASK_COST_CEILING_USD`, default $2/task). To pin
cheaper models: `SMART_MODEL=gpt-5.4-mini FAST_MODEL=gpt-5.4-mini python eval/run_eval.py`.

## Output

```
runs/<timestamp>/
  eval.db                 isolated database for the run
  SUMMARY.md              per-task status / routing / tokens / wall-time / side-effects
  raw/<task_id>.json      captured output + objective signals + workspace file list
  raw/<task_id>.log       trimmed run log (for debugging a failure)
  grading/<task_id>.md    the packet YOU fill in  ← start here
```

## The workflow

1. `python eval/run_eval.py` → produces `runs/<ts>/`.
2. Skim `SUMMARY.md` for routing mismatches / failures / side-effect warnings.
3. Open each `grading/<task_id>.md`, read what the team produced, and fill in the
   rubric (see `RUBRIC.md`). The two free-text fields matter most.
4. Tell Claude the run directory; it synthesizes `eval/FINDINGS.md` — the gaps and
   the recommended new agents/stages, prioritized.

`runs/` is git-ignored (throwaway). `tasks/`, `run_eval.py`, `RUBRIC.md`,
`README.md`, and the eventual `FINDINGS.md` are the durable parts.
