"""Monthly hygiene report. Report only: it proposes, it never changes data.

It lists:

* empty collections, and registry rows whose folder is missing;
* tasks open for more than 21 days (proposed for ``review``);
* duplicate memory-file names, and files that contain secrets (kind and line, never the value);
* decisions with no outcome 90 days after they were made;
* jobs that missed their run.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import db, heartbeat
from .context import Context, emit, open_context
from .errors import MemorySystemError
from .redact import clean_cut, scan

JOB = "hygiene"
STALE_TASK_DAYS = 21
DECISION_OUTCOME_DAYS = 90
STANDARD_NAMES = {"project-memory.md", "memory-index.md", "lessons_learned.md", "handover.md",
                  "projects-digest.md", "memory.md"}


def _memory_files(ctx: Context) -> list[Path]:
    files: list[Path] = []
    root = Path(ctx.cfg.projects_dir)
    if root.is_dir():
        files += sorted(p for p in root.rglob("*.md") if p.is_file())
    auto = Path(ctx.cfg.auto_dir)
    if auto.is_dir():
        files += sorted(p for p in auto.glob("*.md") if p.is_file())
    return files


def collect(ctx: Context, now: datetime) -> dict[str, list[str]]:
    """Gather every finding as plain strings, grouped by section."""
    found: dict[str, list[str]] = defaultdict(list)
    root = Path(ctx.cfg.projects_dir)
    for name in ctx.store.list_collections():
        if ctx.store.count(name) == 0:
            found["empty_collections"].append(name)
    for row in ctx.conn.execute("SELECT slug, folder FROM project_registry ORDER BY slug"):
        if not (root / (row["folder"] or row["slug"])).is_dir():
            found["registry_without_folder"].append(f"{row['slug']} (folder {row['folder'] or row['slug']!r})")
    stale_cut = db.iso(now - timedelta(days=STALE_TASK_DAYS))
    decision_cut = db.iso(now - timedelta(days=DECISION_OUTCOME_DAYS))
    have_tables = {r[0] for r in ctx.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for slug in db.list_projects(ctx.conn):
        if not {f"{slug}_tasks", f"{slug}_decisions"} <= have_tables:
            found["registry_without_tables"].append(f"{slug} (no {slug}_tasks / {slug}_decisions table)")
            continue
        for t in ctx.conn.execute(f"SELECT id, title, created_at FROM {db.table(slug, 'tasks')} "
                                  "WHERE status = 'open' AND created_at < ? ORDER BY id", (stale_cut,)):
            days = (now - db.parse_ts(t["created_at"])).days
            found["stale_tasks"].append(f"task:{slug}:{t['id']} open {days} days: {clean_cut(t['title'], 70)} -> propose status review")
        for d in ctx.conn.execute(f"SELECT id, ts, decision FROM {db.table(slug, 'decisions')} "
                                  "WHERE (outcome IS NULL OR outcome = '') AND ts < ? ORDER BY id", (decision_cut,)):
            days = (now - db.parse_ts(d["ts"])).days
            found["decisions_without_outcome"].append(f"decision:{slug}:{d['id']} made {days} days ago: {clean_cut(d['decision'], 70)}")
    by_name: dict[str, list[Path]] = defaultdict(list)
    for path in _memory_files(ctx):
        if path.name.lower() not in STANDARD_NAMES:
            by_name[path.name.lower()].append(path)
        for f in scan(path.read_text(encoding="utf-8", errors="replace")):
            found["files_with_secrets"].append(f"{path.name}:{f.line} looks like {f.kind}")
    for name, paths in sorted(by_name.items()):
        if len(paths) > 1:
            found["duplicate_names"].append(f"{name} appears {len(paths)} times: " +
                                            ", ".join(p.parent.name + "/" + p.name for p in paths))
    for row in heartbeat.check(ctx.conn, now):
        if row.status == "MISSED":
            found["missed_jobs"].append(f"{row.job}: {row.detail}")
    return dict(found)


SECTIONS = (
    ("empty_collections", "Empty collections"),
    ("registry_without_folder", "Registry rows without a folder"),
    ("registry_without_tables", "Registry rows without tables"),
    ("stale_tasks", f"Tasks open more than {STALE_TASK_DAYS} days"),
    ("decisions_without_outcome", f"Decisions with no outcome after {DECISION_OUTCOME_DAYS} days"),
    ("duplicate_names", "Duplicate memory-file names"),
    ("files_with_secrets", "Files that contain secrets"),
    ("missed_jobs", "Jobs that missed a run"),
)


def render(found: dict[str, list[str]], now: datetime) -> str:
    """The report as Markdown."""
    total = sum(len(v) for v in found.values())
    lines = [f"# Memory hygiene report, {now:%Y-%m-%d}", "",
             f"{total} finding(s). This report only proposes; nothing was changed.", ""]
    lines += ["| Check | Findings |", "|---|---|"]
    lines += [f"| {title} | {len(found.get(key, []))} |" for key, title in SECTIONS]
    for key, title in SECTIONS:
        lines += ["", f"## {title}", ""]
        lines += [f"- {item}" for item in found.get(key, [])] or ["None."]
    return "\n".join(lines) + "\n"


def run(ctx: Context, now: datetime | None = None, out: Path | None = None) -> dict[str, Any]:
    """Build the report, write it under ``<data_dir>/reports``, and return counts."""
    now = now or ctx.now()
    found = collect(ctx, now)
    report = render(found, now)
    path = out or Path(ctx.cfg.data_dir) / "reports" / f"hygiene-{now:%Y-%m-%d}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report, encoding="utf-8")
    total = sum(len(v) for v in found.values())
    return {"status": "ok", "rows": total, "detail": f"{total} findings, report written", "report": path.name,
            "counts": {k: len(v) for k, v in found.items()}, "markdown": report}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m memory.hygiene", description=__doc__.splitlines()[0])
    ap.add_argument("--now", help="pretend it is this UTC time (YYYY-MM-DD or YYYY-MM-DDTHH:MM)")
    ap.add_argument("--out", type=Path, help="where to write the report")
    a = ap.parse_args(argv)
    try:
        ctx = open_context()
        try:
            result = run(ctx, db.parse_ts(a.now) if a.now else None, a.out)
        finally:
            ctx.close()
    except MemorySystemError as err:
        emit({"job": JOB, "status": "failed", "rows": 0, "detail": str(err)})
        return 1
    print(result.pop("markdown"))
    emit({"job": JOB, **result})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
