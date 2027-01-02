"""Start the hub: ``python -m hub``."""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading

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
    """Give sessions the same environment a terminal would."""
    for name in _PARENT_SESSION_VARS:
        os.environ.pop(name, None)


def stop_with_the_app() -> None:
    """The desktop app holds our stdin open. When it is gone, however it ended, stop too."""
    def wait() -> None:
        sys.stdin.buffer.read()
        os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=wait, daemon=True).start()


def main() -> None:
    from_app = "--app" in sys.argv[1:]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    port = int(os.getenv("HUB_PORT", "8100"))
    clean_environment()

    import uvicorn
    from hub.auth import new_login
    from hub.server import create_app

    # Printed to the local console only.
    print(f"\n  Session hub: http://localhost:{port}/#token={new_login(remember=not from_app)}\n", flush=True)
    if from_app:
        stop_with_the_app()
    # Always loopback: this page can start sessions that run commands.
    # No access log: the WebSocket URL carries the login token.
    uvicorn.run(create_app(), host="127.0.0.1", port=port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
