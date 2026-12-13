"""Recall regression test.

``checks/recall_golden.json`` maps questions to the source ids that should answer them
(decision rows, documents, chat sessions, memory files). This runs every question through
:mod:`memory.recall`, prints a table and exits 1 when recall@k falls below the threshold in
``checks/thresholds.json``.

Run it in CI, and again whenever a rule, the embedding model or the chunking changes. The
decision log is a ready-made test set: each decision you record is a question you can ask later.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import recall
from .config import Config
from .context import Context, open_context
from .errors import MemorySystemError


@dataclass
class Row:
    qid: str
    question: str
    expected: list[str]
    rank: int | None  # 1-based rank of the best expected id, or None

    def hit(self, k: int) -> bool:
        return self.rank is not None and self.rank <= k


@dataclass
class Report:
    rows: list[Row]
    k: int
    threshold: float
    min_questions: int
    unknown_ids: list[str]

    @property
    def recall(self) -> float:
        return sum(r.hit(self.k) for r in self.rows) / len(self.rows) if self.rows else 0.0

    @property
    def passed(self) -> bool:
        return len(self.rows) >= self.min_questions and self.recall >= self.threshold and not self.unknown_ids


# The checks always come from this repository, next to this file. The path is worked out here and not
# imported from a settings module, so no setting, flag or environment variable can point the grading at
# a copy of the checks an agent wrote itself.
CHECKS_DIR = Path(__file__).resolve().parent.parent / "checks"


def load_checks(checks_dir: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read the golden questions and the thresholds; raise a clear error if either is unusable."""
    try:
        golden = json.loads((checks_dir / "recall_golden.json").read_text(encoding="utf-8"))
        limits = json.loads((checks_dir / "thresholds.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise MemorySystemError(f"cannot read the checks in {checks_dir.name}/: {err}") from None
    questions = golden.get("questions")
    if not isinstance(questions, list) or not all(
            isinstance(q, dict) and q.get("question") and isinstance(q.get("expected"), list) and q["expected"]
            for q in questions):
        raise MemorySystemError("recall_golden.json needs a 'questions' list; each item needs 'question' and 'expected'")
    return questions, limits


def evaluate(ctx: Context, questions: list[dict[str, Any]], limits: dict[str, Any]) -> Report:
    """Run every question and score it."""
    k = int(limits.get("k", 5))
    known = recall.known_refs(ctx)
    rows: list[Row] = []
    unknown: list[str] = []
    for i, q in enumerate(questions, 1):
        expected = [str(e) for e in q["expected"]]
        unknown += [e for e in expected if e not in known]
        ids = [r.id for r in recall.search(ctx, q["question"], project=q.get("project"), k=k)]
        ranks = [ids.index(e) + 1 for e in expected if e in ids]
        rows.append(Row(str(q.get("id", f"q{i:02d}")), q["question"], expected, min(ranks) if ranks else None))
    return Report(rows, k, float(limits.get("min_recall", 0.8)), int(limits.get("min_questions", 12)), sorted(set(unknown)))


def format_report(rep: Report) -> str:
    out = [f"{'id':<4} {'rank':>4}  {'hit':<4} expected -> question"]
    for r in rep.rows:
        rank = "-" if r.rank is None else str(r.rank)
        out.append(f"{r.qid:<4} {rank:>4}  {'yes' if r.hit(rep.k) else 'NO':<4} {r.expected[0]} -> {r.question[:60]}")
    hits = sum(r.hit(rep.k) for r in rep.rows)
    out.append("")
    for u in rep.unknown_ids:
        out.append(f"warning: expected id not found in memory: {u}")
    out.append(f"recall@{rep.k} = {hits}/{len(rep.rows)} = {rep.recall:.3f}  "
               f"(threshold {rep.threshold:.2f}, at least {rep.min_questions} questions)  "
               f"{'PASS' if rep.passed else 'FAIL'}")
    return "\n".join(out)


def main(argv: list[str] | None = None, *, checks_dir: Path = CHECKS_DIR) -> int:
    """The command line. The checks folder is fixed; only code (a test) can pass another one."""
    ap = argparse.ArgumentParser(prog="python -m memory.regress", description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        cfg = Config.from_env()
        questions, limits = load_checks(checks_dir)
        ctx = open_context(cfg, create=False)
        try:
            rep = evaluate(ctx, questions, limits)
        finally:
            ctx.close()
    except MemorySystemError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps({"recall": rep.recall, "k": rep.k, "passed": rep.passed, "unknown_ids": rep.unknown_ids,
                          "rows": [{"id": r.qid, "rank": r.rank, "hit": r.hit(rep.k)} for r in rep.rows]}))
    else:
        print(format_report(rep))
    return 0 if rep.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
