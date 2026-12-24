# Team vs Claude Code — results log

Benchmark: `eval/bench_vs_claude_code.py` (see `CLAUDE.md` → "Benchmark vs Claude Code").
Scoring uses hidden acceptance tests that neither system sees. Claude Code runs headless
(`claude -p`) in its own bash sandbox, with the same network allowlist and model.

## Baseline — 2026-12-15 (6 tasks, model `claude-opus-4-7`)

| Task | Difficulty | Team | Claude Code |
|---|---|---|---|
| lru_cache | easy | ✅ 8/8 · $0.66 · 141s (build_and_test) | ✅ 8/8 · $0.95 · 46s |
| duration_parser | medium | ✅ 35/35 · $1.14 · 172s (full_sdlc) | ✅ 35/35 · $0.72 · 63s |
| token_bucket | medium | ✅ 11/11 · $1.07 · 205s (full_sdlc) | ✅ 11/11 · $0.93 · 67s |
| pagination_bugfix | medium | ✅ 10/10 · $0.97 · 156s (full_sdlc) | ✅ 10/10 · $0.82 · 42s |
| inventory_feature | medium | ✅ 6/6 · $1.50 · 200s (full_sdlc) | ✅ 6/6 · $1.26 · 82s |
| flatten_dict | hard | ✅ 10/10 · $0.32 · 45s (plan_and_build) | ✅ 10/10 · $0.96 · 46s |
| **Total** | | **6/6 · 80/80 · $5.66 · 918s** | **6/6 · 80/80 · $5.64 · 345s** |

No human was needed by either system.

**Verdict: no measurable advantage yet.** Correctness and cost are tied, and Claude Code
is 2.7× faster.

Findings:
- **The benchmark is saturated.** Both systems scored 100%, so it can't separate them.
  It needs a harder tier: larger and multi-file codebases, specs with traps, and edge
  cases a single pass tends to miss. That is where review and independent verification
  should pay off.
- **The team over-processes precise specs.** 4 of 6 tasks went to `full_sdlc` (PM +
  reviewer), which accounts for most of the speed gap.
- **`flatten_dict` went to `plan_and_build`,** which runs no QA and no verifier. It passed,
  but skipping verification is the wrong trade-off for the team's core advantage.
- **Infrastructure:** the first attempt exhausted the Claude subscription's 5-hour limit
  mid-run. That exposed the usage-limit and misrouting bugs fixed in commit 57cd481, and
  the runner now waits out limits instead of scoring them as losses.

Runs: `eval/bench/runs/20261215-184808` (lru_cache), `…-185155` (partial; flatten_dict
invalid because of the usage limit), and the final run for the remaining 4 tasks.
Run artefacts are git-ignored.

<!-- run 20261218-183406 -->
## Run 20261218-183406

Code: `not recorded`. Smart model: `claude-opus-4-7`.

| System | Fully solved | Hidden tests passed | Cost | Wall time | Human needed |
|---|---|---|---|---|---|
| team | 1/2 | 100/101 | $8.50 | 1646s | 0 |
| claude_code | 1/3 | 125/128 | $8.42 | 1487s | 0 |

### Per task

| Task | Difficulty | System | Pipeline | Hidden tests | Status | Cost | Wall |
|---|---|---|---|---|---|---|---|
| bank_transfers | expert | team | build_and_test | ✅ 42/42 | qa_passed | $2.90 | 531s |
| bank_transfers | expert | claude_code | — | ✅ 42/42 | completed | $2.82 | 457s |
| cron_next | expert | team | build_and_test | ❌ 58/59 | qa_passed | $5.60 | 1115s |
| cron_next | expert | claude_code | — | ❌ 58/59 | completed | $3.77 | 769s |
| job_queue_bugs | expert | claude_code | — | ❌ 25/27 | completed | $1.83 | 260s |
| job_queue_bugs | expert | team | build_and_test | ⚠️ invalid (usage limit) 24/27 | usage_limit | $1.47 | 3132s |
<!-- end 20261218-183406 -->

<!-- run 20261222-221239 -->
## Run 20261222-221239

Code: `not recorded`. Smart model: `claude-opus-4-7`.

| System | Fully solved | Hidden tests passed | Cost | Wall time | Human needed |
|---|---|---|---|---|---|
| team | 0/1 | 57/59 | $2.78 | 734s | 0 |

### Per task

| Task | Difficulty | System | Pipeline | Hidden tests | Status | Cost | Wall |
|---|---|---|---|---|---|---|---|
| cron_next | expert | team | build_and_test | ❌ 57/59 | qa_passed | $2.78 | 734s |
<!-- end 20261222-221239 -->

<!-- run 20261222-225454 -->
## Run 20261222-225454

Code: `not recorded`. Smart model: `claude-opus-5-6`.

| System | Fully solved | Hidden tests passed | Cost | Wall time | Human needed |
|---|---|---|---|---|---|
| team | 1/1 | 59/59 | $1.20 | 316s | 0 |

### Per task

| Task | Difficulty | System | Pipeline | Hidden tests | Status | Cost | Wall |
|---|---|---|---|---|---|---|---|
| cron_next | expert | team | build_and_test | ✅ 59/59 | qa_passed | $1.20 | 316s |
<!-- end 20261222-225454 -->

<!-- run 20261222-231818 -->
## Run 20261222-231818

Code: `not recorded`. Smart model: `claude-opus-5-6`.

| System | Fully solved | Hidden tests passed | Cost | Wall time | Human needed |
|---|---|---|---|---|---|
| team | 8/8 | 149/149 | $6.86 | 2015s | 0 |

### Per task

| Task | Difficulty | System | Pipeline | Hidden tests | Status | Cost | Wall |
|---|---|---|---|---|---|---|---|
| bank_transfers | expert | team | build_and_test | ✅ 42/42 | qa_passed | $2.03 | 468s |
| duration_parser | medium | team | build_and_test | ✅ 35/35 | qa_passed | $0.60 | 175s |
| flatten_dict | hard | team | build_and_test | ✅ 10/10 | qa_passed | $0.54 | 168s |
| inventory_feature | medium | team | build_and_test | ✅ 6/6 | qa_passed | $0.56 | 170s |
| job_queue_bugs | expert | team | build_and_test | ✅ 27/27 | qa_passed | $1.43 | 502s |
| lru_cache | easy | team | build_and_test | ✅ 8/8 | qa_passed | $0.58 | 178s |
| pagination_bugfix | medium | team | build_and_test | ✅ 10/10 | qa_passed | $0.44 | 140s |
| token_bucket | medium | team | build_and_test | ✅ 11/11 | qa_passed | $0.70 | 214s |
<!-- end 20261222-231818 -->

<!-- run 20261224-180350 -->
## Run 20261224-180350

Code: `ed06b17`. Smart model: `claude-opus-5-6`.

| System | Fully solved | Hidden tests passed | Cost | Wall time | Human needed |
|---|---|---|---|---|---|
| team | 9/9 | 208/208 | $4.79 | 1478s | 0 |
| claude_code | 9/9 | 208/208 | $2.64 | 390s | 0 |

### Per task

| Task | Difficulty | System | Pipeline | Hidden tests | Status | Cost | Wall |
|---|---|---|---|---|---|---|---|
| bank_transfers | expert | team | build_and_test | ✅ 42/42 | qa_passed | $1.07 | 290s |
| bank_transfers | expert | claude_code | — | ✅ 42/42 | completed | $0.53 | 102s |
| cron_next | expert | team | build_and_test | ✅ 59/59 | qa_passed | $0.79 | 252s |
| cron_next | expert | claude_code | — | ✅ 59/59 | completed | $0.43 | 88s |
| duration_parser | medium | team | build_and_test | ✅ 35/35 | qa_passed | $0.30 | 96s |
| duration_parser | medium | claude_code | — | ✅ 35/35 | completed | $0.21 | 23s |
| flatten_dict | hard | team | build_and_test | ✅ 10/10 | qa_passed | $0.35 | 115s |
| flatten_dict | hard | claude_code | — | ✅ 10/10 | completed | $0.21 | 24s |
| inventory_feature | medium | team | build_and_test | ✅ 6/6 | qa_passed | $0.31 | 101s |
| inventory_feature | medium | claude_code | — | ✅ 6/6 | completed | $0.21 | 21s |
| job_queue_bugs | expert | team | build_and_test | ✅ 27/27 | qa_passed | $0.85 | 252s |
| job_queue_bugs | expert | claude_code | — | ✅ 27/27 | completed | $0.41 | 59s |
| lru_cache | easy | team | build_and_test | ✅ 8/8 | qa_passed | $0.35 | 121s |
| lru_cache | easy | claude_code | — | ✅ 8/8 | completed | $0.19 | 18s |
| pagination_bugfix | medium | team | build_and_test | ✅ 10/10 | qa_passed | $0.25 | 89s |
| pagination_bugfix | medium | claude_code | — | ✅ 10/10 | completed | $0.21 | 21s |
| token_bucket | medium | team | build_and_test | ✅ 11/11 | qa_passed | $0.52 | 161s |
| token_bucket | medium | claude_code | — | ✅ 11/11 | completed | $0.24 | 33s |

Team cost by stage (from the run log): verifier $1.67, coding $1.42 (commit messages $0.06),
qa $0.92 (commit messages $0.07), test_designer $0.65, context_scout $0.13, router and
memory $0.12. The stages add up to $4.91: the task cost left out the router and memory calls.

- Quality is tied. The team costs 1.8x as much and takes 3.8x as long.
- Two thirds of the team's money goes on checking. Three stages write tests for the same
  code: the coding agent, QA (from test design's list) and the verifier.
- One run per task, so small differences are noise.
<!-- end 20261224-180350 -->

## Planted bugs, 2026-12-24 (4 of 15 cases, one run each)

`eval/bug_catch/run.py` on branch `perf/cheaper-checking` (uncommitted, on top of `ed06b17`).
Only the stages after coding run. "Before" is what those stages cost on the same code in
run 20261224-180350.

| Case | Result | Checking before | Checking now |
|---|---|---|---|
| clean_bank_transfers | accepted (correct) | $0.69, 186s | $0.30, 84s |
| clean_cron_next | accepted (correct) | $0.49, 153s | $0.27, 96s |
| bank_failed_transfer_opens_fee_account | caught by QA | not run | $0.10 |
| cron_star_step_is_unrestricted | caught by QA | not run | $0.09 |

- Checking the same correct code costs 52% less ($1.18 to $0.57).
- Both bugs were caught by QA for the right reason. The verifier wasn't needed, so this
  says nothing about what the verifier still catches.
- If all 9 tasks save as much, the team's total goes from $4.91 to about $3.20, still about
  1.2x Claude Code's $2.64. Not measured yet.

## Verifier on Opus 5.6 vs Sonnet 5.6, 2026-12-24 (6 cases each, one run per case)

Only the verifier ran, told that QA had found nothing: `eval/bug_catch/run.py --verifier-only`.
Both at medium effort. Raw data: `eval/bench/runs/bugs-20261224-185209.json`.

| Case | Opus 5.6 | Sonnet 5.6 |
|---|---|---|
| bank_reverse_ignores_frozen_receiver | caught, $0.14 | caught, $0.09 |
| bank_loaded_bank_forgets_reversals | caught, $0.16 | caught, $0.09 |
| cron_fires_at_skipped_local_time | caught, $0.14 | caught, $0.07 |
| queue_backoff_starts_when_noticed | caught, $0.20 | caught, $0.07 |
| clean_bank_transfers | accepted, $0.17 | accepted, $0.11 |
| clean_job_queue_bugs | accepted, $0.16 | accepted, $0.07 |
| **Total** | **4/4 bugs, 0/2 wrong rejections, $0.97** | **4/4 bugs, 0/2 wrong rejections, $0.50** |

- Every rejection named the planted bug, shown by a failing test the verifier wrote.
- The verifier now runs on Sonnet 5.6 (`CLAUDE_CODE_VERIFIER_MODEL`): 48% cheaper here.
- Estimated team total for the 9 tasks: about $2.70, against $4.91 before and $2.64 for
  Claude Code. Not measured yet.

<!-- run 20261224-185529 -->
## Run 20261224-185529

Code: `ed06b17-dirty`. Smart model: `claude-opus-5-6`.

| System | Fully solved | Hidden tests passed | Cost | Wall time | Human needed |
|---|---|---|---|---|---|
| team | 9/9 | 208/208 | $2.56 | 805s | 0 |

### Per task

| Task | Difficulty | System | Pipeline | Hidden tests | Status | Cost | Wall |
|---|---|---|---|---|---|---|---|
| bank_transfers | expert | team | build_and_test | ✅ 42/42 | qa_passed | $0.80 | 216s |
| cron_next | expert | team | build_and_test | ✅ 59/59 | qa_passed | $0.48 | 160s |
| duration_parser | medium | team | build_and_test | ✅ 35/35 | qa_passed | $0.14 | 49s |
| flatten_dict | hard | team | build_and_test | ✅ 10/10 | qa_passed | $0.14 | 53s |
| inventory_feature | medium | team | build_and_test | ✅ 6/6 | qa_passed | $0.14 | 47s |
| job_queue_bugs | expert | team | build_and_test | ✅ 27/27 | qa_passed | $0.40 | 115s |
| lru_cache | easy | team | build_and_test | ✅ 8/8 | qa_passed | $0.12 | 44s |
| pagination_bugfix | medium | team | build_and_test | ✅ 10/10 | qa_passed | $0.12 | 44s |
| token_bucket | medium | team | build_and_test | ✅ 11/11 | qa_passed | $0.22 | 77s |

Team cost by stage: coding $1.42, qa $0.47, verifier $0.41, context_scout $0.11, router $0.07, memory $0.07.

Compared with run 20261224-180350 (same day, same tasks, router and memory included in both):

| | Team before | Team now | Claude Code (run 20261224-180350) |
|---|---|---|---|
| Hidden tests | 208/208 | 208/208 | 208/208 |
| Cost | $4.91 | $2.56 | $2.64 |
| Time | 1478s | 805s | 390s |
| Checking stages | $3.24 | $0.88 | - |

- The team costs 48% less and is level with Claude Code. $0.08 is within the noise of one
  run per task. It still takes about twice as long.
- Cheaper than Claude Code on the small tasks, dearer on bank_transfers ($0.80 vs $0.53).
- On bank_transfers QA sent the code back once, over amounts passed as int subclasses. That
  is arguably stricter than the task asks, and it paid for an extra round.
- Checking strength was tested on 6 of the 10 planted bugs (2 with QA, 4 with only the
  verifier), all caught.
<!-- end 20261224-185529 -->

## One live full_sdlc task, 2026-12-24 (token_bucket, one run)

Commit `335cb2d`, pipeline pinned with `Pipeline type: full_sdlc`. Context scout, PM, coding,
reviewer, QA and verifier ran; deliver was skipped (opt-in).

| Pipeline | Hidden tests | Cost | Time |
|---|---|---|---|
| full_sdlc | 11/11 | $0.62 | 133s |
| build_and_test (run 20261224-185529) | 11/11 | $0.22 | 77s |

By stage: reviewer $0.24, coding $0.22, qa $0.06, verifier $0.04, pm $0.03, context_scout $0.03,
memory $0.01 (no router call: the pipeline was pinned).

- The spec's 7 criteria and 6 edge cases reached the verifier, which judged all 13.
- The reviewer (Opus 5.6) is now the dearest stage. It sent the code back once, and that round
  (second coding pass and second review) cost $0.19.
- The blocking finding was a test that sleeps for 0.05s. The task doesn't forbid that: the PM
  stage added "no sleeping" to the spec. The same round also fixed a real minor bug (refilled
  tokens lost when the clock steps back).
- There is no full_sdlc run from before the cost changes to compare with.

## Old test failures and planted bugs, 2026-12-25 (one run each unless noted)

Agents can now run a failing test on the code as it was before the task
(`utils/original_code.py`). Task: add a function to a module where two unrelated tests
already failed. "Without" is the same code with the tool turned off.

| Pipeline | Tool | Result | Cost | Time | Retries |
|---|---|---|---|---|---|
| build_and_test | without | stuck in needs_input, code correct | $0.93 | 307s | 8 |
| build_and_test | with | qa_passed | $0.15 | 50s | 0 |
| full_sdlc | with | qa_passed | $0.28 | 77s | 0 |

`eval/bug_catch`: 10/10 planted bugs caught (all by QA), 1/5 clean cases wrongly rejected, $1.49.

- The rejected one is `clean_flatten_dict`, over `flatten({}, sep='')`: the code raises, QA expects
  `{}`. Not new: in 5 repeats each, the version before this change rejected it 4 times and this
  one 2 times. The task says "an empty top-level dict returns {}", so QA has a point and the
  case may need changing.
