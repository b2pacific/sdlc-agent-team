# AI Agents

A self-hosted, multi-agent system that automates the software development lifecycle (and a
few personal-productivity chores) with LLM-powered agents coordinated by a central
orchestrator.

You drop a task in (chat UI, JSON file, or schedule). An LLM router classifies it and picks a
pipeline, for example `PM → Coding → Reviewer → QA → Verifier` to build
something, `Research` to answer a question, or `Knowledge` to ingest a document into a
second brain. Each stage is a specialised agent with its own permissions, retry budget and
failure path.

## Highlights

- **Dynamic pipeline routing**: about 15 pipeline templates (full SDLC, review-only, QA-only,
  research, briefing, knowledge ingest/query, and more), chosen per task by a router model.
  Pin one with a `Pipeline type: <name>` line in the task.
- **Specialised agents**: PM, Coding, Reviewer, TestDesigner, QA, Verifier, Research,
  Knowledge (RAG), Productivity (Gmail and Calendar), Content, Scheduler, Memory, Reflection,
  Monitor, ContextScout, Decomposer and others, each under `agents/<name>/`.
- **Self-reliability**: per-stage retries and jump-back targets, failure classification,
  circuit breakers, a self-monitor that watches the system's own success rate, and a
  `needs_input` pause that escalates only decisions a human must make.
- **Safety rails**: a capability matrix per agent (only agents that run builds and tests get a
  shell), risk rules checked on every agent shell command with a human approval gate for
  destructive ones (`rm` outside agent-created files, `git push`, `DROP TABLE`, and so on), agent
  commands run without your GitHub token, path allowlists for local writes, and a chat server
  that refuses other websites and always needs its login link or secret.
  Only you can approve, with the buttons in the chat page. See "Safety" in `CLAUDE.md`.
- **Independent verification**: the Verifier maps each acceptance criterion to evidence and
  runs its own property and golden tests, so the model isn't the only one checking its work.
- **Eval harness**: `eval/` runs realistic tasks end to end and emits grading packets.

## Quick start

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then fill in your keys
python main.py              # starts the orchestrator plus the chat UI on http://localhost:8000
```

On Windows, activate the venv with `.venv\Scripts\Activate.ps1` and copy with
`Copy-Item .env.example .env`.

The chat UI always requires a secret. Set `CHAT_SECRET`, or leave it empty and a
secret is generated into `.chat_secret`; `main.py` prints a one-click login link.
The server listens on `127.0.0.1` by default. To reach it from another machine, set
`CHAT_HOST=0.0.0.0` and list its address in `CHAT_ALLOWED_ORIGINS`.

Agent shell commands run in an OS sandbox on macOS (Seatbelt) and Windows (AppContainer,
no admin rights needed). The first start on Windows takes a minute or two while your
Python, Node and Go installs are made readable inside the sandbox; list other toolchains in
`SANDBOX_TOOL_DIRS`. Linux has no sandbox yet, so there commands are refused until you set
`SANDBOX_REQUIRED=false` in `.env`, which runs them directly on your machine (approvals and
credential stripping still apply).

LLM calls go through the OpenAI API, or through the Claude Agent SDK when
`USE_CLAUDE_CODE=true`. See `.env.example` for every setting. Gmail and Calendar access is
optional: run `scripts/setup_google_auth.py` once.

## Session hub

One page that shows every Claude Code session on your computer and controls the ones it starts.

```bash
python -m hub               # prints a login link for http://localhost:8100
```

- **Central Claude:** one chat that reports on every session, suggests what to do next, and starts
  or messages sessions when you ask. It also tells you when a session finishes, fails or needs
  you; those automatic updates use your Claude quota and can be turned off in the chat. It can't
  approve anything, and it can't start or message sessions while reacting to an update.
- **See everything:** each session's project, branch, status and latest reply, grouped by what
  needs you first. Sessions in your terminals appear too.
- **Control hub sessions:** start, message, interrupt, stop and resume them, answer their
  questions, and approve or decline what they ask to do.
- **You decide:** Claude Code applies your usual permission settings, and anything it would ask
  about waits for your click. "Allow for this session" is never saved to your settings.

Terminal sessions are read-only here, though the central Claude can message them. To control one
from the page, use **Move to hub** when it is idle: it closes in its terminal and continues here with
the same conversation.
Hub sessions stop when the hub stops and resume on your next message. The hub only listens on
this computer. Settings: `HUB_PORT` (default 8100) and `HUB_STORE` (default `hub_data/sessions.json`).

## Layout

| Path | What it is |
|------|------------|
| `main.py`, `config.py` | Entrypoint and all tunables (env-driven) |
| `orchestrator/` | Router, pipeline executor and validator, failure classifier, stage invoker |
| `agents/` | One package per agent |
| `utils/` | LLM client, tool runner, workspace, approval and risk gates, Google and GitHub clients |
| `db/` | SQLite schema and data access |
| `hub/` | Session hub: board, session manager, transcript reader and page |
| `chat/` | FastAPI and WebSocket chat UI |
| `eval/` | End-to-end quality eval harness, rubric and findings |
| `docs/` | Benchmark reports |
| `tests/` | Unit and integration tests (`pytest`) |
| `CLAUDE.md` | Detailed architecture reference (also used as AI-assistant context) |

## Tests

```bash
pytest tests/
```
