# Hosting

The memory system is a folder, a SQLite file, and (optionally) two small services. It does not need a server. It is easier to leave running on one.

## Options

| Where | Good for | Notes |
|---|---|---|
| Your laptop, no Docker | Trying it, a single person | `python -m memory.seed`, then run the jobs yourself. Vectors stay in `data/vectors.json`. That file is written by one process at a time: do not run two jobs together |
| Docker Compose on a small machine | A real setup | `docker compose up -d`. A mini PC, a home server or a small cloud VM is plenty. A few thousand chunks is a small workload for Qdrant |
| Existing infrastructure | You already run Qdrant, Ollama or Paperless | Set `QDRANT_URL`, `OLLAMA_URL`, `PAPERLESS_URL` and drop the services you do not need from the compose file |

## Sizing

- Python and SQLite are not the bottleneck. Embedding is. A local Ollama model on a CPU is slower than a hosted embedder, which in turn costs money per token.
- That is the reason the jobs are change-only. A nightly run on an unchanged folder embeds nothing and takes seconds.
- Back up `data/memory.db` (it is a single file; copy it with SQLite's `.backup` command or when no job is running) and the Qdrant volume. The vectors can be rebuilt from SQL and files, the other way round is not true: **SQL and files are the source, vectors are rebuildable**. The one exception is an `agent-note` written through the vector server's `upsert_text`: it exists only as a vector point, so it is in the Qdrant volume backup or nowhere.

## Network and access

- The compose file binds Qdrant and Ollama to `127.0.0.1`. Keep it that way unless you add authentication.
- To use the services from another machine, put a reverse proxy with TLS and authentication in front, or use a private network such as a VPN. The compose file already requires a Qdrant API key (`QDRANT_API_KEY` in `.env`). Over plain `http://` the jobs send that key only to the machine itself or to hosts named in `MEMORY_HTTP_TRUSTED_HOSTS`; anything else needs `https://`.
- The MCP servers talk over stdio, so they run on the same machine as the agent that starts them. They read the database file directly; they are not network services.

## Embedders

| `EMBEDDER` | Needs | Notes |
|---|---|---|
| `hash` | Nothing | Offline and deterministic. A weak baseline for tests and demos |
| `ollama` | A running Ollama with `nomic-embed-text` (compose profile `ollama`) | Local and free. 768 dimensions |
| `voyage` | `VOYAGE_API_KEY` | Hosted. The default model name in the config is `voyage-3`: check it against the provider's current model list, and make sure its dimension matches your existing collections |

Switching embedder changes the vector size. Collections hold one size, so a switch needs a fresh vector store (delete the Qdrant volume or `vectors.json`) and a full re-embed. The next run will do it, because the jobs rebuild whatever is missing.

## The nightly summarizer

Without `ANTHROPIC_API_KEY` and `ANTHROPIC_MODEL`, `harvest` reads recorded summaries from `data/summaries/`, which is how the sample runs offline. With both set, it asks the Anthropic Messages API to summarize each new transcript. Redaction runs on the transcript before it is sent, and again on what comes back.

## Updating the pinned images

The tags in `docker-compose.yml` are pinned so an update never happens by surprise. To update: change the tag, `docker compose pull`, `docker compose up -d`. Qdrant storage is forward-compatible between minor versions; read the release notes for a major jump.
