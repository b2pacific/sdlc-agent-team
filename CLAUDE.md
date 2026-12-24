# AI Agents — E2E SDLC Automation

A multi-agent system that automates the end-to-end Software Development Lifecycle using LLM-powered agents coordinated by a central orchestrator with dynamic pipeline routing.

## Architecture

The `Orchestrator` uses an **LLM-powered router** to dynamically determine which agents are needed for each task. Instead of a fixed pipeline, the router classifies the task and selects from predefined pipeline templates. Tasks are stored in a SQLite database (`tasks.db`).

### Dynamic Pipeline Routing

When a task is picked up, the router LLM classifies it and selects a pipeline template:

| Template | Stages | Use Case |
|----------|--------|----------|
| `full_sdlc` | PM → Coding → Reviewer → QA → Verifier → (Deliver, opt-in) | Building new code from a description (Verifier gates the terminal status on acceptance-criteria + independent oracles) |
| `research_quick` | Research | Knowledge queries, explanations, summaries |
| `research_deep` | ResearchInvestigator → ResearchSynthesizer | Multi-source research where every claim must be verified first |
| `spec_only` | PM | Requirements / user stories only |
| `review_only` | Reviewer | Reviewing existing code |
| `review_deep` | EvidenceCollector → ReviewSynthesizer | Evidence-backed review (e.g. dependency upgrades); see **Deep Review Pipeline** |
| `qa_only` | TestDesigner → QA | Testing existing code (lists cases AND runs them) |
| `test_design` | TestDesigner | List test cases for existing code without executing them |
| `plan_and_build` | Coding | Quick prototypes, no review/test |
| `build_and_test` | Coding → QA → Verifier → (Deliver, opt-in) | Code + tests + acceptance verification, no formal review |
| `productivity` | Productivity | Email and calendar management |
| `content_create` | Content | Draft or publish social content |
| `curate` | Research | Fetch and summarise RSS feeds / URLs |
| `briefing` | Synthesis | Personal daily briefing across all sources |
| `knowledge_ingest` | Knowledge | Ingest a document/URL into the second brain |
| `knowledge_query` | Knowledge | Query the second brain with semantic search |
| `monitor` | Monitor | Register a monitor from a plain request ("Monitor acme/api for new issues") |
| `decompose` | Decomposer → (parts run as their own tasks) → Coding → QA → Verifier → (Deliver, opt-in) | Split one large, multi-part task into a dependency DAG of sub-tasks (opt-in; `DECOMPOSITION_ENABLED`) |

Falls back to `full_sdlc` if the router LLM call fails.

When `CONTEXT_SCOUT_ENABLED=true`, a `context_scout` stage is **prepended** to `full_sdlc`, `build_and_test`, `plan_and_build`, and `review_deep` — it gathers the repos/files/docs the task needs (local → GitHub → web) before the pipeline commits, and sets `workspace_path` when it confidently locates the target repo. Both `context_scout` and `decompose` are off by default (see **Autonomy**).

### Task Status Flows

```
pending → (routed to pipeline) → completed / qa_passed / failed / qa_exhausted / cancelled
                              ↘ needs_input (paused, awaiting a human answer) → pending (resumed)
pending (a dependency ended failed / qa_exhausted / cancelled) → failed ("dependency_failed: ...")
```

Dependencies are satisfied only by a **successful** terminal status (`qa_passed`/`completed`). A dependency that fails or is cancelled fails its dependents (transitively, one dispatch cycle per level) instead of letting them build on broken work or wait forever.

Crash recovery resumes, not restarts: the executor records `checkpoint_stage` at every stage start, and `db.reset_stale_tasks` turns it into `resume_from` for resumable stages (`coding`, `reviewer`, `test_designer`, `verifier`; `qa` steps back to `test_designer` in pipelines that have one). The orphan sweep only resets tasks that are **not** owned by a live worker thread; slow-but-alive tasks are left alone (wedged stages are bounded by `STAGE_WALLCLOCK_BUDGET_SEC`).

Per-stage statuses: `decomposing`, `scouting_context`, `spec_generation`, `coding`, `reviewing`, `designing_tests`, `qa_running`, `verifying`, `debugging`, `researching`, `briefing`, `knowledge_ingesting`, `knowledge_querying`, `registering_monitor`.

`needs_input` is a **paused** status (not terminal, not in-progress): crash recovery (`reset_stale_tasks`) leaves it alone and dependents keep waiting until it resumes. It is set when a stage exhausts its retry budget and the team escalates for human input (see **Self-Reliability**). Answering re-queues the task (`resume_from` set) and it resumes from the stuck stage rather than re-running from scratch.

> Note: the `coding` agent (`agents/coding/agent.py`) replaced the old separate Planner, Builder and Debugger agents — it plans, edits, runs commands and fixes failures in one reactive tool loop. Those agents no longer exist. Their leftover code paths were removed; only the old `plans`/`debug_reports` tables remain for existing databases.

A task can pin its routing by including a `Pipeline type: <name>` line anywhere in the description (case-insensitive). When `<name>` is a known template, the router skips its LLM call and uses that template directly. Useful when you know exactly which pipeline you want and don't want the router LLM to second-guess you.

### Agents

| Agent | Entry Point | Role |
|-------|-------------|------|
| PM | `agents/pm/agent.py` | LLM-powered with tool use: fetches external context (GitHub issues, URLs), then generates a spec (user stories, acceptance criteria, edge cases) |
| Coding | `agents/coding/agent.py` | LLM-powered reactive tool loop: explores the workspace, writes files (`write_workspace_file`), runs builds/tests (`run_command`), passes a compile gate (`utils/build_check.py`), then commits (`agents/coding/git_manager.py`). Re-entered on reviewer/QA/verifier failure with the error as context |
| Reviewer | `agents/reviewer/agent.py` | LLM-powered: reviews correctness, security, and code quality; approves or feeds findings back into replanning; only sends plan-touched files to the LLM (falls back to all workspace files if no file steps exist) |
| TestDesigner | `agents/test_designer/agent.py` | Builds a structured code inventory (`utils/code_inventory.py`: Python is parsed, only other languages go to the model, capped at `CODE_ANALYSIS_TIMEOUT_SEC` and optional), then lists prioritised test cases with the LLM (no test code, no execution). Output feeds QA in `qa_only` or stands alone as the `test_design` result; the build pipelines don't use it |
| QA/SDET | `agents/qa/agent.py` | LLM-powered: writes and runs tests. In the build pipelines it designs them itself: it checks the coding agent's tests against the task and adds only what they leave unproven (`QA_GAPS_PROMPT`). In `qa_only` it implements TestDesigner's cases (`QA_SYSTEM_PROMPT`). Reports passed cases as a list of ids and details only for the rest; `full_results` fills in one record per case, and a case QA doesn't mention counts as skipped, never passed. Gets the spec (acceptance criteria + edge cases): a test whose expectation contradicts the spec is fixed, not reported as a code bug; failures QA marks as wrong tests (with a spec quote) don't send the code back |
| Verifier | `agents/verifier/agent.py` | LLM-powered (gap 5): when the pipeline has no PM spec (`build_and_test`, `plan_and_build`) it derives acceptance criteria from the task description in the same call, so it never silently passes through; maps each acceptance criterion — and each spec edge case, checked as an `Edge case: …` criterion — → satisfying test/code (traceability), and generates + runs **independent** oracle tests against the real implementation, only where no existing test proves the requirement. `unmet` verdict loops back to `coding` (`VERIFIER_MAX_RETRIES`), then escalates. Runs after QA in `full_sdlc`/`build_and_test` |
| Delivery | `agents/delivery/agent.py` | Phase 3, opt-in per task: pushes the agent branch, opens a **draft** PR (task, commits, QA/verifier results, autonomous decisions), waits for CI; a CI failure loops back to coding with the failing logs (no workspace wipe), bounded by `DELIVERY_MAX_CI_FIXES`. Never merges, never force-pushes, never pushes the default branch. The only stage that uses credentials, via fixed trusted commands |
| SelfMonitor | `agents/self_monitor/agent.py` | Watches the team's own vital signs (gap 2): rolling success rate, stuck-task count, escalation backlog. Fires `monitor_alerts` (reusing the external monitor's alert table + WebSocket push) on threshold trips, deduped by `[kind]` prefix. Runs on a periodic orchestrator sweep (`SELF_MONITOR_INTERVAL`) |
| Research | `agents/research/agent.py` | LLM-powered: answers queries with insights, sources, and summaries; cached in DB |
| Productivity | `agents/productivity/agent.py` | Tool-calling agent: reads/sends Gmail, manages Google Calendar; write actions require approval |
| Content | `agents/content/agent.py` | Drafts and publishes social content (Twitter, LinkedIn, Medium); reads style guide + memories |
| Scheduler | `agents/scheduler/agent.py` | Creates and triggers time-based or recurring tasks (cron, interval, once) |
| Memory | `agents/memory/agent.py` | Stores and queries semantic/episodic learnings extracted from completed task pipelines |
| Reflection | `agents/reflection/agent.py` | Periodically analyses task outcomes for patterns, failures, and improvement suggestions |
| Synthesis | `agents/synthesis/agent.py` | Aggregates tasks, memory, calendar, email, and monitor alerts into a structured daily briefing |
| Knowledge | `agents/knowledge/agent.py` | Second brain: ingests text/PDF/URL documents, chunks and embeds them, answers queries via cosine similarity RAG |
| Monitor | `agents/monitor/agent.py` | Watches external sources (GitHub repos, RSS feeds, URLs, issues) and fires alerts only when state changes |
| EvidenceCollector | `agents/evidence_collector/agent.py` | Stage 1 of `review_deep`: reactive `run_with_tools` loop — reasons and collects evidence in one pass, adapts when tool calls fail (old version not in cache → falls back to git clone or fetches release notes). Captures every tool call as an Evidence record; outputs a compact JSON summary (review_type, scope, questions_to_answer). |
| ReviewSynthesizer | `agents/review_synthesizer/agent.py` | Stage 2 of `review_deep`: synthesizes a ReviewResult from the EvidenceBundle. Uses `run_with_tools` so it can read workspace files, run grep/go list, and call dependency resolver tools during reasoning to ground every critical/major finding in inspected evidence. |
| ContextScout | `agents/context_scout/agent.py` | Opt-in pre-flight (WS-D): a bounded reactive `run_with_tools` loop that gathers the repos/files/docs a task needs (`web_search` → `locate_repo`/`clone_if_missing` → `read_local_file`/GitHub) before the pipeline commits. Emits a `ContextBundle` (injected into pm/coding prompts via `utils/context_recall.py`) and sets `workspace_path` when it confidently locates one target repo. Never blocks — degrades to an empty bundle on failure. |
| Decomposer | `agents/decomposer/agent.py` | Opt-in (WS-E): splits one large task into a dependency DAG of sub-tasks (+ optional aggregation task), materialised as real DB tasks with `depends_on` edges + `parent_task_id`/`depth` metadata. Depth- and fan-out-bounded (`MAX_DECOMPOSITION_DEPTH`, `MAX_SUBTASKS`); idempotent on rerun. |

### Capability Matrix

Agents have restricted read/write/trigger permissions (`utils/capabilities.py`). Tool access is derived from them (`utils/tool_groups.py`). Workspace tools are gated per agent by `WorkspaceToolRunner` (`utils/workspace_tools.py:workspace_tools_for`):

- `read_workspace_file` needs `workspace` in can_read
- `write_workspace_file` / `edit_workspace_file` (replace exact text in place) need `workspace` in can_write
- `run_workspace_command` / `run_command` (a full shell) need the `shell_exec` capability. Reading the workspace never implies running commands.

| Agent | Can Read | Can Write | Shell (`shell_exec`) |
|-------|----------|-----------|----------------------|
| PM | tasks, workspace, external, local files, repo discovery | spec | no |
| Coding | tasks, workspace, plans, qa_reports, memories, external, local files, dependency resolver | workspace | yes |
| Reviewer | workspace, plans, external, local files, local MCP/skills, dependency resolver | reviews, github_review | yes (runs build/tests/linters) |
| EvidenceCollector | tasks, workspace, plans, external, memories, local files, repo discovery | artifacts | yes |
| ReviewSynthesizer | plans, workspace, artifacts, local files, dependency resolver | reviews, github_review | yes |
| TestDesigner | workspace, plans, memories, local files | test_designs | no |
| QA | workspace, plans, test_designs, local files | workspace (test files), qa_reports | yes |
| Verifier | tasks, workspace, plans, qa_reports, memories | workspace | yes |
| Research | external, local files | artifacts, local_files_write | no |
| Productivity | tasks, external | productivity_results | no (Gmail + Calendar APIs) |
| Content | tasks, external, memories | workspace, content_results | no (Twitter, LinkedIn, Medium APIs) |
| Scheduler | tasks, schedules | tasks, schedules | no |
| Memory | tasks, memories | memories | no |
| Reflection | tasks, builds, reviews, qa_reports, debug_reports, memories | memories | no |
| Synthesis | tasks, memories, productivity_results, monitor_alerts, knowledge | briefings | no |
| Knowledge | external | knowledge | no |
| Monitor | external | monitors, monitor_alerts | no |

### Pipeline Execution

Each pipeline stage has optional `on_failure` (jump-back target) and `max_retries` fields. This enables retry loops:
- Coding failure → retries Coding with the error (up to `MAX_REPLAN_ATTEMPTS`)
- Reviewer rejection (critical/major findings) → back to Coding (up to `MAX_REPLAN_ATTEMPTS`)
- QA failure → back to Coding (up to `MAX_DEBUG_ATTEMPTS`)
- Verifier `unmet` → back to Coding (up to `VERIFIER_MAX_RETRIES`)

A rejection always carries its reasons: `_handle_failure` stores `format_qa_feedback` / `format_verifier_feedback` (failing tests, unmet criteria, oracle output) in `last_error`, which the Coding agent sees on the retry.

`preserve_outputs` on a stage names upstream stages whose output is kept **and not run again** on the way back from its `on_failure` jump (`PipelineContext.reuse`). Only list stages whose output doesn't depend on the changed code, never `qa`. No template needs it now; pipelines saved before test design left the build templates still do. QA re-runs after every fix, with its previous report, and reuses its existing test files.

When a stage runs out of retries the task escalates to `needs_input` (see **Self-Reliability**).

### Directory Layout

```
tasks/              # Input: task JSON files dropped by external callers (ingested via db.task_exists check, not moved)
workspace/          # Per-task working directories where code is built and tested
outputs/            # Pipeline results written as JSON on completion
knowledge/          # Drop personal documents here for ingestion (txt, md, pdf)
db/                 # Database schema and manager
orchestrator/       # Orchestrator, router, pipeline executor, and validator
agents/             # One subdirectory per agent
utils/              # Shared utilities (workspace reader, risk checker + approval gate, retry, result types, capabilities, contracts, llm client, tool runner)
```

## Running the System

```bash
export OPENAI_API_KEY=sk-...
export SMART_MODEL=gpt-4o      # optional: reasoning agents (PM, Coding, Reviewer, TestDesigner, Synthesis, Reflection, Chat). Defaults to MODEL or gpt-5.4-mini.
export FAST_MODEL=gpt-4o-mini  # optional: mechanical agents (QA, Content, Productivity, Memory, Knowledge, Monitor, Research, Router). Defaults to gpt-5.4-mini.
export ROUTER_MODEL=gpt-4o     # optional: pipeline router specifically. Defaults to FAST_MODEL.
export GITHUB_TOKEN=ghp_...    # required for git push, gh pr create, and tool calls to GitHub
export GITHUB_USERNAME=myuser  # required for fork-and-PR workflow on external repos
export GITHUB_ORG=myorg        # optional: short repo names are resolved as github.com/<GITHUB_ORG>/<name>
export GIT_AUTHOR_NAME="AI Agent"       # optional: git commit author name
export GIT_AUTHOR_EMAIL="agent@localhost"  # optional: git commit author email
python main.py
```

## Creating a Task

Drop a JSON file into `tasks/`:

```json
{
  "task_id": "task1",
  "description": "Create a Python script that calculates fibonacci numbers with unit tests",
  "status": "pending"
}
```

Non-code tasks work too:

```json
{
  "task_id": "research1",
  "description": "Tell me everything about stone age tools and their evolution",
  "status": "pending"
}
```

To declare dependencies:

```json
{
  "task_id": "task2",
  "description": "Add a CLI wrapper around the fibonacci module from task1",
  "depends_on": ["task1"],
  "status": "pending"
}
```

To run a task on a schedule, add `schedule`. `cron` uses the usual rules (Sunday is 0 or 7) in the computer's local time; `run_at` is an ISO time, local unless it names a timezone. `workspace_path` and `deliver` apply to every run. Deleting a schedule is final even if its file stays in `tasks/`; to bring it back, use a new `task_id`.

```json
{
  "task_id": "weekday-briefing",
  "description": "Give me my morning briefing",
  "schedule": {"type": "recurring", "cron": "0 9 * * 1-5"}
}
```

A file that can't be used is skipped with a warning, once until it is edited. A task whose dependencies don't exist yet waits for them.

The orchestrator ingests task files automatically, routes them to the appropriate pipeline, and writes results to `outputs/{task_id}.json`.

## Step Types (Plan Schema, legacy)

These step types come from the old Planner/Builder plan format. The Coding agent no longer produces plans; it calls workspace tools directly. The types are still recognised when reading older `plans` rows (`utils/workspace.py:FILE_EDIT_STEP_TYPES`):

| Type | Required Inputs | Description |
|------|-----------------|-------------|
| `create_file` | `path`, `content` | Write a new file to the task workspace |
| `edit_file` | `path`, `content` | Append content to an existing file |
| `replace_in_file` | `path`, `old`, `new` | Replace the first occurrence of `old` with `new` in an existing file |
| `read_file` | `path` | Read a file and capture its contents into the execution log |
| `run_command` | `command` | Execute a shell command (non-zero exit = failure) |
| `test` | `command` | Run tests — failure triggers replanning |
| `clone_repo` | `url`, `directory` (opt) | Clone an external git repository into the workspace |

## Configuration (`config.py`)

| Variable | Default | Description |
|----------|---------|-------------|
| `OPENAI_API_KEY` | `$OPENAI_API_KEY` env | OpenAI API key |
| `SMART_MODEL` | `$MODEL` or `gpt-5.4-mini` | Model for reasoning/judgment agents (PM, Coding, Reviewer, TestDesigner, Synthesis, Reflection, Chat) |
| `FAST_MODEL` | `gpt-5.4-mini` | Model for mechanical/structured agents (QA, Content, Productivity, Memory, Knowledge, Monitor, Research, Router) |
| `MODEL` | _(deprecated)_ | Backward-compatible alias for `SMART_MODEL`. New code should set `SMART_MODEL` and `FAST_MODEL` directly |
| `ROUTER_MODEL` | `$FAST_MODEL` | Pipeline router model — can be pinned cheaper than the rest of the FAST tier |
| `AGENT_MODEL_OVERRIDES` | `{}` | Per-agent escape hatch (Python dict in `config.py`); maps agent name → model string. Bypasses the tier default |
| `CLAUDE_CODE_SMART_MODEL` | `$CLAUDE_CODE_MODEL` or `claude-sonnet-5-6` | Smart-tier model when `USE_CLAUDE_CODE=true` |
| `CLAUDE_CODE_FAST_MODEL` | `claude-haiku-5-5` | Fast-tier model when `USE_CLAUDE_CODE=true` |
| `CLAUDE_CODE_MODEL` | _(deprecated)_ | Backward-compatible alias for `CLAUDE_CODE_SMART_MODEL` |
| `CLAUDE_CODE_AGENT_MODEL_OVERRIDES` | verifier only | Per-agent override map for the Claude Code SDK backend; the agent keeps its tier's effort |
| `CLAUDE_CODE_VERIFIER_MODEL` | `claude-sonnet-5-6` | Verifier model on the SDK backend, whatever the smart tier is. Chosen with `eval/bug_catch`; re-run that before changing it |
| `TASK_PICKUP_INTERVAL` | `5` | Seconds between orchestrator polling cycles |
| `MAX_REPLAN_ATTEMPTS` | `3` | Max Coding retries after a coding failure or review rejection |
| `MAX_DEBUG_ATTEMPTS` | `2` | Max QA-failure loops back to Coding |
| `VERIFIER_MAX_RETRIES` | `2` | Times an unmet-acceptance-criteria verdict loops back to coding before escalating |
| `TASK_COST_CEILING_USD` | `2.00` | Autonomy governor: per-task LLM-spend ceiling. Reaching it pauses the pipeline and escalates for approval (SDK backend reports cost; on the raw OpenAI path the tool-turn cap is the bound). `0` disables |
| `MAX_TOOL_TURNS_SMART` / `MAX_TOOL_TURNS_FAST` | `30` / `10` | Autonomy governor: tool-call round cap for the raw OpenAI `run_with_tools` loop (mirrors the SDK path's `max_turns`). On cap-hit the loop drops tools and forces a final answer |
| `WEB_SEARCH_PROVIDER` / `WEB_SEARCH_MAX_RESULTS` | `duckduckgo` / `5` | Public `web_search` tool backend (keyless DuckDuckGo HTML) and result cap |
| `DEV_ROOTS` | `~/Documents,~/code,~/go/src,~/workspace,~/projects` | Roots scanned by `locate_repo`; also form the `write_local_file` allowlist |
| `REPO_CACHE_DIR` | `<workspace>/_repo_cache` | Where `clone_if_missing` clones org repos not found locally |
| `LOCAL_WRITE_EXTRA_ROOTS` | `""` | Extra roots `write_local_file` may write into, beyond DEV_ROOTS/workspace/repo-cache/temp |
| `ISOLATED_CHECKOUTS` | `true` | Tasks that change an existing repository work in their own clone and return a branch (see **Task workspaces**) |
| `REPO_CHECKS` / `REPO_CHECK_FIX_ROUNDS` / `REPO_CHECK_TIMEOUT_SEC` | `true` / `2` / `180` | Run the repository's own linters and type checkers on a task's changes; how often new problems go back to the coding agent; limit per check |
| `CLEANUP_AFTER_DAYS` | `7` | Delete clones of finished tasks and unused installed packages after this many days (see **Task workspaces**). `0` = never |
| `CONTEXT_SCOUT_ENABLED` / `CONTEXT_SCOUT_MAX_TURNS` | `false` / `12` | Opt-in pre-flight context stage and its tool-turn budget |
| `DECOMPOSITION_ENABLED` | `false` | Opt-in: makes the `decompose` pipeline selectable |
| `MAX_DECOMPOSITION_DEPTH` / `MAX_SUBTASKS` | `2` / `8` | Decomposition recursion-depth and fan-out caps |
| `MEMORY_RECALL_TOP_K` | `5` | Past learnings injected into PM/coding/test_designer prompts (gap 1) |
| `MEMORY_RECALL_MIN_SCORE` | `0.0` | Min relevance score a memory needs to be recalled |
| `SELF_MONITOR_INTERVAL` | `600` | Seconds between self-monitor vital-signs sweeps |
| `SELF_MONITOR_WINDOW` | `20` | Recent terminal tasks scored for the rolling success rate |
| `SELF_MONITOR_MIN_SUCCESS_RATE` | `0.6` | Below this (with ≥ `SELF_MONITOR_MIN_SAMPLE` samples) fires a health alert |
| `SELF_MONITOR_STUCK_THRESHOLD` | `3` | Stuck-task count that trips a health alert |
| `RELATED_CONTEXT_MAX_CHARS` | `60000` | Unchanged files sent to test design and the verifier as context, next to the task's changed files (always sent; found with git, `utils/workspace.py:read_task_files`) |
| `CODE_ANALYSIS_TIMEOUT_SEC` | `120` | Cap on test design's optional model call that inventories non-Python files; on timeout it continues without it |
| `QA_COMMAND_TIMEOUT` | `120` | Seconds before a QA test/command step is killed (prevents indefinite hang) |
| `WORKER_THREADS` | `4` | Thread pool size for concurrent task pipelines |
| `DB_PATH` | `tasks.db` | SQLite database file path |
| `GITHUB_TOKEN` | `""` | GitHub personal access token — required for `git push`, `gh pr create`, and GitHub tool calls |
| `GITHUB_USERNAME` | `""` | GitHub username of the token owner — required for fork-and-PR workflow on external repos |
| `GITHUB_ORG` | `""` | Default GitHub org; short repo names (e.g. `repo-a`) are resolved to `github.com/<GITHUB_ORG>/repo-a` |
| `GIT_AUTHOR_NAME` | `"AI Agent"` | Git commit author name injected into builder subprocess calls |
| `GIT_AUTHOR_EMAIL` | `"agent@localhost"` | Git commit author email injected into builder subprocess calls |
| `GIT_IDENTITY` | `"bot"` | Whose identity drives the orchestrator's own (trusted) git calls in `git_manager`. `"bot"` injects `GITHUB_TOKEN` and overrides `~/.gitconfig` and `GIT_AUTHOR_*`. `"user"` leaves your `~/.gitconfig`, SSH agent, and `gh auth login` token alone (commits are authored by you). Commands chosen by agents never get these credentials (see **Safety**). HTTP tool calls in `utils/tool_runner.py` keep using `GITHUB_TOKEN` regardless. |
| `CHAT_SECRET` | `""` | Chat UI/API secret. Auth is always on: when empty, one is generated into `.chat_secret` (0600) and a login link is printed at startup |
| `CHAT_ALLOWED_ORIGINS` | `""` | Extra browser origins (comma-separated) allowed to use the chat API/WebSocket; same-origin localhost / `CHAT_HOST` is always allowed |
| `COMMAND_SANDBOX` | `auto` | OS sandbox for agent commands: `auto` (Seatbelt on macOS, AppContainer on Windows), `seatbelt`, `appcontainer`, `off` |
| `SANDBOX_REQUIRED` | `true` | Refuse agent commands when no sandbox backend is available (fail closed) |
| `SANDBOX_NETWORK` | `allowlist` | `allowlist` (localhost + allowed domains via proxy), `none` (localhost only), `open` |
| `SANDBOX_ALLOWED_DOMAINS` / `SANDBOX_EXTRA_DOMAINS` | registries + GitHub | Domains sandboxed commands may reach (subdomains included); `EXTRA` appends to the default list |
| `SANDBOX_DENY_READ_EXTRA` / `SANDBOX_ALLOW_WRITE_EXTRA` | `""` | Extra comma-separated paths to hide from / make writable for sandboxed commands |
| `SANDBOX_TOOL_DIRS` | `""` | Windows: extra toolchain folders (JDK, Rust, ...) readable inside the sandbox |
| `SANDBOX_STATE_DIR` | `workspace/_sandbox` | Per-workspace redirected install dirs; removed when a task workspace is wiped |
| `DELIVERY_DEFAULT` | `false` | Deliver (push + draft PR + CI watch) every code task, not just opted-in ones |
| `DELIVERY_CI_TIMEOUT_SEC` / `DELIVERY_CI_POLL_SEC` | `1200` / `20` | How long / how often the deliver stage waits on PR checks |
| `DELIVERY_NO_CI_GRACE_SEC` | `90` | No checks after this long = the repo has no CI |
| `DELIVERY_MAX_CI_FIXES` | `2` | CI failures sent back to coding before giving up |
| `SECRET_SCAN_ALLOW` | `""` | Ids of secret-scan findings a human has checked and lets through (comma-separated) |
| `PR_FOLLOWUP_ENABLED` / `PR_FOLLOWUP_INTERVAL` | `false` / `300` | Watch the PRs the team opened for comments and conflicts, and how often (seconds) |
| `PR_FOLLOWUP_MAX_ROUNDS` / `PR_FOLLOWUP_QUIET_SEC` | `5` / `120` | Follow-up rounds per PR; how long nobody must have commented before a round starts |
| `PR_FOLLOWUP_TRUSTED` | `""` | GitHub users whose PR comments count without write access: `owner/repo: alice bob; owner/other: carol`. No wildcards |
| `AUTONOMY_LEVEL` | `autonomous` | `supervised` (humans answer everything), `autonomous` (tech-lead decider answers what a human doesn't own), `unattended` (also times out human-owned questions) |
| `MAX_AUTONOMOUS_DECISIONS` | `3` | Escalations the decider may resolve per task before a human is required |
| `NEEDS_INPUT_TIMEOUT_HOURS` | `24` | `unattended` only: fail a task parked in `needs_input` this long, with a report |
| `USAGE_LIMIT_FALLBACK_PAUSE_MIN` | `30` | Pause length when a usage-limit message has no parseable reset time |
| `NOTIFY_DESKTOP` | `true` | macOS desktop notification when a task needs a human |
| `APPROVAL_FAIL_FAST_UNATTENDED` | `true` | When an approval needs a human but none is reachable (no chat UI connected), deny immediately (`no_approver`) instead of blocking the stage for `APPROVAL_TIMEOUT_SECONDS` |
| `KNOWLEDGE_CHUNK_SIZE` | `800` | Words per knowledge chunk |
| `KNOWLEDGE_CHUNK_OVERLAP` | `100` | Overlapping words between adjacent chunks |
| `KNOWLEDGE_TOP_K` | `5` | Number of chunks returned per knowledge query |
| `KNOWLEDGE_EMBEDDING_MODEL` | `text-embedding-3-small` | OpenAI embedding model used by the knowledge agent |
| `MONITOR_CHECK_INTERVAL` | `300` | Seconds between monitor sweep runs in the orchestrator loop |
| `BRIEFING_LOOKBACK_HOURS` | `24` | Hours of task history included in a daily briefing |

## Benchmark vs Claude Code (`eval/bench_vs_claude_code.py`)

Head-to-head yardstick for "better than Claude Code". Each task in `eval/bench/tasks/<id>/` (`task.json` spec, optional `seed/` repo, `hidden/` acceptance tests, `reference/` solution) is solved by the **team** (full orchestrator, user config) and by **plain Claude Code** (`claude -p` headless, its own bash sandbox, the same network allowlist, the team's smart model, a budget cap), from the same starting point. Both are scored by hidden tests neither system sees (copied in afterwards, run in the command sandbox), plus cost, wall time and human interventions. `tests/test_bench_tasks.py` checks every task's hidden tests pass on its reference and fail on its starting point. Runs land in `eval/bench/runs/<ts>/REPORT.md` (git-ignored), and every run is added to `eval/bench/RESULTS.md` with its cost by stage: keep that file in commits, and add conclusions under the run. **Both systems spend the same Claude subscription quota as an interactive session.**

The benchmark can't show whether the checking stages still work, because the coding agent usually gets the code right. Before making QA or the verifier cheaper, run `python eval/bug_catch/run.py`: it runs only the stages after coding on working code with one planted bug (`eval/bug_catch/cases.py`), or none, and counts bugs caught and correct code wrongly rejected. `--code <checkout>` runs another version for comparison.

## Delivery (Phase 3)

Opt in per task with `"deliver": true` in the task JSON (stored as task metadata) or a `Deliver: pr` line in the description; `DELIVERY_DEFAULT=true` delivers every code task. The `deliver` stage (`skip_if="delivery_not_requested"`) runs after the verifier:

1. Skips (recorded, not a failure) when the workspace has no GitHub `origin` — internal task workspaces are local-only.
2. Refuses to deliver from the default branch / `main` / `master` / a detached HEAD; commits any pending agent changes.
3. `git push --set-upstream origin HEAD:refs/heads/<branch>` with `git_manager._git_env()` (never a force flag). On a permission denial with `GITHUB_USERNAME` set, forks via `gh repo fork` and pushes there (PR head `user:branch`).
4. Reuses an open PR for the branch, else `gh pr create --draft` with a body listing the task, commits, QA/verifier verdicts and every decision made without a human.
5. Polls `gh pr checks` until done (`DELIVERY_CI_TIMEOUT_SEC`; no checks within `DELIVERY_NO_CI_GRACE_SEC` = no CI). On failure, `gh run view --log-failed` tails become the coding agent's `last_error` (`delivery_ci_failed` predicate); fix commits are pushed to the same PR on the next pass.

Live test against real GitHub: `python eval/delivery_live.py` uses the private fixture repo `b2pacific/sdlc-agent-delivery-test` (no CI; never push to its `main`); details in `eval/RUNBOOK.md` §9.

### Secrets are never pushed (`utils/secret_scan.py`)

Before every push delivery checks all commits GitHub doesn't have yet, commit messages included (a key removed by a later commit would still be public). It looks for known key formats, private keys, passwords in URLs, random-looking values assigned to `password` / `token` / `api_key` (not in test files), newly added files such as `.env` or `id_rsa`, and the values of this machine's own secret environment variables. A finding, or a check that fails, means nothing is pushed: the delivery result is an error with file, line and id (never the value), and a human is notified. `SECRET_SCAN_ALLOW` lets checked findings through by id; there is no marker for the code, because agents write the code. The PR title and body are redacted.

### Following up on the PR (`agents/delivery/followup.py`, opt-in: `PR_FOLLOWUP_ENABLED`)

Delivery remembers its PR in the task metadata (`pull_request`). A sweep every `PR_FOLLOWUP_INTERVAL` checks the open ones. A comment that asks for a change, or a conflict with the base branch, queues the **original task** again at `coding`, in the same clone and branch; QA, the verifier and delivery follow, and the commits go to the same PR.

- Only comments by people with write access (`collaborators/<user>/permission`) or listed for that repository in `PR_FOLLOWUP_TRUSTED` count; bots never do. GitHub shows the permission only to people who can push, so on a repository you can't push to, only the list counts.
- A fast-model call skips comments that ask for nothing ("thanks"). A "changes requested" review always counts. It waits until nobody has commented for `PR_FOLLOWUP_QUIET_SEC`.
- Conflicts: the base branch is merged into the PR's branch (`git_manager.merge_ref`), never the other way round, and nothing is force-pushed. Commits others pushed to the PR are merged in first. `original_commit` moves to the merged base, so its changes don't count as the task's own.
- What was asked reaches every stage as a steering note (`notes_for`), so QA and the verifier don't reject it as breaking the original task. `start_commit` is set per round: a failed attempt undoes only that round.
- At most `PR_FOLLOWUP_MAX_ROUNDS` per PR, each with its own `TASK_COST_CEILING_USD`; then a human is told once. The team posts no comments. A merged or closed PR is no longer watched, and a round that was still running doesn't push.
- Needs the task's clone, so not with `ISOLATED_CHECKOUTS=false`.
- Live test: `python eval/pr_followup_live.py` (same private repository; never pushes to its `main`).

GitHub calls use the `gh` CLI with `GIT_IDENTITY` (your own login for `user`, the bot token for `bot`). The output JSON carries the delivery result (PR URL, CI status) plus the verifier/QA verdict. Verifier oracle files are deleted after running (and may never overwrite an existing file), so they are never pushed.

## Task workspaces

Internal task workspaces (`workspace/<task_id>`) live inside this repo's checkout, so each one is made **its own git repository** by the coding agent (`git_manager.ensure_workspace_repo`: `main` branch, default `.gitignore`, a "workspace baseline" commit recorded as `original_commit`). Every sandboxed command in an internal workspace also gets `GIT_CEILING_DIRECTORIES=<WORKSPACE_DIR>`, so git can never discover — and stage or commit into — the orchestrator's own repo. `WorkspaceToolRunner` strips a re-stated workspace prefix (`workspace/<task>/foo.py` → `foo.py`) when no such real subdirectory exists.

**Hand-off between tasks** (`git_manager.merge_workspace`): before coding starts in an internal workspace, the finished work of every task in `depends_on` is merged in with git (carried as a bundle file, because a sandbox can't read another task's folder). `original_commit` is the point after those merges, so later stages see only the task's own changes. Files changed differently by two dependencies are committed with conflict markers and named in the coding prompt (`handoff_note`); coding fails while a marker remains. Files ignored by git are not handed on. Sub-tasks of a task with a `workspace_path` are chained by the decomposer to run one at a time, each on top of the last.

### Tasks on an existing repository (`utils/checkout.py`)

A task with a `workspace_path` whose pipeline writes code or tests (`coding`, `qa`, `verifier`) works in its own clone, `workspace/_checkouts/<task_id>`, on its own agent branch. The executor creates it before the first stage that isn't `context_scout` or `decomposer` and points the task's `workspace_path` at it.

- The user's checkout is never touched: not its files, current branch, index or stash. When a run ends or pauses, `publish` copies the agent branch into the user's repository. It never overwrites a branch someone else changed or that is checked out; then the work stays in the clone and the output says so.
- The clone starts from the **committed** state of the current branch. Uncommitted changes are left out and reported in the output's `checkout.notes`. Ignored files (`.env`, `node_modules`), submodules and Git LFS contents aren't there either.
- A task that depends on others in the same repository starts with their branches merged in; a conflict goes to a human. A split task starts with its parts' branches, and `original_commit` stays before them, so all of their work is checked; a retry goes back to `start_commit` (task metadata) and keeps it.
- Agents see the clone's path wherever the description names the repository (`localise`).
- A task that names no repository but depends on tasks that all worked in one continues there (`follow`). Not when one of them left code in its own folder, or with `"workspace_path": ""`.
- Read-only pipelines (`review_only`, `review_deep`, `test_design`) read the user's checkout directly, unless they depend on a task that has a clone. Then they get a clone with that work merged in; `original_commit` stays before it, so it is what gets reviewed, and no branch is added to the user's repository.
- Not a git worktree: that commits into the user's `.git`, which would have to be opened to agent commands.
- Clean-up (`utils/cleanup.py`): once a day the orchestrator deletes the clones of tasks finished more than `CLEANUP_AFTER_DAYS` ago, and installed packages (`SANDBOX_STATE_DIR`) unused for as long. A clone stays when it has uncommitted changes or commits missing from the user's repository, when another task still depends on it, while its PR is being followed, or when a failed task's stash holds earlier attempts. A deleted clone is marked `removed` in the metadata; running the task again starts a new one. `workspace/<task_id>` folders are never deleted: they are the only copy of the result.
- `ISOLATED_CHECKOUTS=false` works directly in the repository, as before; then run one task at a time per repository.

### The repository's own instructions (`utils/repo_instructions.py`)

Coding, QA, the reviewer and both `review_deep` stages get the repository's `AGENTS.md`, `CLAUDE.md`, `.claude/CLAUDE.md`, `.github/copilot-instructions.md` and `.cursorrules` in their prompt (24,000 characters together; identical files once), the paths of `AGENTS.md` / `CLAUDE.md` in subfolders, and a pointer to `CONTRIBUTING.md`. A file missing from a task's clone, because the user keeps it out of git, is read from the user's checkout. Links that leave the repository are ignored. The task and the user's notes win over these files. The user's personal `~/.claude/CLAUDE.md` and files in parent folders are not used.

### The repository's own checks (`utils/repo_checks.py`)

After the compile gate, the coding agent runs the linters, formatters and type checkers the repository itself configures, on the files the task changed: gofmt, golangci-lint, cargo fmt, clippy, ruff, black, flake8, mypy, and the `lint` / `typecheck` / `format:check` scripts in `package.json`; `make lint` only when none of these apply.

- Only new problems count. A check that complains runs again on a copy of the code from before the task, and lines it already said there (ignoring numbers) are left out. Checks run on throwaway copies, because many `lint` scripts rewrite files.
- Formatting is repaired without a model, only in files that were well formatted before.
- The rest goes to the coding agent (`_fix_check_problems`, at most `REPO_CHECK_FIX_ROUNDS` times), on top of its committed work and as part of the same commit. A fix that breaks the build is thrown away.
- What is left never fails the task. It becomes a warning, and the result is listed in the PR description.
- When QA adds tests, the checks run again and repair the formatting; other problems in QA's tests are only reported.
- Missing Python tools are installed for the task, in the version the repository pins. Other missing tools, and scripts whose packages aren't installed, are reported as not run.

### Tests that already failed (`utils/original_code.py`)

Coding, QA and the reviewer have a tool `run_on_original_code(command)` when the task started from existing code. It runs the command on a throwaway copy of the workspace reset to `original_commit`, with git-ignored files and installed packages kept, in the same sandbox. Nothing runs up front: it costs nothing unless a test fails.

QA marks such a failure `pre_existing`, but `settle_old_failures` only accepts it when that test is reported as failed in the output of a run on the original code, and never for a test the task names. Accepted ones become `skipped`, are listed in the QA summary, and don't send the code back. `qa_only` has no such tool: it reports every failure.

## Concurrency

The orchestrator uses a `ThreadPoolExecutor` (size `WORKER_THREADS`) to run task pipelines concurrently. An in-memory `_active` set prevents the same task from being dispatched twice.

## Safety

Agents run shell commands on the host, so every agent-chosen command is constrained:

- **Command policy** (`utils/command_policy.py`), applied before `run_command` / `run_workspace_command` and `utils/step_executor.run_shell` (QA/verifier test runs) execute:
  1. *Hard deny* (no approval possible): `sudo`/`su`, force / mirror / delete pushes (incl. `+ref` and `:ref`), piping downloads into a shell or interpreter, `rm` or redirects targeting paths outside the workspace / temp / `DEV_ROOTS` allowlist, `DROP DATABASE`, dumping the environment, `gh auth|secret|repo delete`.
  2. *Read-only mode* for `run_workspace_command`: refuses file-mutating commands, `sed -i`, state-changing git commands and redirects into the workspace. Builds, tests and clones into temp dirs are allowed.
  3. *Risk rules* (`risk_rules` table, seeded from `DEFAULT_RISK_RULES`) via `RiskChecker` → `approval_gate.request_approval`. Without task/DB context it fails closed (deny). Includes Windows `del`/`erase`, `rd`, `Remove-Item`. `seed_risk_rules` adds missing defaults to an existing database and never re-adds one you disabled. `rm` skips approval only when every target is a plain path inside the workspace holding no pre-existing file; a step that only deletes `__pycache__` / `.pytest_cache` inside the workspace never needs it, also as part of a longer command. Commands are split the way the OS shell would (`_split_command`).
- **Credential-free environment** (`utils/safe_env.py`): agent commands, QA/verifier test runs (`utils/step_executor.run_shell`) and the compile gate get an env with API keys, tokens, cloud creds and `SSH_AUTH_SOCK` stripped, a git config with no credential helper and hooks disabled, and an empty `GH_CONFIG_DIR`. Agents can't write inside `.git/` via `write_workspace_file`.
- **OS sandbox** (`utils/sandbox.py`; macOS Seatbelt via `sandbox-exec`, Windows AppContainer in `utils/win_sandbox.py`): every agent command, test run, compile gate **and the orchestrator's own local git operations** run confined.
  - *Writes*: only the workspace, a per-workspace state dir (`SANDBOX_STATE_DIR`; `PYTHONUSERBASE`, `npm_config_prefix`, `GOBIN`, `GOPATH`, `CARGO_INSTALL_ROOT`, `GEM_HOME` are redirected there, so `pip install` into a system Python lands per-task and later stages can use it; agents are told not to build virtual environments or delete temp folders), temp dirs, `/dev` and toolchain download caches. In an existing repo `.git/config` and `.git/hooks` stay read-only.
  - *Reads*: denied for credential stores (SSH, cloud CLIs, gh, netrc, registry tokens, keychains, browser profiles, shell history, assistant configs), this project's `.env` / `.chat_secret` / task DB, and other tasks' workspaces. Keychain access via `securityd` is blocked too.
  - *Network* (`SANDBOX_NETWORK`): `allowlist` (default) permits localhost plus `SANDBOX_ALLOWED_DOMAINS` through an in-process filtering proxy (`utils/egress_proxy.py`; CONNECT/HTTP to ports 80/443 only, TLS untouched); `none` = localhost only; `open` = unrestricted. The chat port and Docker/Podman/SSH-agent/gpg-agent sockets are always blocked.
  - Timed-out commands have their whole process group killed (the whole job on Windows).
  - Windows: string commands run through cmd.exe and `python3` is mapped to `python`; git runs from argument lists with no shell.
  - Windows AppContainer: one container per workspace. Reads are *deny by default* (stricter than macOS): only the workspace, its state dir (also home and temp), toolchains, the repo cache, Windows and Program Files are visible. The host's localhost is unreachable, so `allowlist` mode runs `utils/sandbox_runtime/relay.py` inside the container, joined to the egress proxy by a named pipe only that container may open. `_check_workspace` refuses a workspace that contains this project or the home folder; links in place of `.git` are refused. Setup errors return 126, never an unconfined run.
  - Windows toolchains: Python and Go get one extra read permission entry for a capability only these containers hold (undo: `icacls <dir> /remove:g *S-1-15-3-1024-966052250-185357249-1215476685-4077935870-1015805965-2957802579-2761690218-894764284`); Node is copied to `workspace/_sandbox_tools` and patched, because stock Node can't open its child-process pipes in a container. `sandbox_runtime/` also holds the Python and Node startup shims and the `dir`/`del` replacements.
  - Windows limits: Git Bash tools (`grep`, `ls`, `sh`), PowerShell file cmdlets, git worktrees and submodules don't work inside.
  - `SANDBOX_REQUIRED=true` (default): when no backend is available (Linux) agent commands are **refused** (exit 126), so agents can't build or test. `SANDBOX_REQUIRED=false` runs them unconfined, with the policy, approvals and credential-free env still applied; the orchestrator's own fixed git commands still run, credential-free.
- **Smoke test** (`eval/sandbox_smoke.py`): replays real agent command sequences (pip/pytest, npm, go, git, background servers, abuse attempts) through the live policy → sandbox → proxy path without LLM calls. Run it after changing any of these layers.
- **Trusted git** (`agents/coding/git_manager.py`): local git ops use `safe_env.trusted_git_env()` (no credentials) inside the sandbox, with `GIT_SAFETY_OVERRIDES` (hooksPath=/dev/null, fsmonitor/gpgSign off, pager/editor neutered) beating any repo config; arguments are passed as argv (the LLM-written commit message never reaches a shell). Host-side read-only git (`workspace_state`, `build_check`, coding retry diff) uses the same env. Only `_git_env()` carries credentials, used only by the opt-in delivery stage.
- **Stage cancellation** (`utils/stage_context.py`): a stage that exceeds its wall-clock budget is flagged cancelled; its abandoned thread's workspace tool calls are refused so it can't race the retry, its running LLM call is stopped within seconds, and new LLM calls and retries are refused so it stops spending quota.
- **Chat server** (`chat/auth.py`): secret always required; WebSocket and non-GET HTTP requests must come from an allowed Origin; Host header checked against DNS rebinding.
- **No claude.ai connectors**: every SDK call passes `--strict-mcp-config`, so agents don't see the user's connectors (Slack, Docs, ...); the permission callback also denies any MCP server the task didn't ask for
- **Per-agent tools** (`workspace_tools_for`): an agent only gets the workspace tools its capabilities allow (see Capability Matrix)
- **Approvals are human-only**: the chat AI has no tool to approve or reject; only the Approve/Reject buttons (HTTP `/tasks/{id}/approve` or the WebSocket `approve` message) can, and both check the approval exists, belongs to the task and is still pending
- **Task ids** must match `[A-Za-z0-9][A-Za-z0-9._-]{0,199}` (`db.manager.is_valid_task_id`) because they become `workspace/<id>` and `outputs/<id>.json`; `_wipe_workspace` also refuses anything that isn't a direct child of `workspace/`
- **Audit loop** never disables risk rules; it only logs `recommend_rule_relaxation` entries for rules humans approve > `AUDIT_RULE_APPROVAL_THRESHOLD`. Protected rules (force push, DROP, rmtree) are never suggested.

## Key Files

| File | Purpose |
|------|---------|
| `main.py` | Entry point — initialises DB, creates directories, starts the orchestrator |
| `config.py` | Directory paths and runtime constants |
| `orchestrator/orchestrator.py` | Central coordinator — routes tasks, runs monitor checks, delegates to pipeline executor |
| `orchestrator/router.py` | LLM-powered router — classifies tasks and selects pipeline templates |
| `orchestrator/agent_registry.py` | Agent registration (output types, input resolvers, failure checks) |
| `orchestrator/pipeline_executor.py` | Dynamic pipeline runner — walks stages, resolves inputs, handles retries/loops, writes output |
| `orchestrator/pipeline_validator.py` | Validates pipeline definitions before execution |
| `db/schema.py` | SQLite schema initialisation |
| `db/manager.py` | All DB read/write operations for all tables |
| `utils/result_types.py` | Pydantic models for all agent outputs |
| `utils/llm_client.py` | Shared OpenAI client + `run_with_tools()` |
| `utils/llm_pricing.py` | Token prices, to estimate calls that died before reporting their cost |
| `utils/tool_runner.py` | Tool definitions + execution: GitHub, URL, RSS, YouTube. `fetch_url` returns readable text in parts of 20,000 characters |
| `utils/html_text.py` | HTML page → readable text and links (standard library only) |
| `utils/cron.py` | Cron expressions, in local time |
| `utils/capabilities.py` | Capability matrix for all agents |
| `utils/contracts.py` | `filter_context()` — strips context keys agents are not permitted to receive |
| `utils/sandbox.py` | OS command sandbox (Seatbelt profile, env redirection, process-group timeout) |
| `utils/win_sandbox.py` | Windows AppContainer backend: permissions, toolchains, processes, proxy relay |
| `utils/egress_proxy.py` | Domain-allowlisting HTTP(S) proxy for sandboxed commands |
| `utils/command_policy.py` | Pre-execution command policy (hard deny, read-only mode, risk rules → approval) |
| `agents/delivery/followup.py` | Review comments and merge conflicts on the team's open PRs → another round of the task |
| `utils/secret_scan.py` | Finds passwords and keys in unpublished commits before delivery pushes them |
| `utils/cleanup.py` | Deletes finished tasks' clones and unused installed packages |
| `utils/repo_checks.py` | Runs the repository's own linters, formatters and type checkers, and keeps only new problems |
| `utils/original_code.py` | Runs a command on the code as it was before the task, to tell old test failures from new ones |
| `utils/repo_instructions.py` | The repository's `AGENTS.md` / `CLAUDE.md` etc. for the prompts of agents that write or judge code |
| `utils/checkout.py` | Per-task clone of the user's repository, and copying the result back as a branch |
| `utils/safe_env.py` | Credential-free env + git safety overrides for agent and local-git subprocesses |
| `utils/workspace.py` | Shared workspace file reader; per-file cap 50 KB, aggregate cap 400 KB (safety net against token overflow) |
| `utils/risk_checker.py` | Evaluates the DB risk rules for a shell command (called by `utils/command_policy.py`) |
| `utils/approval_gate.py` | Blocks a stage until a human approves/rejects in the chat UI |
| `utils/code_inventory.py` | Function/class inventory parsed from Python source, for test design |
| `utils/retry.py` | Retry wrapper with configurable attempts and delay |
| `utils/memory_recall.py` | Recalls + injects relevant past learnings into core-agent prompts (gap 1) |
| `utils/escalation.py` | Non-blocking, resumable human escalation for exhausted tasks (gap 6) |
| `utils/clarification_gate.py` | DB + WebSocket clarification records (blocking gate; reused non-blocking by escalation) |
| `utils/task_inbox.py` | User-posted note/context/cancel steering delivered at stage boundaries |
| `utils/workspace_state.py` | Observable workspace ground-truth (files/bytes/diff) for coding success detection |
| `utils/build_check.py` | Post-coding compile gate before commit |
| `utils/llm_parsing.py` | Lenient LLM-JSON parsing + `format_steering_block` |
| `utils/model_router.py` | `model_for(agent)` — smart/fast tier resolution + per-agent overrides |
| `agents/self_monitor/agent.py` | Self-monitor — team vital signs → `monitor_alerts` (gap 2) |
| `agents/verifier/agent.py` | Verifier — acceptance-criteria traceability + independent oracle (gap 5) |
| `agents/context_scout/agent.py` | Context scout — opt-in pre-flight context gathering; emits `ContextBundle`, may set `workspace_path` (WS-D) |
| `agents/decomposer/agent.py` | Decomposer — splits a task into a sub-task DAG with depth/fan-out guards (WS-E) |
| `utils/context_recall.py` | Injects the scout's `ContextBundle` into pm/coding prompts (mirrors `memory_recall`) |
| `utils/tool_groups.py` | Tool→capability groups incl. `web_read` (adds `web_search`) and `repo_discovery` |
| `orchestrator/failure_classifier.py` | Per-exception retry strategy (abort / backoff / retry-once) |
| `orchestrator/failure_predicates.py` | Stage-failure policy predicates (incl. `verifier_unmet`) |
| `agents/synthesis/agent.py` | Synthesis agent — aggregates all sources into a daily briefing |
| `agents/synthesis/llm.py` | LLM prompt for structured briefing generation |
| `agents/knowledge/agent.py` | Knowledge agent — ingest, query, delete personal documents |
| `agents/knowledge/chunker.py` | Word-window text chunker with configurable overlap |
| `agents/knowledge/embedder.py` | OpenAI embeddings API wrapper with batching + cosine similarity |
| `agents/knowledge/llm.py` | RAG answer generation from retrieved chunks |
| `agents/monitor/agent.py` | Monitor agent — conditional external signal monitoring with state diffing |
| `chat/server.py` | FastAPI + WebSocket server; `notify_monitor_alert()` pushes alerts to clients |

## Error Recovery

- Coding failure: error recorded on the task, workspace snapshotted then wiped (internal tasks) or stashed and reset (the task's clone of an existing repo), Coding retries with the error as context
- Reviewer rejection / QA failure / Verifier `unmet`: findings fed back, Coding retries
- Retries are counted per stage in memory; when a stage runs out, the task escalates to `needs_input`
- A process crash leaves tasks in an in-progress status; on the next start `reset_stale_tasks()` puts them back to `pending`. A periodic sweep resets only tasks past `TASK_STALE_TIMEOUT` that no live worker owns; slow running tasks are left alone and reported by the self-monitor
- Install commands: `utils/command_normalizer.py` rewrites unsafe package-manager flags before execution (e.g. `pip install` → `pip install --break-system-packages`, `npm install -g` → `npm install`)
- External context: PM, Coding and the review agents fetch it on demand via tool calls (GitHub issues, PRs, URLs)

## Self-Reliability

Four capabilities let the team improve itself, watch its own health, verify it built the right thing, and escalate crisply instead of dead-ending.

### 1. Closed learning loop (`utils/memory_recall.py`)
The Reflection → Memory relevance loop already existed (`orchestrator._post_pipeline` boosts/decays `relevance_score` by task outcome), but the core agents never *retrieved* memories, so it was starved of data. `memory_recall.recall(task, agent, db)` runs in the PM/coding/test_designer/verifier input resolvers: it pulls the top-`MEMORY_RECALL_TOP_K` relevant memories, logs the access (feeding the relevance loop), and stashes them on the task dict. Each memory records its project (`memories.repo`, from `project_of`: `owner/name` on GitHub, else the folder, `""` for tasks without a repository); a task only sees memories of its own project and those that apply everywhere (`NULL`: older ones, and reflection findings that span projects). Prompt builders render them via `format_recall_block(task)` — mirroring `format_steering_block`, so no `run()` signatures changed.

### 2. Self-monitoring (`agents/self_monitor/agent.py`)
A periodic orchestrator sweep (`SELF_MONITOR_INTERVAL`) scores vital signs — rolling success rate over the last `SELF_MONITOR_WINDOW` terminal tasks, stuck-task count (reuses `get_orphaned_tasks`), escalation backlog (`needs_input` count) — and fires `monitor_alerts` against a reserved `__self__` monitor row (created by `db.ensure_system_monitor()`, `enabled=0` so the external sweep skips it). Alerts reuse the external monitor's WebSocket push + briefing surfacing and dedupe on a `[kind]` content prefix (`db.has_open_self_alert`).

### 3. Verifier + independent oracle (`agents/verifier/agent.py`)
Runs after QA in `full_sdlc`/`build_and_test`. Traceability maps each acceptance criterion → satisfying test/code; the independent oracle **generates and runs** fresh property/golden tests against the real implementation (only where no existing test proves the criterion; the model answers by criterion number and writes shared Python setup once, and `agents/verifier/llm.py:_expand` builds the full files, each run on its own), breaking the LLM-checks-LLM circularity. When an oracle fails but the verifier's own review found the criterion met, `recheck_tests` judges it against the task description, without seeing the code: a wrong test is corrected and re-run, or dropped; anything else stays a failure. Verdict `unmet` (a criterion unmet OR an executed oracle failed) is routed back to `coding` by the `verifier_unmet` predicate up to `VERIFIER_MAX_RETRIES`, then escalates. DB-backed inputs (spec from `tasks.spec_json`, QA from the latest report) so an escalation resume starting at `verifier` needs no rehydration.

### 4. Non-blocking resumable escalation (`utils/escalation.py`)
When a stage exhausts its retry budget, `escalation.escalate()` uses a small LLM to write a *specific* human ask, creates a `clarification` approval (the record type the chat UI renders) + WebSocket push, parks the task in `needs_input`, and frees the worker thread — it does **not** block on the clarification gate. It also classifies the ask: implementation-level → `resume_from` = stuck stage; requirements-level → `resume_from` = first stage. When answered (`chat/server.py` clarify handlers → `resume_escalated_task`), the answer is posted as a steering-context note and the task flips to `pending`.

**Resume-from-stage** (not full re-run): the orchestrator loads the persisted pipeline (`get_pipeline`) instead of re-routing, and `pipeline_executor.execute(resume_from=...)` starts at the recorded stage after `_rehydrate_stage_outputs` seeds the upstream outputs a downstream resolver reads from DB-persisted artifacts (coding from the latest build, test_designer from the latest QA report). Reconstruction is best-effort — a failure degrades to a single-stage re-run, never a crash.

## Autonomy

Five capabilities let the team run a single task end-to-end — gathering its own context and asking the human only when a decision genuinely requires one. The first is always on; the last two are opt-in.

### 1. Governor (always on) — the safety floor
- **Tool-loop cap**: the raw OpenAI `run_with_tools` loop is bounded by a per-tier `MAX_TOOL_TURNS_*`; on cap-hit it drops tools and forces a final answer (the SDK path already enforces its own `max_turns`).
- **Usage by stage**: routing and memory calls are included (`Orchestrator._charged_to`); tokens (cache reads and writes included) and cost per agent are saved as `usage_by_stage` in the task metadata and `outputs/<task>.json`. A call killed before it reports its cost is estimated from the messages that arrived (`utils/llm_pricing.py`), a lower bound.
- **Per-call cap**: a call may spend at most what the task has left under its ceiling (minimum $0.25), so one long loop can't overshoot it by much. `llm_client` enforces it from the token counts instead of passing it to the CLI, which would show the model its remaining money; models without a known price still use the CLI's own limit.
- **Cost ceiling**: `pipeline_executor` checks `get_task_cost()` before each stage against `TASK_COST_CEILING_USD` and escalates (parks in `needs_input`) rather than overspending. Enforced on the SDK backend (which reports cost); the OpenAI path relies on the turn cap. A split task and its parts share **one** ceiling (`db.job_cost`); parts that can run at the same time each get an equal share of what is left, and a human's answer to any of them resets the window for the whole job.
- **Gather-before-you-ask**: the `ask_user` tool description, the escalation prompt, and the coding/evidence prompts require agents to exhaust local → GitHub → web discovery first, and to escalate only human-owned decisions (scope, credentials, irreversible actions) — never factual gaps.

### 2. Public web search (`web_search`, `utils/tool_runner.py`)
Keyless DuckDuckGo backend (pluggable via `WEB_SEARCH_PROVIDER`) so agents can DISCOVER URLs, not just fetch known ones. Added to the `web_read` tool group, so every `external`-capable agent inherits it. Returns `[{title, url, snippet}]`; agents then `fetch_url`/`summarize_url` the best hit.

### 3. Repo discovery (`locate_repo` / `clone_if_missing`, `utils/tool_runner.py`)
`locate_repo` scans `DEV_ROOTS` for a git repo matching a name; `clone_if_missing` shallow-clones it from the configured `GITHUB_ORG` into `REPO_CACHE_DIR` when absent (org-scoped names only — never a raw URL). Exposed via the `repo_discovery` capability (granted to pm, evidence_collector, research_investigator, context_scout). Once a repo is located and `workspace_path` is set, the existing external-workspace machinery runs the whole pipeline inside it. `write_local_file` is allowlisted to `DEV_ROOTS`/workspace/repo-cache/temp so autonomous writes can't escape into credential stores.

### 4. Context scout (opt-in — `CONTEXT_SCOUT_ENABLED`) & auto-decomposition (opt-in — `DECOMPOSITION_ENABLED`)
- **Context scout** (`agents/context_scout/agent.py`): a pre-flight stage prepended to the code/investigation pipelines that composes the governor + web search + repo discovery into "gather everything before starting". Emits a `ContextBundle` (injected into pm/coding prompts via `utils/context_recall.py`) and sets `workspace_path` on a confident single-repo locate. Never blocks the pipeline.
- **Decomposition** (`agents/decomposer/agent.py`): the `decompose` pipeline splits one big task into a dependency DAG of sub-tasks, created via `db.create_task` with `depends_on` edges and `parent_task_id`/`root_task_id`/`depth` metadata. Parts that write code run `plan_and_build` (coding and their own tests only). The split task itself then waits: `PipelineExecutor._wait_for_parts` parks it as `pending`, depending on all its parts, and it resumes at `coding` to join their work and run QA and the verifier **once**, against the original request, with all the parts' files counted as changed. A failed part fails it; cancelling it stops its parts. A plan with a single code part isn't split off. Work without code (research, specs) skips the join and may get an aggregation task. A depth backstop in `route_task` plus a fan-out cap prevent runaway recursion/fan-out.


### Usage-limit pause (`utils/usage_pause.py`)
A subscription usage limit ("You've hit your 5-hour limit · resets 11pm …") arrives as ordinary assistant text. `llm_client.check_result_text` recognises it (short messages only), raises `LlmUsageLimitError` and **trips a global pause** until the stated reset (+2 min; `USAGE_LIMIT_FALLBACK_PAUSE_MIN` when unparseable). While paused the orchestrator dispatches nothing; any stage during which the pause tripped is re-queued as `pending` with `resume_from=<stage>` (even if the agent swallowed the error and returned a degraded result) — never failed, escalated, retried or notified. The router won't persist a keyword-fallback route while paused, and the decider never defers an infrastructure error to a human.

### 5. Tech-lead decider — the team answers its own questions (`AUTONOMY_LEVEL`)
- **Escalations** (`utils/escalation.resolve_or_escalate`): when a stage exhausts its retry budget, the tech-lead decider (`utils/decider.py`, smart tier) is asked first. If the question is an implementation choice it answers, the answer is posted to the task inbox as an authoritative note, the decision is recorded, and the task is re-queued to **resume itself** (`resume_from` as before). Only human-owned questions park the task in `needs_input`: **credentials**, **irreversible** / externally visible actions, **scope** changes, **budget**. A code guardrail forces those categories to a human whatever the model says. `MAX_AUTONOMOUS_DECISIONS` per task bounds decide → resume → fail loops; the cost-ceiling escalation is always human-only.
- **`ask_user`** now uses the stage context (it used to return its default almost everywhere) and goes through the decider; a human-owned question goes to a reachable human (`approval_gate._approver_reachable`), otherwise the agent is told not to take the action and to proceed conservatively. Never blocks with nobody to answer.
- **Decision ledger**: every decision (`autonomous_decisions` in task metadata) appears in `outputs/<task>.json` with its assumption and rationale, for human review.
- **Cost across resumes**: `cost_usd_total` accumulates over runs; the ceiling applies to spend since `cost_baseline_usd`, which a human answer resets (an explicit go-ahead). Autonomous resumes do not reset it.
- **Notifications** (`utils/notify.py`): when a task needs a human, a macOS desktop notification (`NOTIFY_DESKTOP`). On Windows/Linux the question waits in the chat UI.
- **Levels**: `supervised` (every escalation/question → human; previous behaviour), `autonomous` (default), `unattended` (as autonomous, and `needs_input` older than `NEEDS_INPUT_TIMEOUT_HOURS` is failed with a report naming the open question; dependents fail via dependency propagation).
- **Live judgement check**: `eval/decider_live.py` replays realistic escalations through the real decider (implementation choices must be answered, human-owned ones deferred).

## Database Tables

| Table | Purpose |
|-------|---------|
| `tasks` | Task state, spec, retry/debug counters, error fields, `escalation_context` + `resume_from` (WS4 escalation/resume) |
| `task_deps` | Dependency edges between tasks |
| `plans` | Versioned plan steps per task |
| `builds` | Build records linked to plans |
| `reviews` | Code review verdicts and findings |
| `qa_reports` | QA results per build |
| `debug_reports` | (legacy) patch plans from the removed Debugger agent |
| `research` | Cached research results (keyed by query string) |
| `pipelines` | Routed pipeline definitions per task |
| `audit_log` | Capability use and violation log |
| `memories` | Semantic/episodic learnings extracted from completed pipelines |
| `memory_summaries` | Legacy, unused (summarization was removed: it deleted the memories it summarized) |
| `scheduled_tasks` | Cron/interval/once schedules with task templates |
| `risk_rules` | Approval-gate patterns for dangerous commands |
| `workspace_files` | Tracks pre-existing vs. agent-created files per task |
| `conversations` | Chat message history (session-based) |
| `approvals` | Pending human approval requests with payloads |
| `user_feeds` | RSS feed subscriptions |
| `agent_results` | Generic JSON results for productivity, content, synthesis, knowledge |
| `briefings` | Generated daily briefings (sections + summary) |
| `knowledge_documents` | Ingested documents with source info and content hash (dedup) |
| `knowledge_chunks` | Chunked text with OpenAI embedding vectors for similarity search |
| `monitors` | Registered proactive monitors with state snapshots and check intervals |
| `monitor_alerts` | Fired alerts from monitors (seen_at NULL = unread) |

## Phase 6 — Personal Assistant Features

### Daily Briefing

```json
{"task_id": "brief1", "description": "Give me my morning briefing", "status": "pending"}
```

### Second Brain — Ingest

```json
{"task_id": "ingest1", "description": "Add this to my knowledge base: https://docs.python.org/3/", "status": "pending"}
```

```json
{"task_id": "ingest2", "description": "Ingest file:/Users/me/notes/project-ideas.md", "status": "pending"}
```

### Second Brain — Query

```json
{"task_id": "query1", "description": "What do I know about Python async patterns?", "status": "pending"}
```

### Proactive Monitor

```json
{"task_id": "mon1", "description": "Monitor the anthropic/claude-code GitHub repo for new issues", "status": "pending"}
```

Monitors are registered via the chat UI (`register_monitor` tool) or as tasks. The first check only records what is already there; a failed fetch keeps the saved state. Every `MONITOR_CHECK_INTERVAL` seconds the orchestrator starts a sweep of all due monitors on its own background thread, so slow fetches never delay task dispatch; a sweep still running is not started twice. Alerts appear in:
- The next daily briefing
- Immediately in open chat pages (WebSocket push)
- `list_alerts` tool in the chat UI

Monitor source types:

| `source_type` | Required config keys | What it watches |
|---------------|---------------------|-----------------|
| `github_repo` | `repo` | New issues / PRs opened |
| `rss_feed` | `feed_url` | New feed items |
| `url_change` | `url` | Page content hash change |
| `github_issue` | `repo`, `number` | State / label / comment changes |
| `custom_query` | `url` + `condition_prompt` | LLM evaluates user-defined condition |

## Output Format

Pipeline results are written to `outputs/{task_id}.json`:

```json
{
  "task_id": "research1",
  "pipeline_type": "research_quick",
  "status": "completed",
  "result": {
    "insights": ["..."],
    "sources": ["..."],
    "summary": "..."
  }
}
```

## Deep Review Pipeline (`review_deep`)

The `review_deep` pipeline runs two stages: `evidence_collector` → `review_synthesizer`.

### evidence_collector
- Reactive `run_with_tools` loop — reasons AND collects evidence in a single pass (no separate planner stage).
- Classifies review type: `behavioral_equivalence | correctness | security | general`.
- For **dependency upgrade PRs**, the agent:
  1. Finds all callers (`grep -r "libname" --include="*.go" -l .`)
  2. Reads the top caller files in detail
  3. Finds and reads relevant test files
  4. Reads old AND new library source via `resolve_dependency` + `read_dependency_source`. If old version is not in Go module cache, falls back to `git clone <repo> --branch <old-tag>` or fetches release notes from GitHub.
  5. Reads changelogs (vendor dir or GitHub releases)
  6. Checks for behavioral differences: serialization format, partition keys, producer acks/durability, flush/close semantics, error handling, config key names
  7. Runs `go build ./...` and `go test ./...`
- Adapts when tool calls fail — no static plan to be stuck on.
- Every tool call is captured automatically as an Evidence record by `_EvidenceCaptureRunner`.
- Outputs a compact JSON (review_type, scope, questions_to_answer) as its final message.
- File: `agents/evidence_collector/agent.py`, `agents/evidence_collector/llm.py`

### review_synthesizer
- Uses `run_with_tools` — not blind reasoning from the bundle alone.
- Has access to workspace tools: `read_workspace_file`, `run_workspace_command`, `resolve_dependency`, `read_dependency_source`, `list_dependency_files`.
- Enforces citation invariant in code: every critical/major finding must cite at least one evidence ID; violations are downgraded to "suggestion".
- File: `agents/review_synthesizer/llm.py`, `agents/review_synthesizer/agent.py`

### Citation Validation
- `orchestrator/citation_validator.py` validates CodeCitations: `sha256(excerpt) == content_hash` AND `_extract_lines(file_content, start, end) == content_hash`.
- `ENFORCE_CITATIONS = True` by default; violations set verdict to `blocked`.
- CodeCitation requires: `module`, `resolved_version`, `file`, `line_range: tuple[int,int]`, `excerpt`, `content_hash`.
- `find_versioned_source_dir(canonical_path, version) → Path | None` is in `utils/dependency_resolver.py`.

### Key Files

| File | Purpose |
|------|---------|
| `agents/evidence_collector/agent.py` | Reactive collection loop + `_EvidenceCaptureRunner` + `_parse_final_json` |
| `agents/evidence_collector/llm.py` | `SYSTEM_PROMPT` for the reactive investigator loop |
| `agents/review_synthesizer/llm.py` | `run_with_tools` synthesis with live workspace tool access |
| `agents/review_synthesizer/agent.py` | Citation invariant enforcement + CodeCitation construction |
| `utils/dependency_resolver.py` | `find_versioned_source_dir` + `resolve_dependency` + `read_dependency_source` |
