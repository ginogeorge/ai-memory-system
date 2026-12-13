# Architecture

```mermaid
flowchart LR
    T[data/transcripts + summaries] --> H[harvest]
    H --> DB[(SQLite<br/>chat_log, tasks, changelog)]
    DB --> CE[chat_embed]
    P[data/projects/*] --> FS[projectsync]
    A[data/auto-memory] --> MS[memsync]
    D[data/docs or Paperless] --> DI[doc_ingest]
    CE --> V[(Vectors<br/>chat_summaries)]
    FS --> V2[(memory_files)]
    MS --> V2
    DI --> V3[(documents)]
    FS --> DG[PROJECTS-DIGEST.md]
    H --> L[LESSONS_LEARNED.md]
    DB --> RC[recall<br/>BM25 + vectors, fused]
    V --> RC
    V2 --> RC
    V3 --> RC
    RC --> RG[regress<br/>golden questions]
    DB --> MCP[MCP servers]
    V2 --> MCP
```

## Three layers, one job each

| Layer | Holds | Why |
|---|---|---|
| **SQLite** | Decisions with outcomes, tasks, metrics, run history, the changelog, chat summaries | Exact answers, counts, joins, backups. If SQL and a vector disagree, SQL wins |
| **Vectors** | Chunks of chats, project files, auto-memory notes and documents | Finding something by meaning when you do not remember its words |
| **Files** | `CLAUDE.md`, `PROJECT-MEMORY.md`, `MEMORY-INDEX.md`, `HANDOVER.md`, `LESSONS_LEARNED.md`, the digests | Instructions and context an agent reads at the start of a session |

The files in `claude/` are the template for the third layer.

## The data folder

Everything the jobs read and write lives under `MEMORY_DATA_DIR` (default `data/`). `python -m memory.seed` fills it from `seed/`.

```
data/
  memory.db                 SQLite (the source of truth)
  vectors.json              only when no Qdrant is configured
  manifest.json             written by memsync
  reports/                  hygiene reports
  projects/<folder>/        PROJECT-MEMORY.md, MEMORY-INDEX.md, memory/*.md, LESSONS_LEARNED.md
  projects/PROJECTS-DIGEST.md
  auto-memory/              notes with front matter (name, description, type)
  docs/                     .txt and .md documents (the folder source)
  transcripts/<project>__<session>.jsonl
  summaries/<project>__<session>.json
```

A project has a slug (`bike_shop`) and a folder (`bike-shop`). The slug names its tables (`bike_shop_decisions`, `_tasks`, `_metrics`, `_runs`); the registry row links the two.

## The sync engine

`memory/syncer.py` is the one engine behind every embedding job. A job turns its sources into a list of documents and calls `plan_sync`, then `apply_plan`.

1. Redact each document, then cut it into overlapping chunks (about 1200 characters, at most 300 chunks).
2. Compare with what is stored: a content hash for the text and a second hash for the metadata (title, tags).
3. **Unchanged** documents cost nothing. **Metadata-only** changes update the payload without embedding. **Edited** documents embed their new chunks and remove chunks that no longer exist. **Orphans** (stored, but gone from the source) are reported, never deleted by the engine.

Because the plan is computed before anything is written, a dry run is free and a guard can inspect it. Every sync passes a mass-delete guard before it writes. Documents that left the source (for `doc_ingest`, which deletes them), documents whose text became empty and documents that lost chunks all count toward `--max-deletes` (default 10). The run also stops when more than max(50, 20%) of the stored chunks would go at once, and when the source held documents and now none of them has any text (an empty listing, or every file truncated). A refused run changes nothing; pass `--allow-mass-delete N` with exactly the number of documents it reported to go ahead.

## The jobs

| Job | When (UTC) | What it does |
|---|---|---|
| `harvest` | 22:30 | Reads new or changed transcripts, takes a summary (recorded, or from Claude if configured), writes the chat row, turns open loops into tasks (`chat:<session>:<n>`, written once) and corrections into `LESSONS_LEARNED.md`. A chat the summarizer missed makes the run `degraded`, and says which |
| `chat_embed` | 23:00 | One point per chat session (title and summary) into `chat_summaries` |
| `projectsync` | 23:30 | Project sync: project memory files into `memory_files`, skipping stubs under 200 bytes. Writes `PROJECTS-DIGEST.md`. Reports orphan folders and points |
| `memsync` | 00:30 | Auto-memory notes into `memory_files`, and `manifest.json` |
| `doc_ingest` | 02:00 | A folder or Paperless-ngx into `documents`, with the mass-delete guard |
| `hygiene` | 06:00 on the 1st | A report only: stale tasks, decisions with no outcome, duplicate names, files that contain secrets, missed jobs |
| `heartbeat check` | hourly | Compares each job's last run with its schedule |

Each job runs under `heartbeat`: a `job_runs` row is written at the start and closed at the end with a status (`ok`, `degraded` or `failed`), a row count and a short redacted detail. The expected schedule of each job is a row in `job_schedule` (cron expression in UTC and a grace period in minutes). `heartbeat check` finds the most recent time each job should have started, and calls it `MISSED` if no run started after that and the grace has passed. This is what catches the job that "succeeded" by never running.

## Recall

`python -m memory.recall "question"` searches two ways and fuses them with reciprocal-rank fusion:

- **Keyword**: BM25 over decisions, tasks, changelog rows and chat summaries from SQL.
- **Vectors**: the three collections, dropping hits below half the best score, because a weak embedder returns noise that would crowd out the exact matches.

Every result carries an id such as `decision:bakery:3`, `chat:bakery__oven-thermostat`, `file:bakery/memory/oven_notes.md` or `doc:folder:compost-rules`, so an answer can always cite where it came from.

## The MCP servers

| Server | Tools | What it cannot do |
|---|---|---|
| `memory_sql` | `query`, `list_tables`, `describe_table` | Write. The file is opened read-only and every statement is vetted by SQLite's own authorizer, not by text matching. See below |
| `memory_writer` | `add_decision`, `add_task`, `set_task_status`, `log_change`, `record_outcome` | Run raw SQL, or delete anything. Project names must match a strict slug rule, and values are always parameters |
| `memory_vector` | `list_collections`, `search_text`, `upsert_text` | Delete. `upsert_text` writes only to `memory_files`, always as an `agent-note`, so it cannot overwrite what a job synced |

How `memory_sql` is made read-only, in layers: the database is opened with `mode=ro`; `PRAGMA query_only` is on; a SQLite authorizer allows only reads and refuses `ATTACH`, `PRAGMA` writes, `load_extension` and anything that is not a `SELECT`; a statement that never reaches a `SELECT` is refused (this catches `VACUUM`); only one statement runs per call; rows are capped at 500, a query is stopped after 5 seconds, and a value larger than 1 MB is refused. A regular expression is not part of the guard.

## Checks guarded against agent edits

`checks/` holds the golden questions and the pass mark. An agent may write memory content (project folders and their memory files, `HANDOVER.md`, `PROJECT-MEMORY.md`, `MEMORY-INDEX.md`, `LESSONS_LEARNED.md` and `data/`), and nothing that is code, configuration or grading. `.claude/settings.json` denies edits to `memory/`, `memory_mcp/`, `tools/`, `runner/`, `examples/`, `schema/`, `checks/`, `tests/`, `.github/`, `.claude/`, `claude/hooks/`, `.git/`, `.gitleaks.toml`, `.gitignore`, `pyproject.toml`, `docker-compose.yml` and `.env.example`, and `claude/hooks/protect_checks.py` blocks file tools, MCP tools and any tool with a `command` string (Bash, PowerShell, Monitor) that may write to them; any error inside the hook blocks the call. The regression check works out the path of `checks/` in its own file: there is no setting, flag or environment variable to point it elsewhere. The point is simple: an agent that can change the test can pass the test.

This is a guardrail against accidents, not a security boundary. The shell part is a heuristic. The hook runs with `onFailure: "block"` (Claude Code 2.1.295 or later), so a hook that cannot start or crashes blocks the call; on older versions such a hook lets the call through. CI on a protected branch with required checks and code-owner review ([`.github/CODEOWNERS`](../.github/CODEOWNERS)) is the real control; see "Make the checks binding" in the [README](../README.md).
