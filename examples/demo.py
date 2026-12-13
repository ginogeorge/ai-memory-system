"""A one-minute tour of the memory system. Offline, no setup, about two seconds.

    python examples/demo.py

It builds the sample (a bakery, a bike-repair shop and a community garden) in a temporary
folder with the hash embedder and an in-memory vector store, then shows seven things:
the nightly jobs, recall with sources, change-only re-runs, redaction, the read-only SQL
guard, the missed-run check and the recall regression score. The clock is fixed, so the
output is the same every time. Nothing is written outside the temporary folder.
"""
from __future__ import annotations

import json
import sys
import tempfile
import textwrap
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from memory_mcp import memory_sql  # noqa: E402
from memory import (chat_embed, doc_ingest, harvest, heartbeat, memsync, projectsync,  # noqa: E402
                    recall, regress, seed)
from memory.config import Config  # noqa: E402
from memory.context import open_context  # noqa: E402
from memory.embed import HashEmbedder  # noqa: E402
from memory.vector import MemoryStore  # noqa: E402

WIDTH = 78


class Clock:
    """A clock that only moves when the demo says so."""

    def __init__(self, start: datetime) -> None:
        self.t = start

    def __call__(self) -> datetime:
        return self.t


def section(number: int, title: str) -> None:
    print(f"\n{number}. {title}")
    print("-" * WIDTH)


def jobs(clock: Clock):
    """The nightly jobs with the time each one normally starts (UTC)."""
    return (("harvest", harvest.run, (22, 31)), ("chat_embed", chat_embed.run, (23, 1)),
            ("projectsync", projectsync.run, (23, 31)), ("memsync", memsync.run, (0, 31)),
            ("doc_ingest", lambda c: doc_ingest.run(c, doc_ingest.FolderSource(c.cfg.docs_dir)), (2, 1)))


def run_night(ctx, clock: Clock, night: datetime, skip: tuple[str, ...] = ()) -> list[dict]:
    """Run the jobs the way the scheduler would, one heartbeat row each, moving the clock."""
    results = []
    for name, fn, (hour, minute) in jobs(clock):
        if name in skip:
            continue
        day = night if hour >= 12 else night + timedelta(days=1)
        clock.t = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
        results.append(heartbeat.track(ctx, name, fn))
    return results


def show_jobs(results: list[dict]) -> None:
    print(f"{'job':<11} {'status':<9} detail")
    for r in results:
        print(f"{r['job']:<11} {r['status']:<9} {textwrap.shorten(str(r.get('detail', '')), 56, placeholder='...')}")


def main() -> int:
    print("AI memory system - demo")
    print("offline: hash embedder, in-memory vectors, fixed clock, temporary folder")
    with tempfile.TemporaryDirectory(prefix="ai-memory-demo-", ignore_cleanup_errors=True) as tmp:
        clock = Clock(datetime(2026, 12, 13, 22, 0))
        cfg = Config.for_dir(tmp)
        ctx = open_context(cfg, store=MemoryStore(), embedder=HashEmbedder(), now=clock)
        try:
            return tour(ctx, clock, Path(tmp))
        finally:
            ctx.close()


def tour(ctx, clock: Clock, work: Path) -> int:
    # 1 -------------------------------------------------------------------------------------
    section(1, "Seed the sample and run the nightly jobs (each under a heartbeat row)")
    seed.copy_seed_files(ctx.cfg)
    seed.load_database(ctx)
    first = run_night(ctx, clock, datetime(2026, 12, 13))
    show_jobs(first)
    print(f"\nvector collections: " + ", ".join(f"{n} ({ctx.store.count(n)})" for n in sorted(ctx.store.list_collections())))

    # 2 -------------------------------------------------------------------------------------
    section(2, "Recall: SQL keyword search and vector search, fused, with sources")
    clock.t = datetime(2026, 12, 14, 9, 0)
    questions = (("Why did we repair the oven instead of buying one?", None),
                 ("How often do we feed the sourdough starter?", None),
                 ("How do I know when brake pads are worn out?", None),
                 ("Why did we stop selling gluten-free muffins?", None),
                 ("What are my preferences for answer length?", None))
    for text, project in questions:
        print(f"Q: {text}")
        for r in recall.search(ctx, text, project=project, k=2):
            print(f"   [{r.id}]  {r.kind}  ({'+'.join(r.via)})")
            print(f"      {r.title[:66]}")

    # 3 -------------------------------------------------------------------------------------
    section(3, "Run it again: only what changed gets embedded")
    second = run_night(ctx, clock, datetime(2026, 12, 14))
    print(f"{'job':<11} {'embedded':>8} {'unchanged':>10}")
    for r in second:
        if r["job"] == "harvest":
            print(f"{r['job']:<11} {r.get('sessions', 0):>8} {r.get('unchanged', 0):>10}   (chats summarised)")
        else:
            print(f"{r['job']:<11} {r.get('embedded', 0):>8} {r.get('unchanged', 0):>10}")
    total = sum(r.get("embedded", 0) for r in second if r["job"] != "harvest")
    print(f"\n{total} embeddings on the second night. Nothing changed, so nothing was paid for.")

    # 4 -------------------------------------------------------------------------------------
    section(4, "Redaction: a secret in a chat never reaches the database or the vectors")
    fake = "sk-" + "demo" + "1234" * 6  # privacy-ok  (an obviously fake key, built at run time)
    lines = [{"role": "user", "text": f"The supplier portal login failed. The key I used was {fake}", "ts": "2026-12-14T08:00:00"},
             {"role": "assistant", "text": "Replace that key, and keep it in your password manager, not in notes.", "ts": "2026-12-14T08:01:00"}]
    (ctx.cfg.transcripts_dir / "bakery__supplier-login.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    (ctx.cfg.summaries_dir / "bakery__supplier-login.json").write_text(json.dumps({
        "title": "Supplier portal login", "summary": f"The login failed with the key {fake}; the owner will replace it.",
        "decisions": [], "open_loops": ["Replace the supplier portal key."], "corrections": []}), encoding="utf-8")
    clock.t = datetime(2026, 12, 14, 22, 31)
    result = harvest.run(ctx)
    chat_embed.run(ctx)
    row = ctx.conn.execute("SELECT summary FROM chat_log WHERE session_id = 'bakery__supplier-login'").fetchone()
    vector_text = " ".join(r.payload["text"] for r in ctx.store.scroll("chat_summaries"))
    print("secret in the summary we were given : yes")
    print(f"redactions made by harvest          : {result['redactions']}")
    print(f"summary as stored in SQL            : {row['summary']}")
    print(f"key present in SQL or vectors       : {'YES' if fake in row['summary'] or fake in vector_text else 'no'}")

    # 5 -------------------------------------------------------------------------------------
    section(5, "The SQL server an agent gets can read, and cannot write")
    ctx.conn.commit()
    server = memory_sql.build_server(ctx.cfg.db)

    def call(sql: str) -> tuple[bool, str]:
        reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": "query", "arguments": {"sql": sql}}})["result"]
        return reply["isError"], reply["content"][0]["text"]

    try:
        bad, text = call("SELECT status, COUNT(*) AS n FROM bakery_tasks GROUP BY status ORDER BY status")
        print("SELECT status, COUNT(*) FROM bakery_tasks GROUP BY status")
        print("  -> " + ", ".join(f"{r[0]}: {r[1]}" for r in json.loads(text)["rows"]))
        for sql in ("UPDATE bakery_tasks SET status = 'done'",
                    "WITH t AS (SELECT id FROM bakery_tasks) DELETE FROM bakery_tasks WHERE id IN (SELECT id FROM t)",
                    "ATTACH DATABASE 'other.db' AS other"):
            _, text = call(sql)
            print(f"{sql[:72]}")
            print(f"  -> {text[:96]}")
        _, text = call("SELECT COUNT(*) AS n FROM bakery_tasks")
        print(f"tasks still in the table: {json.loads(text)['rows'][0][0]}")
    finally:
        server.close()

    # 6 -------------------------------------------------------------------------------------
    section(6, "Heartbeat: which job did not run?")
    for job, when in (("hygiene", "2026-12-01T06:01:00"), ("heartbeat_check", "2026-12-16T08:00:00")):
        run_id = heartbeat.start_run(ctx.conn, job, datetime.fromisoformat(when))
        heartbeat.end_run(ctx.conn, run_id, "ok", 0, "simulated history", datetime.fromisoformat(when))
    # another night passes; every job runs except doc_ingest, which silently does nothing
    run_night(ctx, clock, datetime(2026, 12, 15), skip=("doc_ingest",))
    now = datetime(2026, 12, 16, 8, 0)
    table = heartbeat.check(ctx.conn, now)
    print(f"checked at {now:%Y-%m-%d %H:%M} UTC\n")
    print("\n".join(line if len(line) <= 100 else line[:97] + "..." for line in heartbeat.format_check(table).splitlines()))
    missed = [r for r in table if r.problem]
    print(f"\n{len(missed)} problem: {', '.join(r.job for r in missed)}")

    # 7 -------------------------------------------------------------------------------------
    section(7, "Regression check: do the known questions still find the known answers?")
    questions_, limits = regress.load_checks(ROOT / "checks")
    report = regress.evaluate(ctx, questions_, limits)
    misses = [r for r in report.rows if not r.hit(report.k)]
    hits = len(report.rows) - len(misses)
    print(f"{len(report.rows)} golden questions, top {report.k} results each")
    for r in misses:
        print(f"  miss {r.qid}: {r.question[:62]}")
    print(f"recall@{report.k} = {hits}/{len(report.rows)} = {report.recall:.3f}  "
          f"(threshold {report.threshold:.2f})  {'PASS' if report.passed else 'FAIL'}")
    print("\nDone. Real setup: README.md, 'Run it for real'.")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
