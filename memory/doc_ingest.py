"""Document ingest: a folder of ``.txt``/``.md`` files, or an existing Paperless-ngx.

Both sources produce the same thing, a list of :class:`SourceDoc`, which the change-only
sync engine embeds into the ``documents`` collection.

Guards:

* **Change-only.** Same content and metadata: nothing is embedded. A metadata-only change
  (title, tags) updates the payload without embedding. An edited document has its stale
  chunks removed.
* **Mass-delete guard** (:func:`memory.syncer.check_delete_guard`). Documents that left the
  source, documents whose text became empty and documents with stale chunks all count toward
  ``--max-deletes`` (default 10). The run also stops when more than max(50, 20%) of the stored
  chunks would go, or when the source held documents and now none has any text. A refused run
  changes nothing, unless ``--allow-mass-delete N`` names exactly that number of documents.
* ``--dry-run`` prints the plan and writes nothing. At most ``max_chunks`` (300) chunks per document.
"""
from __future__ import annotations

import argparse
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Protocol

from .chunk import DEFAULT_MAX_CHUNKS
from .config import Config
from .context import Context, emit, open_context
from .errors import ConfigError, GuardError, MemorySystemError, SourceError
from .httpjson import Transport, request_json
from .redact import clean_cut
from .syncer import DEFAULT_MAX_DELETES, Doc, apply_plan, check_delete_guard, plan_sync, read_source_file

JOB = "doc_ingest"
COLLECTION = "documents"
PAGE_SIZE = 100
MAX_PAGES = 1000


@dataclass
class SourceDoc:
    doc_id: str
    title: str
    text: str
    meta: dict[str, Any] = field(default_factory=dict)


class DocSource(Protocol):
    name: str

    def documents(self) -> Iterator[SourceDoc]: ...


class FolderSource:
    """``.txt`` and ``.md`` files in one folder. The file stem is the document id.

    A file that is too large or not UTF-8 is skipped and listed in ``errors``; it is never
    treated as gone, so its stored chunks stay until it can be read again.
    """

    name = "folder"

    def __init__(self, folder: Path, max_bytes: int | None = None) -> None:
        self.folder = Path(folder)
        self.max_bytes = max_bytes
        self.errors: list[tuple[str, str]] = []

    def documents(self) -> Iterator[SourceDoc]:
        if not self.folder.is_dir():
            raise SourceError(f"document folder not found: {self.folder.name}")
        self.errors = []
        for path in sorted(self.folder.iterdir()):
            if path.is_file() and path.suffix.lower() in (".txt", ".md"):
                try:
                    text = read_source_file(path, self.max_bytes)
                except SourceError as err:
                    self.errors.append((path.stem, str(err)))
                    continue
                first = text.strip().splitlines()[0].lstrip("# ").strip() if text.strip() else path.stem
                yield SourceDoc(path.stem, clean_cut(first, 120) or path.stem, text, {"path": path.name})


class PaperlessSource:
    """Documents from Paperless-ngx, read page by page. The token comes from the environment.

    Only ``GET /api/documents/?page=N&page_size=100`` is used. The ``next`` link of each page
    is followed only if it stays on the configured host, so the token is never sent elsewhere.
    """

    name = "paperless"

    def __init__(self, base_url: str, token: str, transport: Transport = request_json) -> None:
        if not base_url or not token:
            raise ConfigError("the Paperless source needs PAPERLESS_URL and PAPERLESS_TOKEN in the environment")
        self.base = base_url.rstrip("/")
        self._headers = {"Authorization": f"Token {token}"}
        self._send = transport

    def _same_host(self, url: str) -> bool:
        a, b = urllib.parse.urlsplit(self.base), urllib.parse.urlsplit(url)
        return (a.scheme, a.netloc) == (b.scheme, b.netloc)

    def documents(self) -> Iterator[SourceDoc]:
        url: str | None = f"{self.base}/api/documents/?page=1&page_size={PAGE_SIZE}"
        for _ in range(MAX_PAGES):
            if url is None:
                return
            status, page = self._send("GET", url, None, dict(self._headers), 60.0)
            if status != 200 or not isinstance(page, dict) or not isinstance(page.get("results"), list):
                raise SourceError(f"Paperless answered status {status} for a document page")
            for d in page["results"]:
                yield SourceDoc(
                    str(d["id"]), str(d.get("title") or f"document {d['id']}"), str(d.get("content") or ""),
                    {"tags": sorted(str(t) for t in d.get("tags", [])), "correspondent": d.get("correspondent"),
                     "document_type": d.get("document_type"), "created": str(d.get("created", ""))[:10]})
            nxt = page.get("next")
            if nxt and not self._same_host(str(nxt)):
                raise SourceError("Paperless sent a next-page link to another host; refusing to follow it")
            url = str(nxt) if nxt else None
        raise SourceError("Paperless returned too many pages; stopping")


def get_source(cfg: Config, kind: str, folder: Path | None = None, transport: Transport = request_json) -> DocSource:
    if kind == "paperless":
        return PaperlessSource(cfg.paperless_url, cfg.paperless_token, transport)
    return FolderSource(folder or cfg.docs_dir)


def to_docs(source: DocSource) -> list[Doc]:
    """Turn source documents into sync documents (key ``doc:<source>:<id>``)."""
    return [Doc(key=f"doc:{source.name}:{d.doc_id}", project="documents", title=d.title, text=d.text,
                meta={**d.meta, "doc_id": d.doc_id}) for d in source.documents()]


def run(ctx: Context, source: DocSource, *, dry_run: bool = False, max_deletes: int = DEFAULT_MAX_DELETES,
        allow_mass_delete: int | None = None, max_chunks: int = DEFAULT_MAX_CHUNKS) -> dict[str, Any]:
    """Sync one source into ``documents``. Raises GuardError (before any write) if the delete guard trips."""
    docs = to_docs(source)
    unreadable = [f"doc:{source.name}:{doc_id}: {reason}" for doc_id, reason in getattr(source, "errors", [])]
    plan = plan_sync(ctx.store, COLLECTION, source.name, docs, max_chunks=max_chunks)
    for doc_id, _ in getattr(source, "errors", []):  # unreadable now is not the same as gone
        plan.orphans.pop(f"doc:{source.name}:{doc_id}", None)
    touched = check_delete_guard(plan, max_deletes=max_deletes, allow_mass_delete=allow_mass_delete)
    removing = len(plan.orphans)
    base = {"source": source.name, "dry_run": dry_run, "documents": len(docs)}
    if dry_run:
        return {"status": "degraded" if unreadable else "ok", "rows": 0, **base, "unreadable": unreadable,
                "would_embed": len(plan.to_embed), "would_update_meta": len(plan.meta_only),
                "unchanged": len(plan.unchanged), "would_delete": removing, "would_shrink": touched - removing,
                "detail": f"dry run: {len(plan.to_embed)} to embed, {len(plan.meta_only)} metadata-only, "
                          f"{len(plan.unchanged)} unchanged, {removing} to delete"}
    stats = apply_plan(ctx.store, COLLECTION, source.name, plan, ctx.embedder, now=ctx.now()).to_dict()
    if removing:
        ids = [i for ids in plan.orphans.values() for i in ids]
        ctx.store.delete(COLLECTION, ids)
    stats["deleted"] = removing
    stats["error_keys"] = stats["error_keys"] + unreadable
    stats["errors"] = len(stats["error_keys"])
    status = "degraded" if stats["errors"] or stats["truncated"] else "ok"
    detail = (f"{stats['embedded']} embedded, {stats['unchanged']} unchanged, {stats['meta_updated']} metadata-only, "
              f"{stats['stale_removed']} stale chunks removed, {removing} documents deleted, {stats['errors']} errors")
    return {"status": status, "rows": stats["embedded"] + stats["meta_updated"], "detail": detail, **base, **stats}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m memory.doc_ingest", description=__doc__.splitlines()[0])
    ap.add_argument("--source", choices=("folder", "paperless"), default="folder")
    ap.add_argument("--dir", type=Path, help="folder to read (default MEMORY_DOCS_DIR)")
    ap.add_argument("--dry-run", action="store_true", help="show the plan; write nothing")
    ap.add_argument("--max-deletes", type=int, default=DEFAULT_MAX_DELETES)
    ap.add_argument("--allow-mass-delete", type=int, metavar="N",
                    help="allow a run that removes chunks from exactly N documents, past the guard")
    a = ap.parse_args(argv)
    try:
        ctx = open_context()
        try:
            stats = run(ctx, get_source(ctx.cfg, a.source, a.dir), dry_run=a.dry_run, max_deletes=a.max_deletes,
                        allow_mass_delete=a.allow_mass_delete)
        finally:
            ctx.close()
    except MemorySystemError as err:
        emit({"job": JOB, "status": "failed", "rows": 0, "detail": str(err)})
        return 2 if isinstance(err, GuardError) else 1
    emit({"job": JOB, **stats})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
