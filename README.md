# AI Memory System

[![tests](https://github.com/ginogeorge/ai-memory-system/actions/workflows/tests.yml/badge.svg)](https://github.com/ginogeorge/ai-memory-system/actions/workflows/tests.yml) ![license](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue) ![commercial license](https://img.shields.io/badge/commercial%20license-available-green)

A memory for AI agents that survives the chat, the laptop and the model. Facts and decisions live in SQLite. Meaning-based recall lives in a vector store. Instructions live in plain Markdown files. Small nightly jobs keep the three in step, and they only re-embed what changed. Secrets are redacted before anything is stored, the SQL tool an agent gets cannot write, and a guardrail keeps the agent from editing the code and the checks that grade the memory by accident (a protected branch with code-owner review is what makes that binding).

The write-up that goes with it, with what worked and what broke: **[ginojohn.com/ai-memory-system](https://ginojohn.com/ai-memory-system)**.

> For general information only. The sample projects, people and data are made up. See [Use at your own risk](#use-at-your-own-risk).

```mermaid
flowchart LR
    A[Chats<br/>transcripts + summaries] --> J
    B[Project memory files<br/>Markdown] --> J
    C[Documents<br/>folder or Paperless-ngx] --> J
    D[Auto-memory notes] --> J
    J[Nightly jobs<br/>change-only, redacted,<br/>heartbeat per run] --> S[(SQLite<br/>decisions, tasks, runs)]
    J --> V[(Vectors<br/>Qdrant or in memory)]
    J --> F[Files<br/>digests, lessons, handover]
    S --> R[Recall<br/>keyword + vector, fused]
    V --> R
    S --> M[MCP servers<br/>read-only SQL, typed writer,<br/>vector search]
    V --> M
    R --> G[Agent]
    M --> G
    F --> G
    K[Checks guarded against accidental edits<br/>golden questions, schema, CI, tests] -.-> R
```

## Try it in one minute

```bash
python examples/demo.py
```

No Docker, no API keys, no network. It builds a made-up bakery, bike-repair shop and community garden in a temporary folder, runs the nightly jobs, and prints seven short sections: the jobs and their heartbeat rows; recall answers with their sources; a second run that embeds nothing; a fake secret caught before it is stored; the read-only SQL server refusing an `UPDATE`; the heartbeat check flagging one job that did not run; and the recall regression score. It takes about two seconds. Python 3.11+, standard library only.

```bash
python -m unittest discover -s tests      # the tests (also offline)
python -m memory.seed --hash              # build the sample in ./data
python -m memory.recall "why did we repair the oven?"
python -m memory.regress                  # the recall regression check
```

## Run it for real

You need Docker with Compose 2.24 or newer. The compose file starts Qdrant (vectors), optionally Ollama (local embeddings), and a small scheduler that runs the nightly jobs from [`runner/crontab`](runner/crontab).

```bash
mkdir -p data                         # the runner writes here
cp .env.example .env                  # then edit it (QDRANT_API_KEY is required); .env is never committed
docker compose up -d                  # Qdrant and the runner
docker compose --profile ollama up -d # also start Ollama and pull the embedding model
docker compose run --rm runner python -m memory.seed   # optional: load the sample
```

Compose refuses to start until `.env` sets `QDRANT_API_KEY` (make one with `python -c "import secrets; print(secrets.token_hex(24))"`). The runner runs as user id 1000 by default; set `MEMORY_UID` and `MEMORY_GID` in `.env` if yours differ, so it can write to `data/`. Then pick an embedder in `.env`: `EMBEDDER=ollama` (local, free, needs the `ollama` profile), `EMBEDDER=voyage` (hosted, needs a key), or `EMBEDDER=hash` (offline, weak, for tests). Put your own project folders, transcripts and documents under `data/` (see [`docs/architecture.md`](docs/architecture.md) for the layout), and register your agents with [`claude/mcp.json.example`](claude/mcp.json.example). Hosting notes are in [`docs/hosting.md`](docs/hosting.md); using an existing Paperless-ngx is in [`docs/paperless.md`](docs/paperless.md).

The Docker image tags in `docker-compose.yml` are pinned. Check them against the current releases before you rely on them.

## Make the checks binding

The deny rules in [`.claude/settings.json`](.claude/settings.json) and the hook in [`claude/hooks/protect_checks.py`](claude/hooks/protect_checks.py) let an agent write memory content (project folders and their memory files, `HANDOVER.md`, `PROJECT-MEMORY.md`, `MEMORY-INDEX.md`, `LESSONS_LEARNED.md` and `data/`) and keep it from editing anything that is code, configuration or grading: `memory/`, `memory_mcp/`, `tools/`, `runner/`, `examples/`, `schema/`, `checks/`, `tests/`, `.github/`, `.claude/`, `claude/hooks/`, `.git/`, `.gitleaks.toml`, `.gitignore`, `pyproject.toml`, `docker-compose.yml` and `.env.example`. They are a guardrail, not a security boundary: the shell heuristic can be talked around. The hook runs with `onFailure: "block"` (Claude Code 2.1.295 or later), so a hook that cannot start or crashes blocks the call; on older versions such a hook lets the call through. What makes the checks binding is the hosting side:

1. **Protect the main branch.** In your Git host's branch protection (or ruleset) for `main`: require a pull request, block force pushes and deletion, and include administrators.
2. **Require CI.** Mark the `python`, `compose` and `secrets` jobs of [`.github/workflows/tests.yml`](.github/workflows/tests.yml) as required status checks, so a change that breaks the tests or the recall regression cannot merge.
3. **Require code-owner review.** Put your own user or team in [`.github/CODEOWNERS`](.github/CODEOWNERS) in place of `@ginogeorge` and turn on "Require review from Code Owners". Every change then needs a person's approval, whoever (or whatever) wrote it.

Give an agent its own account or token without admin rights, so it cannot change these settings either.

## What's in the repo

| Path | What it is |
|---|---|
| [`memory/`](memory/) | The package: [`db.py`](memory/db.py) (SQLite, project tables, slug rules), [`syncer.py`](memory/syncer.py) (the one change-only sync engine), [`redact.py`](memory/redact.py), [`embed.py`](memory/embed.py), [`vector.py`](memory/vector.py), [`recall.py`](memory/recall.py), [`regress.py`](memory/regress.py), [`heartbeat.py`](memory/heartbeat.py), [`cronexpr.py`](memory/cronexpr.py) |
| Nightly jobs | [`harvest.py`](memory/harvest.py) (chats to summaries, tasks, lessons), [`chat_embed.py`](memory/chat_embed.py), [`projectsync.py`](memory/projectsync.py) (project sync: project files and digests), [`memsync.py`](memory/memsync.py) (auto-memory notes), [`doc_ingest.py`](memory/doc_ingest.py) (folder or Paperless, with a mass-delete guard), [`hygiene.py`](memory/hygiene.py) (monthly report) |
| [`memory_mcp/`](memory_mcp/) | Three stdio MCP servers: `memory_sql` (read-only), `memory_writer` (typed tools, no delete), `memory_vector` (search, one safe write, no delete) |
| [`claude/`](claude/) | Templates for an agent: `CLAUDE.md` memory protocol, a `project-memory` skill, auto-memory examples, and the `protect_checks.py` hook |
| [`.claude/settings.json`](.claude/settings.json) | Deny rules and the hook wiring for Claude Code in this repository |
| [`checks/`](checks/) | The golden recall questions and the pass threshold. Guarded against accidental agent edits; CI and code-owner review are what make them binding |
| [`schema/schema.sql`](schema/schema.sql) | The shared tables: project registry, chat log, changelog, job runs, job schedule, decisions |
| [`runner/`](runner/) | The crontab and the small scheduler the compose file runs |
| [`seed/`](seed/) | The invented sample: three projects, six chats, six documents, SQL rows |
| [`examples/demo.py`](examples/demo.py) | The offline tour |
| [`tests/`](tests/) | Offline unit tests, one per guardrail |
| [`docs/`](docs/) | [architecture](docs/architecture.md), [lessons](docs/lessons.md), [hosting](docs/hosting.md), [privacy](docs/privacy.md), [paperless](docs/paperless.md) |
| [`tools/privacy_scan.py`](tools/privacy_scan.py) | CI scan for IPs, e-mails, tokens and card-like numbers |

## Design principles

- **SQL is truth.** Decisions, tasks, runs and the changelog are rows you can query, count and back up. Vectors and files add to them, but a decision or a task never lives only in a vector.
- **Vectors are for recall.** Meaning-based search finds the note you cannot remember the words for. It is noisy, so recall fuses it with keyword search and drops weak vector hits.
- **Files are for instructions.** `CLAUDE.md`, `PROJECT-MEMORY.md` and `HANDOVER.md` are plain Markdown that a person and an agent both read.
- **Change-only jobs.** Every job hashes what it reads and embeds only what changed. A second run costs nothing, and a test proves it.
- **Secrets are never stored.** Text is scanned and redacted before it reaches SQL, vectors or files. The memory says where a secret is kept, never what it is.
- **Permissions that were never built.** The SQL server opens the file read-only and has no write flag. The vector server has no delete tool. You cannot misuse a button that does not exist.
- **Checks out of the agent's casual reach.** Deny rules and a hook let an agent write memory content but stop it from editing code, configuration, the golden questions, the tests or the guard by accident. That is a guardrail, not a security boundary: CI on a protected branch with code-owner review is the real control (see below).
- **The decision log is a test set.** Every decision with its outcome becomes a question the memory should still be able to answer. If recall drops, the regression check fails.
- **"Succeeded" is not "done".** Every job writes a heartbeat row, and a separate check compares the rows with the schedule. A job that never started shows up as missed.

## Status

A reference template, not a drop-in product. It is tested offline with a hash embedder, which is a weak baseline: one of the 21 golden questions misses on it, and a real embedder may do better. The Docker part is exercised in CI against a real Qdrant, but not against a real Ollama or Voyage account. Try it on a copy of your data first.

## Use at your own risk

- This is sample code for learning and as a starting point. It comes with no warranty of any kind; see [LICENSE](LICENSE).
- It is not professional advice of any kind. The sample projects, people and documents are made up.
- Back up your data before you point the jobs at it, and read the privacy notes in [`docs/privacy.md`](docs/privacy.md): redaction is a safety net, not a guarantee.
- AI summaries can be wrong. The nightly summarizer can also miss chats, and the system records that rather than hiding it.
- These are my own views, not those of any employer or client.

## About

Built by a program and operations leader who designs AI automation for real businesses. [ginojohn.com](https://ginojohn.com) · [Get in touch](https://ginojohn.com/contact)

## License

Source-available, dual licensed:

- **Free** for personal use, study, research, hobby projects and noncommercial organizations, under the [PolyForm Noncommercial License 1.0.0](LICENSE).
- **Commercial use** (inside a business, as a paid or hosted service, in client work, or resold) needs a commercial license from me. See [COMMERCIAL-LICENSE.md](COMMERCIAL-LICENSE.md) or [get in touch](https://ginojohn.com/contact).
