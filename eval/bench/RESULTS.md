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
