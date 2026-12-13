"""Embedders: turn text into vectors.

* ``HashEmbedder``: deterministic feature hashing of word unigrams and bigrams, 768
  dimensions, L2-normalised. No network, no model. It serves the demo and the tests and
  is a fair baseline, not a substitute for a real model.
* ``OllamaEmbedder``: a local model through Ollama's ``/api/embed`` (default ``nomic-embed-text``).
* ``VoyageEmbedder``: Voyage AI over HTTPS (key from ``VOYAGE_API_KEY``).

Choose one with the ``EMBEDDER`` setting. A collection holds one vector size only; the
vector store raises a clear error if the embedder and the collection disagree.
"""
from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

from .config import Config
from .errors import ConfigError, EmbedError
from .httpjson import Transport, request_json

HASH_DIM = 768
_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    "a an and are as at be been but by for from had has have how i if in into is it its of on or our so "
    "that the their them then there these they this to was we were what when where which who why will "
    "with you your do did does not no can could should would about".split())


def _stem(token: str) -> str:
    """Very small plural stripper so ``loaves`` and ``loaf``-style variants meet in the middle."""
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def tokens(text: str) -> list[str]:
    """Lowercase word tokens without stop words, lightly stemmed."""
    return [_stem(t) for t in _TOKEN.findall(text.lower()) if t not in _STOP]


class Embedder(Protocol):
    """Anything with a name, a (possibly unknown until first use) dimension and ``embed``."""

    name: str
    dim: int | None

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class HashEmbedder:
    """Deterministic, offline feature-hashing embedder (see module docstring)."""

    name = "hash"

    def __init__(self, dim: int = HASH_DIM) -> None:
        self.dim = dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]

    def _one(self, text: str) -> list[float]:
        toks = tokens(text)
        feats: dict[str, int] = {}
        for tok in toks:
            feats[tok] = feats.get(tok, 0) + 1
        for a, b in zip(toks, toks[1:]):
            key = f"{a} {b}"
            feats[key] = feats.get(key, 0) + 1
        vec = [0.0] * self.dim
        for feat, count in feats.items():
            h = int.from_bytes(hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest(), "big")
            sign = 1.0 if (h >> 40) & 1 else -1.0
            vec[h % self.dim] += sign * (1.0 + math.log(count))
        norm = math.sqrt(sum(x * x for x in vec))
        if norm == 0.0:  # empty text maps to one fixed unit vector
            vec[0] = 1.0
            return vec
        return [x / norm for x in vec]


class OllamaEmbedder:
    """Embeddings from a local Ollama server."""

    name = "ollama"

    def __init__(self, url: str, model: str, transport: Transport = request_json) -> None:
        self.url, self.model, self._send = url.rstrip("/"), model, transport
        self.dim: int | None = None

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        status, body = self._send("POST", f"{self.url}/api/embed",
                                  {"model": self.model, "input": texts}, {}, 120.0)
        vectors = body.get("embeddings") if isinstance(body, dict) else None
        if status != 200 or not isinstance(vectors, list) or len(vectors) != len(texts):
            hint = f" (is the model {self.model!r} pulled?)" if status == 404 else ""
            raise EmbedError(f"Ollama /api/embed gave status {status} and no usable vectors{hint}")
        self.dim = len(vectors[0])
        return vectors


class VoyageEmbedder:
    """Embeddings from Voyage AI. The key is read from the environment and only sent as a header."""

    name = "voyage"
    URL = "https://api.voyageai.com/v1/embeddings"

    def __init__(self, api_key: str, model: str, transport: Transport = request_json) -> None:
        if not api_key:
            raise ConfigError("EMBEDDER=voyage needs VOYAGE_API_KEY in the environment")
        self._key, self.model, self._send = api_key, model, transport
        self.dim: int | None = None

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        status, body = self._send("POST", self.URL, {"input": texts, "model": self.model},
                                  {"Authorization": f"Bearer {self._key}"}, 60.0)
        data = body.get("data") if isinstance(body, dict) else None
        if status != 200 or not isinstance(data, list) or len(data) != len(texts):
            raise EmbedError(f"Voyage embeddings gave status {status} and no usable vectors")
        vectors = [d["embedding"] for d in sorted(data, key=lambda d: d.get("index", 0))]
        self.dim = len(vectors[0])
        return vectors


def get_embedder(cfg: Config, transport: Transport = request_json) -> Embedder:
    """Build the embedder named by ``cfg.embedder``."""
    if cfg.embedder == "hash":
        return HashEmbedder()
    if cfg.embedder == "ollama":
        return OllamaEmbedder(cfg.ollama_url, cfg.ollama_model, transport)
    if cfg.embedder == "voyage":
        return VoyageEmbedder(cfg.voyage_api_key, cfg.voyage_model, transport)
    raise ConfigError(f"unknown embedder {cfg.embedder!r}")
