"""One object that carries what every job needs: settings, database, vectors, embedder, clock."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from . import db
from .config import Config
from .embed import Embedder, get_embedder
from .errors import ConfigError
from .vector import VectorStore, open_store


@dataclass
class Context:
    cfg: Config
    conn: sqlite3.Connection
    store: VectorStore
    embedder: Embedder
    now: Callable[[], datetime] = field(default=db.utcnow)

    def close(self) -> None:
        self.conn.close()


def open_context(cfg: Config | None = None, *, store: VectorStore | None = None,
                 embedder: Embedder | None = None, now: Callable[[], datetime] | None = None,
                 create: bool = True) -> Context:
    """Open the database (creating the schema when ``create``) and build the store and embedder."""
    cfg = cfg or Config.from_env()
    if not create and not cfg.db.exists():
        raise ConfigError(f"no database at {cfg.db}; build the sample first with: python -m memory.seed")
    conn = db.connect(cfg.db)
    if create:
        db.init_schema(conn)
    return Context(cfg, conn, store or open_store(cfg), embedder or get_embedder(cfg), now or db.utcnow)


def emit(stats: dict[str, Any]) -> None:
    """Print the job's result as the last line of output: one JSON object.

    ``heartbeat run`` reads this line to fill in the run row.
    """
    print(json.dumps(stats, sort_keys=True, default=str))


def run_job_cli(job: str, fn: Callable[[Context], dict[str, Any]], argv: list[str] | None = None) -> int:
    """Shared ``main`` for the jobs: open the context, run, print one JSON line, return an exit code."""
    from .errors import MemorySystemError  # local import keeps the module light
    try:
        ctx = open_context()
        try:
            stats = fn(ctx)
        finally:
            ctx.close()
    except MemorySystemError as err:
        emit({"job": job, "status": "failed", "rows": 0, "detail": str(err)})
        return 1
    emit({"job": job, **stats})
    return 1 if stats.get("status") == "failed" else 0
