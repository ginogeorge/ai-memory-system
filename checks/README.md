# Checks

These files grade the memory. An agent that can edit its own tests can make any failing check pass, so they are guarded against agent edits, and CI with code-owner review makes them binding.

| File | What it is |
|---|---|
| `recall_golden.json` | Questions with the source ids that should answer them (`decision:bakery:3`, `doc:folder:compost-rules`, `file:bakery/memory/oven_notes.md` ...). Each question has an `id`, a `question`, an optional `project`, and `expected`: any one of those ids in the top `k` results counts as a hit |
| `thresholds.json` | `k` (how many results count), `min_recall` (the pass mark) and `min_questions` (so the set cannot be quietly shrunk) |

Run it with `python -m memory.regress`. It exits 0 on a pass, 1 below the threshold, and 2 if it cannot run (no database, unreadable files). An expected id that does not exist in memory fails the run, because that usually means a rename broke the check.

## How the set grows

The decision log is the source of the questions. When a decision gets an outcome, ask what question a future session would ask that this decision answers, and add it here. The owner adds questions; the agent does not.

## The known miss

`q17` (baguette bake time in the deck oven) misses on the hash embedder: the answer is in a memory file, but chats and decisions about the same oven crowd it out of the top five. A stronger embedder may find it; that is untested here. It stays in the set as an honest example of a weak baseline, and the threshold (0.85) leaves room for exactly this one miss out of 21.

## What the protection does, and what it does not

An agent may write memory content: project folders and their memory files, `HANDOVER.md`, `PROJECT-MEMORY.md`, `MEMORY-INDEX.md`, `LESSONS_LEARNED.md` and `data/`. Everything that is code, configuration or grading is protected: `memory/`, `memory_mcp/`, `tools/`, `runner/`, `examples/`, `schema/`, `checks/`, `tests/`, `.github/`, `.claude/`, `claude/hooks/`, `.git/`, `.gitleaks.toml`, `.gitignore`, `pyproject.toml`, `docker-compose.yml` and `.env.example`. `.claude/settings.json` denies edits to them, `.github/CODEOWNERS` gives them an owner, and a PreToolUse hook (`claude/hooks/protect_checks.py`, started by `claude/hooks/run_hook.sh`) blocks file tools, MCP tools and any tool whose input has a `command` string (Bash, PowerShell, Monitor) that may write to them. The regression check works out the path of `checks/` itself, next to its own file, so no setting can point it at another copy. The hook blocks (exit 2) on any error of its own. Both are tested in `tests/test_ops.py`.

This is a guardrail against accidents, not a security boundary. A shell heuristic can be talked around. The hook runs with `onFailure: "block"` (Claude Code 2.1.295 or later), so a hook that cannot start or crashes blocks the call; on older versions such a hook lets the call through. The real control is CI on a protected branch with code-owner review: see "Make the checks binding" in the [README](../README.md).
