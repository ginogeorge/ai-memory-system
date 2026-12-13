"""Recall: ask a question, get ranked answers with their sources.

Two searches run side by side:

* **keyword** (BM25) over decisions, tasks, chat sessions and the changelog in SQL;
* **vector** search over ``chat_summaries``, ``memory_files`` and ``documents``.

The two ranked lists are merged with reciprocal-rank fusion, so an item both searches like rises.
Every result carries a source ``id`` (for example ``decision:bakery:3``) and a label.

    python -m memory.recall "why did we change the proofing time" [--project P] [-k 8] [--json]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from typing import Any

from . import db
from .context import Context, open_context
from .embed import tokens
from .errors import MemorySystemError
from .redact import clean_cut

RRF_K = 60
VECTOR_FLOOR = 0.5  # drop vector hits scoring under half of the best hit: they are noise
COLLECTIONS = ("chat_summaries", "memory_files", "documents")


@dataclass
class Result:
    id: str
    kind: str
    project: str
    title: str
    snippet: str
    score: float = 0.0
    via: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "project": self.project, "title": self.title,
                "snippet": self.snippet, "score": round(self.score, 5), "via": self.via}


@dataclass
class _Item:
    ref: str
    kind: str
    project: str
    title: str
    text: str


def _loads(raw: str | None) -> list[str]:
    try:
        value = json.loads(raw or "[]")
    except ValueError:
        return []
    return [str(v) for v in value] if isinstance(value, list) else []


def sql_items(ctx: Context, project: str | None = None) -> list[_Item]:
    """Everything the keyword search can see."""
    items: list[_Item] = []
    slugs = [project] if project else db.list_projects(ctx.conn)
    for slug in slugs:
        db.check_slug(slug)
        for r in ctx.conn.execute(f"SELECT id, decision, rationale, outcome FROM {db.table(slug, 'decisions')}"):
            items.append(_Item(f"decision:{slug}:{r['id']}", "decision", slug, r["decision"],
                               " ".join(filter(None, [r["decision"], r["rationale"], r["outcome"]]))))
        for r in ctx.conn.execute(f"SELECT id, title, notes, status FROM {db.table(slug, 'tasks')}"):
            items.append(_Item(f"task:{slug}:{r['id']}", "task", slug, r["title"],
                               " ".join(filter(None, [r["title"], r["notes"]]))))
    where, args = ("WHERE project = ?", (project,)) if project else ("", ())
    for r in ctx.conn.execute(f"SELECT * FROM chat_log {where}", args):
        text = " ".join([r["title"] or "", r["summary"] or "", *_loads(r["decisions"]), *_loads(r["open_loops"]),
                         *_loads(r["corrections"])])
        items.append(_Item(f"chat:{r['session_id']}", "chat", r["project"], r["title"] or r["session_id"], text))
    where, args = ("WHERE project = ?", (project,)) if project else ("", ())
    for r in ctx.conn.execute(f"SELECT id, project, summary, detail FROM changelog {where}", args):
        items.append(_Item(f"change:{r['id']}", "change", r["project"] or "", r["summary"],
                           " ".join(filter(None, [r["summary"], r["detail"]]))))
    return items


def bm25(query: str, items: list[_Item], k1: float = 1.4, b: float = 0.75) -> list[tuple[_Item, float]]:
    """Rank ``items`` for ``query`` with BM25 over the shared word tokens. Zero-score items are dropped."""
    q = set(tokens(query))
    docs = [(item, tokens(item.text)) for item in items]
    if not q or not docs:
        return []
    avg = sum(len(t) for _, t in docs) / len(docs) or 1.0
    df = {w: sum(1 for _, t in docs if w in t) for w in q}
    scored = []
    for item, toks in docs:
        score = 0.0
        for w in q:
            tf = toks.count(w)
            if not tf:
                continue
            idf = math.log(1 + (len(docs) - df[w] + 0.5) / (df[w] + 0.5))
            score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * len(toks) / avg))
        if score > 0:
            scored.append((item, score))
    scored.sort(key=lambda p: (-p[1], p[0].ref))
    return scored


def vector_hits(ctx: Context, question: str, k: int, project: str | None) -> list[_Item]:
    """Best vector matches across the three collections, one per source ref, best first."""
    available = set(ctx.store.list_collections())
    wanted = [c for c in COLLECTIONS if c in available]
    if not wanted:
        return []
    vec = ctx.embedder.embed([question])[0]
    where = {"project": project} if project else None
    best: dict[str, tuple[float, _Item]] = {}
    for name in wanted:
        for hit in ctx.store.search(name, vec, k * 3, where):
            p = hit.payload
            ref = str(p.get("ref") or p.get("doc_key") or hit.id)
            kind = ref.split(":", 1)[0]
            item = _Item(ref, {"file": "memory-file", "auto": "auto-memory", "doc": "document"}.get(kind, kind),
                         str(p.get("project", "")), str(p.get("title", "")), str(p.get("text", "")))
            if ref not in best or hit.score > best[ref][0]:
                best[ref] = (hit.score, item)
    ranked = sorted(best.values(), key=lambda s: (-s[0], s[1].ref))
    floor = ranked[0][0] * VECTOR_FLOOR if ranked else 0.0
    return [item for score, item in ranked if score >= floor]


def fuse(keyword: list[_Item], vector: list[_Item], k: int) -> list[Result]:
    """Reciprocal-rank fusion of the two ranked lists."""
    merged: dict[str, Result] = {}
    for via, ranked in (("keyword", keyword), ("vector", vector)):
        for rank, item in enumerate(ranked, 1):
            r = merged.setdefault(item.ref, Result(item.ref, item.kind, item.project, item.title,
                                                   clean_cut(" ".join(item.text.split()), 200)))
            r.score += 1.0 / (RRF_K + rank)
            r.via.append(via)
            if via == "vector" and len(item.text) > len(r.snippet):
                r.snippet = clean_cut(" ".join(item.text.split()), 200)
    return sorted(merged.values(), key=lambda r: (-r.score, r.id))[:k]


def search(ctx: Context, question: str, *, project: str | None = None, k: int = 8) -> list[Result]:
    """Answer ``question`` from SQL and vectors; return at most ``k`` results."""
    if project is not None:
        db.require_project(ctx.conn, project)
    keyword = [i for i, _ in bm25(question, sql_items(ctx, project))][: k * 3]
    return fuse(keyword, vector_hits(ctx, question, k, project), k)


def known_refs(ctx: Context) -> set[str]:
    """Every source id that recall could return (used to check the golden file)."""
    refs = {i.ref for i in sql_items(ctx)}
    for name in COLLECTIONS:
        refs |= {str(r.payload.get("ref")) for r in ctx.store.scroll(name)}
    return refs


def format_results(results: list[Result]) -> str:
    if not results:
        return "no results"
    out = []
    for n, r in enumerate(results, 1):
        where = f" ({r.project})" if r.project else ""
        out.append(f"{n:>2}. [{r.id}] {r.kind}{where}  {r.score:.4f}  via {'+'.join(r.via)}")
        out.append(f"    {clean_cut(r.title, 90)}")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m memory.recall", description=__doc__.splitlines()[0])
    ap.add_argument("question")
    ap.add_argument("--project")
    ap.add_argument("-k", type=int, default=8)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        ctx = open_context(create=False)
        try:
            results = search(ctx, a.question, project=a.project, k=a.k)
        finally:
            ctx.close()
    except MemorySystemError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    print(json.dumps([r.to_dict() for r in results], indent=2) if a.json else format_results(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
