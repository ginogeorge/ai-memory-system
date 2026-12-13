"""The change-only sync engine shared by every embedding job.

A job turns its sources into a list of :class:`Doc` and calls :func:`plan_sync`, then
:func:`apply_plan`. The plan is computed without embedding anything, so a dry run is free
and a guard (such as the mass-delete guard) can look at it before anything is written.

For each document the plan decides one of:

* **unchanged**: same chunks, same content hash, same metadata. Nothing is embedded.
* **metadata only**: same text, new title or tags. The payload is updated, nothing is embedded.
* **embed**: new or edited. New chunks are embedded; chunks that no longer exist are removed.
* **orphan**: in the store but no longer in the source. Reported. Deleting is the caller's decision.

Before a plan that removes anything is applied, :func:`check_delete_guard` counts the documents that
would lose chunks (orphans, documents whose text is now empty, documents with stale chunks) and the
chunks themselves. Too many of either, or a source whose documents all came back empty, stops the run
before anything is written, unless the caller names the exact number of documents.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import db
from .chunk import DEFAULT_MAX_CHUNKS, chunk_text_ex
from .embed import Embedder
from .errors import GuardError, MemorySystemError, SourceError
from .redact import clean
from .vector import Point, VectorStore, batched, point_id


DEFAULT_MAX_DELETES = 10
MAX_FILE_BYTES = 5 * 1024 * 1024  # a memory or document file larger than this is skipped, not read
MASS_CHUNK_FLOOR = 50
MASS_CHUNK_SHARE = 0.20


def read_source_file(path: Path, max_bytes: int | None = None) -> str:
    """Read one UTF-8 text file for a job. Raises SourceError (naming the file, not its content) when it
    is too large or not UTF-8, so the job can skip it, count it as an error and carry on."""
    max_bytes = MAX_FILE_BYTES if max_bytes is None else max_bytes
    try:
        size = path.stat().st_size
        if size > max_bytes:
            raise SourceError(f"{path.name}: {size} bytes, more than the {max_bytes}-byte limit; skipped")
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as err:
        raise SourceError(f"{path.name}: not UTF-8 text (byte {err.start}); skipped") from None
    except OSError as err:
        raise SourceError(f"{path.name}: cannot be read ({type(err).__name__}); skipped") from None


def sha(text: str) -> str:
    """sha256 hex digest of ``text``."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class Doc:
    """One source document. ``key`` is its stable identity and doubles as the ``ref`` shown in recall."""

    key: str
    project: str
    title: str
    text: str
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class Prepared:
    doc: Doc
    text: str
    chunks: list[str]
    content_hash: str
    meta_hash: str
    ids: list[str]
    truncated: bool
    redactions: int
    stale_ids: list[str] = field(default_factory=list)


@dataclass
class Plan:
    to_embed: list[Prepared] = field(default_factory=list)
    meta_only: list[tuple[Prepared, list[str]]] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    orphans: dict[str, list[str]] = field(default_factory=dict)
    redactions: int = 0
    truncated: list[str] = field(default_factory=list)
    stored_docs: int = 0
    stored_chunks: int = 0


@dataclass
class SyncStats:
    docs_embedded: int = 0
    chunks_embedded: int = 0
    unchanged: int = 0
    meta_updated: int = 0
    stale_removed: int = 0
    orphans: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    redactions: int = 0
    truncated: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"embedded": self.docs_embedded, "chunks": self.chunks_embedded, "unchanged": self.unchanged,
                "meta_updated": self.meta_updated, "stale_removed": self.stale_removed,
                "orphans": len(self.orphans), "orphan_keys": self.orphans, "errors": len(self.errors),
                "error_keys": self.errors, "redactions": self.redactions, "truncated": self.truncated}


def prepare(doc: Doc, max_chunks: int = DEFAULT_MAX_CHUNKS) -> Prepared:
    """Redact, chunk and hash one document."""
    text, findings = clean(doc.text)
    chunks, truncated = chunk_text_ex(text, max_chunks=max_chunks)
    title, _ = clean(doc.title)
    meta_json = json.dumps({"title": title, "project": doc.project, "meta": doc.meta}, sort_keys=True, default=str)
    return Prepared(doc, text, chunks, sha(text), sha(meta_json),
                    [point_id(f"{doc.key}#{i}") for i in range(len(chunks))], truncated, len(findings))


def plan_sync(store: VectorStore, collection: str, source: str, docs: list[Doc], *,
              max_chunks: int = DEFAULT_MAX_CHUNKS) -> Plan:
    """Compare ``docs`` with what the store already holds for ``source``. Writes nothing."""
    existing: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for rec in store.scroll(collection, {"source": source}):
        existing.setdefault(str(rec.payload.get("doc_key")), []).append((rec.id, rec.payload))
    plan = Plan(stored_docs=len(existing), stored_chunks=sum(len(v) for v in existing.values()))
    seen: set[str] = set()
    for doc in docs:
        seen.add(doc.key)
        prep = prepare(doc, max_chunks)
        plan.redactions += prep.redactions
        if prep.truncated:
            plan.truncated.append(doc.key)
        have = existing.get(doc.key, [])
        have_ids = {i for i, _ in have}
        if have_ids == set(prep.ids) and all(p.get("content_hash") == prep.content_hash for _, p in have):
            if all(p.get("meta_hash") == prep.meta_hash for _, p in have):
                plan.unchanged.append(doc.key)
            else:
                plan.meta_only.append((prep, prep.ids))
        else:
            prep.stale_ids = sorted(have_ids - set(prep.ids))
            plan.to_embed.append(prep)
    plan.orphans = {k: [i for i, _ in recs] for k, recs in sorted(existing.items()) if k not in seen}
    return plan


def deletions(plan: Plan, *, orphans: bool = True) -> tuple[int, int]:
    """``(documents that would lose chunks, chunks that would be removed)``.

    ``orphans`` says whether the caller deletes orphans too (doc_ingest does; :func:`sync` only reports them).
    """
    gone = plan.orphans if orphans else {}
    docs = len(gone) + sum(1 for p in plan.to_embed if p.stale_ids)
    chunks = sum(len(ids) for ids in gone.values()) + sum(len(p.stale_ids) for p in plan.to_embed)
    return docs, chunks


def check_delete_guard(plan: Plan, *, max_deletes: int = DEFAULT_MAX_DELETES,
                       allow_mass_delete: int | None = None, orphans: bool = True) -> int:
    """Return how many documents would lose chunks, or raise GuardError (before any write) if that is too many.

    Refused, unless ``allow_mass_delete`` names exactly that number of documents, when:

    * more than ``max_deletes`` documents would lose chunks (left the source, became empty, or shrank);
    * more than max(50, 20%) of the stored chunks would go in one run;
    * the source held documents and now none of them has any text (an empty listing, or every file emptied).
    """
    docs, chunks = deletions(plan, orphans=orphans)
    if docs == 0:
        return 0
    with_text = sum(1 for p in plan.to_embed if p.chunks) + len(plan.meta_only) + len(plan.unchanged)
    emptied = plan.stored_docs > 0 and with_text == 0
    chunk_limit = max(MASS_CHUNK_FLOOR, int(plan.stored_chunks * MASS_CHUNK_SHARE))
    if allow_mass_delete is not None and allow_mass_delete == docs:
        return docs
    reasons = []
    if emptied:
        reasons.append("the source lists no documents at all, or none with any text")
    if docs > max_deletes:
        reasons.append(f"more than --max-deletes {max_deletes}")
    if chunks > chunk_limit:
        reasons.append(f"{chunks} of {plan.stored_chunks} stored chunks, more than {chunk_limit}")
    if reasons:
        raise GuardError(f"refusing to remove chunks from {docs} documents ({'; '.join(reasons)}). "
                         f"Nothing was changed. If this is right, run again with --allow-mass-delete {docs}.")
    return docs


def _payload(prep: Prepared, source: str, chunk: int, synced_at: str) -> dict[str, Any]:
    d = prep.doc
    title, _ = clean(d.title)
    return {**d.meta, "source": source, "project": d.project, "title": title, "text": prep.chunks[chunk],
            "content_hash": prep.content_hash, "meta_hash": prep.meta_hash, "synced_at": synced_at,
            "doc_key": d.key, "ref": d.key, "chunk": chunk}


def apply_plan(store: VectorStore, collection: str, source: str, plan: Plan, embedder: Embedder, *,
               now: datetime | None = None, batch_size: int = 16) -> SyncStats:
    """Carry out a plan. One failing document is counted and skipped; the rest continue."""
    stamp = db.iso(now or db.utcnow())
    stats = SyncStats(unchanged=len(plan.unchanged), orphans=sorted(plan.orphans),
                      redactions=plan.redactions, truncated=list(plan.truncated))
    for prep, ids in plan.meta_only:
        for chunk, pid in enumerate(ids):
            store.update_payload(collection, [pid], _payload(prep, source, chunk, stamp))
        stats.meta_updated += 1
    for group in batched(plan.to_embed, batch_size):
        for prep in group:
            try:
                title, _ = clean(prep.doc.title)
                inputs = [f"{title}\n{c}" for c in prep.chunks]
                vectors = embedder.embed(inputs) if inputs else []
                points = [Point(pid, vec, _payload(prep, source, i, stamp))
                          for i, (pid, vec) in enumerate(zip(prep.ids, vectors))]
                store.upsert(collection, points)
                if prep.stale_ids:
                    store.delete(collection, prep.stale_ids)
                    stats.stale_removed += len(prep.stale_ids)
            except MemorySystemError as err:
                stats.errors.append(f"{prep.doc.key}: {err}")
                continue
            stats.docs_embedded += 1
            stats.chunks_embedded += len(prep.chunks)
    return stats


def sync(store: VectorStore, collection: str, source: str, docs: list[Doc], embedder: Embedder, *,
         now: datetime | None = None, max_chunks: int = DEFAULT_MAX_CHUNKS, max_deletes: int = DEFAULT_MAX_DELETES,
         allow_mass_delete: int | None = None) -> SyncStats:
    """Plan, check the delete guard, and apply in one call (orphans are only reported, never deleted here)."""
    plan = plan_sync(store, collection, source, docs, max_chunks=max_chunks)
    check_delete_guard(plan, max_deletes=max_deletes, allow_mass_delete=allow_mass_delete, orphans=False)
    return apply_plan(store, collection, source, plan, embedder, now=now)
