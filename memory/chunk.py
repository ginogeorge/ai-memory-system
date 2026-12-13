"""Paragraph-aware text chunking: about 1,200 characters with 150 characters of overlap."""
from __future__ import annotations

import re

DEFAULT_SIZE = 1200
DEFAULT_OVERLAP = 150
DEFAULT_MAX_CHUNKS = 300


def _split_long(paragraph: str, limit: int) -> list[str]:
    """Break one long paragraph into pieces of at most ``limit`` characters (sentences, then words)."""
    pieces: list[str] = []
    cur = ""
    for sentence in re.split(r"(?<=[.!?])\s+", paragraph):
        while len(sentence) > limit:
            cut = sentence.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            head, sentence = sentence[:cut], sentence[cut:].lstrip()
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.append(head)
        if cur and len(cur) + 1 + len(sentence) > limit:
            pieces.append(cur)
            cur = sentence
        else:
            cur = f"{cur} {sentence}".strip()
    if cur:
        pieces.append(cur)
    return pieces


def _tail(chunk: str, overlap: int) -> str:
    """The last ``overlap`` characters of a chunk, starting at a word boundary."""
    if overlap <= 0 or len(chunk) <= overlap:
        return chunk if overlap > 0 else ""
    tail = chunk[-overlap:]
    space = tail.find(" ")
    return tail[space + 1:] if 0 <= space < len(tail) - 1 else tail


def chunk_text_ex(text: str, size: int = DEFAULT_SIZE, overlap: int = DEFAULT_OVERLAP,
                  max_chunks: int = DEFAULT_MAX_CHUNKS) -> tuple[list[str], bool]:
    """Chunk ``text``. Returns ``(chunks, truncated)``; ``truncated`` is True if ``max_chunks`` cut it short.

    No chunk is longer than ``size``. Each chunk after the first starts with the end of the
    one before it, so a sentence that straddles a boundary is still found whole.
    """
    if size <= overlap or size < 50:
        raise ValueError("size must be at least 50 and larger than overlap")
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text.replace("\r\n", "\n")) if p.strip()]
    limit = size - overlap - 2  # room for the overlap and the blank line that joins it
    pieces: list[str] = []
    for p in paragraphs:
        pieces.extend(_split_long(p, limit) if len(p) > limit else [p])
    chunks: list[str] = []
    cur = ""
    for piece in pieces:
        if cur and len(cur) + 2 + len(piece) > size:
            chunks.append(cur)
            cur = f"{_tail(cur, overlap)}\n\n{piece}".strip()
        else:
            cur = f"{cur}\n\n{piece}" if cur else piece
    if cur:
        chunks.append(cur)
    if len(chunks) > max_chunks:
        return chunks[:max_chunks], True
    return chunks, False


def chunk_text(text: str, size: int = DEFAULT_SIZE, overlap: int = DEFAULT_OVERLAP,
               max_chunks: int = DEFAULT_MAX_CHUNKS) -> list[str]:
    """Like :func:`chunk_text_ex` but returns only the chunks."""
    return chunk_text_ex(text, size, overlap, max_chunks)[0]
