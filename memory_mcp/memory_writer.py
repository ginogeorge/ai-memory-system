"""``memory-writer``: typed write tools and nothing else.

There is no raw SQL write here and no delete. The five tools are ``add_decision``, ``add_task``,
``set_task_status``, ``log_change`` and ``record_outcome``. Each one validates its arguments,
refuses an unknown project, passes text through the redaction scanner, and goes through the
parameterised helpers in :mod:`memory.db`. A project name never reaches SQL unless it matches
the slug rule and exists in the registry.
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from memory_mcp.jsonrpc import Server, Tool, ToolError
from memory import db
from memory.errors import GuardError
from memory.redact import clean

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SLUG = {"type": "string", "minLength": 2, "maxLength": 31}


def _safe(text: str) -> tuple[str, int]:
    cleaned, found = clean(text)
    return cleaned, len(found)


class Writer:
    """The typed operations, bound to one database connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def _run(self, fn: Any) -> Any:
        try:
            return fn()
        except GuardError as err:
            raise ToolError(str(err)) from None
        except sqlite3.Error as err:
            self.conn.rollback()
            raise ToolError(f"database refused the change: {err}") from None

    def add_decision(self, a: dict[str, Any]) -> dict[str, Any]:
        text, n1 = _safe(a["decision"])
        why, n2 = _safe(a["rationale"])
        new_id = self._run(lambda: db.add_decision(self.conn, a["project"], text, why,
                                                   supersedes_id=a.get("supersedes_id")))
        return {"id": new_id, "redactions": n1 + n2}

    def add_task(self, a: dict[str, Any]) -> dict[str, Any]:
        if a.get("due") and not DATE_RE.match(a["due"]):
            raise ToolError("invalid due: use YYYY-MM-DD")
        title, n1 = _safe(a["title"])
        notes, n2 = _safe(a["notes"])
        new_id = self._run(lambda: db.add_task(self.conn, a["project"], title, status=a["status"], due=a.get("due"),
                                               source="mcp-writer", notes=notes))
        return {"id": new_id, "redactions": n1 + n2}

    def set_task_status(self, a: dict[str, Any]) -> dict[str, Any]:
        self._run(lambda: db.set_task_status(self.conn, a["project"], a["task_id"], a["status"]))
        return {"id": a["task_id"], "status": a["status"]}

    def log_change(self, a: dict[str, Any]) -> dict[str, Any]:
        summary, n1 = _safe(a["summary"])
        detail, n2 = _safe(a["detail"])
        new_id = self._run(lambda: db.log_change(self.conn, a["project"], summary, detail, kind="agent"))
        return {"id": new_id, "redactions": n1 + n2}

    def record_outcome(self, a: dict[str, Any]) -> dict[str, Any]:
        outcome, n = _safe(a["outcome"])
        self._run(lambda: db.record_outcome(self.conn, a["project"], a["decision_id"], outcome))
        return {"id": a["decision_id"], "redactions": n}


def _schema(required: list[str], props: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "required": required, "properties": props}


def build_server(conn: sqlite3.Connection) -> Server:
    """The ``memory-writer`` MCP server."""
    w = Writer(conn)
    text = lambda n: {"type": "string", "maxLength": n}  # noqa: E731
    tools = [
        Tool("add_decision", "Record a decision with its reason. Returns the new decision id.",
             _schema(["project", "decision"], {
                 "project": SLUG, "decision": {**text(2000), "minLength": 3}, "rationale": {**text(4000), "default": ""},
                 "supersedes_id": {"type": "integer", "minimum": 1}}), w.add_decision),
        Tool("add_task", "Add a task to a project. Status is open, next or someday.",
             _schema(["project", "title"], {
                 "project": SLUG, "title": {**text(300), "minLength": 3},
                 "status": {"type": "string", "enum": ["open", "next", "someday"], "default": "open"},
                 "due": {"type": "string", "maxLength": 10}, "notes": {**text(2000), "default": ""}}), w.add_task),
        Tool("set_task_status", "Change a task's status (open, next, review, someday, done).",
             _schema(["project", "task_id", "status"], {
                 "project": SLUG, "task_id": {"type": "integer", "minimum": 1},
                 "status": {"type": "string", "enum": list(db.TASK_STATUSES)}}), w.set_task_status),
        Tool("log_change", "Append a line to the system changelog.",
             _schema(["project", "summary"], {
                 "project": SLUG, "summary": {**text(300), "minLength": 3}, "detail": {**text(4000), "default": ""}}),
             w.log_change),
        Tool("record_outcome", "Grade a past decision by recording what happened.",
             _schema(["project", "decision_id", "outcome"], {
                 "project": SLUG, "decision_id": {"type": "integer", "minimum": 1},
                 "outcome": {**text(2000), "minLength": 3}}), w.record_outcome),
    ]
    return Server("memory-writer", "0.1.0", tools)


def main() -> int:
    from memory.config import Config
    cfg = Config.from_env()
    if not Path(cfg.db).is_file():
        print("memory-writer: database not found; run python -m memory.seed first", file=sys.stderr)
        return 1
    conn = db.connect(cfg.db)
    db.init_schema(conn)
    build_server(conn).serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
