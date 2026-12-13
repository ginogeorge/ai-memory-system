-- Shared tables: shared by every project. Per-project tables (<slug>_decisions,
-- <slug>_tasks, <slug>_metrics, <slug>_runs) are created by db.new_project().
-- All timestamps are UTC text: YYYY-MM-DDTHH:MM:SS.

CREATE TABLE IF NOT EXISTS project_registry (
    slug            TEXT PRIMARY KEY,
    title           TEXT,
    folder          TEXT,              -- folder name under MEMORY_PROJECTS_DIR
    created_at      TEXT NOT NULL,
    last_synced_at  TEXT,
    notes           TEXT
);

CREATE TABLE IF NOT EXISTS chat_log (
    session_id     TEXT PRIMARY KEY,
    project        TEXT NOT NULL,
    title          TEXT,
    session_date   TEXT,
    summary        TEXT,
    decisions      TEXT,               -- JSON array of strings
    open_loops     TEXT,               -- JSON array of strings
    corrections    TEXT,               -- JSON array of strings
    message_count  INTEGER NOT NULL DEFAULT 0,
    content_hash   TEXT NOT NULL,      -- sha256 of the redacted transcript
    harvested_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS changelog (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    project  TEXT,
    kind     TEXT NOT NULL DEFAULT 'change',
    summary  TEXT NOT NULL,
    detail   TEXT
);

CREATE TABLE IF NOT EXISTS job_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job         TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    ended_at    TEXT,
    status      TEXT NOT NULL CHECK (status IN ('running', 'ok', 'degraded', 'failed')),
    rows        INTEGER NOT NULL DEFAULT 0,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS idx_job_runs_job ON job_runs (job, started_at);

CREATE TABLE IF NOT EXISTS job_schedule (
    job            TEXT PRIMARY KEY,
    cron           TEXT NOT NULL,      -- 5 fields, UTC
    grace_minutes  INTEGER NOT NULL DEFAULT 30,
    description    TEXT,
    enabled        INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS shared_decisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    project       TEXT,
    decision      TEXT NOT NULL,
    rationale     TEXT,
    outcome       TEXT,
    outcome_date  TEXT,
    supersedes_id INTEGER REFERENCES shared_decisions (id)
);
