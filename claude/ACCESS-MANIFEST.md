# Access manifest

What the assistant can reach, and where each secret is kept. Check this before saying "I have no access".
Never write a key, token or password in this file.

| Capability | How | Limits | Credential kept in |
|---|---|---|---|
| Read the memory database | MCP `memory-sql` | read-only, one SELECT per call, 500 rows | none (local file) |
| Write decisions, tasks, changes | MCP `memory-writer` | typed tools only, no delete | none (local file) |
| Search and add notes | MCP `memory-vector` | no delete tool | Qdrant key: password manager, folder "memory" |
| Documents | Paperless-ngx adapter | read-only API token | password manager, folder "memory" |
| Embeddings | Ollama on the same host | local only | none |

## Not available on purpose
- A raw SQL write.
- A delete in the vector store.
- Editing code, configuration or grading: `memory/`, `memory_mcp/`, `tools/`, `runner/`, `examples/`, `schema/`, `checks/`, `tests/`, `.github/`, `.claude/`, `claude/hooks/`, `.git/`, `.gitleaks.toml`, `.gitignore`, `pyproject.toml`, `docker-compose.yml` or `.env.example`. Memory content (project folders and their memory files, `HANDOVER.md`, `PROJECT-MEMORY.md`, `MEMORY-INDEX.md`, `LESSONS_LEARNED.md` and `data/`) is yours to write.
