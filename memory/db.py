"""SQLite access: schema, projects and the typed write helpers.

SQL is the source of truth. Every value goes through a bound parameter. The only
text ever placed inside a statement is a table name built from a slug that passed
:func:`check_slug`, and it is quoted.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .errors import GuardError

SCHEMA_FILE = Path(__file__).resolve().parent.parent / "schema" / "schema.sql"
SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
TASK_STATUSES = ("open", "next", "review", "someday", "done")
PROJECT_SUFFIXES = ("decisions", "tasks", "metrics", "runs")
SHARED_TABLES = frozenset({"project_registry", "chat_log", "changelog", "job_runs",
                          "job_schedule", "shared_decisions"})
# "sqlite" would make names SQLite reserves for itself.
RESERVED_SLUGS = frozenset({"sqlite"})
TS_FORMAT = "%Y-%m-%dT%H:%M:%S"


def utcnow() -> datetime:
    """Current UTC time as a naive datetime (the format every table uses)."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def iso(moment: datetime) -> str:
    """Format a datetime the way the tables store it."""
    return moment.strftime(TS_FORMAT)


def parse_ts(text: str) -> datetime:
    """Parse a stored timestamp (a bare date is accepted and means midnight)."""
    text = text.strip().replace("Z", "")
    if len(text) == 10:
        text += "T00:00:00"
    return datetime.fromisoformat(text[:19])


def connect(path: str | Path) -> sqlite3.Connection:
    """Open (and create) the database with rows addressable by column name."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Create the shared tables if they are missing."""
    conn.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))
    conn.commit()


def check_slug(slug: object) -> str:
    """Return ``slug`` if it is safe to use inside a table name, else raise GuardError."""
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
        raise GuardError("project slug must be 2-31 characters: a lowercase letter, then lowercase letters, "
                         "digits or underscores")
    if slug in RESERVED_SLUGS or any(f"{slug}_{s}" in SHARED_TABLES for s in PROJECT_SUFFIXES):
        raise GuardError(f"project slug {slug!r} would collide with a built-in table")
    return slug


def q(name: str) -> str:
    """Quote an identifier. ``name`` must already have passed :func:`check_slug`."""
    return '"' + name.replace('"', '""') + '"'


def table(slug: str, suffix: str) -> str:
    """The quoted name of a per-project table."""
    if suffix not in PROJECT_SUFFIXES:
        raise GuardError(f"unknown project table {suffix!r}")
    return q(f"{check_slug(slug)}_{suffix}")


def _project_ddl(slug: str) -> str:
    statuses = ", ".join(f"'{s}'" for s in TASK_STATUSES)
    dec, tasks, metrics, runs = (table(slug, s) for s in PROJECT_SUFFIXES)
    return f"""
    CREATE TABLE IF NOT EXISTS {dec} (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        ts            TEXT NOT NULL,
        decision      TEXT NOT NULL,
        rationale     TEXT,
        outcome       TEXT,
        outcome_date  TEXT,
        supersedes_id INTEGER REFERENCES {dec} (id)
    );
    CREATE TABLE IF NOT EXISTS {tasks} (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        title       TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ({statuses})),
        due         TEXT,
        source      TEXT NOT NULL DEFAULT 'manual',
        source_id   TEXT UNIQUE,
        notes       TEXT,
        created_at  TEXT NOT NULL,
        updated_at  TEXT,
        done_at     TEXT
    );
    CREATE TABLE IF NOT EXISTS {metrics} (
        id     INTEGER PRIMARY KEY AUTOINCREMENT,
        ts     TEXT NOT NULL,
        name   TEXT NOT NULL,
        value  REAL NOT NULL,
        unit   TEXT
    );
    CREATE TABLE IF NOT EXISTS {runs} (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        ts      TEXT NOT NULL,
        job     TEXT NOT NULL,
        status  TEXT NOT NULL,
        detail  TEXT
    );
    """


def new_project(conn: sqlite3.Connection, slug: str, *, title: str | None = None,
                folder: str | None = None, now: datetime | None = None) -> bool:
    """Create the four per-project tables and the registry row. Returns True if it was new."""
    check_slug(slug)
    conn.executescript(_project_ddl(slug))
    cur = conn.execute(
        "INSERT OR IGNORE INTO project_registry (slug, title, folder, created_at) VALUES (?, ?, ?, ?)",
        (slug, title or slug.replace("_", " ").title(), folder or slug, iso(now or utcnow())))
    conn.commit()
    return cur.rowcount == 1


def project_exists(conn: sqlite3.Connection, slug: str) -> bool:
    """True when ``slug`` is in the registry."""
    check_slug(slug)
    return conn.execute("SELECT 1 FROM project_registry WHERE slug = ?", (slug,)).fetchone() is not None


def require_project(conn: sqlite3.Connection, slug: str) -> str:
    """Return ``slug`` if it is valid and registered; otherwise raise GuardError."""
    if not project_exists(conn, slug):
        raise GuardError(f"unknown project {slug!r}; known projects: {', '.join(list_projects(conn)) or 'none'}")
    return slug


def list_projects(conn: sqlite3.Connection) -> list[str]:
    """Registered project slugs, sorted."""
    return [r["slug"] for r in conn.execute("SELECT slug FROM project_registry ORDER BY slug")]


def folder_for(conn: sqlite3.Connection, slug: str) -> str:
    """The folder name registered for a project (falls back to the slug)."""
    row = conn.execute("SELECT folder FROM project_registry WHERE slug = ?", (slug,)).fetchone()
    return (row["folder"] if row and row["folder"] else slug)


def add_decision(conn: sqlite3.Connection, slug: str, decision: str, rationale: str = "", *,
                 supersedes_id: int | None = None, now: datetime | None = None) -> int:
    """Record a decision and return its id."""
    require_project(conn, slug)
    cur = conn.execute(
        f"INSERT INTO {table(slug, 'decisions')} (ts, decision, rationale, supersedes_id) VALUES (?, ?, ?, ?)",
        (iso(now or utcnow()), decision, rationale, supersedes_id))
    conn.commit()
    return int(cur.lastrowid)


def record_outcome(conn: sqlite3.Connection, slug: str, decision_id: int, outcome: str, *,
                   now: datetime | None = None) -> None:
    """Grade a past decision. Raises GuardError if the decision does not exist.

    If the decision already had an outcome, the old one is written to the changelog first, in the
    same transaction, so a later grade can never silently erase an earlier one.
    """
    require_project(conn, slug)
    old = conn.execute(f"SELECT outcome, outcome_date FROM {table(slug, 'decisions')} WHERE id = ?",
                       (decision_id,)).fetchone()
    if old is not None and old["outcome"]:
        conn.execute("INSERT INTO changelog (ts, project, kind, summary, detail) VALUES (?, ?, ?, ?, ?)",
                     (iso(now or utcnow()), slug, "outcome-replaced",
                      f"decision {decision_id}: outcome replaced", f"previous outcome ({old['outcome_date']}): {old['outcome']}"))
    cur = conn.execute(
        f"UPDATE {table(slug, 'decisions')} SET outcome = ?, outcome_date = ? WHERE id = ?",
        (outcome, iso(now or utcnow())[:10], decision_id))
    if cur.rowcount != 1:
        conn.rollback()
        raise GuardError(f"no decision {decision_id} in project {slug!r}")
    conn.commit()


def add_task(conn: sqlite3.Connection, slug: str, title: str, *, status: str = "open", due: str | None = None,
             source: str = "manual", source_id: str | None = None, notes: str = "",
             now: datetime | None = None) -> int | None:
    """Add a task. Returns its id, or None if ``source_id`` already exists (re-runs create nothing)."""
    require_project(conn, slug)
    if status not in TASK_STATUSES:
        raise GuardError(f"task status must be one of {', '.join(TASK_STATUSES)}")
    cur = conn.execute(
        f"INSERT OR IGNORE INTO {table(slug, 'tasks')} (title, status, due, source, source_id, notes, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)", (title, status, due, source, source_id, notes, iso(now or utcnow())))
    conn.commit()
    return int(cur.lastrowid) if cur.rowcount == 1 else None


def set_task_status(conn: sqlite3.Connection, slug: str, task_id: int, status: str, *,
                    now: datetime | None = None) -> None:
    """Move a task to a new status; ``done`` also stamps ``done_at``."""
    require_project(conn, slug)
    if status not in TASK_STATUSES:
        raise GuardError(f"task status must be one of {', '.join(TASK_STATUSES)}")
    stamp = iso(now or utcnow())
    cur = conn.execute(
        f"UPDATE {table(slug, 'tasks')} SET status = ?, updated_at = ?, done_at = ? WHERE id = ?",
        (status, stamp, stamp if status == "done" else None, task_id))
    if cur.rowcount != 1:
        conn.rollback()
        raise GuardError(f"no task {task_id} in project {slug!r}")
    conn.commit()


def log_change(conn: sqlite3.Connection, project: str | None, summary: str, detail: str = "", *,
               kind: str = "change", now: datetime | None = None) -> int:
    """Append a row to the system changelog and return its id."""
    if project is not None:
        require_project(conn, project)
    cur = conn.execute(
        "INSERT INTO changelog (ts, project, kind, summary, detail) VALUES (?, ?, ?, ?, ?)",
        (iso(now or utcnow()), project, kind, summary, detail))
    conn.commit()
    return int(cur.lastrowid)


def log_project_run(conn: sqlite3.Connection, slug: str, job: str, status: str, detail: str = "", *,
                    now: datetime | None = None) -> None:
    """Add a row to ``<slug>_runs`` (the per-project run log shown in the digest)."""
    conn.execute(f"INSERT INTO {table(slug, 'runs')} (ts, job, status, detail) VALUES (?, ?, ?, ?)",
                 (iso(now or utcnow()), job, status, detail))
    conn.commit()
