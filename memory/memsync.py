"""Embed the assistant's auto-memory files into ``memory_files`` (source ``auto-memory``).

Each file starts with front matter holding ``name``, ``description`` and ``type``
(``user``, ``feedback``, ``project`` or ``reference``). ``MEMORY.md`` is the index and is
not embedded. The job is change-only, writes ``manifest.json`` next to the data, and
reports points whose file is gone without deleting them.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .context import Context, run_job_cli
from .redact import clean
from .errors import SourceError
from .syncer import Doc, read_source_file, sha, sync

JOB = "memsync"
COLLECTION = "memory_files"
SOURCE = "auto-memory"
TYPES = ("user", "feedback", "project", "reference")
INDEX_NAME = "MEMORY.md"


def parse_front_matter(text: str) -> tuple[dict[str, str], str]:
    """Split ``---`` front matter (simple ``key: value`` lines) from the body."""
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text
    meta: dict[str, str] = {}
    for i, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            return meta, "\n".join(lines[i + 1:]).strip()
        key, sep, value = line.partition(":")
        if sep:
            meta[key.strip().lower()] = value.strip()
    return {}, text  # never closed: treat as no front matter


def run(ctx: Context) -> dict[str, Any]:
    """Embed new or edited auto-memory files and write the manifest."""
    root = Path(ctx.cfg.auto_dir)
    docs: list[Doc] = []
    manifest: list[dict[str, Any]] = []
    skipped: list[str] = []
    unreadable: list[str] = []
    for path in sorted(root.glob("*.md")) if root.is_dir() else []:
        if path.name == INDEX_NAME:
            continue
        try:
            text = read_source_file(path)
        except SourceError as err:
            unreadable.append(f"auto:{path.name}: {err}")
            continue
        meta, body = parse_front_matter(text)
        if not all(meta.get(k) for k in ("name", "description", "type")) or meta["type"] not in TYPES:
            skipped.append(path.name)
            continue
        docs.append(Doc(key=f"auto:{path.name}", project="global", title=meta["name"],
                        text=f"{meta['description']}\n\n{body}", meta={"path": path.name, "type": meta["type"]}))
        manifest.append({"file": path.name, "name": clean(meta["name"])[0], "type": meta["type"],
                         "description": clean(meta["description"])[0], "bytes": len(text.encode("utf-8")),
                         "content_hash": sha(text)})
    stats = sync(ctx.store, COLLECTION, SOURCE, docs, ctx.embedder, now=ctx.now()).to_dict()
    stats["error_keys"] = stats["error_keys"] + unreadable
    stats["errors"] = len(stats["error_keys"])
    manifest_path = Path(ctx.cfg.data_dir) / "manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps({"files": manifest}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    detail = (f"{stats['embedded']} embedded, {stats['unchanged']} unchanged, {len(skipped)} skipped "
              f"(no valid front matter), {stats['orphans']} orphan points, {stats['errors']} errors")
    return {"status": "degraded" if stats["errors"] else "ok", "rows": stats["embedded"], "detail": detail,
            **stats, "skipped": skipped, "files": len(manifest)}


def main(argv: list[str] | None = None) -> int:
    return run_job_cli(JOB, run, argv)


if __name__ == "__main__":
    raise SystemExit(main())
