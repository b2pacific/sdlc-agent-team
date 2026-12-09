import logging
import os
import threading

import uvicorn

from config import DB_PATH, TASKS_DIR, WORKSPACE_DIR, OUTPUTS_DIR, CHAT_HOST, CHAT_PORT, KNOWLEDGE_DIR
from db.schema import initialize_db
from db.manager import DatabaseManager
from orchestrator.orchestrator import Orchestrator


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

logger = logging.getLogger(__name__)


def setup_directories():
    dirs = [
        TASKS_DIR,
        WORKSPACE_DIR,
        OUTPUTS_DIR,
        KNOWLEDGE_DIR,
    ]
    for d in dirs:
        os.makedirs(d, exist_ok=True)


DEFAULT_RISK_RULES = [
    ("command_pattern", r"\brm\s",
     "Shell rm — may delete pre-existing files"),
    ("command_pattern", r"\brmdir\s",
     "Shell rmdir — may delete pre-existing directories"),
    ("command_pattern", r"shutil\.rmtree",
     "Python shutil.rmtree — recursive deletion"),
    ("command_pattern", r"git\s+push",
     "Git push — may overwrite existing remote branch"),
    ("command_pattern", r"git\s+push.*--force",
     "Git force-push — destructive remote overwrite"),
    ("command_pattern", r"gh\s+pr\s+create",
     "GitHub PR creation — creates a visible external artifact"),
    ("command_pattern", r"DROP\s+TABLE",
     "SQL DROP TABLE — destructive database operation"),
    ("command_pattern", r"DROP\s+DATABASE",
     "SQL DROP DATABASE — destructive database operation"),
]


def seed_risk_rules(db: DatabaseManager):
    if db.risk_rules_exist():
        return
    for condition_type, pattern, description in DEFAULT_RISK_RULES:
        db.add_risk_rule(condition_type, pattern, description, created_by="system")
    logger.info(f"Seeded {len(DEFAULT_RISK_RULES)} default risk rules")


def run_orchestrator(db: DatabaseManager):
    from chat.server import notify_task_update

    def on_task_status_change(task_id: str, status: str, extra: dict = None):
        notify_task_update(task_id, status, extra=extra)

    orchestrator = Orchestrator(db, on_task_status_change=on_task_status_change)
    orchestrator.start()


if __name__ == "__main__":
    logger.info("Starting AI Agents system…")

    setup_directories()
    initialize_db(DB_PATH)

    db = DatabaseManager(DB_PATH)
    seed_risk_rules(db)

    # Start orchestrator polling loop in a background daemon thread
    orch_thread = threading.Thread(target=run_orchestrator, args=(db,), daemon=True)
    orch_thread.start()
    logger.info("Orchestrator started in background thread")

    # Import the FastAPI app after DB is initialized
    from chat.server import app

    # Start FastAPI + uvicorn in the main thread (blocking)
    display_host = "localhost" if CHAT_HOST in ("0.0.0.0", "::") else CHAT_HOST
    logger.info(f"Chat server starting — open http://{display_host}:{CHAT_PORT} in your browser")
    try:
        uvicorn.run(app, host=CHAT_HOST, port=CHAT_PORT, log_level="info")
    except BaseException:
        logger.exception("Chat server failed to start; orchestrator still running")

    # Keep main thread alive so daemon workers are not killed by interpreter finalization
    # (handles the case where uvicorn exits early, e.g. port already in use)
    orch_thread.join()
