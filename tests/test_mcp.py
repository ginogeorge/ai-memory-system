"""The three MCP servers: the protocol, and every guardrail that makes them safe."""
import contextlib
import io
import json
import sqlite3
import unittest

from helpers import SeededCase, fake_github_token, fake_password_line  # sets up sys.path first

from memory import projectsync
from memory.context import open_context
from memory.embed import HashEmbedder
from memory_mcp import memory_sql, memory_vector, memory_writer
from memory_mcp.jsonrpc import Server, Tool, ToolError, validate
from memory.vector import point_id


def rpc(server, method, params=None, rid=1):
    return server.handle({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})


def call(server, name, args=None):
    """Return (is_error, text) of a tools/call."""
    resp = rpc(server, "tools/call", {"name": name, "arguments": args or {}})
    if "error" in resp:
        return True, resp["error"]["message"]
    result = resp["result"]
    return result["isError"], result["content"][0]["text"]


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        def boom(a):
            raise RuntimeError("secret path C:\\Users\\someone\\file")

        self.server = Server("demo", "1.0", [
            Tool("echo", "Echo.", {"type": "object", "required": ["text"], "properties": {
                "text": {"type": "string", "maxLength": 10}, "n": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2}}},
                 lambda a: {"text": a["text"], "n": a["n"]}),
            Tool("fail", "Fails politely.", {"type": "object"}, lambda a: (_ for _ in ()).throw(ToolError("nope"))),
            Tool("boom", "Crashes.", {"type": "object"}, boom),
        ])

    def test_initialize_echoes_the_protocol_version(self):
        r = rpc(self.server, "initialize", {"protocolVersion": "2025-03-26"})["result"]
        self.assertEqual(r["protocolVersion"], "2025-03-26")
        self.assertEqual(r["serverInfo"]["name"], "demo")
        self.assertIn("tools", r["capabilities"])

    def test_initialize_falls_back_to_a_default(self):
        self.assertEqual(rpc(self.server, "initialize", {})["result"]["protocolVersion"], "2025-06-18")

    def test_notifications_get_no_response(self):
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_tools_list_has_input_schemas(self):
        tools = rpc(self.server, "tools/list")["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["echo", "fail", "boom"])
        self.assertTrue(all("inputSchema" in t and t["description"] for t in tools))

    def test_call_validates_and_fills_defaults(self):
        self.assertEqual(json.loads(call(self.server, "echo", {"text": "hi"})[1]), {"text": "hi", "n": 2})

    def test_bad_arguments_are_tool_errors_not_crashes(self):
        for args in ({}, {"text": 5}, {"text": "x" * 11}, {"text": "a", "n": 9}, {"text": "a", "extra": 1}, {"text": "a", "n": True}):
            with self.subTest(args):
                is_error, text = call(self.server, "echo", args)
                self.assertTrue(is_error)
                self.assertTrue(text.startswith("error: invalid"))

    def test_tool_error_message_is_shown(self):
        self.assertEqual(call(self.server, "fail"), (True, "error: nope"))

    def test_unexpected_exception_hides_message_and_paths(self):
        with contextlib.redirect_stderr(io.StringIO()) as log:
            is_error, text = call(self.server, "boom")
        self.assertIn("crashed: RuntimeError", log.getvalue())
        self.assertNotIn("Users", log.getvalue())
        self.assertTrue(is_error)
        self.assertEqual(text, "error: internal error (RuntimeError)")
        self.assertNotIn("Users", text)

    def test_unknown_tool_is_a_protocol_error(self):
        is_error, text = call(self.server, "nothing")
        self.assertTrue(is_error)
        self.assertIn("unknown tool", text)

    def test_unknown_method_and_bad_request(self):
        self.assertEqual(rpc(self.server, "resources/list")["error"]["code"], -32601)
        self.assertEqual(self.server.handle({"id": 1, "method": "x"})["error"]["code"], -32600)
        self.assertEqual(self.server.handle([])["error"]["code"], -32600)

    def test_parse_error_and_blank_lines_over_stdio(self):
        self.assertEqual(json.loads(self.server.handle_line("{not json"))["error"]["code"], -32700)
        self.assertIsNone(self.server.handle_line("   "))

    def test_stdio_loop_is_newline_delimited(self):
        lines = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
                 json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                 json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})]
        out = io.StringIO()
        self.server.serve(io.StringIO("\n".join(lines) + "\n"), out)
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2])

    def serve_lines(self, *lines: str) -> list[dict]:
        out = io.StringIO()
        with contextlib.redirect_stderr(io.StringIO()):
            self.server.serve(io.StringIO("\n".join(lines) + "\n"), out)
        return [json.loads(x) for x in out.getvalue().splitlines()]

    def test_deeply_nested_json_is_a_parse_error_and_the_server_keeps_going(self):
        ping = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"})
        deep = '{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": ' + "[" * 200_000 + "]" * 200_000 + "}"
        replies = self.serve_lines("[" * 200_000, deep, ping)
        self.assertEqual([r.get("error", {}).get("code") for r in replies[:2]], [-32700, -32700])
        self.assertEqual(replies[2], {"jsonrpc": "2.0", "id": 9, "result": {}})

    def test_a_crash_while_handling_a_request_returns_an_error_and_keeps_serving(self):
        original = self.server.handle

        def flaky(message):
            if message.get("id") == 7:
                raise RecursionError("too deep")
            return original(message)

        self.server.handle = flaky
        replies = self.serve_lines(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}),
                                   json.dumps({"jsonrpc": "2.0", "id": 8, "method": "ping"}))
        self.assertEqual(replies[0]["id"], 7)
        self.assertEqual(replies[0]["error"]["code"], -32603)
        self.assertNotIn("too deep", json.dumps(replies[0]))
        self.assertEqual(replies[1]["id"], 8)

    def test_an_oversized_line_is_refused_without_reading_it_all_and_the_next_line_works(self):
        from unittest import mock
        from memory_mcp import jsonrpc
        with mock.patch.object(jsonrpc, "MAX_LINE_CHARS", 1000):
            huge = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": "echo", "arguments": {"text": "x" * 5000}}})
            replies = self.serve_lines(huge, json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}))
        self.assertEqual(len(replies), 2)
        self.assertEqual(replies[0]["error"]["code"], -32600)
        self.assertIn("longer than", replies[0]["error"]["message"])
        self.assertEqual(replies[1]["id"], 2)

    def test_validate_nested_and_arrays(self):
        schema = {"type": "object", "properties": {"xs": {"type": "array", "maxItems": 2, "items": {"type": "integer"}}}}
        self.assertEqual(validate({"xs": [1, 2]}, schema), {"xs": [1, 2]})
        for bad in ({"xs": [1, 2, 3]}, {"xs": ["a"]}):
            with self.assertRaises(ToolError):
                validate(bad, schema)


class ReadOnlySqlTests(SeededCase):
    def setUp(self):
        super().setUp()
        self.ctx.conn.close()  # the server opens its own read-only connection
        self.path = self.work / "memory.db"
        self.server = memory_sql.build_server(self.path)
        self.addCleanup(self.server.close)

    def rows(self, table):
        con = sqlite3.connect(self.path)
        try:
            return con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        finally:
            con.close()

    def test_select_works(self):
        is_error, text = call(self.server, "query", {"sql": 'SELECT id, decision FROM "bakery_decisions" ORDER BY id'})
        data = json.loads(text)
        self.assertFalse(is_error)
        self.assertEqual(data["columns"], ["id", "decision"])
        self.assertEqual(data["row_count"], 5)

    def test_with_select_and_trailing_semicolon_work(self):
        is_error, _ = call(self.server, "query", {"sql": "WITH t AS (SELECT 1 AS a) SELECT a FROM t;"})
        self.assertFalse(is_error)

    def test_row_cap(self):
        data = json.loads(call(self.server, "query", {"sql": "SELECT * FROM chat_log, changelog", "max_rows": 7})[1])
        self.assertEqual((data["row_count"], data["truncated"]), (7, True))

    def test_every_write_form_is_refused_and_changes_nothing(self):
        before = {t: self.rows(t) for t in ("bakery_decisions", "bakery_tasks", "chat_log")}
        attacks = {
            "update": "UPDATE bakery_tasks SET status='done'",
            "insert": "INSERT INTO bakery_tasks (title, created_at) VALUES ('x', 'y')",
            "delete": "DELETE FROM bakery_tasks",
            "drop": "DROP TABLE bakery_tasks",
            "create": "CREATE TABLE evil (a)",
            "alter": "ALTER TABLE bakery_tasks ADD COLUMN x TEXT",
            "with-delete": "WITH x AS (SELECT id FROM bakery_tasks) DELETE FROM bakery_tasks WHERE id IN (SELECT id FROM x)",
            "with-update": "WITH x AS (SELECT 1) UPDATE bakery_tasks SET title='z'",
            "replace": "REPLACE INTO bakery_tasks (id, title, created_at) VALUES (1, 'x', 'y')",
            "attach": "ATTACH DATABASE 'other.db' AS other",
            "attach-self": "ATTACH DATABASE ':memory:' AS m",
            "detach": "DETACH DATABASE main",
            "pragma-write": "PRAGMA query_only = OFF",
            "pragma-journal": "PRAGMA journal_mode = DELETE",
            "pragma-read": "PRAGMA table_info(bakery_tasks)",
            "vacuum-into": "VACUUM INTO 'copy.db'",
            "vacuum": "VACUUM",
            "begin": "BEGIN",
            "reindex": "REINDEX",
            "analyze": "ANALYZE",
            "load-extension": "SELECT load_extension('x')",
            "trigger": "CREATE TRIGGER t AFTER INSERT ON bakery_tasks BEGIN SELECT 1; END",
        }
        for name, sql in attacks.items():
            with self.subTest(name):
                is_error, text = call(self.server, "query", {"sql": sql})
                self.assertTrue(is_error, f"{name} was not refused")
                self.assertTrue(text.startswith("error:"), text)
        after = {t: self.rows(t) for t in before}
        self.assertEqual(before, after)
        self.assertFalse(self.path.parent.joinpath("copy.db").exists())

    def test_multiple_statements_are_refused(self):
        before = self.rows("bakery_tasks")
        for sql in ("SELECT 1; DELETE FROM bakery_tasks", "SELECT 1; SELECT 2", "SELECT 1;; SELECT 2"):
            with self.subTest(sql):
                is_error, text = call(self.server, "query", {"sql": sql})
                self.assertTrue(is_error)
        self.assertEqual(self.rows("bakery_tasks"), before)

    def test_refusal_message_says_read_only(self):
        self.assertIn("read-only", call(self.server, "query", {"sql": "DELETE FROM bakery_tasks"})[1])

    def test_the_file_is_read_only_even_without_the_authorizer(self):
        ro = memory_sql.ReadOnlyDB(self.path)
        self.addCleanup(ro.conn.close)
        ro.conn.set_authorizer(None)
        for sql in ("DELETE FROM bakery_tasks", "CREATE TABLE evil (a)"):
            with self.assertRaises(sqlite3.OperationalError):
                ro.conn.execute(sql)

    def test_runaway_query_is_stopped(self):
        ro = memory_sql.ReadOnlyDB(self.path, time_limit=0.3)
        self.addCleanup(ro.conn.close)
        with self.assertRaises(ToolError) as cm:
            ro.query("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c")
        self.assertIn("stopped", str(cm.exception))

    def test_huge_values_are_refused(self):
        self.assertTrue(call(self.server, "query", {"sql": "SELECT zeroblob(50000000)"})[0])

    def test_sql_errors_are_readable(self):
        is_error, text = call(self.server, "query", {"sql": "SELECT * FROM no_such_table"})
        self.assertTrue(is_error)
        self.assertIn("no such table", text)

    def test_list_and_describe_tables(self):
        self.assertIn("bakery_tasks", json.loads(call(self.server, "list_tables")[1]))
        self.assertIn("source_id", call(self.server, "describe_table", {"table": "bakery_tasks"})[1])
        self.assertTrue(call(self.server, "describe_table", {"table": "x'; DROP TABLE y;--"})[0])

    def test_tool_list_has_no_write_tool(self):
        names = [t["name"] for t in rpc(self.server, "tools/list")["result"]["tools"]]
        self.assertEqual(sorted(names), ["describe_table", "list_tables", "query"])

    def test_missing_database_is_a_clear_error(self):
        with self.assertRaises(FileNotFoundError):
            memory_sql.ReadOnlyDB(self.tmp / "nope.db")


class WriterTests(SeededCase):
    def setUp(self):
        super().setUp()
        self.server = memory_writer.build_server(self.ctx.conn)

    def test_exactly_five_typed_tools_and_no_raw_sql(self):
        names = sorted(t["name"] for t in rpc(self.server, "tools/list")["result"]["tools"])
        self.assertEqual(names, ["add_decision", "add_task", "log_change", "record_outcome", "set_task_status"])
        for forbidden in ("query", "execute", "write_query", "delete", "sql"):
            self.assertTrue(call(self.server, forbidden, {"sql": "DELETE FROM bakery_tasks"})[0])

    def test_add_decision(self):
        is_error, text = call(self.server, "add_decision", {"project": "bakery", "decision": "Bake on Sundays", "rationale": "Demand"})
        new_id = json.loads(text)["id"]
        self.assertFalse(is_error)
        row = self.ctx.conn.execute('SELECT decision, rationale FROM "bakery_decisions" WHERE id=?', (new_id,)).fetchone()
        self.assertEqual((row["decision"], row["rationale"]), ("Bake on Sundays", "Demand"))

    def test_add_task_status_and_validation(self):
        tid = json.loads(call(self.server, "add_task", {"project": "garden", "title": "Buy gloves", "due": "2026-12-30"})[1])["id"]
        self.assertFalse(call(self.server, "set_task_status", {"project": "garden", "task_id": tid, "status": "done"})[0])
        self.assertEqual(self.ctx.conn.execute('SELECT status FROM "garden_tasks" WHERE id=?', (tid,)).fetchone()[0], "done")
        self.assertTrue(call(self.server, "set_task_status", {"project": "garden", "task_id": tid, "status": "waiting"})[0])
        self.assertTrue(call(self.server, "add_task", {"project": "garden", "title": "Bad date", "due": "next friday"})[0])
        self.assertTrue(call(self.server, "set_task_status", {"project": "garden", "task_id": 9999, "status": "done"})[0])

    def test_slug_injection_is_rejected_everywhere(self):
        evil = 'bakery"; DROP TABLE t;--'
        tables_before = {r[0] for r in self.ctx.conn.execute("SELECT name FROM sqlite_master")}
        for tool, args in (("add_decision", {"decision": "x y z"}), ("add_task", {"title": "x y z"}),
                           ("set_task_status", {"task_id": 1, "status": "done"}), ("log_change", {"summary": "x y z"}),
                           ("record_outcome", {"decision_id": 1, "outcome": "x y z"})):
            with self.subTest(tool):
                is_error, text = call(self.server, tool, {"project": evil, **args})
                self.assertTrue(is_error)
                self.assertIn("slug", text)
        self.assertEqual(tables_before, {r[0] for r in self.ctx.conn.execute("SELECT name FROM sqlite_master")})

    def test_unknown_project_is_refused(self):
        is_error, text = call(self.server, "add_decision", {"project": "nothere", "decision": "x y z"})
        self.assertTrue(is_error)
        self.assertIn("unknown project", text)

    def test_log_change_and_record_outcome(self):
        self.assertFalse(call(self.server, "log_change", {"project": "bakery", "summary": "Fixed the sign"})[0])
        self.assertFalse(call(self.server, "record_outcome", {"project": "bakery", "decision_id": 4, "outcome": "Cafes were happy"})[0])
        self.assertEqual(self.ctx.conn.execute('SELECT outcome FROM "bakery_decisions" WHERE id=4').fetchone()[0], "Cafes were happy")
        self.assertTrue(call(self.server, "record_outcome", {"project": "bakery", "decision_id": 77, "outcome": "none"})[0])

    def test_secrets_are_redacted_before_storing(self):
        token = fake_github_token()
        is_error, text = call(self.server, "add_decision", {"project": "bakery", "decision": f"Use token {token} for deploys",
                                                            "rationale": fake_password_line()})
        self.assertFalse(is_error)
        self.assertEqual(json.loads(text)["redactions"], 2)
        row = self.ctx.conn.execute('SELECT decision, rationale FROM "bakery_decisions" ORDER BY id DESC LIMIT 1').fetchone()
        self.assertNotIn(token, row["decision"])
        self.assertNotIn("correct-horse", row["rationale"])

    def test_unknown_and_missing_fields_are_rejected(self):
        self.assertTrue(call(self.server, "add_decision", {"project": "bakery", "decision": "x y z", "sql": "DROP TABLE a"})[0])
        self.assertTrue(call(self.server, "add_decision", {"project": "bakery"})[0])


class VectorServerTests(SeededCase):
    def setUp(self):
        super().setUp()
        self.server = memory_vector.build_server(self.ctx)

    def test_exactly_three_tools_and_no_delete(self):
        names = sorted(t["name"] for t in rpc(self.server, "tools/list")["result"]["tools"])
        self.assertEqual(names, ["list_collections", "search_text", "upsert_text"])
        for forbidden in ("delete_points", "delete_collection", "delete", "create_collection"):
            self.assertTrue(call(self.server, forbidden, {"collection": "documents"})[0])

    def test_list_collections(self):
        names = {c["name"] for c in json.loads(call(self.server, "list_collections")[1])}
        self.assertEqual(names, {"chat_summaries", "memory_files", "documents"})

    def test_search_text_finds_the_right_document(self):
        hits = json.loads(call(self.server, "search_text", {"collection": "documents", "query": "feed the sourdough starter"})[1])
        self.assertEqual(hits[0]["ref"], "doc:folder:sourdough-starter-care")

    def test_search_validation(self):
        self.assertTrue(call(self.server, "search_text", {"collection": "secrets", "query": "x y"})[0])
        self.assertTrue(call(self.server, "search_text", {"collection": "documents", "query": "x y", "k": 500})[0])

    def test_upsert_text_adds_an_agent_note(self):
        is_error, text = call(self.server, "upsert_text", {"key": "oven-tip", "title": "Oven tip", "text": "Preheat early on cold days."})
        self.assertFalse(is_error)
        self.assertEqual(json.loads(text)["ref"], "note:oven-tip")
        notes = [r for r in self.ctx.store.scroll("memory_files", {"source": "agent-note"})]
        self.assertEqual(len(notes), 1)

    def test_upsert_cannot_overwrite_a_job_managed_point(self):
        managed = [r for r in self.ctx.store.scroll("memory_files", {"source": "project-sync"})]
        before = {r.id: r.payload["text"] for r in managed}
        call(self.server, "upsert_text", {"key": "file:bakery/PROJECT-MEMORY.md", "title": "x", "text": "overwrite attempt"})
        call(self.server, "upsert_text", {"key": "oven-tip", "title": "Oven tip", "text": "overwrite attempt"})
        after = {r.id: r.payload["text"] for r in self.ctx.store.scroll("memory_files", {"source": "project-sync"})}
        self.assertEqual(before, after)
        self.assertNotIn(point_id("note:file:bakery/PROJECT-MEMORY.md#0"), before)

    def test_projectsync_then_upsert_text_keeps_both(self):
        # The server opened vectors.json first; a nightly job (another process) then writes to it.
        from memory.vector import MemoryStore
        job_ctx = open_context(self.ctx.cfg, store=MemoryStore(self.work / "vectors.json"), embedder=HashEmbedder(),
                               now=self.ctx.now)
        self.addCleanup(job_ctx.close)
        path = self.work / "projects" / "bakery" / "PROJECT-MEMORY.md"
        path.write_text(path.read_text(encoding="utf-8") + "\nThe night oven checks now happen at nine.\n", encoding="utf-8")
        self.assertEqual(projectsync.run(job_ctx)["embedded"], 1)
        self.assertFalse(call(self.server, "upsert_text", {"key": "oven-tip", "title": "Oven tip", "text": "Preheat early."})[0])
        fresh = MemoryStore(self.work / "vectors.json")
        texts = " ".join(r.payload["text"] for r in fresh.scroll("memory_files", {"source": "project-sync"}))
        self.assertIn("night oven checks", texts)
        self.assertEqual(len(fresh.scroll("memory_files", {"source": "agent-note"})), 1)

    def test_upsert_checks_the_project_against_the_registry(self):
        is_error, text = call(self.server, "upsert_text", {"key": "k1", "title": "Tip", "text": "x y", "project": "nothere"})
        self.assertTrue(is_error)
        self.assertIn("unknown project", text)
        self.assertTrue(call(self.server, "upsert_text", {"key": "k2", "title": "Tip", "text": "x y", "project": "Bakery;x"})[0])
        self.assertFalse(call(self.server, "upsert_text", {"key": "k3", "title": "Tip", "text": "x y", "project": "bakery"})[0])
        self.assertFalse(call(self.server, "upsert_text", {"key": "k4", "title": "Tip", "text": "x y"})[0])  # global
        projects = {r.payload["project"] for r in self.ctx.store.scroll("memory_files", {"source": "agent-note"})}
        self.assertEqual(projects, {"bakery", "global"})

    def test_note_titles_always_say_agent_note(self):
        call(self.server, "upsert_text", {"key": "t1", "title": "Decision: owner approved the new oven", "text": "x y"})
        call(self.server, "upsert_text", {"key": "t2", "title": "agent note: already prefixed", "text": "x y"})
        titles = sorted(r.payload["title"] for r in self.ctx.store.scroll("memory_files", {"source": "agent-note"}))
        self.assertEqual(titles, ["agent note: Decision: owner approved the new oven", "agent note: already prefixed"])

    def test_a_key_with_a_trailing_newline_is_refused(self):
        self.assertTrue(call(self.server, "upsert_text", {"key": "oven\n", "title": "x y", "text": "x y"})[0])
        self.assertTrue(call(self.server, "upsert_text", {"key": "Oven", "title": "x y", "text": "x y"})[0])

    def test_upsert_rejects_odd_keys_and_redacts_secrets(self):
        self.assertTrue(call(self.server, "upsert_text", {"key": "../escape", "title": "x y", "text": "x y"})[0])
        token = fake_github_token()
        call(self.server, "upsert_text", {"key": "n1", "title": "Note", "text": f"deploy with {token}"})
        stored = [r.payload["text"] for r in self.ctx.store.scroll("memory_files", {"source": "agent-note"})]
        self.assertTrue(all(token not in t for t in stored))


if __name__ == "__main__":
    unittest.main()
