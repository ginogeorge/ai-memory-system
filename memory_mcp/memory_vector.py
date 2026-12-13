"""``memory-vector``: search the vector store and add notes. It has no delete tool.

Three tools: ``list_collections``, ``search_text`` and ``upsert_text``. An agent can look
things up and leave a note, but it cannot remove or overwrite anything it did not write:

* There is no delete tool. Deletes happen only inside the guarded ingest jobs.
* ``upsert_text`` writes to ``memory_files`` only, always with source ``agent-note`` and an id
  derived from ``note:<key>``, so it can never replace a point that a nightly job manages.
* Notes pass through the redaction scanner before they are embedded.
* A note's project must be ``global`` or a project in the registry, and its title always starts
  with ``agent note:`` so recall results show plainly that an agent, not a person or a job, wrote it.
"""
from __future__ import annotations

import re
import sys
from typing import Any

from memory_mcp.jsonrpc import Server, Tool, ToolError
from memory.context import Context
from memory.errors import MemorySystemError
from memory.recall import COLLECTIONS
from memory.syncer import sha
from memory.redact import clean, clean_cut
from memory.vector import Point, point_id
from memory import db

KEY_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,79}")
NOTE_TITLE_PREFIX = "agent note: "
NOTE_COLLECTION = "memory_files"
NOTE_SOURCE = "agent-note"
MAX_NOTE_CHARS = 4000


def build_server(ctx: Context) -> Server:
    """The ``memory-vector`` MCP server, using the context's store and embedder."""

    def list_collections(_: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"name": n, "points": ctx.store.count(n)} for n in ctx.store.list_collections()]

    def search_text(a: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            vec = ctx.embedder.embed([a["query"]])[0]
            where = {"project": a["project"]} if a.get("project") else None
            hits = ctx.store.search(a["collection"], vec, a["k"], where)
        except MemorySystemError as err:
            raise ToolError(str(err)) from None
        return [{"ref": h.payload.get("ref"), "score": round(h.score, 4), "project": h.payload.get("project"),
                 "title": h.payload.get("title"), "snippet": clean_cut(str(h.payload.get("text", "")), 300)} for h in hits]

    def upsert_text(a: dict[str, Any]) -> dict[str, Any]:
        if not KEY_RE.fullmatch(a["key"]):
            raise ToolError("invalid key: use lowercase letters, digits, '.', '_' or '-' (1-80 characters)")
        project = a["project"]
        try:
            if project != "global":
                db.require_project(ctx.conn, project)
        except MemorySystemError as err:
            raise ToolError(f"{err}; or use 'global'") from None
        text, found = clean(a["text"])
        title, _ = clean(" ".join(a["title"].split()))
        if title.lower().startswith(NOTE_TITLE_PREFIX):
            title = title[len(NOTE_TITLE_PREFIX):]
        title = NOTE_TITLE_PREFIX + title
        ref = f"note:{a['key']}"
        try:
            vec = ctx.embedder.embed([f"{title}\n{text}"])[0]
            ctx.store.upsert(NOTE_COLLECTION, [Point(point_id(f"{ref}#0"), vec, {
                "source": NOTE_SOURCE, "project": project, "title": title, "text": text, "content_hash": sha(text),
                "synced_at": db.iso(ctx.now()), "doc_key": ref, "ref": ref, "chunk": 0})])
        except MemorySystemError as err:
            raise ToolError(str(err)) from None
        return {"ref": ref, "redactions": len(found)}

    tools = [
        Tool("list_collections", "List the vector collections and how many points each holds.",
             {"type": "object", "properties": {}}, list_collections),
        Tool("search_text", "Semantic search in one collection.",
             {"type": "object", "required": ["collection", "query"], "properties": {
                 "collection": {"type": "string", "enum": list(COLLECTIONS)},
                 "query": {"type": "string", "minLength": 2, "maxLength": 1000},
                 "k": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                 "project": {"type": "string", "maxLength": 31}}}, search_text),
        Tool("upsert_text", "Save a short note to memory_files as an agent note. It can replace only notes with the same key.",
             {"type": "object", "required": ["key", "title", "text"], "properties": {
                 "key": {"type": "string", "maxLength": 80}, "title": {"type": "string", "minLength": 2, "maxLength": 200},
                 "text": {"type": "string", "minLength": 2, "maxLength": MAX_NOTE_CHARS},
                 "project": {"type": "string", "maxLength": 31, "default": "global"}}}, upsert_text),
    ]
    return Server("memory-vector", "0.1.0", tools)


def main() -> int:
    from memory.context import open_context
    try:
        ctx = open_context(create=False)
    except MemorySystemError as err:
        print(f"memory-vector: {err}", file=sys.stderr)
        return 1
    build_server(ctx).serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
