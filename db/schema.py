from __future__ import annotations
import sqlite3
import logging

logger = logging.getLogger(__name__)

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT UNIQUE NOT NULL,
    description     TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending',
    spec_json       TEXT,
    last_error      TEXT,
    last_failed_step INTEGER,
    review_feedback TEXT,
    retry_count     INTEGER NOT NULL DEFAULT 0,
    debug_count     INTEGER NOT NULL DEFAULT 0,
    metadata_json   TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS task_deps (
    task_id     TEXT NOT NULL,
    depends_on  TEXT NOT NULL,
    PRIMARY KEY (task_id, depends_on),
    FOREIGN KEY (task_id) REFERENCES tasks(task_id),
    FOREIGN KEY (depends_on) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS plans (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    steps_json  TEXT NOT NULL,
    version     INTEGER NOT NULL DEFAULT 1,
    status      TEXT NOT NULL DEFAULT 'active',
    created_at  TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS builds (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id             TEXT NOT NULL,
    plan_id             INTEGER NOT NULL,
    status              TEXT NOT NULL DEFAULT 'running',
    completed_steps_json TEXT,
    current_step        INTEGER NOT NULL DEFAULT 0,
    error               TEXT,
    failed_step         INTEGER,
    created_at          TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id),
    FOREIGN KEY (plan_id) REFERENCES plans(id)
);

CREATE TABLE IF NOT EXISTS reviews (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    build_id    INTEGER NOT NULL,
    verdict     TEXT NOT NULL,
    summary     TEXT,
    findings_json TEXT,
    created_at  TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id),
    FOREIGN KEY (build_id) REFERENCES builds(id)
);

CREATE TABLE IF NOT EXISTS qa_reports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL,
    build_id        INTEGER,
    overall_status  TEXT NOT NULL,
    test_strategy   TEXT,
    summary         TEXT,
    results_json    TEXT,
    created_at      TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS debug_reports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL,
    qa_report_id    INTEGER NOT NULL,
    patch_plan_json TEXT,
    status          TEXT NOT NULL DEFAULT 'pending',
    created_at      TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id),
    FOREIGN KEY (qa_report_id) REFERENCES qa_reports(id)
);

CREATE TABLE IF NOT EXISTS research (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    query           TEXT NOT NULL,
    insights_json   TEXT NOT NULL,
    sources_json    TEXT,
    summary         TEXT,
    requested_by    TEXT,
    task_id         TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pipelines (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL,
    pipeline_type   TEXT NOT NULL,
    stages_json     TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT,
    agent_type  TEXT NOT NULL,
    action      TEXT NOT NULL,
    detail      TEXT,
    violation   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memories (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_type     TEXT NOT NULL,
    category        TEXT NOT NULL,
    content         TEXT NOT NULL,
    tags_json       TEXT NOT NULL DEFAULT '[]',
    source_task_id  TEXT,
    relevance_score REAL NOT NULL DEFAULT 0.0,
    access_count    INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_summaries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    summary_text    TEXT NOT NULL,
    memory_ids_json TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_access_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id   INTEGER NOT NULL,
    task_id     TEXT NOT NULL,
    agent_type  TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id      TEXT UNIQUE NOT NULL,
    description      TEXT NOT NULL,
    schedule_type    TEXT NOT NULL,
    cron_expression  TEXT,
    run_at           TEXT,
    interval_seconds INTEGER,
    task_template    TEXT NOT NULL,
    enabled          INTEGER NOT NULL DEFAULT 1,
    last_run_at      TEXT,
    next_run_at      TEXT,
    run_count        INTEGER NOT NULL DEFAULT 0,
    max_runs         INTEGER,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS risk_rules (
    rule_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    condition_type TEXT NOT NULL,
    pattern        TEXT NOT NULL,
    description    TEXT NOT NULL,
    created_by     TEXT NOT NULL DEFAULT 'system',
    enabled        INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS workspace_files (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id          TEXT NOT NULL,
    file_path        TEXT NOT NULL,
    created_by_agent INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS conversations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      TEXT NOT NULL,
    role            TEXT NOT NULL,
    content         TEXT NOT NULL,
    task_id         TEXT,
    metadata_json   TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL,
    agent           TEXT NOT NULL,
    action_type     TEXT NOT NULL,
    description     TEXT NOT NULL,
    payload_json    TEXT,
    status          TEXT NOT NULL DEFAULT 'pending',
    responded_at    TEXT,
    created_at      TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS user_feeds (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    feed_url    TEXT UNIQUE NOT NULL,
    label       TEXT,
    category    TEXT NOT NULL DEFAULT 'general',
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_results (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    agent       TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
);

-- Phase 6 — Synthesis (Daily Briefing)
CREATE TABLE IF NOT EXISTS briefings (
    id              TEXT PRIMARY KEY,
    sections_json   TEXT NOT NULL,
    summary         TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

-- Phase 6 — Knowledge (Second Brain)
CREATE TABLE IF NOT EXISTS knowledge_documents (
    id              TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    source_type     TEXT NOT NULL,
    source_path     TEXT NOT NULL,
    content_hash    TEXT UNIQUE NOT NULL,
    created_at      TEXT NOT NULL,
    metadata_json   TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS knowledge_chunks (
    id              TEXT PRIMARY KEY,
    doc_id          TEXT NOT NULL REFERENCES knowledge_documents(id) ON DELETE CASCADE,
    content         TEXT NOT NULL,
    embedding_json  TEXT NOT NULL,
    chunk_index     INTEGER NOT NULL,
    token_count     INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_kchunks_doc ON knowledge_chunks(doc_id);

-- Phase 6 — Proactive Monitors
CREATE TABLE IF NOT EXISTS monitors (
    id                      TEXT PRIMARY KEY,
    name                    TEXT NOT NULL,
    source_type             TEXT NOT NULL,
    config_json             TEXT NOT NULL DEFAULT '{}',
    condition_prompt        TEXT NOT NULL DEFAULT '',
    check_interval_seconds  INTEGER NOT NULL DEFAULT 3600,
    last_checked_at         TEXT,
    last_state_json         TEXT,
    enabled                 INTEGER NOT NULL DEFAULT 1,
    created_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS monitor_alerts (
    id          TEXT PRIMARY KEY,
    monitor_id  TEXT NOT NULL REFERENCES monitors(id),
    content     TEXT NOT NULL,
    severity    TEXT NOT NULL DEFAULT 'info',
    fired_at    TEXT NOT NULL,
    seen_at     TEXT,
    briefing_id TEXT
);

-- QA Agent — Persistent Test Case Registry
CREATE TABLE IF NOT EXISTS test_cases (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    qa_report_id    INTEGER NOT NULL,
    task_id         TEXT NOT NULL,
    case_id         TEXT NOT NULL,
    scenario        TEXT NOT NULL,
    category        TEXT,
    target          TEXT,
    priority        TEXT DEFAULT 'medium',
    case_json       TEXT NOT NULL,
    status          TEXT DEFAULT 'pending',
    created_at      TEXT NOT NULL,
    FOREIGN KEY (qa_report_id) REFERENCES qa_reports(id),
    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
);
CREATE INDEX IF NOT EXISTS idx_test_cases_task ON test_cases(task_id);
CREATE INDEX IF NOT EXISTS idx_test_cases_target ON test_cases(target);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

-- F1.1 — Configurable approval policies
-- action_type and agent_pattern are optional glob-style filters.
-- policy: 'require_human' | 'auto_approve' | 'notify'
-- Priority: higher value wins when multiple rows match.
CREATE TABLE IF NOT EXISTS approval_policies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    action_type     TEXT,           -- NULL = match all action types
    agent_pattern   TEXT,           -- NULL = match all agents
    command_pattern TEXT,           -- NULL = match all commands (SQL LIKE syntax)
    policy          TEXT NOT NULL DEFAULT 'require_human',
    priority        INTEGER NOT NULL DEFAULT 0,
    description     TEXT,
    enabled         INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS recon_cache (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    commit_sha  TEXT NOT NULL,
    recon_json  TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (task_id, commit_sha)
);

CREATE TABLE IF NOT EXISTS comparisons (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    base_task_id    TEXT NOT NULL,
    ref_task_id     TEXT NOT NULL,
    pipeline_type   TEXT NOT NULL,
    comparison_json TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Task steering inbox: user-posted notes / context / cancel requests that the
-- pipeline drains at each stage boundary. See utils/task_inbox.py.
CREATE TABLE IF NOT EXISTS task_inbox (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id           TEXT NOT NULL,
    kind              TEXT NOT NULL,        -- 'note' | 'context' | 'cancel'
    content           TEXT NOT NULL,
    source            TEXT NOT NULL,        -- 'user' | 'chat_agent'
    priority          INTEGER NOT NULL DEFAULT 0,
    consumed_at       TEXT,
    consumed_by_stage INTEGER,
    consumed_by_agent TEXT,
    created_at        TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
);
CREATE INDEX IF NOT EXISTS idx_task_inbox_unconsumed
    ON task_inbox(task_id, consumed_at);
"""

MIGRATIONS = [
    "ALTER TABLE qa_reports ADD COLUMN test_cases_json TEXT",
    "ALTER TABLE qa_reports ADD COLUMN code_analysis_json TEXT",
    "ALTER TABLE qa_reports ADD COLUMN assertion_review_json TEXT",
    "ALTER TABLE qa_reports ADD COLUMN chunk_results_json TEXT",
    "ALTER TABLE qa_reports ADD COLUMN coverage_json TEXT",
    "ALTER TABLE tasks ADD COLUMN dispatched_at TEXT",
    "ALTER TABLE tasks ADD COLUMN workspace_path TEXT",
    "ALTER TABLE tasks ADD COLUMN original_branch TEXT",
    "ALTER TABLE tasks ADD COLUMN original_commit TEXT",
    "ALTER TABLE tasks ADD COLUMN agent_branch TEXT",
    "ALTER TABLE tasks ADD COLUMN metadata_json TEXT",
    # Deep-review extras: evidence, scope, comparison tables, etc.
    # Single blob keeps the migration trivial and Phase E additions schema-free.
    # `build_id=0` is the sentinel for build-less reviews (review_only / review_deep),
    # matching the existing qa_reports pattern in pipeline_executor.py.
    "ALTER TABLE reviews ADD COLUMN extras_json TEXT",
    # Research cache TTL: tracks when the result was cached so stale entries
    # can be ignored by find_research(). Backfill existing rows with created_at.
    "ALTER TABLE research ADD COLUMN cached_at TEXT",
    "UPDATE research SET cached_at = created_at WHERE cached_at IS NULL",
    # Comparison harness: stores team vs reference diffs
    "CREATE TABLE IF NOT EXISTS comparisons (id INTEGER PRIMARY KEY AUTOINCREMENT, base_task_id TEXT NOT NULL, ref_task_id TEXT NOT NULL, pipeline_type TEXT NOT NULL, comparison_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')))",
    # Clarification gate: stores the user's text answer to an agent question
    "ALTER TABLE approvals ADD COLUMN answer TEXT",
    # Escalation (WS4): a crisp 'what I need' summary written when a task
    # exhausts its retry budget, and the stage to resume from once answered.
    "ALTER TABLE tasks ADD COLUMN escalation_context TEXT",
    "ALTER TABLE tasks ADD COLUMN resume_from TEXT",
    # Crash recovery: the stage a pipeline was in when it last made progress,
    # so a restart resumes there instead of re-running the whole pipeline.
    "ALTER TABLE tasks ADD COLUMN checkpoint_stage TEXT",
    # The project a memory is about: a repository, "" for tasks without one, NULL when
    # it applies everywhere (utils/memory_recall.py:project_of).
    "ALTER TABLE memories ADD COLUMN repo TEXT",
]


def _migrate_reviews_nullable_build_id(conn: sqlite3.Connection) -> None:
    """Drop the NOT NULL + FK constraint on reviews.build_id.

    Originally `build_id` was NOT NULL with `FOREIGN KEY (build_id) REFERENCES
    builds(id)` — fine for full_sdlc, but it made the existing build-less
    pipelines (review_only, qa_only) unable to persist their report rows.
    The previous workaround was a `build_id=0` sentinel, but that fails FK
    validation since builds.id starts at 1. The reviews table is reliably
    empty in practice (build-less reviews were silently dropped before this
    fix), so we recreate it with `build_id` nullable and no FK constraint.

    Idempotent: detects whether the old constraint shape is present before
    rebuilding.
    """
    info = conn.execute("PRAGMA table_info(reviews)").fetchall()
    if not info:
        return  # table doesn't exist yet (fresh DB) — main SCHEMA already
                # creates the new shape... except SCHEMA itself still has
                # NOT NULL, so we always run the rebuild once.
    cols = {row[1]: row for row in info}  # name -> (cid, name, type, notnull, dflt, pk)
    bid = cols.get("build_id")
    if bid is None:
        return
    notnull = bool(bid[3])
    if not notnull:
        return  # already migrated

    # Pull existing data (likely empty) so we can restore it.
    rows = conn.execute(
        "SELECT id, task_id, build_id, verdict, summary, findings_json, "
        "extras_json, created_at FROM reviews"
    ).fetchall() if "extras_json" in cols else conn.execute(
        "SELECT id, task_id, build_id, verdict, summary, findings_json, "
        "NULL as extras_json, created_at FROM reviews"
    ).fetchall()

    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("ALTER TABLE reviews RENAME TO reviews_old")
        conn.execute(
            "CREATE TABLE reviews ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "task_id TEXT NOT NULL, "
            "build_id INTEGER, "          # nullable now; no FK
            "verdict TEXT NOT NULL, "
            "summary TEXT, "
            "findings_json TEXT, "
            "extras_json TEXT, "
            "created_at TEXT NOT NULL, "
            "FOREIGN KEY (task_id) REFERENCES tasks(task_id)"
            ")"
        )
        for r in rows:
            conn.execute(
                "INSERT INTO reviews "
                "(id, task_id, build_id, verdict, summary, findings_json, "
                "extras_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(r),
            )
        conn.execute("DROP TABLE reviews_old")
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
    logger.info("Migrated reviews table: build_id is now nullable, FK dropped")


def _migrate_builds_nullable_plan_id(conn: sqlite3.Connection) -> None:
    """Drop the NOT NULL + FK constraint on builds.plan_id.

    Originally `plan_id` was NOT NULL with `FOREIGN KEY (plan_id) REFERENCES
    plans(id)` — fine for the legacy Planner→Builder split where every build
    had a plan. The unified `coding` agent has no separate plan row, so its
    build records (needed for retry error_history and escalation resume
    rehydration) had nowhere to go. We recreate the table with `plan_id`
    nullable and no FK, preserving existing rows.

    Idempotent: only rebuilds when the old NOT NULL shape is present.
    """
    info = conn.execute("PRAGMA table_info(builds)").fetchall()
    if not info:
        return
    cols = {row[1]: row for row in info}  # name -> (cid, name, type, notnull, dflt, pk)
    pid = cols.get("plan_id")
    if pid is None or not bool(pid[3]):
        return  # missing table handled elsewhere, or already migrated

    rows = conn.execute(
        "SELECT id, task_id, plan_id, status, completed_steps_json, "
        "current_step, error, failed_step, created_at FROM builds"
    ).fetchall()

    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("ALTER TABLE builds RENAME TO builds_old")
        conn.execute(
            "CREATE TABLE builds ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "task_id TEXT NOT NULL, "
            "plan_id INTEGER, "               # nullable now; no FK to plans
            "status TEXT NOT NULL DEFAULT 'running', "
            "completed_steps_json TEXT, "
            "current_step INTEGER NOT NULL DEFAULT 0, "
            "error TEXT, "
            "failed_step INTEGER, "
            "created_at TEXT NOT NULL, "
            "FOREIGN KEY (task_id) REFERENCES tasks(task_id)"
            ")"
        )
        for r in rows:
            conn.execute(
                "INSERT INTO builds "
                "(id, task_id, plan_id, status, completed_steps_json, "
                "current_step, error, failed_step, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(r),
            )
        conn.execute("DROP TABLE builds_old")
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
    logger.info("Migrated builds table: plan_id is now nullable, FK dropped")


def init_db(db_path: str):
    initialize_db(db_path)


def initialize_db(db_path: str):
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SCHEMA)
        for migration in MIGRATIONS:
            try:
                conn.execute(migration)
            except sqlite3.OperationalError:
                pass  # column already exists
        _migrate_reviews_nullable_build_id(conn)
        _migrate_builds_nullable_plan_id(conn)
        conn.commit()
        logger.info(f"Database initialized at {db_path}")
    finally:
        conn.close()
