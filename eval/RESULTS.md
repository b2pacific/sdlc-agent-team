# What the measurements say

A part stays in this project only if it still helps with the current models.

## The agent pipeline: removed

Nine coding tasks with hidden tests, Opus 5.6, December 2026: the old team of agents (planner, coder,
reviewer, tester, verifier) against plain Claude Code.

| | Hidden tests passed | Cost | Time |
|---|---|---|---|
| Team of agents | 208/208 | $2.56 | 805s |
| Claude Code alone | 208/208 | $2.64 | 390s |

Same result in twice the time, so the pipeline is gone. It is kept at the git tag `pre-session-hub`.

## The independent check: kept, optional

`python eval/bug_catch/run.py` gives the checker finished code: 10 versions with one planted bug that
the code's own tests miss, and 5 correct ones.

| Checker | Bugs caught | Correct code rejected | Cost |
|---|---|---|---|
| Old tester and verifier agents | 10/10 | 1/5 | not compared |
| `hub/checker.py`, Sonnet 5.6, 2 January 2027 | 10/10 | 0/5 | $2.93 |

After that run the prompt was made stricter (a reproduced problem is never a pass). The correct versions were run
again with it: 0/5 rejected, $1.00. The buggy ones were not.

Fifteen small cases, run once: enough to see that it works, not to compare models closely. Run it again
when the model or the prompt changes. If sessions stop leaving such bugs, remove the checker too.
