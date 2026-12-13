"""``memory-sql``: a read-only SQL server for the memory database.

The safest permission is the one that was never built. This server has no way to write:

1. The file is opened with ``mode=ro`` (SQLite refuses every write at the file level).
2. ``PRAGMA query_only=ON`` is set as well.
3. A SQLite *authorizer* runs for every statement and allows only reads. It is the engine's
   own parser deciding, not a text pattern, so ``WITH x AS (...) DELETE``, ``ATTACH``,
   ``PRAGMA`` writes and ``VACUUM INTO`` are all refused.
4. Only one statement per call (the engine rejects a second one), at most ``MAX_ROWS`` rows,
   a time limit, and a cap on the size of any value.

There is no write flag. Changes go through ``memory-writer``, which has typed tools only.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

from memory_mcp.jsonrpc import Server, Tool, ToolError

# Authorizer action codes (named constants exist in recent Pythons; these are SQLite's own numbers).
SQLITE_READ = getattr(sqlite3, "SQLITE_READ", 20)
SQLITE_SELECT = getattr(sqlite3, "SQLITE_SELECT", 21)
SQLITE_FUNCTION = getattr(sqlite3, "SQLITE_FUNCTION", 31)
SQLITE_RECURSIVE = getattr(sqlite3, "SQLITE_RECURSIVE", 33)
MAX_ROWS = 500
DEFAULT_ROWS = 100
MAX_CELL_CHARS = 2000
MAX_VALUE_BYTES = 1_000_000
TIME_LIMIT_SECONDS = 5.0
DENIED_FUNCTIONS = frozenset({"load_extension"})


class ReadOnlyDB:
    """A read-only view of one SQLite file."""

    def __init__(self, path: str | Path, time_limit: float = TIME_LIMIT_SECONDS) -> None:
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError("database file not found")
        self.conn = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True)
        self.conn.execute("PRAGMA query_only = ON")
        self.conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
        self._seen_select = False
        self._deadline = 0.0
        self.time_limit = time_limit
        self.conn.set_authorizer(self._authorize)
        self.conn.set_progress_handler(self._progress, 1000)

    def _authorize(self, action: int, arg1: str | None, arg2: str | None, db: str | None, source: str | None) -> int:
        if action == SQLITE_SELECT:
            self._seen_select = True
            return sqlite3.SQLITE_OK
        if action in (SQLITE_READ, SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == SQLITE_FUNCTION and (arg2 or "").lower() not in DENIED_FUNCTIONS:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY  # insert, update, delete, create, drop, attach, pragma, transaction...

    def _progress(self) -> int:
        return 1 if time.monotonic() > self._deadline else 0

    def query(self, sql: str, max_rows: int = DEFAULT_ROWS, params: tuple = ()) -> dict[str, Any]:
        """Run one read-only statement; return columns, rows and whether the rows were cut."""
        max_rows = max(1, min(int(max_rows), MAX_ROWS))
        self._seen_select = False
        self._deadline = time.monotonic() + self.time_limit
        try:
            cur = self.conn.execute(sql, params)
            rows = cur.fetchmany(max_rows + 1)
        except sqlite3.ProgrammingError as err:
            raise ToolError("only one statement per call is allowed") from err
        except sqlite3.DatabaseError as err:
            if "not authorized" in str(err).lower():
                raise ToolError("refused: this server is read-only; only a single SELECT or WITH ... SELECT is allowed") from None
            if "interrupted" in str(err).lower():
                raise ToolError(f"query stopped after {self.time_limit:g} seconds") from None
            raise ToolError(f"sql error: {err}") from None
        if not self._seen_select:
            raise ToolError("refused: this server is read-only; only a single SELECT or WITH ... SELECT is allowed")
        columns = [d[0] for d in cur.description or []]
        truncated = len(rows) > max_rows
        return {"columns": columns, "rows": [[self._cell(v) for v in r] for r in rows[:max_rows]],
                "row_count": min(len(rows), max_rows), "truncated": truncated}

    @staticmethod
    def _cell(value: Any) -> Any:
        if isinstance(value, bytes):
            return f"<{len(value)} bytes>"
        if isinstance(value, str) and len(value) > MAX_CELL_CHARS:
            return value[:MAX_CELL_CHARS] + "..."
        return value

    def tables(self) -> list[str]:
        return [r[0] for r in self.query("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")["rows"]]

    def describe(self, table: str) -> str:
        result = self.query("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", 1, (table,))
        if not result["rows"]:
            raise ToolError(f"no such table: {table}")
        return result["rows"][0][0]


def build_server(db_path: str | Path) -> Server:
    """The ``memory-sql`` MCP server for one database file."""
    ro = ReadOnlyDB(db_path)
    tools = [
        Tool("query", "Run ONE read-only SQL statement (SELECT or WITH ... SELECT) on the memory database. "
                      "Writes are impossible: use memory-writer for changes.",
             {"type": "object", "required": ["sql"], "properties": {
                 "sql": {"type": "string", "minLength": 1, "maxLength": 5000},
                 "max_rows": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "default": DEFAULT_ROWS}}},
             lambda a: ro.query(a["sql"], a["max_rows"])),
        Tool("list_tables", "List the tables in the memory database.", {"type": "object", "properties": {}},
             lambda a: ro.tables()),
        Tool("describe_table", "Show the CREATE statement of one table.",
             {"type": "object", "required": ["table"], "properties": {"table": {"type": "string", "maxLength": 100}}},
             lambda a: ro.describe(a["table"])),
    ]
    server = Server("memory-sql", "0.1.0", tools)
    server.on_close(ro.conn.close)
    return server


def main() -> int:
    from memory.config import Config
    from memory.errors import MemorySystemError
    try:
        build_server(Config.from_env().db).serve()
    except (MemorySystemError, FileNotFoundError) as err:
        import sys
        print(f"memory-sql: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
