"""Config, chunking, embedders, cron expressions and the SQL helpers."""
import json
import os
import sqlite3
import unittest
from datetime import datetime
from unittest import mock

from helpers import TempDirCase, fake_api_key, fake_config_secrets, fake_voyage_key, make_ctx  # sets up sys.path first

from memory import chunk, cronexpr, db, embed
from memory.config import Config
from memory.errors import ConfigError, EmbedError, GuardError, NetworkError
from memory.httpjson import request_json


class ConfigTests(unittest.TestCase):
    def test_defaults_need_nothing(self):
        cfg = Config.from_env({})
        self.assertEqual(cfg.embedder, "hash")
        self.assertEqual(cfg.vector_backend, "memory")
        self.assertEqual(cfg.db.as_posix(), "data/memory.db")
        self.assertEqual(cfg.ollama_model, "nomic-embed-text")

    def test_qdrant_url_switches_backend(self):
        self.assertEqual(Config.from_env({"QDRANT_URL": "http://qdrant:6333/"}).vector_backend, "qdrant")
        self.assertEqual(Config.from_env({"QDRANT_URL": "http://qdrant:6333/"}).qdrant_url, "http://qdrant:6333")

    def test_bad_embedder_is_a_clear_error(self):
        with self.assertRaises(ConfigError) as cm:
            Config.from_env({"EMBEDDER": "magic"})
        self.assertIn("ollama, voyage, hash", str(cm.exception))

    def test_keys_never_appear_in_repr_or_describe(self):
        cfg = Config.from_env(fake_config_secrets())
        text = repr(cfg) + json.dumps(cfg.describe())
        self.assertNotIn("not-a-real-key", text)
        self.assertNotIn("also-fake-token", text)
        self.assertEqual(cfg.describe()["voyage_api_key"], "set")

    def test_for_dir_ignores_the_real_environment(self):
        cfg = Config.for_dir("somewhere")
        self.assertEqual(cfg.vector_backend, "memory")
        self.assertEqual(cfg.db.parent.name, "somewhere")


class _LocalServer:
    """A tiny HTTP server on 127.0.0.1 for the transport tests (no network leaves the machine)."""

    def __init__(self, handler):
        import http.server
        import threading
        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _handler(status=200, body=b"{}", headers=None, seen=None):
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            if seen is not None:
                seen.append(dict(self.headers))
            self.send_response(status)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return H


class HttpTests(unittest.TestCase):
    def serve(self, **kw):
        server = _LocalServer(_handler(**kw))
        self.addCleanup(server.close)
        return server

    def test_file_urls_are_refused(self):
        with self.assertRaises(ConfigError):
            request_json("GET", "file:///etc/passwd")

    def test_proxies_from_the_environment_are_ignored(self):
        import importlib
        import urllib.request
        from memory import httpjson
        # The default ProxyHandler (which reads HTTP_PROXY and friends) is replaced by one with no proxies.
        self.assertFalse([h for h in httpjson._OPENER.handlers
                          if isinstance(h, urllib.request.ProxyHandler) and getattr(h, "proxies", None)])
        server = self.serve(body=b'{"ok": 1}')
        dead = "http://127.0.0.1:9"  # nothing listens here: a request sent through it would fail
        env = {"HTTP_PROXY": dead, "http_proxy": dead, "HTTPS_PROXY": dead, "https_proxy": dead,
               "NO_PROXY": "", "no_proxy": ""}
        try:
            with mock.patch.dict(os.environ, env):
                fresh = importlib.reload(httpjson)
                self.assertEqual(fresh.request_json("GET", server.url + "/x"), (200, {"ok": 1}))
        finally:
            importlib.reload(httpjson)

    def test_urls_with_credentials_are_refused_and_never_echoed(self):
        from memory import httpjson
        secret = "pw" + "Zq81xx"
        for url in (f"http://alice9:{secret}@127.0.0.1:1/x", f"https://{secret}@example.invalid/x",
                    f"http://alice9:{secret}@[::1]:1/x"):
            with self.subTest(url.split("@")[1]):
                with self.assertRaises(ConfigError) as cm:
                    httpjson.request_json("GET", url)
                self.assertNotIn(secret, str(cm.exception))
                self.assertNotIn("alice9", str(cm.exception))

    def test_error_messages_name_the_host_not_the_userinfo(self):
        from memory import httpjson
        with self.assertRaises(NetworkError) as cm:
            httpjson.request_json("GET", "http://127.0.0.1:9/x", timeout=2)
        self.assertIn("127.0.0.1:9", str(cm.exception))

    def test_redirects_are_refused_and_the_error_names_only_the_status(self):
        secret = fake_api_key()
        for code in (301, 302, 307, 308):
            server = self.serve(status=code, headers={"Location": f"https://elsewhere.example.com/?k={secret}"})
            with self.subTest(code), self.assertRaises(NetworkError) as cm:
                request_json("GET", server.url + "/", headers={"Api-Key": secret})
            message = str(cm.exception)
            self.assertIn(f"HTTP {code}", message)
            self.assertNotIn(secret, message)
            self.assertNotIn("elsewhere", message)
            self.assertNotIn("Location", message)

    def test_credentials_are_not_sent_over_plain_http_to_a_remote_host(self):
        for name in ("Authorization", "api-key", "X-API-KEY"):
            with self.subTest(name), self.assertRaises(ConfigError) as cm:
                request_json("GET", "http://vectors.example.com:6333/collections", headers={name: "value"})
            self.assertNotIn("value", str(cm.exception))
        # no credential: plain http is fine (the request then fails to connect, which is a NetworkError)
        with self.assertRaises(NetworkError):
            request_json("GET", "http://127.0.0.1:9/x", timeout=2)

    def test_credentials_may_go_to_the_machine_itself_or_a_trusted_private_host(self):
        seen: list = []
        server = self.serve(body=b'{"ok": true}', seen=seen)
        self.assertEqual(request_json("GET", server.url + "/", headers={"api-key": "k"}), (200, {"ok": True}))
        self.assertEqual({k.lower(): v for k, v in seen[0].items()}.get("api-key"), "k")
        from memory.httpjson import check_credentials_transport
        import urllib.parse
        for url in ("http://localhost:1/", "http://[::1]:1/", "https://vectors.example.com/"):
            check_credentials_transport(urllib.parse.urlsplit(url), {"Authorization": "x"})
        with mock.patch.dict(os.environ, {"MEMORY_HTTP_TRUSTED_HOSTS": "qdrant, ollama"}):
            check_credentials_transport(urllib.parse.urlsplit("http://qdrant:6333/"), {"api-key": "x"})
            with self.assertRaises(ConfigError):
                check_credentials_transport(urllib.parse.urlsplit("http://qdrant.example.com/"), {"api-key": "x"})

    def test_the_response_size_is_capped(self):
        server = self.serve(body=b'{"a": "' + b"x" * 5000 + b'"}')
        with self.assertRaises(NetworkError) as cm:
            request_json("GET", server.url + "/", max_bytes=1000)
        self.assertIn("cap", str(cm.exception))
        self.assertEqual(request_json("GET", server.url + "/", max_bytes=10_000)[0], 200)
        with mock.patch.dict(os.environ, {"MEMORY_HTTP_MAX_MB": "0.001"}), self.assertRaises(NetworkError):
            request_json("GET", server.url + "/")
        with mock.patch.dict(os.environ, {"MEMORY_HTTP_MAX_MB": "lots"}), self.assertRaises(ConfigError):
            request_json("GET", server.url + "/")


class ChunkTests(unittest.TestCase):
    def test_empty_text_gives_no_chunks(self):
        self.assertEqual(chunk.chunk_text(""), [])
        self.assertEqual(chunk.chunk_text("  \n\n "), [])

    def test_short_text_is_one_chunk(self):
        self.assertEqual(chunk.chunk_text("One paragraph."), ["One paragraph."])

    def test_chunks_respect_size_and_overlap(self):
        text = "\n\n".join(f"Paragraph {i}. " + "word " * 60 for i in range(20))
        chunks = chunk.chunk_text(text, size=600, overlap=100)
        self.assertGreater(len(chunks), 3)
        self.assertTrue(all(len(c) <= 600 for c in chunks))
        # the end of one chunk reappears at the start of the next
        tail = chunks[0][-60:].split()[-3:]
        self.assertTrue(all(w in chunks[1][:200] for w in tail))

    def test_long_paragraph_is_split(self):
        chunks = chunk.chunk_text("A sentence here. " * 400, size=500, overlap=50)
        self.assertGreater(len(chunks), 5)
        self.assertTrue(all(len(c) <= 500 for c in chunks))

    def test_max_chunks_caps_and_reports(self):
        text = "\n\n".join("para " * 100 for _ in range(30))
        chunks, truncated = chunk.chunk_text_ex(text, size=400, overlap=50, max_chunks=5)
        self.assertEqual(len(chunks), 5)
        self.assertTrue(truncated)
        self.assertFalse(chunk.chunk_text_ex("short", max_chunks=5)[1])

    def test_bad_sizes_are_rejected(self):
        with self.assertRaises(ValueError):
            chunk.chunk_text("x", size=100, overlap=100)

    def test_a_word_with_no_spaces_is_still_cut(self):
        chunks = chunk.chunk_text("x" * 5000, size=1200, overlap=150)
        self.assertTrue(all(len(c) <= 1200 for c in chunks))


class EmbedTests(unittest.TestCase):
    def setUp(self):
        self.h = embed.HashEmbedder()

    def test_dimension_and_normalisation(self):
        vec = self.h.embed(["a loaf of sourdough bread"])[0]
        self.assertEqual(len(vec), 768)
        self.assertAlmostEqual(sum(x * x for x in vec), 1.0, places=6)

    def test_deterministic(self):
        self.assertEqual(self.h.embed(["same text"]), self.h.embed(["same text"]))

    def test_similar_text_is_closer_than_unrelated_text(self):
        a, b, c = self.h.embed(["brake pads are worn out", "worn brake pads need replacing", "garden compost bins"])
        dot = lambda x, y: sum(p * q for p, q in zip(x, y))  # noqa: E731
        self.assertGreater(dot(a, b), dot(a, c) + 0.1)

    def test_empty_text_gives_a_valid_unit_vector(self):
        vec = self.h.embed([""])[0]
        self.assertAlmostEqual(sum(x * x for x in vec), 1.0)

    def test_ollama_embedder_posts_to_api_embed(self):
        seen = {}

        def transport(method, url, body, headers, timeout):
            seen.update(method=method, url=url, body=body)
            return 200, {"embeddings": [[0.1, 0.2, 0.3], [0.3, 0.2, 0.1]]}

        e = embed.OllamaEmbedder("http://ollama:11434/", "nomic-embed-text", transport)
        out = e.embed(["a", "b"])
        self.assertEqual(seen["url"], "http://ollama:11434/api/embed")
        self.assertEqual(seen["body"], {"model": "nomic-embed-text", "input": ["a", "b"]})
        self.assertEqual((len(out), e.dim), (2, 3))

    def test_ollama_failure_is_a_clear_error(self):
        e = embed.OllamaEmbedder("http://ollama:11434", "missing-model", lambda *a: (404, {"error": "x"}))
        with self.assertRaises(EmbedError) as cm:
            e.embed(["a"])
        self.assertIn("pulled", str(cm.exception))

    def test_voyage_sends_the_key_only_as_a_header_and_never_in_errors(self):
        key = fake_voyage_key()
        seen = {}

        def transport(method, url, body, headers, timeout):
            seen.update(headers=headers, body=body)
            return 401, {"detail": "bad key"}

        e = embed.VoyageEmbedder(key, "voyage-3", transport)
        with self.assertRaises(EmbedError) as cm:
            e.embed(["a"])
        self.assertEqual(seen["headers"], {"Authorization": f"Bearer {key}"})
        self.assertNotIn(key, json.dumps(seen["body"]))
        self.assertNotIn(key, str(cm.exception))

    def test_voyage_without_a_key_is_a_config_error(self):
        with self.assertRaises(ConfigError):
            embed.VoyageEmbedder("", "voyage-3")

    def test_get_embedder_picks_by_setting(self):
        self.assertIsInstance(embed.get_embedder(Config.from_env({"EMBEDDER": "hash"})), embed.HashEmbedder)
        self.assertIsInstance(embed.get_embedder(Config.from_env({"EMBEDDER": "ollama"})), embed.OllamaEmbedder)


class CronTests(unittest.TestCase):
    def test_star_and_numbers(self):
        c = cronexpr.parse("30 22 * * *")
        self.assertTrue(c.matches(datetime(2026, 12, 14, 22, 30)))
        self.assertFalse(c.matches(datetime(2026, 12, 14, 22, 31)))

    def test_list_range_and_step(self):
        c = cronexpr.parse("0,30 9-17/2 * * *")
        self.assertEqual(sorted(c.hours), [9, 11, 13, 15, 17])
        self.assertEqual(sorted(c.minutes), [0, 30])
        self.assertEqual(len(cronexpr.parse("*/15 * * * *").minutes), 4)

    def test_sunday_is_zero_or_seven(self):
        self.assertEqual(cronexpr.parse("0 0 * * 7").weekdays, cronexpr.parse("0 0 * * 0").weekdays)
        self.assertTrue(cronexpr.parse("0 0 * * 0").matches(datetime(2026, 12, 13, 0, 0)))  # a Sunday

    def test_previous_fire_same_day_and_yesterday(self):
        self.assertEqual(cronexpr.previous_fire("30 22 * * *", datetime(2026, 12, 15, 4, 0)), datetime(2026, 12, 14, 22, 30))
        self.assertEqual(cronexpr.previous_fire("30 22 * * *", datetime(2026, 12, 14, 23, 0)), datetime(2026, 12, 14, 22, 30))

    def test_previous_fire_at_the_exact_minute_counts(self):
        self.assertEqual(cronexpr.previous_fire("0 * * * *", datetime(2026, 12, 15, 4, 0, 30)), datetime(2026, 12, 15, 4, 0))

    def test_previous_fire_monthly_crosses_month_boundary(self):
        self.assertEqual(cronexpr.previous_fire("0 6 1 * *", datetime(2026, 12, 15, 4, 0)), datetime(2026, 12, 1, 6, 0))
        self.assertEqual(cronexpr.previous_fire("0 6 1 * *", datetime(2026, 12, 1, 5, 59)), datetime(2026, 11, 1, 6, 0))

    def test_day_of_month_or_day_of_week_when_both_are_set(self):
        c = cronexpr.parse("0 0 1 * 1")  # the 1st OR a Monday
        self.assertTrue(c.matches(datetime(2026, 12, 14, 0, 0)))   # a Monday, not the 1st
        self.assertTrue(c.matches(datetime(2026, 12, 1, 0, 0)))    # the 1st (a Tuesday)
        self.assertFalse(c.matches(datetime(2026, 12, 15, 0, 0)))

    def test_next_fire(self):
        self.assertEqual(cronexpr.next_fire("0 2 * * *", datetime(2026, 12, 14, 4, 0)), datetime(2026, 12, 15, 2, 0))

    def test_invalid_expressions(self):
        for bad in ("", "* * * *", "60 * * * *", "* 24 * * *", "*/0 * * * *", "a * * * *", "5-1 * * * *",
                    "1,,2 * * * *", "* * 32 * *", "* * * 13 *", "* * * * 8"):
            with self.subTest(bad):
                with self.assertRaises(cronexpr.CronError):
                    cronexpr.parse(bad)

    def test_impossible_date_never_fires(self):
        with self.assertRaises(cronexpr.CronError):
            cronexpr.previous_fire("0 0 30 2 *", datetime(2026, 12, 14))


class DbTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.ctx = make_ctx(self.tmp)
        self.addCleanup(self.ctx.close)
        self.conn = self.ctx.conn
        db.new_project(self.conn, "bakery")

    def test_new_project_creates_four_tables_and_a_registry_row(self):
        names = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"bakery_decisions", "bakery_tasks", "bakery_metrics", "bakery_runs"} <= names)
        self.assertEqual(db.list_projects(self.conn), ["bakery"])
        self.assertFalse(db.new_project(self.conn, "bakery"))  # second time: nothing new

    def test_slug_rule_rejects_unsafe_names(self):
        for bad in ('bakery"; DROP TABLE x;--', "Bakery", "1bakery", "a", "x" * 40, "bake ry", "bake-ry", "", None, "sqlite",
                    "job", "shared"):
            with self.subTest(bad):
                with self.assertRaises(GuardError):
                    db.check_slug(bad)

    def test_injection_attempt_creates_nothing(self):
        before = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master")}
        with self.assertRaises(GuardError):
            db.new_project(self.conn, 'x"; CREATE TABLE evil (a);--')
        self.assertEqual(before, {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master")})

    def test_unknown_project_is_refused(self):
        with self.assertRaises(GuardError):
            db.add_decision(self.conn, "nothere", "x")

    def test_decision_outcome_and_supersedes(self):
        d1 = db.add_decision(self.conn, "bakery", "Use butter A", "cheaper")
        d2 = db.add_decision(self.conn, "bakery", "Use butter B", "better", supersedes_id=d1)
        db.record_outcome(self.conn, "bakery", d1, "Customers noticed the taste")
        row = self.conn.execute('SELECT outcome, outcome_date FROM "bakery_decisions" WHERE id=?', (d1,)).fetchone()
        self.assertEqual(row["outcome"], "Customers noticed the taste")
        self.assertRegex(row["outcome_date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(self.conn.execute('SELECT supersedes_id FROM "bakery_decisions" WHERE id=?', (d2,)).fetchone()[0], d1)

    def test_a_replaced_outcome_is_kept_in_the_changelog(self):
        d1 = db.add_decision(self.conn, "bakery", "Use butter A", "cheaper")
        db.record_outcome(self.conn, "bakery", d1, "First grade")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM changelog WHERE kind='outcome-replaced'").fetchone()[0], 0)
        db.record_outcome(self.conn, "bakery", d1, "Second grade")
        rows = self.conn.execute("SELECT project, summary, detail FROM changelog WHERE kind='outcome-replaced'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["project"], "bakery")
        self.assertIn(f"decision {d1}", rows[0]["summary"])
        self.assertIn("First grade", rows[0]["detail"])

    def test_outcome_for_missing_decision_is_refused(self):
        with self.assertRaises(GuardError):
            db.record_outcome(self.conn, "bakery", 999, "nothing")

    def test_task_status_check_constraint(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute('INSERT INTO "bakery_tasks" (title, status, created_at) VALUES (?,?,?)', ("t", "waiting", "2026-01-01T00:00:00"))
        with self.assertRaises(GuardError):
            db.add_task(self.conn, "bakery", "t", status="waiting")

    def test_task_source_id_is_unique_so_reruns_create_nothing(self):
        first = db.add_task(self.conn, "bakery", "Call supplier", source="chat-harvest", source_id="chat:s:1")
        again = db.add_task(self.conn, "bakery", "Call supplier", source="chat-harvest", source_id="chat:s:1")
        self.assertIsNotNone(first)
        self.assertIsNone(again)

    def test_done_stamps_done_at(self):
        tid = db.add_task(self.conn, "bakery", "Do it")
        db.set_task_status(self.conn, "bakery", tid, "done")
        self.assertIsNotNone(self.conn.execute('SELECT done_at FROM "bakery_tasks" WHERE id=?', (tid,)).fetchone()[0])
        db.set_task_status(self.conn, "bakery", tid, "open")
        self.assertIsNone(self.conn.execute('SELECT done_at FROM "bakery_tasks" WHERE id=?', (tid,)).fetchone()[0])

    def test_timestamps_round_trip(self):
        self.assertEqual(db.parse_ts("2026-12-14"), datetime(2026, 12, 14))
        self.assertEqual(db.iso(db.parse_ts("2026-12-14T07:08:09Z")), "2026-12-14T07:08:09")


if __name__ == "__main__":
    unittest.main()
