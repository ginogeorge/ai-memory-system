"""Nightly harvest: chat transcripts -> summaries -> SQL.

Reads ``<transcripts_dir>/<project>__<session>.jsonl`` (one ``{"role", "text", "ts"}`` per
line), redacts it, asks a summarizer for a summary, decisions, open loops and corrections,
and stores the result in ``chat_log`` keyed by the transcript's content hash.

* Open loops become tasks: status ``open``, source ``chat-harvest``, source id
  ``chat:<session>:<n>``. A re-run creates nothing new.
* Corrections are appended once to the project's ``LESSONS_LEARNED.md``.
* If the summarizer misses a chat, the run is ``degraded`` (not ``ok``) and says which.

Summarizers: :class:`RecordedSummarizer` replays JSON from the summaries folder (offline);
:class:`ClaudeSummarizer` calls the Anthropic Messages API when ``ANTHROPIC_API_KEY`` and
``ANTHROPIC_MODEL`` are both set.
"""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from . import db
from .config import Config
from .context import Context, run_job_cli
from .errors import ConfigError, MemorySystemError, SourceError
from .httpjson import Transport, request_json
from .redact import clean, clean_all, clean_cut
from .syncer import read_source_file, sha

JOB = "harvest"
MAX_TRANSCRIPT_CHARS = 60_000
SUMMARY_KEYS = ("summary", "decisions", "open_loops", "corrections")
# A message time stamp as the transcripts write it. Anything else is not used as a date, so a stray value
# cannot reach LESSONS_LEARNED.md or the session row.
TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ][0-9:]{5,8}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:?\d{2})?)?")
TRANSCRIPT_MAX_BYTES = 50 * 1024 * 1024
NAME_RE = re.compile(r"^(?P<project>[a-z][a-z0-9_]{1,30})__(?P<rest>[A-Za-z0-9][A-Za-z0-9._-]{0,80})$")


class SummarizerUnavailable(MemorySystemError):
    """The summarizer has nothing for this chat (no recording, or the API failed)."""


class Summarizer(Protocol):
    def summarize(self, session_id: str, project: str, transcript: str) -> dict[str, Any]: ...


def _normalise(raw: Any) -> dict[str, Any]:
    """Check the summary shape: text plus three lists of strings."""
    if not isinstance(raw, dict) or not isinstance(raw.get("summary"), str):
        raise SummarizerUnavailable("summary JSON needs a 'summary' string")
    out: dict[str, Any] = {"summary": raw["summary"], "title": clean_cut(str(raw.get("title") or ""), 120)}
    for key in SUMMARY_KEYS[1:]:
        items = raw.get(key, [])
        if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
            raise SummarizerUnavailable(f"summary JSON field {key!r} must be a list of strings")
        out[key] = items
    return out


class RecordedSummarizer:
    """Replays ``<summaries_dir>/<session_id>.json``. Missing file -> SummarizerUnavailable."""

    def __init__(self, summaries_dir: Path) -> None:
        self.dir = Path(summaries_dir)

    def summarize(self, session_id: str, project: str, transcript: str) -> dict[str, Any]:
        path = self.dir / f"{session_id}.json"
        if not path.is_file():
            raise SummarizerUnavailable(f"no recorded summary for {session_id}")
        try:
            return _normalise(json.loads(path.read_text(encoding="utf-8")))
        except ValueError as err:
            raise SummarizerUnavailable(f"recorded summary for {session_id} is not valid JSON: {err}") from None


class ClaudeSummarizer:
    """Summaries from the Anthropic Messages API. Needs both the key and the model name."""

    URL = "https://api.anthropic.com/v1/messages"
    SYSTEM = ("You summarise a work chat for a memory system. Reply with one JSON object only, with keys: "
              "title (short string), summary (3-5 sentences), decisions (list of strings), open_loops "
              "(list of tasks still to do), corrections (list of things the user corrected). "
              "Never repeat a password, key or token; write [secret] instead.")

    def __init__(self, api_key: str, model: str, transport: Transport = request_json) -> None:
        if not api_key or not model:
            raise ConfigError("the Claude summarizer needs ANTHROPIC_API_KEY and ANTHROPIC_MODEL in the environment")
        self._key, self.model, self._send = api_key, model, transport

    def summarize(self, session_id: str, project: str, transcript: str) -> dict[str, Any]:
        body = {"model": self.model, "max_tokens": 1500, "system": self.SYSTEM,
                "messages": [{"role": "user", "content": transcript[:MAX_TRANSCRIPT_CHARS]}]}
        headers = {"x-api-key": self._key, "anthropic-version": "2023-06-01"}
        try:
            status, data = self._send("POST", self.URL, body, headers, 120.0)
        except MemorySystemError as err:
            raise SummarizerUnavailable(f"summarizer unreachable: {err}") from None
        blocks = data.get("content") if isinstance(data, dict) else None
        if status != 200 or not blocks:
            raise SummarizerUnavailable(f"summarizer answered status {status} for {session_id}")
        text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        start, end = text.find("{"), text.rfind("}")
        try:
            return _normalise(json.loads(text[start:end + 1]))
        except ValueError:
            raise SummarizerUnavailable(f"summarizer reply for {session_id} was not JSON") from None


def get_summarizer(cfg: Config, kind: str = "auto", transport: Transport = request_json) -> Summarizer:
    """``recorded``, ``claude``, or ``auto`` (Claude only when both settings are present)."""
    if kind == "claude" or (kind == "auto" and cfg.anthropic_api_key and cfg.anthropic_model):
        return ClaudeSummarizer(cfg.anthropic_api_key, cfg.anthropic_model, transport)
    return RecordedSummarizer(cfg.summaries_dir)


@dataclass
class Transcript:
    session_id: str
    project: str
    text: str
    messages: int
    date: str
    first_user: str


def read_transcript(path: Path) -> Transcript | None:
    """Parse one transcript file; return None if the name is wrong or it holds no messages.

    Raises SourceError when the file is too large or not UTF-8 (the run skips it and is degraded).
    """
    m = NAME_RE.match(path.stem)
    if not m:
        return None
    lines: list[str] = []
    date, first_user, n = "", "", 0
    for raw in read_source_file(path, TRANSCRIPT_MAX_BYTES).splitlines():
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(msg, dict) or not isinstance(msg.get("text"), str):
            continue
        n += 1
        role = str(msg.get("role", "user"))
        lines.append(f"[{role}] {msg['text']}")
        ts = msg.get("ts")
        if not date and isinstance(ts, str) and TS_RE.fullmatch(ts):
            date = ts[:10]
        if role == "user" and not first_user:
            first_user = msg["text"]
    if not n:
        return None
    return Transcript(path.stem, m["project"], "\n".join(lines), n, date, first_user)


MAX_LESSON_CHARS = 300


def lesson_line(text: str) -> str:
    """One correction as one safe Markdown list item: a single line, no leading heading, quote or
    list marker that could restructure the file, and at most MAX_LESSON_CHARS characters."""
    line = " ".join(str(text).split())
    line = re.sub(r"^[\s#>*+\-|`=~]+", "", line)
    line = line.replace("<!--", "< !--").replace("-->", "-- >")
    return clean_cut(line, MAX_LESSON_CHARS)


def _append_lessons(path: Path, entries: list[tuple[str, str]]) -> int:
    """Append ``(marker, line)`` entries that are not in the file yet. Returns how many were added."""
    existing = path.read_text(encoding="utf-8") if path.exists() else "# Lessons learned\n\n"
    new = [line for marker, line in entries if marker not in existing]
    if new:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(existing.rstrip("\n") + "\n" + "\n".join(new) + "\n", encoding="utf-8")
    return len(new)


def run(ctx: Context, summarizer: Summarizer | None = None) -> dict[str, Any]:
    """Harvest every transcript that is new or changed since the last run."""
    summarizer = summarizer or get_summarizer(ctx.cfg)
    stats = {"sessions": 0, "unchanged": 0, "tasks_created": 0, "lessons_added": 0, "redactions": 0}
    missed: list[str] = []
    bad_files: list[str] = []
    transcripts = sorted(ctx.cfg.transcripts_dir.glob("*.jsonl")) if ctx.cfg.transcripts_dir.is_dir() else []
    unreadable: list[str] = []
    for path in transcripts:
        try:
            t = read_transcript(path)
        except SourceError as err:
            unreadable.append(str(err))
            continue
        if t is None:
            bad_files.append(path.name)
            continue
        if not db.project_exists(ctx.conn, t.project):
            bad_files.append(f"{path.name} (unknown project)")
            continue
        text, found = clean(t.text)
        digest = sha(text)
        row = ctx.conn.execute("SELECT content_hash FROM chat_log WHERE session_id = ?", (t.session_id,)).fetchone()
        if row and row["content_hash"] == digest:
            stats["unchanged"] += 1
            continue
        try:
            s = summarizer.summarize(t.session_id, t.project, text)
        except SummarizerUnavailable as err:
            missed.append(t.session_id)
            db.log_change(ctx.conn, t.project, f"harvest missed {t.session_id}", clean_cut(str(err), 300),
                          kind="degraded", now=ctx.now())
            continue
        redactions = len(found)
        fields: dict[str, Any] = {}
        for key in SUMMARY_KEYS:
            value = s[key]
            if isinstance(value, str):
                value, f = clean(value)
                redactions += len(f)
            else:
                value, n = clean_all(value)
                redactions += n
            fields[key] = value
        title, f = clean(s.get("title") or t.first_user or t.session_id)
        redactions += len(f)
        title = title[:120] if s.get("title") else title[:60]
        ctx.conn.execute(
            "INSERT OR REPLACE INTO chat_log (session_id, project, title, session_date, summary, decisions, "
            "open_loops, corrections, message_count, content_hash, harvested_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (t.session_id, t.project, title, t.date, fields["summary"], json.dumps(fields["decisions"]),
             json.dumps(fields["open_loops"]), json.dumps(fields["corrections"]), t.messages, digest,
             db.iso(ctx.now())))
        created = 0
        for n, loop in enumerate(fields["open_loops"], 1):
            if db.add_task(ctx.conn, t.project, loop, source="chat-harvest", source_id=f"chat:{t.session_id}:{n}",
                           now=ctx.now()) is not None:
                created += 1
        lessons = Path(ctx.cfg.projects_dir) / db.folder_for(ctx.conn, t.project) / "LESSONS_LEARNED.md"
        added = _append_lessons(lessons, [
            (f"source: chat:{t.session_id}:c{n})",
             f"- {t.date or 'undated'} (source: chat:{t.session_id}:c{n}): {lesson_line(c)}")
            for n, c in enumerate(fields["corrections"], 1) if lesson_line(c)])
        db.log_project_run(ctx.conn, t.project, JOB, "ok", f"{t.session_id}: {created} tasks, {added} lessons",
                           now=ctx.now())
        ctx.conn.commit()
        stats["sessions"] += 1
        stats["tasks_created"] += created
        stats["lessons_added"] += added
        stats["redactions"] += redactions
    detail = (f"{stats['sessions']} harvested, {stats['unchanged']} unchanged, {stats['tasks_created']} tasks, "
              f"{stats['lessons_added']} lessons, {stats['redactions']} redactions")
    status = "ok"
    if missed:
        status = "degraded"
        detail += f"; summarizer missed {len(missed)}: {', '.join(missed)}"
    if bad_files:
        detail += f"; skipped files: {', '.join(bad_files)}"
    if unreadable:
        status = "degraded"
        detail += f"; unreadable: {', '.join(unreadable)}"
    return {"status": status, "rows": stats["sessions"], "detail": detail, **stats, "missed": missed,
            "errors": len(unreadable), "error_keys": unreadable}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m memory.harvest", description=__doc__.splitlines()[0])
    ap.add_argument("--summarizer", choices=("auto", "recorded", "claude"), default="auto")
    a = ap.parse_args(argv)
    return run_job_cli(JOB, lambda ctx: run(ctx, get_summarizer(ctx.cfg, a.summarizer)))


if __name__ == "__main__":
    raise SystemExit(main())
