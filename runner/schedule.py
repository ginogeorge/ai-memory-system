"""A tiny cron runner for the ``runner`` container: reads ``runner/crontab`` and runs the jobs.

    python runner/schedule.py runner/crontab            # run forever, checking once a minute
    python runner/schedule.py runner/crontab --once 2026-12-14T22:30   # run what is due at that minute, then exit

Safety: it never uses a shell, and it only runs commands of the form ``python -m memory.<module> ...``.
The heartbeat wrapper must have ``--`` before the command it runs, and that command must have the
same form (the check is ``memory.heartbeat.command_allowed``, which the heartbeat applies again).
It logs the job name and the exit code, never the environment.
"""
from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memory import cronexpr  # noqa: E402
from memory.heartbeat import command_allowed as allowed  # noqa: E402  (one allowlist for both)



@dataclass(frozen=True)
class Entry:
    cron: cronexpr.CronExpr
    argv: list[str]
    line_no: int


def parse_crontab(text: str) -> list[Entry]:
    """Parse crontab text. Raises ``ValueError`` with the line number on a bad or disallowed line."""
    entries: list[Entry] = []
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split(None, 5)
        if len(fields) < 6:
            raise ValueError(f"line {n}: expected 5 time fields and a command")
        try:
            cron = cronexpr.parse(" ".join(fields[:5]))
        except cronexpr.CronError as err:
            raise ValueError(f"line {n}: {err}") from None
        try:
            argv = shlex.split(fields[5])
        except ValueError as err:
            raise ValueError(f"line {n}: {err}") from None
        if not allowed(argv):
            raise ValueError(f"line {n}: only commands of the form 'python -m memory.<module> ...' are allowed, "
                             "also after '--'")
        entries.append(Entry(cron, argv, n))
    return entries


def due(entries: list[Entry], moment: datetime) -> list[Entry]:
    """The entries that fire at this exact minute."""
    return [e for e in entries if e.cron.matches(moment)]


def launch(entry: Entry) -> subprocess.Popen:
    """Start one job without waiting for it (a slow job must not delay the next minute)."""
    argv = [sys.executable, *entry.argv[1:]]
    print(f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M}Z] start line {entry.line_no}: {' '.join(entry.argv[2:6])}", flush=True)
    return subprocess.Popen(argv)  # noqa: S603 - fixed prefix, no shell


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("crontab", type=Path)
    ap.add_argument("--once", help="run what is due at this UTC minute (YYYY-MM-DDTHH:MM), wait, and exit")
    a = ap.parse_args(argv)
    try:
        entries = parse_crontab(a.crontab.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        print(f"schedule: {err}", file=sys.stderr)
        return 2
    if a.once:
        moment = datetime.fromisoformat(a.once).replace(second=0, microsecond=0)
        procs = [launch(e) for e in due(entries, moment)]
        return max([p.wait() for p in procs] or [0])
    running: list[subprocess.Popen] = []
    while True:
        now = datetime.now(timezone.utc).replace(tzinfo=None, second=0, microsecond=0)
        running = [p for p in running if p.poll() is None]
        running += [launch(e) for e in due(entries, now)]
        time.sleep(60 - datetime.now(timezone.utc).second)


if __name__ == "__main__":
    raise SystemExit(main())
