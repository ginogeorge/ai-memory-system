"""Vector stores: Qdrant over REST, and an in-memory twin with the same interface.

``MemoryStore`` needs no server and can persist to one JSON file, so the demo and CI
run without Docker. ``QdrantStore`` talks to a real Qdrant with urllib only.

Point ids are ``uuid5(namespace, source_key)``: the same source always lands on the
same point, which is what makes the jobs idempotent. Collections are created at the
first upsert, when there is data to put in them, not up front.
"""
from __future__ import annotations

import json
import math
import os
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Protocol

from .config import Config
from .errors import VectorError
from .httpjson import Transport, request_json
from .redact import clean_cut

NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://ginojohn.com/ai-memory-system")
SCROLL_PAGE = 256


def point_id(source_key: str) -> str:
    """The stable point id for a source key."""
    return str(uuid.uuid5(NAMESPACE, source_key))


@dataclass(frozen=True)
class Point:
    id: str
    vector: list[float]
    payload: dict[str, Any]


@dataclass(frozen=True)
class Record:
    id: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class Hit:
    id: str
    score: float
    payload: dict[str, Any]


Where = dict[str, Any]  # payload key -> exact value


class VectorStore(Protocol):
    """What the jobs need from a store."""

    def list_collections(self) -> list[str]: ...
    def count(self, collection: str) -> int: ...
    def ensure_collection(self, collection: str, dim: int) -> None: ...
    def upsert(self, collection: str, points: list[Point]) -> None: ...
    def search(self, collection: str, vector: list[float], k: int, where: Where | None = None) -> list[Hit]: ...
    def scroll(self, collection: str, where: Where | None = None) -> list[Record]: ...
    def delete(self, collection: str, ids: list[str]) -> None: ...
    def update_payload(self, collection: str, ids: list[str], payload: dict[str, Any]) -> None: ...


def _dim_error(collection: str, have: int, want: int) -> VectorError:
    return VectorError(f"collection {collection!r} holds {have}-dimension vectors but the embedder produced "
                       f"{want}. Use the same embedder as before, or a new collection.")


def _matches(payload: dict[str, Any], where: Where | None) -> bool:
    return not where or all(payload.get(k) == v for k, v in where.items())


def _try_lock(fd: int) -> bool:
    """Take an exclusive lock on an open file without waiting. False if another process holds it."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


class MemoryStore:
    """In-memory vectors with exact cosine search; optionally saved to ``path`` as JSON.

    Several processes may open the same file (a nightly job and the MCP vector server, say).
    Every write takes an operating-system lock on ``<path>.lock``, re-reads the file if another
    process changed it, applies the change and saves, so one writer never overwrites what
    another just wrote. The lock is released by the system if a process dies, so a crash
    leaves nothing to clean up. Reads re-read the file when it changed on disk.
    """

    LOCK_TIMEOUT = 15.0  # seconds to wait for another writer

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else None
        self._data: dict[str, dict[str, Any]] = {}
        self._seen: tuple[int, int] | None = None
        self._refresh()

    def _stamp(self) -> tuple[int, int] | None:
        try:
            st = self.path.stat() if self.path else None
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_size) if st else None

    def _refresh(self) -> None:
        """Re-read the file if it changed since this process last read or wrote it."""
        if not self.path:
            return
        stamp = self._stamp()
        if stamp is not None and stamp != self._seen:
            self._data = json.loads(self.path.read_text(encoding="utf-8"))
        self._seen = stamp

    @contextmanager
    def _writing(self):
        """Hold the lock, bring the data up to date, let the caller change it, then save."""
        if not self.path:
            yield
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_name(self.path.name + ".lock")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR)
        try:
            deadline = time.monotonic() + self.LOCK_TIMEOUT
            while not _try_lock(fd):
                if time.monotonic() > deadline:
                    raise VectorError(f"another process is writing {self.path.name} (lock {lock.name}); "
                                      "try again when it has finished")
                time.sleep(0.05)
            try:
                self._refresh()
                yield
                self._save()
            finally:
                _unlock(fd)
        finally:
            os.close(fd)

    def _save(self) -> None:
        if not self.path:
            return
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.path)
        self._seen = self._stamp()

    def list_collections(self) -> list[str]:
        self._refresh()
        return sorted(self._data)

    def count(self, collection: str) -> int:
        self._refresh()
        return len(self._data.get(collection, {}).get("points", {}))

    def _ensure(self, collection: str, dim: int) -> None:
        col = self._data.setdefault(collection, {"dim": dim, "points": {}})
        if col["dim"] != dim:
            raise _dim_error(collection, col["dim"], dim)

    def ensure_collection(self, collection: str, dim: int) -> None:
        self._refresh()
        if collection in self._data:
            self._ensure(collection, dim)
            return
        with self._writing():
            self._ensure(collection, dim)

    def upsert(self, collection: str, points: list[Point]) -> None:
        if not points:
            return
        with self._writing():
            self._ensure(collection, len(points[0].vector))
            col = self._data[collection]
            for p in points:
                if len(p.vector) != col["dim"]:
                    raise _dim_error(collection, col["dim"], len(p.vector))
                col["points"][p.id] = {"vector": [round(x, 6) for x in p.vector], "payload": p.payload}

    def search(self, collection: str, vector: list[float], k: int, where: Where | None = None) -> list[Hit]:
        self._refresh()
        col = self._data.get(collection)
        if not col:
            return []
        if len(vector) != col["dim"]:
            raise _dim_error(collection, col["dim"], len(vector))
        qn = math.sqrt(sum(x * x for x in vector)) or 1.0
        scored = []
        for pid, p in col["points"].items():
            if not _matches(p["payload"], where):
                continue
            v = p["vector"]
            vn = math.sqrt(sum(x * x for x in v)) or 1.0
            scored.append(Hit(pid, sum(a * b for a, b in zip(vector, v)) / (qn * vn), p["payload"]))
        scored.sort(key=lambda h: (-h.score, h.id))
        return scored[:k]

    def scroll(self, collection: str, where: Where | None = None) -> list[Record]:
        self._refresh()
        pts = self._data.get(collection, {}).get("points", {})
        return [Record(pid, p["payload"]) for pid, p in pts.items() if _matches(p["payload"], where)]

    def delete(self, collection: str, ids: list[str]) -> None:
        with self._writing():
            pts = self._data.get(collection, {}).get("points", {})
            for pid in ids:
                pts.pop(pid, None)

    def update_payload(self, collection: str, ids: list[str], payload: dict[str, Any]) -> None:
        with self._writing():
            pts = self._data.get(collection, {}).get("points", {})
            for pid in ids:
                if pid in pts:
                    pts[pid]["payload"] = {**pts[pid]["payload"], **payload}


class QdrantStore:
    """Qdrant over its REST API. The optional key is sent as the ``api-key`` header and never logged."""

    def __init__(self, url: str, api_key: str = "", transport: Transport = request_json) -> None:
        self.url = url.rstrip("/")
        self._headers = {"api-key": api_key} if api_key else {}
        self._send = transport

    def _call(self, method: str, path: str, body: dict | None = None, *, ok: tuple[int, ...] = (200,)) -> Any:
        status, data = self._send(method, f"{self.url}{path}", body, dict(self._headers), 60.0)
        if status not in ok:
            info = data.get("status") if isinstance(data, dict) else None
            detail = clean_cut(str(info.get("error", "")), 160) if isinstance(info, dict) else ""
            raise VectorError(f"Qdrant answered {status} for {method} {path.split('?')[0]}"
                              + (f": {detail}" if detail else ""))
        return data

    @staticmethod
    def _filter(where: Where | None) -> dict | None:
        if not where:
            return None
        return {"must": [{"key": k, "match": {"value": v}} for k, v in where.items()]}

    def list_collections(self) -> list[str]:
        data = self._call("GET", "/collections")
        return sorted(c["name"] for c in data["result"]["collections"])

    def count(self, collection: str) -> int:
        status, data = self._send("POST", f"{self.url}/collections/{collection}/points/count",
                                  {"exact": True}, dict(self._headers), 60.0)
        if status == 404:
            return 0
        if status != 200:
            raise VectorError(f"Qdrant answered {status} counting {collection!r}")
        return int(data["result"]["count"])

    def ensure_collection(self, collection: str, dim: int) -> None:
        status, data = self._send("GET", f"{self.url}/collections/{collection}", None, dict(self._headers), 30.0)
        if status == 200:
            vectors = data["result"]["config"]["params"]["vectors"]
            have = vectors.get("size") if isinstance(vectors, dict) else None
            if have is not None and have != dim:
                raise _dim_error(collection, int(have), dim)
            return
        if status != 404:
            raise VectorError(f"Qdrant answered {status} looking for collection {collection!r}")
        self._call("PUT", f"/collections/{collection}", {"vectors": {"size": dim, "distance": "Cosine"}})

    def upsert(self, collection: str, points: list[Point]) -> None:
        if not points:
            return
        self.ensure_collection(collection, len(points[0].vector))
        self._call("PUT", f"/collections/{collection}/points?wait=true",
                   {"points": [{"id": p.id, "vector": p.vector, "payload": p.payload} for p in points]})

    def search(self, collection: str, vector: list[float], k: int, where: Where | None = None) -> list[Hit]:
        body: dict[str, Any] = {"vector": vector, "limit": k, "with_payload": True}
        flt = self._filter(where)
        if flt:
            body["filter"] = flt
        status, data = self._send("POST", f"{self.url}/collections/{collection}/points/search",
                                  body, dict(self._headers), 60.0)
        if status == 404:
            return []
        if status != 200:
            raise VectorError(f"Qdrant answered {status} searching {collection!r}")
        return [Hit(str(r["id"]), float(r["score"]), r.get("payload") or {}) for r in data["result"]]

    def scroll(self, collection: str, where: Where | None = None) -> list[Record]:
        out: list[Record] = []
        offset: Any = None
        while True:
            body: dict[str, Any] = {"limit": SCROLL_PAGE, "with_payload": True, "with_vector": False}
            flt = self._filter(where)
            if flt:
                body["filter"] = flt
            if offset is not None:
                body["offset"] = offset
            status, data = self._send("POST", f"{self.url}/collections/{collection}/points/scroll",
                                      body, dict(self._headers), 60.0)
            if status == 404:
                return out
            if status != 200:
                raise VectorError(f"Qdrant answered {status} reading {collection!r}")
            result = data["result"]
            out.extend(Record(str(p["id"]), p.get("payload") or {}) for p in result["points"])
            offset = result.get("next_page_offset")
            if offset is None:
                return out

    def delete(self, collection: str, ids: list[str]) -> None:
        if ids:
            self._call("POST", f"/collections/{collection}/points/delete?wait=true", {"points": ids})

    def update_payload(self, collection: str, ids: list[str], payload: dict[str, Any]) -> None:
        if ids:
            self._call("POST", f"/collections/{collection}/points/payload?wait=true",
                       {"payload": payload, "points": ids})


def open_store(cfg: Config, transport: Transport = request_json) -> VectorStore:
    """The store named by ``cfg.vector_backend`` (``memory`` persists to ``<data_dir>/vectors.json``)."""
    if cfg.vector_backend == "qdrant":
        return QdrantStore(cfg.qdrant_url, cfg.qdrant_api_key, transport)
    return MemoryStore(cfg.data_dir / "vectors.json")


def batched(items: Iterable[Any], size: int) -> Iterable[list[Any]]:
    """Yield lists of at most ``size`` items."""
    batch: list[Any] = []
    for item in items:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch
