"""Heartbeat: every job leaves a run row, and a missing row is noticed.

``run`` wraps a command::

    python -m memory.heartbeat run --job harvest -- python -m memory.harvest

It writes a ``job_runs`` row when the job starts and fills it in when it ends: status, row
count and a short detail taken from the last JSON line the job printed. ``check`` compares
``job_schedule`` (a cron expression plus a grace period) with the last run of each job
and prints OK, MISSED or FAILED, exiting 1 if anything is wrong. "Succeeded" is not the same
as "done", so a job that reports ``degraded`` is shown as such.

``run`` (and the scheduler) only accept a command of the form ``python -m memory.<module> ...``,
with ``--`` before it. It runs under the same Python as the heartbeat itself.

All times are UTC.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from . import cronexpr, db
from .config import Config
from .context import Context
from .errors import MemorySystemError
from .redact import clean_cut

STATUSES = ("ok", "degraded", "failed")


def start_run(conn: sqlite3.Connection, job: str, now: datetime) -> int:
    """Insert a ``running`` row and return its id."""
    cur = conn.execute("INSERT INTO job_runs (job, started_at, status) VALUES (?, ?, 'running')", (job, db.iso(now)))
    conn.commit()
    return int(cur.lastrowid)


def end_run(conn: sqlite3.Connection, run_id: int, status: str, rows: int, detail: str, now: datetime) -> None:
    """Close a run row. The detail is passed through the redaction scanner, then cut to 400 characters."""
    conn.execute("UPDATE job_runs SET ended_at = ?, status = ?, rows = ?, detail = ? WHERE id = ?",
                 (db.iso(now), status, int(rows), clean_cut(detail, 400), run_id))
    conn.commit()


def track(ctx: Context, job: str, fn: Callable[[Context], dict[str, Any]]) -> dict[str, Any]:
    """Run ``fn(ctx)`` in-process with heartbeat rows. A crash is recorded as ``failed`` and returned, not raised."""
    run_id = start_run(ctx.conn, job, ctx.now())
    try:
        stats = fn(ctx)
        status = stats.get("status", "ok") if stats.get("status") in STATUSES else "ok"
        end_run(ctx.conn, run_id, status, int(stats.get("rows", 0)), str(stats.get("detail", "")), ctx.now())
        return {"job": job, **stats, "status": status}
    except Exception as err:  # noqa: BLE001 - the point is to record any failure
        end_run(ctx.conn, run_id, "failed", 0, f"{type(err).__name__}: {err}", ctx.now())
        return {"job": job, "status": "failed", "rows": 0, "detail": f"{type(err).__name__}: {err}"}


def last_json_line(text: str) -> dict[str, Any]:
    """The last line of ``text`` that is a JSON object, or an empty dict."""
    for line in reversed(text.strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    return {}


COMMAND_PREFIX = ["python", "-m"]
MODULE_RE = re.compile(r"memory\.[a-z_][a-z0-9_]*")
RUN_OPTIONS = {"--job", "--timeout"}


def _run_options_ok(words: list[str]) -> bool:
    """The words between ``run`` and ``--``: only ``--job X`` and ``--timeout N``."""
    i = 0
    while i < len(words):
        w = words[i]
        if "=" in w and w.split("=", 1)[0] in RUN_OPTIONS:
            i += 1
        elif w in RUN_OPTIONS and i + 1 < len(words) and not words[i + 1].startswith("-"):
            i += 2
        else:
            return False
    return True


def command_allowed(argv: list[str]) -> bool:
    """True for ``python -m memory.<module> args...``.

    ``python -m memory.heartbeat run`` must be followed by its own options, then ``--``, then a
    command that is allowed in the same way. Any other ``--`` hands on a command that is checked too.
    """
    if argv[:2] != COMMAND_PREFIX or len(argv) < 3 or not MODULE_RE.fullmatch(argv[2]):
        return False
    rest = argv[3:]
    if argv[2] == "memory.heartbeat" and rest[:1] == ["run"]:
        if "--" not in rest:
            return False
        cut = rest.index("--")
        return _run_options_ok(rest[1:cut]) and command_allowed(rest[cut + 1:])
    if "--" in rest:
        return command_allowed(rest[rest.index("--") + 1:])
    return True


def run_command(conn: sqlite3.Connection, job: str, argv: list[str], *, timeout: int = 3600,
                now: Callable[[], datetime] = db.utcnow) -> tuple[int, dict[str, Any]]:
    """Run ``argv`` as a child process under a heartbeat row. Returns ``(exit_code, result)``."""
    run_id = start_run(conn, job, now())
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as err:
        reason = "timed out" if isinstance(err, subprocess.TimeoutExpired) else f"could not start: {type(err).__name__}"
        end_run(conn, run_id, "failed", 0, reason, now())
        return 1, {"job": job, "status": "failed", "rows": 0, "detail": reason}
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    info = last_json_line(proc.stdout)
    if proc.returncode != 0:
        status = "failed"
        detail = clean_cut(str(info.get("detail") or proc.stderr.strip() or f"exit code {proc.returncode}"), 300,
                           tail=not info.get("detail"))
    else:
        status = info.get("status") if info.get("status") in STATUSES else "ok"
        detail = clean_cut(str(info.get("detail", "")), 400)
    rows = int(info.get("rows", 0)) if str(info.get("rows", 0)).lstrip("-").isdigit() else 0
    end_run(conn, run_id, status, rows, detail, now())
    return proc.returncode, {"job": job, "status": status, "rows": rows, "detail": detail}


@dataclass(frozen=True)
class CheckRow:
    job: str
    cron: str
    status: str          # OK, MISSED or FAILED
    due: datetime
    last_run: str | None
    detail: str

    @property
    def problem(self) -> bool:
        return self.status != "OK"


def check(conn: sqlite3.Connection, now: datetime) -> list[CheckRow]:
    """Compare each enabled expectation with its latest run."""
    rows: list[CheckRow] = []
    for exp in conn.execute("SELECT * FROM job_schedule WHERE enabled = 1 ORDER BY job"):
        due = cronexpr.previous_fire(exp["cron"], now)
        grace = timedelta(minutes=int(exp["grace_minutes"]))
        run = conn.execute("SELECT * FROM job_runs WHERE job = ? AND started_at >= ? ORDER BY started_at DESC, id DESC LIMIT 1",
                           (exp["job"], db.iso(due))).fetchone()
        last = conn.execute("SELECT started_at FROM job_runs WHERE job = ? ORDER BY started_at DESC, id DESC LIMIT 1",
                            (exp["job"],)).fetchone()
        last_run = last["started_at"] if last else None
        if run is None:
            if now <= due + grace:
                status, detail = "OK", f"due {db.iso(due)}, still inside the {exp['grace_minutes']} min grace"
            else:
                status, detail = "MISSED", f"no run since {db.iso(due)} (grace {exp['grace_minutes']} min)"
        elif run["status"] == "failed":
            status, detail = "FAILED", f"{run['started_at']}: {run['detail'] or 'no detail'}"
        elif run["status"] == "running":
            started = db.parse_ts(run["started_at"])
            if now - started > grace:
                status, detail = "FAILED", f"started {run['started_at']} and never finished"
            else:
                status, detail = "OK", f"running since {run['started_at']}"
        else:
            note = " (degraded)" if run["status"] == "degraded" else ""
            status, detail = "OK", f"{run['status']}{note}, {run['rows']} rows. {run['detail'] or ''}".strip()
        rows.append(CheckRow(exp["job"], exp["cron"], status, due, last_run, detail))
    return rows


def format_check(rows: list[CheckRow]) -> str:
    """An aligned table for a terminal."""
    if not rows:
        return "no jobs are registered in job_schedule"
    w = max(len(r.job) for r in rows)
    wc = max(len(r.cron) for r in rows)
    lines = [f"{'job':<{w}}  {'cron (UTC)':<{wc}}  {'status':<6}  detail"]
    lines += [f"{r.job:<{w}}  {r.cron:<{wc}}  {r.status:<6}  {r.detail}" for r in rows]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m memory.heartbeat", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run a command under a heartbeat row")
    r.add_argument("--job", required=True)
    r.add_argument("--timeout", type=int, default=3600, help="seconds before the child is stopped")
    r.add_argument("command", nargs=argparse.REMAINDER, help="-- then the command to run")
    c = sub.add_parser("check", help="compare expectations with the last runs; exit 1 on a problem")
    c.add_argument("--now", help="pretend it is this UTC time (YYYY-MM-DDTHH:MM)")
    c.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        conn = db.connect(Config.from_env().db)
        db.init_schema(conn)
        if a.cmd == "run":
            if a.command[:1] != ["--"] or len(a.command) < 2:
                ap.error("put -- and then the command: run --job NAME -- python -m memory.<module> ...")
            cmd = a.command[1:]
            if not command_allowed(cmd):
                print("error: only 'python -m memory.<module> ...' can run under the heartbeat", file=sys.stderr)
                return 2
            code, _ = run_command(conn, a.job, [sys.executable, *cmd[1:]], timeout=a.timeout)
            return code
        now = db.parse_ts(a.now) if a.now else db.utcnow()
        rows = check(conn, now)
    except MemorySystemError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps([{"job": x.job, "status": x.status, "due": db.iso(x.due), "last_run": x.last_run,
                           "detail": x.detail} for x in rows]))
    else:
        print(format_check(rows))
    problems = [x for x in rows if x.problem]
    print(json.dumps({"job": "heartbeat_check", "status": "failed" if problems else "ok", "rows": len(rows),
                      "detail": f"{len(problems)} of {len(rows)} jobs need attention"}))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
