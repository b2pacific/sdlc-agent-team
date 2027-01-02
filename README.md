# Session hub

One page that shows every Claude Code session on your computer, with one central Claude you talk to.
It tells you what each session is doing, asks what to do next, and passes on your decisions.

## Start

You need [Claude Code](https://claude.com/claude-code), signed in, and Python 3.12. The pull request
features also need the [GitHub CLI](https://cli.github.com), signed in.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m hub               # prints a login link for http://localhost:8100
```

### As a Mac app

```bash
desktop/build.sh            # needs Apple's command line tools (xcode-select --install)
open "dist/Session Hub.app"
```

The app is a window around the same page. It starts the hub by itself, so you need no terminal, shows macOS
notifications and the number of waiting sessions in the Dock, and turns speech into text on your Mac. Closing its
window leaves the sessions running; quitting stops them. If a hub is already running in a terminal, the app
connects to it and asks for its login token. Keep this folder where it is: the app runs the hub from it.

## What it does

- **Central Claude:** reports on every session, suggests what to do next, and starts, messages or checks
  sessions when you ask. It tells you when a session finishes, fails or needs you. Those automatic updates
  use your Claude quota and can be turned off in the chat. **Clear chat**, or `/clear`, starts it over.
- **Every session on one board:** project, branch, status and latest reply, with what needs you first.
  Sessions in your terminals appear too.
  Sessions that scripts run (`claude -p`) are listed apart, collapsed.
- **Control:** start, message, interrupt, stop and resume sessions, choose the model, use slash commands, open any
  tool call to see its input and result, answer questions, and approve or decline what they ask to do.
- **Permissions per session:** Claude Code's auto mode (the default: it runs ordinary commands and holds back risky
  ones), ask before edits and commands, edit files without asking, or plan first. Only you can change this, on the page.
- **Files:** attach, paste or drop files and images on a message.
- **Voice:** **Speak** writes what you say into the message. It works in the Mac app and in Chrome (which may send the
  audio to Google), not in Firefox.
- **Close, reopen, delete:** closing takes a session off the board and keeps its conversation under **Past
  conversations**. Deleting removes Claude Code's saved conversation for good.
- **Notifications:** with the page in the background, you are told when a session needs you, fails or finishes, a
  check ends, or a pull request needs attention. Until they are allowed, a button at the top turns them on.
- **Move to hub:** terminal sessions are read-only here, though the central Claude can message them. Moving an
  idle one closes it in its terminal and continues the same conversation on the page.
- **Check work:** a separate Claude that didn't write the code tests it against what you asked. You decide
  whether its findings go back to the session. It never runs by itself.
- **Open draft PR:** the session commits, pushes and opens a draft. It is told never to merge.
- **Pull requests:** failing checks, conflicts and unanswered comments on your open pull requests show on the
  session that opened them. **Fix PR issues** asks that session to deal with them.

## What stays with you

- Claude Code applies your usual permission settings. Anything it would ask about waits for your click.
  "Allow for this session" is never saved to your settings.
- The central Claude can't approve anything, and can't start or message sessions while reacting to an update.
- Before a hub session pushes, its unpublished commits are scanned for passwords and keys. Force pushes, deleting
  a remote branch, pushes to the main branch and merges always ask you, in every permission mode. This catches
  mistakes; it can't see what a script does.
- The hub only listens on this computer and always needs its login link. It stores only a hash of the login token,
  so that a session can't read it and approve its own requests. Sessions still run as you: this is not a sandbox.

Hub sessions stop when the hub stops and resume on your next message. Claude Code skips its "do you trust this
folder" question for them, so only start sessions in folders you trust.

## Settings

Environment variables, all optional:

| Name | Default | Meaning |
|---|---|---|
| `HUB_PORT` | `8100` | Port of the page |
| `HUB_DATA` | `hub_data/` | Where the session list, login hashes and attached files (for 30 days) are kept |
| `HUB_SECRET` | random at each start | A fixed login token. Other programs you run may be able to read it |
| `HUB_CHECKER_MODEL` | `sonnet` | Model for **Check work** |
| `SECRET_SCAN_ALLOW` | | Ids of secret findings you have checked and accept |

## Tests

```bash
python -m pytest tests                    # no model calls
python eval/bug_catch/run.py              # does the checker still catch bugs? costs about $3
```

Results so far are in [eval/RESULTS.md](eval/RESULTS.md).

This project used to be a team of SDLC agents. That version is at the git tag `pre-session-hub`.
