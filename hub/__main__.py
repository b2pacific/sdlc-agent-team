"""Start the hub: ``python -m hub``."""
from __future__ import annotations

import logging
import os

# Set by Claude Code for its own child processes. Hub sessions are not children
# of whichever session happened to start the hub.
_PARENT_SESSION_VARS = (
    "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_CHILD_NOTES_DIR",
    "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS",
)


def clean_environment() -> None:
    """Give sessions the same environment a terminal would.

    Importing ``config`` loads this project's ``.env`` into ``os.environ``, and
    sessions inherit that. Its API keys and GitHub token are not meant for them.
    """
    for name in _PARENT_SESSION_VARS:
        os.environ.pop(name, None)
    before = set(os.environ)
    import config  # noqa: F401
    for name in set(os.environ) - before:
        del os.environ[name]


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    port = int(os.getenv("HUB_PORT", "8100"))
    clean_environment()

    import uvicorn
    from chat.auth import chat_secret
    from hub.server import create_app

    # Printed to the local console only.
    print(f"\n  Session hub: http://localhost:{port}/#token={chat_secret()}\n", flush=True)
    # Always loopback: this page can start sessions that run commands.
    # No access log: the WebSocket URL carries the login token.
    uvicorn.run(create_app(), host="127.0.0.1", port=port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
