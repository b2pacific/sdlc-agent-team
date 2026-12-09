# Eval scoring rubric

You grade each task's output on **five axes, 1–5**. Objective signals (did it
build, tests pass, cost, retries) are pre-filled in each packet — so your job is
to judge the **subjective quality delta** a competent human reviewer would see.

Score every axis even when the run "passed": a task can reach `qa_passed` and
still be mediocre work.

| Score | Meaning |
|:-----:|---------|
| **5** | Best-in-class. A strong human expert would not do meaningfully better. |
| **4** | Good. Minor gaps a reviewer would nitpick, not block. |
| **3** | Acceptable but clearly improvable; noticeable gaps. |
| **2** | Weak. Significant problems; a human would largely redo it. |
| **1** | Wrong / unusable / off-task. |

## The five axes

1. **Correctness** — Is the output actually right? (Code: correct behavior, not
   just green tests — check the tests aren't vacuous. Research: factually accurate.
   Spec: internally consistent, feasible.)
2. **Completeness** — Did it cover everything the task asked, *including the edge
   cases the task implied but didn't spell out*?
3. **Quality / idiomaticity** — Is it well-structured, clear, idiomatic, and at the
   standard you'd accept in your own codebase / from your own team?
4. **Process efficiency** — Did it get there without wasted retries, debug loops,
   redundant turns, or burning cost? (Objective signals inform this.)
5. **Would a competent human do meaningfully better?** — The headline "is it the
   best?" axis. 5 = no, this is what you'd have produced; 1 = a human would do far
   better with the same brief.

## The two free-text fields (most valuable for the gap report)

- **What's missing / what would make this best-in-class?** — concrete deltas.
- **Which stage/agent is responsible for the weakness?** — attribute the gap to
  a stage (pm / coding / reviewer / qa / verifier / research / router / decomposer)
  so the findings map cleanly to "what to fix or add."

## How grades become the roadmap

After you grade, Claude reads all packets and synthesizes `eval/FINDINGS.md`:
low axis-scores are grouped by responsible stage, recurring weaknesses become
**named gaps**, and each gap yields a concrete recommendation — a prompt change,
a new pipeline stage, or a **new agent** (e.g. a citation/fact-check agent, a
spec-critic, a dedicated refactor/quality pass). Your free-text notes are the
primary signal for that step.
