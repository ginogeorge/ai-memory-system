"""Build the sample: schema, three invented projects, then the nightly jobs once.

    python -m memory.seed [--hash] [--workdir DIR]

The sample projects are a bakery, a bike-repair shop and a community garden. The files in
``seed/`` are copied into the working data folder first, so the jobs can write
``LESSONS_LEARNED.md`` and ``PROJECTS-DIGEST.md`` without touching the repository.
The jobs then run in order: harvest, chat_embed, projectsync, memsync, doc_ingest, each under a
heartbeat row.
"""
from __future__ import annotations

import argparse
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from . import chat_embed, db, doc_ingest, harvest, heartbeat, memsync, projectsync
from .config import REPO_ROOT, Config
from .context import Context, open_context
from .errors import MemorySystemError

SEED_DIR = REPO_ROOT / "seed"
PROJECTS = (("bakery", "bakery", "Neighbourhood bakery"),
            ("bike_shop", "bike-shop", "Bike-repair shop"),
            ("garden", "garden", "Community garden"))
COPIES = (("projects", "projects_dir"), ("transcripts", "transcripts_dir"), ("summaries", "summaries_dir"),
          ("docs", "docs_dir"), ("auto-memory", "auto_dir"))

JOBS: tuple[tuple[str, Callable[[Context], dict[str, Any]]], ...] = (
    ("harvest", harvest.run),
    ("chat_embed", chat_embed.run),
    ("projectsync", projectsync.run),
    ("memsync", memsync.run),
    ("doc_ingest", lambda ctx: doc_ingest.run(ctx, doc_ingest.FolderSource(ctx.cfg.docs_dir))),
)


def copy_seed_files(cfg: Config, seed_dir: Path = SEED_DIR) -> None:
    """Copy the sample folders into the working data folder."""
    for name, attr in COPIES:
        src = seed_dir / name
        if src.is_dir():
            shutil.copytree(src, getattr(cfg, attr), dirs_exist_ok=True)


def load_database(ctx: Context, seed_dir: Path = SEED_DIR) -> None:
    """Create the three projects and load ``seed/sql/seed.sql`` (inserts only, safe to repeat)."""
    for slug, folder, title in PROJECTS:
        db.new_project(ctx.conn, slug, title=title, folder=folder, now=ctx.now())
    ctx.conn.executescript((seed_dir / "sql" / "seed.sql").read_text(encoding="utf-8"))
    ctx.conn.commit()


def seed(ctx: Context, *, run_jobs: bool = True, seed_dir: Path = SEED_DIR) -> list[dict[str, Any]]:
    """Seed the database and files, then run the nightly jobs. Returns one result per job."""
    copy_seed_files(ctx.cfg, seed_dir)
    load_database(ctx, seed_dir)
    if not run_jobs:
        return []
    return [heartbeat.track(ctx, name, fn) for name, fn in JOBS]


def format_results(results: list[dict[str, Any]]) -> str:
    w = max((len(r["job"]) for r in results), default=4)
    lines = [f"{'job':<{w}}  {'status':<8} {'rows':>4}  detail"]
    lines += [f"{r['job']:<{w}}  {r['status']:<8} {r.get('rows', 0):>4}  {r.get('detail', '')}" for r in results]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m memory.seed", description=__doc__.splitlines()[0])
    ap.add_argument("--hash", action="store_true", help="use the offline hash embedder whatever EMBEDDER says")
    ap.add_argument("--workdir", type=Path, help="data folder (default MEMORY_DATA_DIR or ./data)")
    ap.add_argument("--no-jobs", action="store_true", help="load the sample only; do not run the jobs")
    a = ap.parse_args(argv)
    try:
        cfg = Config.from_env()
        if a.workdir:
            cfg = Config.from_env_in(a.workdir)
        if a.hash:
            cfg = replace(cfg, embedder="hash")
        ctx = open_context(cfg)
        try:
            results = seed(ctx, run_jobs=not a.no_jobs)
        finally:
            ctx.close()
    except MemorySystemError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    print(f"data folder: {cfg.data_dir}   embedder: {cfg.embedder}   vectors: {cfg.vector_backend}")
    if results:
        print(format_results(results))
    return 1 if any(r["status"] == "failed" for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
