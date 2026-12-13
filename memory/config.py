"""Settings, read from the environment only.

Nothing in this file holds a secret. Keys are read from environment variables,
kept out of ``repr`` and never printed.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Mapping

from .errors import ConfigError

EMBEDDERS = ("ollama", "voyage", "hash")
BACKENDS = ("auto", "qdrant", "memory")
REPO_ROOT = Path(__file__).resolve().parent.parent
PATH_VARS = ("MEMORY_DB", "MEMORY_PROJECTS_DIR", "MEMORY_AUTO_DIR", "MEMORY_DOCS_DIR",
             "MEMORY_TRANSCRIPTS_DIR", "MEMORY_SUMMARIES_DIR")


@dataclass(frozen=True)
class Config:
    """All settings for one run. Build it with :meth:`from_env` or :meth:`for_dir`."""

    data_dir: Path
    db: Path
    projects_dir: Path
    auto_dir: Path
    docs_dir: Path
    transcripts_dir: Path
    summaries_dir: Path
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_api_key: str = field(default="", repr=False)
    embedder: str = "hash"
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "nomic-embed-text"
    voyage_api_key: str = field(default="", repr=False)
    voyage_model: str = "voyage-3"
    anthropic_api_key: str = field(default="", repr=False)
    anthropic_model: str = ""
    paperless_url: str = ""
    paperless_token: str = field(default="", repr=False)
    vector_backend: str = "memory"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        """Read every setting from ``env`` (default: ``os.environ``)."""
        e = os.environ if env is None else env

        def get(name: str, default: str = "") -> str:
            return (e.get(name) or default).strip()

        data_dir = Path(get("MEMORY_DATA_DIR", "data"))

        def path(name: str, default: Path) -> Path:
            return Path(get(name)) if get(name) else default

        embedder = get("EMBEDDER", "hash").lower()
        if embedder not in EMBEDDERS:
            raise ConfigError(f"EMBEDDER must be one of {', '.join(EMBEDDERS)} (got {embedder!r})")
        backend = get("VECTOR_BACKEND", "auto").lower()
        if backend not in BACKENDS:
            raise ConfigError(f"VECTOR_BACKEND must be one of {', '.join(BACKENDS)} (got {backend!r})")
        if backend == "auto":
            backend = "qdrant" if get("QDRANT_URL") else "memory"
        return cls(
            data_dir=data_dir,
            db=path("MEMORY_DB", data_dir / "memory.db"),
            projects_dir=path("MEMORY_PROJECTS_DIR", data_dir / "projects"),
            auto_dir=path("MEMORY_AUTO_DIR", data_dir / "auto-memory"),
            docs_dir=path("MEMORY_DOCS_DIR", data_dir / "docs"),
            transcripts_dir=path("MEMORY_TRANSCRIPTS_DIR", data_dir / "transcripts"),
            summaries_dir=path("MEMORY_SUMMARIES_DIR", data_dir / "summaries"),
            qdrant_url=get("QDRANT_URL", "http://127.0.0.1:6333").rstrip("/"),
            qdrant_api_key=get("QDRANT_API_KEY"),
            embedder=embedder,
            ollama_url=get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/"),
            ollama_model=get("OLLAMA_MODEL", "nomic-embed-text"),
            voyage_api_key=get("VOYAGE_API_KEY"),
            voyage_model=get("VOYAGE_MODEL", "voyage-3"),
            anthropic_api_key=get("ANTHROPIC_API_KEY"),
            anthropic_model=get("ANTHROPIC_MODEL"),
            paperless_url=get("PAPERLESS_URL").rstrip("/"),
            paperless_token=get("PAPERLESS_TOKEN"),
            vector_backend=backend,
        )

    @classmethod
    def from_env_in(cls, data_dir: str | Path, env: Mapping[str, str] | None = None) -> "Config":
        """Like :meth:`from_env`, but with every data path moved under ``data_dir``."""
        base = {k: v for k, v in (os.environ if env is None else env).items() if k not in PATH_VARS}
        base["MEMORY_DATA_DIR"] = str(data_dir)
        return cls.from_env(base)

    @classmethod
    def for_dir(cls, directory: str | Path, **overrides: object) -> "Config":
        """A config whose data all lives under ``directory`` (used by tests and the demo).

        It ignores the real environment on purpose, so a test never reaches a live service.
        """
        cfg = cls.from_env({"MEMORY_DATA_DIR": str(directory), "VECTOR_BACKEND": "memory"})
        return replace(cfg, **overrides) if overrides else cfg

    def describe(self) -> dict[str, str]:
        """A safe summary for logs: keys appear only as ``set`` or ``unset``."""
        def flag(value: str) -> str:
            return "set" if value else "unset"
        return {
            "data_dir": str(self.data_dir), "embedder": self.embedder, "vectors": self.vector_backend,
            "qdrant_api_key": flag(self.qdrant_api_key), "voyage_api_key": flag(self.voyage_api_key),
            "anthropic_api_key": flag(self.anthropic_api_key), "paperless_token": flag(self.paperless_token),
        }
