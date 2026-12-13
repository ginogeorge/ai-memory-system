---
name: project-memory
description: Use at the start and end of any work in a project that has a memory system, and whenever a decision, task, correction or secret comes up. Reads the handover and project memory, recalls related items, writes decisions and tasks as they happen, and updates the handover at the end.
---

# Project memory

Follow the memory protocol in `CLAUDE.md`. In short:

1. **Start.** Read `HANDOVER.md`, then `PROJECT-MEMORY.md` and `MEMORY-INDEX.md`. Run
   `python -m memory.recall "<the task>" --project <slug>` and read the top results.
2. **During.** Write as it happens:
   - decision with its reason: `add_decision`
   - task: list it first, write it after a yes: `add_task`
   - change to a system or file: `log_change`
   - result of an old decision: `record_outcome`
   - correction from the user: append to `LESSONS_LEARNED.md` now
3. **Secrets.** Never store one. Name where it is kept.
4. **End.** Update `HANDOVER.md` with open items, items waiting on the owner and dated checks.

If a tool refuses a request (read-only, unknown project, mass-delete guard), report it and stop. Do not look for a way around it.
