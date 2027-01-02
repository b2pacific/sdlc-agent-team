# Session hub

A local page to see and control Claude Code sessions, with one central Claude. See `README.md` for what it does.

**Rule for every change:** if a better model would make it unnecessary, don't build it. No planning, coding or
review agents, prompt chains, routers or memory layers: Claude Code does that work. This project only adds what a
model can't: seeing all sessions, the user's approval, and an independent look at finished work.

## Layout

| Path | What it is |
|---|---|
| `hub/server.py` | Web server, login check, and `Board`: polls sessions and pushes changes to the page |
| `hub/manager.py` | `SessionManager`: runs hub sessions through the Claude Agent SDK, permissions, checks |
| `hub/central.py` | The central Claude: its tools, what it may do, automatic updates |
| `hub/terminals.py` | Finds and closes terminal sessions (`claude agents --json`) |
| `hub/transcripts.py` | Reads Claude Code's own session files |
| `hub/checker.py` | Prompt and limits of the independent check |
| `hub/guard.py`, `hub/secret_scan.py` | What is looked at before a session pushes |
| `hub/pulls.py` | Pull requests of each session and what they need |
| `hub/auth.py` | Login tokens, Host and Origin checks |
| `hub/uploads.py` | Files the user attaches |
| `hub/static/index.html` | The whole page |
| `desktop/` | The Mac app: a window around the page that starts the hub, with notifications and voice |
| `eval/bug_catch/` | Planted bugs that measure the checker |

## Must stay true

- Only the user approves. The central Claude has no approval tool and is told to say so.
- A login token is never written to disk or given to a session, which could use it to approve its own requests.
- Permission modes are chosen only on the page (sessions the central Claude starts get the user's last choice), and `bypassPermissions` is never offered.
- The central Claude acts (`ACT_TOOLS`) only in a turn the user started, because session output can contain
  someone else's instructions. Comments on pull requests are never passed to it, only counts.
- The server listens on loopback only, and every route except the page itself needs a login token.
- Closing a terminal session: only when idle, only a process verified to be Claude, never forced.
- The secret scan fails closed: if the commits can't be listed, nothing is pushed. Findings never contain the secret.
- A check doesn't count if tracked files changed while it ran.
- Nothing merges a pull request without asking the user.

## Working on it

- `python -m pytest tests` makes no model calls and runs on every pull request (Linux and macOS); sessions are faked (`FakeClient`, `Reporter`).
- The fakes don't prove the SDK behaves. After changing `manager.py`, `central.py`, `checker.py` or `guard.py`, also
  try it with a real session, with `HUB_DATA` and `HUB_PORT` set so that it doesn't touch the user's own hub.
- After changing the checker's prompt or model, run `eval/bug_catch/run.py` and update `eval/RESULTS.md`.
