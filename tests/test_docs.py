"""Document ingest: folder and Paperless sources, and the guards around deleting."""
import unittest
from pathlib import Path

from helpers import FAKE_KEY, SeededCase, TempDirCase, fake_github_token, make_ctx  # sets up sys.path first

from memory import doc_ingest
from memory.errors import ConfigError, GuardError, SourceError
from memory.doc_ingest import FolderSource, PaperlessSource


def write_docs(folder: Path, count: int, prefix: str = "note", body: str = "Some text about topic") -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (folder / f"{prefix}{i:02d}.txt").write_text(f"{prefix} {i}\n\n{body} number {i}.", encoding="utf-8")


class FolderIngestTests(SeededCase):
    def source(self):
        return FolderSource(self.ctx.cfg.docs_dir)

    def test_rerun_embeds_nothing(self):
        result = doc_ingest.run(self.ctx, self.source())
        self.assertEqual((result["embedded"], result["unchanged"], result["status"]), (0, 6, "ok"))

    def test_edited_document_embeds_alone_and_stale_chunks_go(self):
        path = self.ctx.cfg.docs_dir / "compost-rules.txt"
        path.write_text("\n\n".join(f"Rule {i}. " + "compost " * 150 for i in range(6)), encoding="utf-8")
        first = doc_ingest.run(self.ctx, self.source())
        self.assertEqual((first["embedded"], first["unchanged"]), (1, 5))
        path.write_text("Compost rules, short version.", encoding="utf-8")
        second = doc_ingest.run(self.ctx, self.source())
        self.assertGreater(second["stale_removed"], 2)
        chunks = [r for r in self.ctx.store.scroll("documents") if r.payload["doc_key"] == "doc:folder:compost-rules"]
        self.assertEqual(len(chunks), 1)

    def test_dry_run_writes_nothing(self):
        (self.ctx.cfg.docs_dir / "new-doc.txt").write_text("A brand new document about welding.", encoding="utf-8")
        before = self.ctx.store.count("documents")
        result = doc_ingest.run(self.ctx, self.source(), dry_run=True)
        self.assertEqual((result["would_embed"], result["would_delete"], result["dry_run"]), (1, 0, True))
        self.assertEqual(self.ctx.store.count("documents"), before)

    def test_a_title_cut_from_the_first_line_is_redacted_before_the_cut(self):
        token = fake_github_token()
        (self.ctx.cfg.docs_dir / "deploy.txt").write_text("d" * 109 + " " + token + "\n\nBody.", encoding="utf-8")
        (doc,) = [d for d in FolderSource(self.ctx.cfg.docs_dir).documents() if d.doc_id == "deploy"]
        self.assertNotIn(token[:10], doc.title)
        self.assertLessEqual(len(doc.title), 120)

    def test_unreadable_and_oversized_files_are_skipped_counted_and_degrade_the_run(self):
        folder = self.ctx.cfg.docs_dir
        (folder / "latin1.txt").write_bytes(b"caf\xe9 " * 100)
        (folder / "huge.txt").write_text("big " * 2000, encoding="utf-8")
        (folder / "fine.txt").write_text("A fine new document about hinges.", encoding="utf-8")
        result = doc_ingest.run(self.ctx, FolderSource(folder, max_bytes=4000))
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["errors"], 2)
        self.assertTrue(any("latin1.txt: not UTF-8" in k for k in result["error_keys"]))
        self.assertTrue(any("huge.txt" in k and "limit" in k for k in result["error_keys"]))
        self.assertEqual(result["embedded"], 1)
        self.assertNotIn("caf", " ".join(result["error_keys"]))

    def test_a_stored_document_that_becomes_unreadable_is_kept_not_deleted(self):
        path = self.ctx.cfg.docs_dir / "compost-rules.txt"
        before = self.ctx.store.count("documents")
        path.write_bytes(b"caf\xe9 " * 100)
        result = doc_ingest.run(self.ctx, self.source())
        self.assertEqual((result["deleted"], result["status"]), (0, "degraded"))
        self.assertEqual(self.ctx.store.count("documents"), before)

    def test_missing_folder_is_a_clear_error(self):
        with self.assertRaises(SourceError):
            doc_ingest.run(self.ctx, FolderSource(self.tmp / "nowhere"))

    def test_source_choice_and_default_folder(self):
        self.assertIsInstance(doc_ingest.get_source(self.ctx.cfg, "folder"), FolderSource)
        with self.assertRaises(ConfigError):
            doc_ingest.get_source(self.ctx.cfg, "paperless")  # no URL or token in this config


class DeleteGuardTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.ctx = make_ctx(self.tmp / "data")
        self.addCleanup(self.ctx.close)
        self.src = self.tmp / "src"
        write_docs(self.src, 20)
        doc_ingest.run(self.ctx, FolderSource(self.src))
        self.assertEqual(self.ctx.store.count("documents"), 20)

    def remove_docs(self, how_many: int) -> None:
        for p in sorted(self.src.iterdir())[:how_many]:
            p.unlink()

    def run_ingest(self, **kw):
        return doc_ingest.run(self.ctx, FolderSource(self.src), **kw)

    def test_a_few_removals_pass_the_default_limit(self):
        self.remove_docs(3)
        result = self.run_ingest()
        self.assertEqual(result["deleted"], 3)
        self.assertEqual(self.ctx.store.count("documents"), 17)

    def test_ten_removals_are_allowed(self):
        self.remove_docs(10)
        self.assertEqual(self.run_ingest()["deleted"], 10)
        self.assertEqual(self.ctx.store.count("documents"), 10)

    def test_eleven_removals_are_refused(self):
        self.remove_docs(11)
        with self.assertRaises(GuardError) as cm:
            self.run_ingest()
        self.assertIn("--max-deletes 10", str(cm.exception))
        self.assertEqual(self.ctx.store.count("documents"), 20)

    def test_mass_delete_is_refused_before_any_write(self):
        self.remove_docs(15)
        before = {r.id for r in self.ctx.store.scroll("documents")}
        with self.assertRaises(GuardError) as cm:
            self.run_ingest()
        self.assertIn("--allow-mass-delete 15", str(cm.exception))
        self.assertIn("Nothing was changed", str(cm.exception))
        self.assertEqual({r.id for r in self.ctx.store.scroll("documents")}, before)

    def test_refusal_also_blocks_new_documents_so_nothing_is_half_done(self):
        self.remove_docs(15)
        write_docs(self.src, 2, prefix="fresh")
        with self.assertRaises(GuardError):
            self.run_ingest()
        keys = {r.payload["doc_key"] for r in self.ctx.store.scroll("documents")}
        self.assertFalse(any("fresh" in k for k in keys))

    def test_allow_mass_delete_must_match_exactly(self):
        self.remove_docs(15)
        for wrong in (14, 16, 0, 20):
            with self.subTest(wrong):
                with self.assertRaises(GuardError):
                    self.run_ingest(allow_mass_delete=wrong)
        self.assertEqual(self.ctx.store.count("documents"), 20)
        self.assertEqual(self.run_ingest(allow_mass_delete=15)["deleted"], 15)
        self.assertEqual(self.ctx.store.count("documents"), 5)

    def test_an_empty_source_trips_the_guard_even_under_the_limit(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        with self.assertRaises(GuardError) as cm:
            doc_ingest.run(self.ctx, FolderSource(empty), max_deletes=100)
        self.assertIn("no documents at all", str(cm.exception))
        self.assertEqual(self.ctx.store.count("documents"), 20)

    def test_truncating_every_file_is_refused(self):
        for p in self.src.iterdir():
            p.write_text("", encoding="utf-8")
        with self.assertRaises(GuardError) as cm:
            self.run_ingest(max_deletes=100)
        self.assertIn("none with any text", str(cm.exception))
        self.assertEqual(self.ctx.store.count("documents"), 20)

    def test_emptied_documents_count_toward_max_deletes(self):
        for p in sorted(self.src.iterdir())[:11]:
            p.write_text("", encoding="utf-8")
        with self.assertRaises(GuardError) as cm:
            self.run_ingest()
        self.assertIn("--allow-mass-delete 11", str(cm.exception))
        self.assertEqual(self.ctx.store.count("documents"), 20)
        self.remove_docs(0)
        result = self.run_ingest(allow_mass_delete=11)
        self.assertEqual(result["stale_removed"], 11)
        self.assertEqual(self.ctx.store.count("documents"), 9)

    def test_a_raised_limit_works(self):
        self.remove_docs(15)
        self.assertEqual(self.run_ingest(max_deletes=15)["deleted"], 15)

    def test_dry_run_reports_would_delete_and_still_enforces_the_guard(self):
        self.remove_docs(4)
        self.assertEqual(self.run_ingest(dry_run=True)["would_delete"], 4)
        self.assertEqual(self.ctx.store.count("documents"), 20)
        self.remove_docs(12)
        with self.assertRaises(GuardError):
            self.run_ingest(dry_run=True)

    def test_max_chunks_truncates_and_degrades(self):
        (self.tmp / "big").mkdir(exist_ok=True)
        (self.tmp / "big" / "huge.txt").write_text("\n\n".join("word " * 120 for _ in range(40)), encoding="utf-8")
        ctx = make_ctx(self.tmp / "data2")
        self.addCleanup(ctx.close)
        result = doc_ingest.run(ctx, FolderSource(self.tmp / "big"), max_chunks=4)
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(ctx.store.count("documents"), 4)


class FakePaperless:
    """Serves pages of documents and records every request."""

    def __init__(self, total=5, per_page=2, base="http://paperless.example.com", next_host=None):
        self.total, self.per_page, self.base, self.next_host = total, per_page, base, next_host or base
        self.requests = []
        self.docs = [{"id": i, "title": f"Invoice {i}", "content": f"Invoice text number {i} for the garden shed.",
                      "tags": [3, 1], "correspondent": 7, "document_type": 2, "created": "2026-11-0%dT00:00:00Z" % (i % 9 + 1)}
                     for i in range(1, total + 1)]

    def __call__(self, method, url, body, headers, timeout):
        self.requests.append((method, url, dict(headers)))
        page = int(url.split("page=")[1].split("&")[0])
        chunk = self.docs[(page - 1) * self.per_page: page * self.per_page]
        more = page * self.per_page < self.total
        nxt = f"{self.next_host}/api/documents/?page={page + 1}&page_size=100" if more else None
        return 200, {"count": self.total, "next": nxt, "results": chunk}


class PaperlessTests(TempDirCase):
    def make(self, fake):
        return PaperlessSource("http://paperless.example.com/", FAKE_KEY, fake)

    def test_pages_are_followed_and_token_header_is_sent(self):
        fake = FakePaperless()
        docs = list(self.make(fake).documents())
        self.assertEqual([d.doc_id for d in docs], ["1", "2", "3", "4", "5"])
        self.assertEqual(len(fake.requests), 3)
        for method, url, headers in fake.requests:
            self.assertEqual((method, headers), ("GET", {"Authorization": f"Token {FAKE_KEY}"}))
            self.assertTrue(url.startswith("http://paperless.example.com/api/documents/"))

    def test_metadata_comes_through_sorted(self):
        doc = next(iter(self.make(FakePaperless()).documents()))
        self.assertEqual(doc.meta["tags"], ["1", "3"])
        self.assertEqual(doc.meta["created"], "2026-11-02")

    def test_a_next_link_to_another_host_is_refused_and_the_token_never_goes_there(self):
        fake = FakePaperless(next_host="http://elsewhere.example.net")
        with self.assertRaises(SourceError) as cm:
            list(self.make(fake).documents())
        self.assertIn("another host", str(cm.exception))
        self.assertEqual(len(fake.requests), 1)

    def test_a_different_scheme_counts_as_another_host(self):
        with self.assertRaises(SourceError):
            list(self.make(FakePaperless(next_host="https://paperless.example.com")).documents())

    def test_bad_status_and_odd_answers_are_clear_errors(self):
        for answer in ((403, {"detail": "no"}), (200, {"nope": 1}), (200, [])):
            with self.subTest(answer):
                src = PaperlessSource("http://paperless.example.com", FAKE_KEY, lambda *a, _a=answer: _a)
                with self.assertRaises(SourceError):
                    list(src.documents())

    def test_endless_paging_is_stopped(self):
        endless = lambda m, url, b, h, t: (200, {"results": [], "next": "http://paperless.example.com/api/documents/?page=2"})  # noqa: E731
        with self.assertRaises(SourceError) as cm:
            list(PaperlessSource("http://paperless.example.com", FAKE_KEY, endless).documents())
        self.assertIn("too many pages", str(cm.exception))

    def test_missing_url_or_token(self):
        with self.assertRaises(ConfigError):
            PaperlessSource("", FAKE_KEY)
        with self.assertRaises(ConfigError):
            PaperlessSource("http://paperless.example.com", "")

    def test_ingest_then_metadata_only_change_embeds_nothing(self):
        ctx = make_ctx(self.tmp)
        self.addCleanup(ctx.close)
        fake = FakePaperless(total=3)
        first = doc_ingest.run(ctx, self.make(fake))
        self.assertEqual((first["embedded"], first["documents"]), (3, 3))
        fake.docs[0]["tags"] = [9]
        fake.docs[0]["title"] = "Renamed invoice"
        second = doc_ingest.run(ctx, self.make(fake))
        self.assertEqual((second["embedded"], second["meta_updated"], second["unchanged"]), (0, 1, 2))
        rec = [r for r in ctx.store.scroll("documents") if r.payload["doc_key"] == "doc:paperless:1"][0]
        self.assertEqual((rec.payload["title"], rec.payload["tags"]), ("Renamed invoice", ["9"]))

    def test_paperless_listing_ids_without_content_is_refused(self):
        ctx = make_ctx(self.tmp)
        self.addCleanup(ctx.close)
        fake = FakePaperless(total=4)
        doc_ingest.run(ctx, self.make(fake))
        self.assertEqual(ctx.store.count("documents"), 4)
        for d in fake.docs:
            d["content"] = ""
        with self.assertRaises(GuardError) as cm:
            doc_ingest.run(ctx, self.make(fake))
        self.assertIn("none with any text", str(cm.exception))
        self.assertEqual(ctx.store.count("documents"), 4)
        del fake.docs[1:]
        fake.total = 1
        fake.docs[0]["content"] = None
        with self.assertRaises(GuardError):
            doc_ingest.run(ctx, self.make(fake))

    def test_documents_from_two_sources_do_not_collide(self):
        ctx = make_ctx(self.tmp)
        self.addCleanup(ctx.close)
        folder = self.tmp / "f"
        write_docs(folder, 2)
        doc_ingest.run(ctx, FolderSource(folder))
        doc_ingest.run(ctx, self.make(FakePaperless(total=2)))
        self.assertEqual(ctx.store.count("documents"), 4)
        self.assertEqual(doc_ingest.run(ctx, FolderSource(folder))["deleted"], 0)


if __name__ == "__main__":
    unittest.main()
