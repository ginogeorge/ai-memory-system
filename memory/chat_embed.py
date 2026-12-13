"""Embed chat sessions into the ``chat_summaries`` collection, change-only.

One point per session: the title and the summary (decisions, open loops and corrections stay
searchable in SQL, so a chat does not outrank the decision it produced). The payload
holds ``content_hash``; a session whose text did not change is counted as unchanged and not
embedded again.
"""
from __future__ import annotations

from typing import Any

from .context import Context, run_job_cli
from .syncer import Doc, sync

JOB = "chat_embed"
COLLECTION = "chat_summaries"
SOURCE = "chat-log"


def session_docs(ctx: Context) -> list[Doc]:
    """One :class:`Doc` per row of ``chat_log``."""
    docs = []
    for r in ctx.conn.execute("SELECT * FROM chat_log ORDER BY session_id"):
        parts = [r["title"] or r["session_id"], r["summary"] or ""]
        docs.append(Doc(key=f"chat:{r['session_id']}", project=r["project"], title=r["title"] or r["session_id"],
                        text="\n\n".join(parts), meta={"session_date": r["session_date"]}))
    return docs


def run(ctx: Context) -> dict[str, Any]:
    """Embed new or edited sessions; report embedded, unchanged and errors."""
    stats = sync(ctx.store, COLLECTION, SOURCE, session_docs(ctx), ctx.embedder, now=ctx.now()).to_dict()
    status = "failed" if stats["errors"] and not stats["embedded"] and not stats["unchanged"] else (
        "degraded" if stats["errors"] else "ok")
    detail = f"{stats['embedded']} embedded, {stats['unchanged']} unchanged, {stats['errors']} errors"
    return {"status": status, "rows": stats["embedded"], "detail": detail, **stats}


def main(argv: list[str] | None = None) -> int:
    return run_job_cli(JOB, run, argv)


if __name__ == "__main__":
    raise SystemExit(main())
