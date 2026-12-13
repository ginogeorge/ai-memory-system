"""Project sync: project memory files into one searchable collection.

For every project folder under ``MEMORY_PROJECTS_DIR`` it embeds ``PROJECT-MEMORY.md``,
``MEMORY-INDEX.md`` and ``memory/*.md`` into ``memory_files`` (source ``project-sync``).

* A stub guard skips files under 200 bytes: an empty template is not knowledge.
* Change-only: an unchanged file is not embedded again.
* ``PROJECTS-DIGEST.md`` (one line per project) is written into every project folder and
  into the data root, so any chat can see the other projects at a glance.
* ``project_registry`` is updated. Folders without a registry row and points whose file is
  gone are **reported, never deleted**.
"""
from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

from . import db
from .context import Context, run_job_cli
from .redact import clean
from .errors import SourceError
from .syncer import Doc, read_source_file, sync

JOB = "projectsync"
COLLECTION = "memory_files"
SOURCE = "project-sync"
STUB_BYTES = 200
FIXED_FILES = ("PROJECT-MEMORY.md", "MEMORY-INDEX.md")


def slug_for_folder(name: str) -> str:
    """Folder ``bike-shop`` belongs to project ``bike_shop``."""
    return name.replace("-", "_")


def project_files(folder: Path) -> list[Path]:
    """The files a project contributes, in a stable order."""
    files = [folder / n for n in FIXED_FILES if (folder / n).is_file()]
    mem = folder / "memory"
    if mem.is_dir():
        files += sorted(p for p in mem.glob("*.md") if p.is_file())
    return files


def digest_line(ctx: Context, slug: str) -> str:
    """One line: open tasks, last decision, last run."""
    open_n = ctx.conn.execute(f"SELECT COUNT(*) FROM {db.table(slug, 'tasks')} WHERE status IN ('open','next')").fetchone()[0]
    dec = ctx.conn.execute(f"SELECT ts, decision FROM {db.table(slug, 'decisions')} ORDER BY ts DESC, id DESC LIMIT 1").fetchone()
    run = ctx.conn.execute(f"SELECT ts, job, status FROM {db.table(slug, 'runs')} ORDER BY ts DESC, id DESC LIMIT 1").fetchone()
    last_dec = (f"{dec['ts'][:10]} {textwrap.shorten(clean(dec['decision'])[0].rstrip('.'), 80, placeholder='...')}"
                if dec else "none yet")
    last_run = f"{run['job']} {run['status']} {run['ts'][:10]}" if run else "none yet"
    return f"- **{slug}**: {open_n} open tasks. Last decision: {last_dec}. Last run: {last_run}."


def build_digest(ctx: Context, slugs: list[str]) -> str:
    lines = ["# Projects digest", "",
             "One line per project. Written by `memory.projectsync`; do not edit by hand.", ""]
    lines += [digest_line(ctx, s) for s in slugs]
    return "\n".join(lines) + "\n"


def _write_if_changed(path: Path, text: str) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return True


def run(ctx: Context) -> dict[str, Any]:
    """Embed project memory files and refresh the digests."""
    root = Path(ctx.cfg.projects_dir)
    registered = set(db.list_projects(ctx.conn))
    docs: list[Doc] = []
    stubs: list[str] = []
    orphan_folders: list[str] = []
    synced: list[str] = []
    unreadable: list[str] = []
    folders = sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    for folder in folders:
        slug = slug_for_folder(folder.name)
        if slug not in registered:
            orphan_folders.append(folder.name)
            continue
        synced.append(slug)
        for path in project_files(folder):
            rel = path.relative_to(folder).as_posix()
            if path.stat().st_size < STUB_BYTES:
                stubs.append(f"{folder.name}/{rel}")
                continue
            try:
                text = read_source_file(path)
            except SourceError as err:
                unreadable.append(f"file:{folder.name}/{rel}: {err}")
                continue
            docs.append(Doc(key=f"file:{folder.name}/{rel}", project=slug, title=f"{folder.name}: {rel}",
                            text=text, meta={"path": f"{folder.name}/{rel}"}))
    stats = sync(ctx.store, COLLECTION, SOURCE, docs, ctx.embedder, now=ctx.now()).to_dict()
    stats["error_keys"] = stats["error_keys"] + unreadable
    stats["errors"] = len(stats["error_keys"])
    stamp = db.iso(ctx.now())
    for slug in synced:
        ctx.conn.execute("UPDATE project_registry SET last_synced_at = ? WHERE slug = ?", (stamp, slug))
    ctx.conn.commit()
    digest = build_digest(ctx, synced)
    written = sum(_write_if_changed(p, digest) for p in
                  [root / "PROJECTS-DIGEST.md", *(root / f.name / "PROJECTS-DIGEST.md" for f in folders
                                                  if slug_for_folder(f.name) in registered)])
    status = "degraded" if stats["errors"] else "ok"
    detail = (f"{stats['embedded']} embedded, {stats['unchanged']} unchanged, {len(stubs)} stubs skipped, "
              f"{stats['orphans']} orphan points, {len(orphan_folders)} orphan folders, {stats['errors']} errors")
    return {"status": status, "rows": stats["embedded"], "detail": detail, **stats, "stubs": stubs,
            "orphan_folders": orphan_folders, "digests_written": written}


def main(argv: list[str] | None = None) -> int:
    return run_job_cli(JOB, run, argv)


if __name__ == "__main__":
    raise SystemExit(main())
