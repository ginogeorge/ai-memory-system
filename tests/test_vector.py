"""Vector stores (in-memory and Qdrant over a fake transport) and the change-only sync engine."""
import unittest

from helpers import FAKE_KEY, TempDirCase, fake_github_token, fake_password_line  # sets up sys.path first

from memory import syncer
from memory.embed import HashEmbedder
from memory.errors import GuardError, VectorError
from memory.vector import MemoryStore, Point, QdrantStore, point_id


def pt(key, vec, **payload):
    return Point(point_id(key), vec, {"source": "t", **payload})


class MemoryStoreTests(TempDirCase):
    def test_point_ids_are_stable_uuids(self):
        self.assertEqual(point_id("a#0"), point_id("a#0"))
        self.assertNotEqual(point_id("a#0"), point_id("a#1"))
        self.assertRegex(point_id("a#0"), r"^[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-")

    def test_upsert_search_scroll_delete(self):
        s = MemoryStore()
        s.upsert("c", [pt("a", [1.0, 0.0], project="x"), pt("b", [0.0, 1.0], project="y")])
        self.assertEqual(s.count("c"), 2)
        self.assertEqual(s.search("c", [1.0, 0.1], 1)[0].id, point_id("a"))
        self.assertEqual([r.id for r in s.scroll("c", {"project": "y"})], [point_id("b")])
        s.delete("c", [point_id("a")])
        self.assertEqual(s.count("c"), 1)

    def test_search_in_a_missing_collection_is_empty_and_creates_nothing(self):
        s = MemoryStore()
        self.assertEqual(s.search("nothing", [1.0], 3), [])
        self.assertEqual(s.list_collections(), [])

    def test_collections_appear_only_when_there_is_data(self):
        s = MemoryStore()
        s.upsert("c", [])
        self.assertEqual(s.list_collections(), [])
        s.upsert("c", [pt("a", [1.0])])
        self.assertEqual(s.list_collections(), ["c"])

    def test_dimension_mismatch_is_a_clear_error(self):
        s = MemoryStore()
        s.upsert("c", [pt("a", [1.0, 0.0])])
        with self.assertRaises(VectorError) as cm:
            s.upsert("c", [pt("b", [1.0, 0.0, 0.0])])
        self.assertIn("2-dimension", str(cm.exception))
        with self.assertRaises(VectorError):
            s.search("c", [1.0, 0.0, 0.0], 1)

    def test_update_payload_keeps_the_vector(self):
        s = MemoryStore()
        s.upsert("c", [pt("a", [1.0, 0.0], title="old")])
        s.update_payload("c", [point_id("a")], {"title": "new"})
        self.assertEqual(s.scroll("c")[0].payload["title"], "new")
        self.assertEqual(s.search("c", [1.0, 0.0], 1)[0].payload["title"], "new")

    def test_json_persistence_round_trip(self):
        path = self.tmp / "v" / "vectors.json"
        MemoryStore(path).upsert("c", [pt("a", [0.5, 0.5], title="kept")])
        again = MemoryStore(path)
        self.assertEqual(again.scroll("c")[0].payload["title"], "kept")
        self.assertEqual(again.count("c"), 1)


class FakeQdrant:
    """Just enough of the Qdrant REST API to check the requests the store sends."""

    def __init__(self, dim=2):
        self.calls, self.collections, self.points, self.dim = [], {}, {}, dim

    def __call__(self, method, url, body, headers, timeout):
        self.calls.append((method, url.split("6333")[-1], body, headers))
        path = url.split("6333")[-1]
        if path == "/collections" and method == "GET":
            return 200, {"result": {"collections": [{"name": n} for n in self.collections]}}
        parts = path.split("?")[0].strip("/").split("/")
        name = parts[1] if len(parts) > 1 else ""
        if len(parts) == 2 and method == "GET":
            return (200, {"result": {"config": {"params": {"vectors": {"size": self.collections[name]}}}}}) \
                if name in self.collections else (404, {"status": {"error": "Not found"}})
        if len(parts) == 2 and method == "PUT":
            self.collections[name] = body["vectors"]["size"]
            return 200, {"result": True}
        if name not in self.collections:
            return 404, {"status": {"error": "Not found"}}
        op = parts[-1]
        pts = self.points.setdefault(name, {})
        if op == "points":
            for p in body["points"]:
                pts[p["id"]] = p
            return 200, {"result": {"status": "completed"}}
        if op == "scroll":
            want = {m["key"]: m["match"]["value"] for m in (body.get("filter") or {}).get("must", [])}
            sel = [p for p in pts.values() if all(p["payload"].get(k) == v for k, v in want.items())]
            start = int(body.get("offset") or 0)
            page = sel[start:start + body["limit"]]
            nxt = start + body["limit"] if start + body["limit"] < len(sel) else None
            return 200, {"result": {"points": [{"id": p["id"], "payload": p["payload"]} for p in page], "next_page_offset": nxt}}
        if op == "search":
            return 200, {"result": [{"id": p["id"], "score": 0.9, "payload": p["payload"]} for p in list(pts.values())[:body["limit"]]]}
        if op == "delete":
            for i in body["points"]:
                pts.pop(i, None)
            return 200, {"result": True}
        if op == "payload":
            for i in body["points"]:
                pts[i]["payload"].update(body["payload"])
            return 200, {"result": True}
        if op == "count":
            return 200, {"result": {"count": len(pts)}}
        return 400, {"status": {"error": "unknown"}}


class QdrantStoreTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeQdrant()
        self.store = QdrantStore("http://qdrant:6333/", FAKE_KEY, self.fake)

    def test_collection_is_created_at_first_upsert_not_before(self):
        self.assertEqual(self.store.list_collections(), [])
        self.assertEqual(self.fake.collections, {})
        self.store.upsert("docs", [pt("a", [1.0, 0.0])])
        self.assertEqual(self.fake.collections, {"docs": 2})
        put = [c for c in self.fake.calls if c[0] == "PUT" and c[1] == "/collections/docs"][0]
        self.assertEqual(put[2], {"vectors": {"size": 2, "distance": "Cosine"}})

    def test_api_key_header_is_sent(self):
        self.store.list_collections()
        self.assertEqual(self.fake.calls[0][3], {"api-key": FAKE_KEY})

    def test_no_key_means_no_header(self):
        fake = FakeQdrant()
        QdrantStore("http://qdrant:6333", "", fake).list_collections()
        self.assertEqual(fake.calls[0][3], {})

    def test_dimension_mismatch_is_detected_before_writing(self):
        self.store.upsert("docs", [pt("a", [1.0, 0.0])])
        with self.assertRaises(VectorError) as cm:
            self.store.upsert("docs", [pt("b", [1.0, 0.0, 0.0])])
        self.assertIn("2-dimension", str(cm.exception))
        self.assertEqual(len(self.fake.points["docs"]), 1)

    def test_scroll_follows_pages_and_filters(self):
        self.store.upsert("docs", [pt(f"k{i}", [1.0, 0.0], source="t" if i % 2 else "other") for i in range(600)])
        self.assertEqual(len(self.store.scroll("docs", {"source": "t"})), 300)

    def test_search_delete_update_count(self):
        self.store.upsert("docs", [pt("a", [1.0, 0.0], title="x")])
        self.assertEqual(self.store.search("docs", [1.0, 0.0], 3)[0].payload["title"], "x")
        self.store.update_payload("docs", [point_id("a")], {"title": "y"})
        self.assertEqual(self.store.scroll("docs")[0].payload["title"], "y")
        self.assertEqual(self.store.count("docs"), 1)
        self.store.delete("docs", [point_id("a")])
        self.assertEqual(self.store.count("docs"), 0)

    def test_missing_collection_reads_as_empty(self):
        self.assertEqual(self.store.search("none", [1.0, 0.0], 3), [])
        self.assertEqual(self.store.scroll("none"), [])
        self.assertEqual(self.store.count("none"), 0)

    def test_server_errors_do_not_leak_the_key(self):
        store = QdrantStore("http://qdrant:6333", FAKE_KEY, lambda *a: (500, {"status": {"error": "boom"}}))
        with self.assertRaises(VectorError) as cm:
            store.list_collections()
        self.assertIn("500", str(cm.exception))
        self.assertNotIn("fake-key", str(cm.exception))


class SharedFileTests(TempDirCase):
    """Two processes with the same vectors.json (a job and the MCP server) must not undo each other."""

    def test_a_second_writer_keeps_what_the_first_one_wrote(self):
        path = self.tmp / "vectors.json"
        server, job = MemoryStore(path), MemoryStore(path)  # both opened before either writes
        job.upsert("memory_files", [pt("file:a#0", [1.0, 0.0], source="project-sync")])
        server.upsert("memory_files", [pt("note:x#0", [0.0, 1.0], source="agent-note")])
        job.delete("memory_files", [point_id("nothing-here")])
        ids = {r.id for r in MemoryStore(path).scroll("memory_files")}
        self.assertEqual(ids, {point_id("file:a#0"), point_id("note:x#0")})
        self.assertEqual(server.count("memory_files"), 2)  # reads see the other writer too

    def test_a_held_lock_makes_a_writer_wait_and_then_give_up(self):
        import os
        from memory import vector
        path = self.tmp / "vectors.json"
        store = MemoryStore(path)
        store.LOCK_TIMEOUT = 0.3
        fd = os.open(path.with_name("vectors.json.lock"), os.O_CREAT | os.O_RDWR)
        self.addCleanup(os.close, fd)
        self.assertTrue(vector._try_lock(fd))
        with self.assertRaises(VectorError) as cm:
            store.upsert("c", [pt("a", [1.0])])
        self.assertIn("another process", str(cm.exception))
        vector._unlock(fd)
        store.upsert("c", [pt("a", [1.0])])
        self.assertEqual(MemoryStore(path).count("c"), 1)


class SyncerTests(unittest.TestCase):
    def setUp(self):
        self.store, self.emb = MemoryStore(), HashEmbedder()

    def run_sync(self, docs, **kw):
        return syncer.sync(self.store, "documents", "t", docs, self.emb, **kw)

    def test_first_run_embeds_second_run_embeds_nothing(self):
        docs = [syncer.Doc("d:1", "p", "One", "First document text."), syncer.Doc("d:2", "p", "Two", "Second text.")]
        self.assertEqual(self.run_sync(docs).docs_embedded, 2)
        again = self.run_sync(docs)
        self.assertEqual((again.docs_embedded, again.unchanged), (0, 2))

    def test_edited_text_re_embeds_and_removes_stale_chunks(self):
        long_text = "\n\n".join(f"Section {i}. " + "alpha " * 150 for i in range(6))
        self.run_sync([syncer.Doc("d:1", "p", "T", long_text)])
        before = self.store.count("documents")
        self.assertGreater(before, 2)
        stats = self.run_sync([syncer.Doc("d:1", "p", "T", "Now it is short.")])
        self.assertEqual(stats.docs_embedded, 1)
        self.assertEqual(self.store.count("documents"), 1)
        self.assertEqual(stats.stale_removed, before - 1)

    def test_metadata_only_change_updates_payload_without_embedding(self):
        class Boom:
            name, dim = "boom", 768

            def embed(self, texts):
                raise AssertionError("must not embed")

        self.run_sync([syncer.Doc("d:1", "p", "Old title", "Same text.", {"tags": ["a"]})])
        stats = syncer.sync(self.store, "documents", "t", [syncer.Doc("d:1", "p", "New title", "Same text.", {"tags": ["a", "b"]})], Boom())
        self.assertEqual((stats.meta_updated, stats.docs_embedded), (1, 0))
        rec = self.store.scroll("documents")[0]
        self.assertEqual((rec.payload["title"], rec.payload["tags"]), ("New title", ["a", "b"]))

    def test_payload_has_the_required_fields(self):
        self.run_sync([syncer.Doc("d:1", "proj", "Title", "Some text.")])
        p = self.store.scroll("documents")[0].payload
        for key in ("source", "project", "title", "text", "content_hash", "synced_at"):
            self.assertIn(key, p)

    def test_secrets_are_redacted_before_embedding_and_counted(self):
        stats = self.run_sync([syncer.Doc("d:1", "p", "Notes", "the " + fake_password_line() + " was here")])
        self.assertEqual(stats.redactions, 1)
        self.assertNotIn("correct-horse", self.store.scroll("documents")[0].payload["text"])

    def test_the_title_sent_to_the_embedder_is_redacted(self):
        seen: list[str] = []

        class Recording:
            name, dim = "rec", 768
            real = HashEmbedder()

            def embed(self, texts):
                seen.extend(texts)
                return self.real.embed(texts)

        token = fake_github_token()
        syncer.sync(self.store, "documents", "t", [syncer.Doc("d:1", "p", f"Deploy notes {token}", "Body text.")], Recording())
        self.assertTrue(seen)
        self.assertFalse(any(token in s for s in seen))
        self.assertIn("[REDACTED:api_token]", seen[0])

    def test_orphans_are_reported_not_deleted(self):
        self.run_sync([syncer.Doc("d:1", "p", "A", "text a"), syncer.Doc("d:2", "p", "B", "text b")])
        stats = self.run_sync([syncer.Doc("d:1", "p", "A", "text a")])
        self.assertEqual(stats.orphans, ["d:2"])
        self.assertEqual(self.store.count("documents"), 2)

    def test_one_failing_document_does_not_stop_the_rest(self):
        from memory.errors import EmbedError

        class Flaky:
            name, dim = "flaky", 768
            real = HashEmbedder()

            def embed(self, texts):
                if "bad" in texts[0]:
                    raise EmbedError("model down")
                return self.real.embed(texts)

        stats = syncer.sync(self.store, "documents", "t", [syncer.Doc("d:1", "p", "bad doc", "x"),
                                                           syncer.Doc("d:2", "p", "good doc", "y")], Flaky())
        self.assertEqual((stats.docs_embedded, len(stats.errors)), (1, 1))

    def test_emptying_every_document_is_refused(self):
        docs = [syncer.Doc(f"d:{i}", "p", f"T{i}", f"Text number {i}.") for i in range(4)]
        self.run_sync(docs)
        emptied = [syncer.Doc(d.key, d.project, d.title, "") for d in docs]
        with self.assertRaises(GuardError) as cm:
            self.run_sync(emptied)
        self.assertIn("none with any text", str(cm.exception))
        self.assertEqual(self.store.count("documents"), 4)
        self.assertEqual(self.run_sync(emptied, allow_mass_delete=4).stale_removed, 4)

    def test_documents_with_stale_chunks_count_toward_max_deletes(self):
        long_text = "\n\n".join(f"Part {i}. " + "beta " * 150 for i in range(3))
        docs = [syncer.Doc(f"d:{i}", "p", "T", long_text) for i in range(12)] + [syncer.Doc("keep", "p", "K", "kept")]
        self.run_sync(docs)
        shrunk = [syncer.Doc(f"d:{i}", "p", "T", f"short {i}") for i in range(11)] + docs[11:]
        before = self.store.count("documents")
        with self.assertRaises(GuardError) as cm:
            self.run_sync(shrunk)
        self.assertIn("--allow-mass-delete 11", str(cm.exception))
        self.assertEqual(self.store.count("documents"), before)
        self.run_sync(shrunk, max_deletes=11)
        self.assertLess(self.store.count("documents"), before)

    def test_removing_most_chunks_of_one_big_document_is_refused(self):
        big = "\n\n".join(f"Chapter {i}. " + "gamma " * 150 for i in range(80))
        self.run_sync([syncer.Doc("big", "p", "Big", big), syncer.Doc("small", "p", "S", "small")])
        stored = self.store.count("documents")
        self.assertGreater(stored, 60)
        with self.assertRaises(GuardError) as cm:
            self.run_sync([syncer.Doc("big", "p", "Big", "Only a line now."), syncer.Doc("small", "p", "S", "small")])
        self.assertIn("stored chunks", str(cm.exception))
        self.assertEqual(self.store.count("documents"), stored)

    def test_orphans_alone_do_not_trip_sync_because_sync_never_deletes_them(self):
        docs = [syncer.Doc(f"d:{i}", "p", "T", f"text {i}") for i in range(15)]
        self.run_sync(docs)
        stats = self.run_sync(docs[:2])
        self.assertEqual(len(stats.orphans), 13)
        self.assertEqual(self.store.count("documents"), 15)

    def test_truncation_is_reported(self):
        text = "\n\n".join("para " * 100 for _ in range(30))
        stats = syncer.sync(self.store, "documents", "t", [syncer.Doc("d:1", "p", "Big", text)], self.emb, max_chunks=3)
        self.assertEqual(stats.truncated, ["d:1"])
        self.assertEqual(self.store.count("documents"), 3)


if __name__ == "__main__":
    unittest.main()
