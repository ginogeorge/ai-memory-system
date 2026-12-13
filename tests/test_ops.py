"""Heartbeat, hygiene, recall, the regression check, the seed, the scheduler, and the protect_checks hook."""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import unittest
import unittest.mock
from datetime import datetime, timedelta
from pathlib import Path

from helpers import NOW, ROOT, SeededCase, TempDirCase, fake_github_token, make_ctx  # sets up sys.path first

import protect_checks
import schedule as scheduler
from memory import cronexpr, heartbeat, hygiene, recall, regress, seed
from memory.errors import MemorySystemError


def run_py(*args: str, data: Path, extra_env: dict | None = None, cwd: Path = ROOT) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("QDRANT", "OLLAMA", "VOYAGE", "ANTHROPIC", "PAPERLESS"))}
    env.update({"MEMORY_DATA_DIR": str(data), "EMBEDDER": "hash", "PYTHONPATH": str(ROOT), **(extra_env or {})})
    return subprocess.run([sys.executable, *args], capture_output=True, text=True, env=env, cwd=cwd, timeout=120)


class HeartbeatCheckTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.ctx = make_ctx(self.tmp)
        self.addCleanup(self.ctx.close)
        self.conn = self.ctx.conn
        self.conn.execute("INSERT INTO job_schedule (job, cron, grace_minutes, enabled) VALUES ('nightly', '30 22 * * *', 60, 1)")
        self.conn.commit()

    def add_run(self, started: str, status: str = "ok", ended: bool = True, detail: str = "") -> None:
        self.conn.execute("INSERT INTO job_runs (job, started_at, ended_at, status, rows, detail) VALUES ('nightly', ?, ?, ?, 3, ?)",
                          (started, started if ended else None, status, detail))
        self.conn.commit()

    def check(self, now: datetime):
        (row,) = heartbeat.check(self.conn, now)
        return row

    def test_ok_when_the_run_after_the_due_time_succeeded(self):
        self.add_run("2026-12-14T22:31:00")
        self.assertEqual(self.check(datetime(2026, 12, 15, 4, 0)).status, "OK")

    def test_missed_when_there_is_no_run_after_the_grace_period(self):
        self.add_run("2026-12-13T22:31:00")  # yesterday's run does not count
        row = self.check(datetime(2026, 12, 15, 4, 0))
        self.assertEqual(row.status, "MISSED")
        self.assertEqual(row.due, datetime(2026, 12, 14, 22, 30))
        self.assertEqual(row.last_run, "2026-12-13T22:31:00")

    def test_inside_the_grace_window_is_still_ok(self):
        self.assertEqual(self.check(datetime(2026, 12, 14, 23, 10)).status, "OK")
        self.assertEqual(self.check(datetime(2026, 12, 14, 23, 30)).status, "OK")
        self.assertEqual(self.check(datetime(2026, 12, 14, 23, 31)).status, "MISSED")

    def test_a_failed_run_is_reported_with_its_detail(self):
        self.add_run("2026-12-14T22:31:00", "failed", detail="EmbedError: model down")
        row = self.check(datetime(2026, 12, 15, 4, 0))
        self.assertEqual(row.status, "FAILED")
        self.assertIn("model down", row.detail)

    def test_degraded_counts_as_ok_but_says_so(self):
        self.add_run("2026-12-14T22:31:00", "degraded")
        row = self.check(datetime(2026, 12, 15, 4, 0))
        self.assertEqual(row.status, "OK")
        self.assertIn("degraded", row.detail)

    def test_a_run_stuck_in_running_becomes_failed_after_the_grace(self):
        self.add_run("2026-12-14T22:31:00", "running", ended=False)
        self.assertEqual(self.check(datetime(2026, 12, 14, 22, 55)).status, "OK")
        stuck = self.check(datetime(2026, 12, 15, 4, 0))
        self.assertEqual(stuck.status, "FAILED")
        self.assertIn("never finished", stuck.detail)

    def test_the_latest_run_wins(self):
        self.add_run("2026-12-14T22:31:00", "failed")
        self.add_run("2026-12-14T22:50:00", "ok")
        self.assertEqual(self.check(datetime(2026, 12, 15, 4, 0)).status, "OK")

    def test_disabled_jobs_are_ignored_and_empty_table_is_explained(self):
        self.conn.execute("UPDATE job_schedule SET enabled = 0")
        self.conn.commit()
        self.assertEqual(heartbeat.check(self.conn, NOW), [])
        self.assertIn("no jobs are registered", heartbeat.format_check([]))

    def test_format_is_an_aligned_table(self):
        text = heartbeat.format_check(heartbeat.check(self.conn, datetime(2026, 12, 15, 4, 0)))
        header, row = text.splitlines()
        self.assertEqual(header.index("status"), row.index("MISSED"))
        self.assertTrue(row.startswith("nightly"))

    def test_monthly_job_is_checked_against_the_first_of_the_month(self):
        self.conn.execute("INSERT INTO job_schedule (job, cron, grace_minutes, enabled) VALUES ('monthly', '0 6 1 * *', 120, 1)")
        self.conn.commit()
        rows = {r.job: r for r in heartbeat.check(self.conn, datetime(2026, 12, 15, 4, 0))}
        self.assertEqual(rows["monthly"].due, datetime(2026, 12, 1, 6, 0))


class HeartbeatRunTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.ctx = make_ctx(self.tmp)
        self.addCleanup(self.ctx.close)

    def last_row(self):
        return self.ctx.conn.execute("SELECT * FROM job_runs ORDER BY id DESC LIMIT 1").fetchone()

    def test_track_records_start_and_end(self):
        out = heartbeat.track(self.ctx, "job_a", lambda ctx: {"rows": 4, "detail": "four things"})
        row = self.last_row()
        self.assertEqual((row["job"], row["status"], row["rows"], row["detail"]), ("job_a", "ok", 4, "four things"))
        self.assertIsNotNone(row["ended_at"])
        self.assertEqual(out["status"], "ok")

    def test_a_crash_becomes_a_failed_row_not_an_exception(self):
        def boom(ctx):
            raise ValueError("it broke")

        out = heartbeat.track(self.ctx, "job_b", boom)
        self.assertEqual(out["status"], "failed")
        self.assertIn("ValueError: it broke", self.last_row()["detail"])

    def test_degraded_status_is_passed_through_and_junk_status_is_ok(self):
        self.assertEqual(heartbeat.track(self.ctx, "j1", lambda c: {"status": "degraded"})["status"], "degraded")
        self.assertEqual(heartbeat.track(self.ctx, "j2", lambda c: {"status": "banana"})["status"], "ok")

    def test_secrets_in_a_detail_are_redacted_and_cut_short(self):
        heartbeat.track(self.ctx, "j3", lambda c: {"detail": f"leaked {fake_github_token()} " + "x" * 900})
        detail = self.last_row()["detail"]
        self.assertNotIn("ghp_", detail)
        self.assertLessEqual(len(detail), 400)

    def test_a_secret_split_by_the_stderr_tail_is_still_redacted(self):
        token = fake_github_token()
        # The old code cut the last 300 characters first, leaving a token piece no rule could match.
        code = (f"import sys; sys.stderr.write('x ' * 250 + {token!r} + ' ' + 'y' * {300 - len(token) + 10}); "
                "sys.exit(4)")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc, result = heartbeat.run_command(self.ctx.conn, "leaky", [sys.executable, "-c", code], now=self.ctx.now)
        detail = self.last_row()["detail"]
        self.assertEqual(rc, 4)
        for piece in (token[4:14], token[-10:]):
            self.assertNotIn(piece, detail)
            self.assertNotIn(piece, result["detail"])
        self.assertLessEqual(len(detail), 300)

    def test_last_json_line(self):
        self.assertEqual(heartbeat.last_json_line('hello\n{"a": 1}\nbye'), {"a": 1})
        self.assertEqual(heartbeat.last_json_line("no json here\n{broken"), {})
        self.assertEqual(heartbeat.last_json_line('{"a": 1}\n{"b": 2}\n'), {"b": 2})
        self.assertEqual(heartbeat.last_json_line("[1, 2]"), {})

    def test_run_command_records_child_result(self):
        code = "import json; print('working'); print(json.dumps({'status': 'degraded', 'rows': 7, 'detail': 'one miss'}))"
        with contextlib.redirect_stdout(io.StringIO()):
            rc, result = heartbeat.run_command(self.ctx.conn, "child", [sys.executable, "-c", code], now=self.ctx.now)
        row = self.last_row()
        self.assertEqual((rc, row["status"], row["rows"], row["detail"]), (0, "degraded", 7, "one miss"))
        self.assertEqual(result["rows"], 7)

    def test_run_command_failure_and_missing_program(self):
        rc, _ = heartbeat.run_command(self.ctx.conn, "bad", [sys.executable, "-c", "import sys; sys.exit(3)"], now=self.ctx.now)
        self.assertEqual((rc, self.last_row()["status"]), (3, "failed"))
        rc, result = heartbeat.run_command(self.ctx.conn, "gone", ["no-such-program-xyz"], now=self.ctx.now)
        self.assertEqual((rc, self.last_row()["status"], result["status"]), (1, "failed", "failed"))

    def test_run_command_timeout(self):
        rc, _ = heartbeat.run_command(self.ctx.conn, "slow", [sys.executable, "-c", "import time; time.sleep(5)"],
                                      timeout=1, now=self.ctx.now)
        self.assertEqual((rc, self.last_row()["detail"]), (1, "timed out"))

    def test_cli_run_and_check(self):
        data = self.tmp / "cli"
        done = run_py("-m", "memory.heartbeat", "run", "--job", "cli_job", "--", "python", "-m", "memory.memsync",
                      data=data)
        self.assertEqual(done.returncode, 0, done.stderr)
        import sqlite3
        con = sqlite3.connect(data / "memory.db")
        self.assertEqual(con.execute("SELECT status FROM job_runs WHERE job='cli_job'").fetchone()[0], "ok")
        con.close()
        # Anything but "-- python -m memory.<module>" is refused before it runs, and leaves no run row.
        for bad in (["sh", "-c", "echo x"], ["--", "sh", "-c", "echo x"], ["--", sys.executable, "-c", "print(1)"],
                    ["--", "python", "-m", "os"], ["--", "python", "-m", "memory.heartbeat", "run", "--job", "y", "sh"]):
            with self.subTest(bad):
                refused = run_py("-m", "memory.heartbeat", "run", "--job", "bad_job", *bad, data=data)
                self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        con = sqlite3.connect(data / "memory.db")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM job_runs WHERE job='bad_job'").fetchone()[0], 0)
        con.close()
        # a job that is registered but never ran is reported and the exit code says so
        import sqlite3
        con = sqlite3.connect(data / "memory.db")
        con.execute("INSERT INTO job_schedule (job, cron, grace_minutes, enabled) VALUES ('ghost', '0 * * * *', 5, 1)")
        con.commit()
        con.close()
        check = run_py("-m", "memory.heartbeat", "check", "--now", "2026-12-15T04:30", data=data)
        self.assertEqual(check.returncode, 1)
        self.assertIn("MISSED", check.stdout)
        self.assertIn("ghost", check.stdout)


class HygieneTests(SeededCase):
    def test_report_has_every_section_and_is_written(self):
        later = NOW + timedelta(days=120)
        result = hygiene.run(self.ctx, later)
        text = (self.work / "reports" / "hygiene-2027-04-13.md").read_text(encoding="utf-8")
        for _, title in hygiene.SECTIONS:
            self.assertIn(f"## {title}", text)
        self.assertEqual(result["report"], "hygiene-2027-04-13.md")
        self.assertIn("only proposes", text)

    def test_old_open_tasks_and_decisions_without_outcome_are_found(self):
        found = hygiene.collect(self.ctx, NOW + timedelta(days=200))
        self.assertTrue(found["stale_tasks"])
        self.assertTrue(any("decision:bakery:1" in d for d in found["decisions_without_outcome"]))
        self.assertTrue(all("propose" in t for t in found["stale_tasks"]))

    def test_nothing_is_stale_just_after_the_tasks_were_made(self):
        found = hygiene.collect(self.ctx, datetime(2026, 10, 5))
        self.assertNotIn("stale_tasks", found)

    def test_secrets_in_memory_files_are_found_by_name_and_line_only(self):
        path = self.work / "projects" / "garden" / "memory" / "shed_and_tools.md"
        path.write_text(path.read_text(encoding="utf-8") + "\nghp_token: " + fake_github_token() + "\n", encoding="utf-8")
        found = hygiene.collect(self.ctx, NOW)
        self.assertTrue(any(f.startswith("shed_and_tools.md:") for f in found["files_with_secrets"]))
        self.assertNotIn("ghp_", json.dumps(found))

    def test_duplicate_names_and_missing_folders(self):
        (self.work / "projects" / "bakery" / "memory" / "pricing.md").write_text("duplicate name", encoding="utf-8")
        self.ctx.conn.execute("INSERT INTO project_registry (slug, title, folder, created_at) VALUES ('ghost', 'Ghost', 'ghost', '2026-12-01T00:00:00')")
        self.ctx.conn.commit()
        found = hygiene.collect(self.ctx, NOW)
        self.assertTrue(any("pricing.md appears 2 times" in d for d in found["duplicate_names"]))
        self.assertTrue(any(r.startswith("ghost") for r in found["registry_without_folder"]))
        self.assertTrue(any(r.startswith("ghost") for r in found["registry_without_tables"]))

    def test_report_only_nothing_is_changed(self):
        before = self.ctx.conn.execute("SELECT (SELECT COUNT(*) FROM bakery_tasks) a, (SELECT COUNT(*) FROM job_runs) b").fetchone()
        hygiene.run(self.ctx, NOW + timedelta(days=200))
        after = self.ctx.conn.execute("SELECT (SELECT COUNT(*) FROM bakery_tasks) a, (SELECT COUNT(*) FROM job_runs) b").fetchone()
        self.assertEqual(tuple(before), tuple(after))


class RecallTests(SeededCase):
    def ids(self, question, **kw):
        return [r.id for r in recall.search(self.ctx, question, **kw)]

    def test_known_answers_rank_in_the_top_three(self):
        self.assertIn("doc:folder:sourdough-starter-care", self.ids("how do I feed the sourdough starter?")[:3])
        self.assertIn("doc:folder:brake-pad-wear-guide", self.ids("when should brake pads be replaced")[:3])

    def test_project_filter_keeps_other_projects_out(self):
        results = recall.search(self.ctx, "oven temperature", project="garden")
        self.assertTrue(all(r.project in (None, "garden") for r in results))
        self.assertNotIn("decision:bakery:3", [r.id for r in results])

    def test_unknown_project_is_refused(self):
        with self.assertRaises(MemorySystemError):
            recall.search(self.ctx, "anything", project="no_such_project")

    def test_results_carry_sources_and_both_paths_are_fused(self):
        results = recall.search(self.ctx, "oven thermostat repair", k=5)
        self.assertLessEqual(len(results), 5)
        self.assertTrue(all(r.id and r.kind and r.via for r in results))
        self.assertTrue(any(len(r.via) == 2 for r in results))

    def test_nothing_in_common_gives_a_short_or_empty_list(self):
        self.assertLessEqual(len(recall.search(self.ctx, "qwertyuiop zxcvbnm", k=3)), 3)
        self.assertIn("no results", recall.format_results([]))

    def test_known_refs_covers_sql_and_vectors(self):
        refs = recall.known_refs(self.ctx)
        for expected in ("decision:bakery:3", "chat:bakery__oven-thermostat", "file:bakery/memory/oven_notes.md",
                         "doc:folder:compost-rules", "auto:feedback_iso_dates.md"):
            self.assertIn(expected, refs)

    def test_bm25_prefers_documents_with_the_rare_word(self):
        items = recall.sql_items(self.ctx)
        ranked = [i.ref for i, _ in recall.bm25("thermostat", items)]
        self.assertTrue(ranked)
        self.assertTrue(any("bakery" in r for r in ranked[:3]))

    def test_format_is_numbered_with_ids(self):
        text = recall.format_results(recall.search(self.ctx, "compost bins", k=3))
        self.assertTrue(text.lstrip().startswith("1. ["))


class RegressTests(SeededCase):
    def setUp(self):
        super().setUp()
        self.questions, self.limits = regress.load_checks(ROOT / "checks")

    def test_shipped_checks_pass_on_the_hash_embedder(self):
        rep = regress.evaluate(self.ctx, self.questions, self.limits)
        self.assertTrue(rep.passed, regress.format_report(rep))
        self.assertGreaterEqual(len(rep.rows), 12)
        self.assertEqual(rep.unknown_ids, [])

    def test_every_golden_id_exists_after_seeding(self):
        known = recall.known_refs(self.ctx)
        for q in self.questions:
            for e in q["expected"]:
                self.assertIn(e, known, q["id"])

    def test_a_high_threshold_fails(self):
        rep = regress.evaluate(self.ctx, self.questions, {**self.limits, "min_recall": 1.01})
        self.assertFalse(rep.passed)
        self.assertIn("FAIL", regress.format_report(rep))

    def test_too_few_questions_fails(self):
        rep = regress.evaluate(self.ctx, self.questions[:3], self.limits)
        self.assertFalse(rep.passed)

    def test_an_unknown_expected_id_fails_loudly(self):
        bad = self.questions + [{"id": "qx", "question": "anything at all", "expected": ["doc:folder:does-not-exist"]}]
        rep = regress.evaluate(self.ctx, bad, self.limits)
        self.assertFalse(rep.passed)
        self.assertEqual(rep.unknown_ids, ["doc:folder:does-not-exist"])
        self.assertIn("warning: expected id not found", regress.format_report(rep))

    def test_a_broken_memory_scores_worse(self):
        self.ctx.conn.execute("DELETE FROM bakery_decisions")
        self.ctx.conn.commit()
        rep = regress.evaluate(self.ctx, self.questions, {**self.limits, "min_recall": 0.0})
        self.assertTrue(rep.unknown_ids)
        self.assertFalse(rep.passed)

    def test_bad_checks_files_are_clear_errors(self):
        with self.assertRaises(MemorySystemError):
            regress.load_checks(self.tmp / "missing")
        broken = self.tmp / "broken"
        broken.mkdir()
        (broken / "thresholds.json").write_text("{}", encoding="utf-8")
        (broken / "recall_golden.json").write_text('{"questions": [{"question": "q"}]}', encoding="utf-8")
        with self.assertRaises(MemorySystemError) as cm:
            regress.load_checks(broken)
        self.assertIn("expected", str(cm.exception))

    def test_the_checks_folder_cannot_be_moved_from_outside(self):
        # No flag and no environment variable may point the check at a copy an agent wrote itself.
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            regress.main(["--checks", str(self.tmp)])
        with unittest.mock.patch.dict(os.environ, {"MEMORY_CHECKS_DIR": str(self.tmp)}):
            self.assertEqual(regress.CHECKS_DIR, ROOT / "checks")
        # The path is defined in regress.py itself; a changed settings module cannot move it.
        import ast
        tree = ast.parse((ROOT / "memory" / "regress.py").read_text(encoding="utf-8"))
        imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        self.assertNotIn("CHECKS_DIR", imported)
        from memory import config
        self.assertFalse(hasattr(config, "CHECKS_DIR"))
        with unittest.mock.patch.object(config, "REPO_ROOT", self.tmp):
            import importlib
            self.assertEqual(importlib.reload(regress).CHECKS_DIR, ROOT / "checks")
        importlib.reload(regress)

    def test_cli_exit_codes(self):
        data = self.tmp / "cli"
        self.assertEqual(run_py("-m", "memory.seed", "--hash", data=data).returncode, 0)
        ok = run_py("-m", "memory.regress", data=data)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("PASS", ok.stdout)
        strict = self.tmp / "strict"
        strict.mkdir()
        (strict / "recall_golden.json").write_text((ROOT / "checks" / "recall_golden.json").read_text(encoding="utf-8"), encoding="utf-8")
        (strict / "thresholds.json").write_text('{"k": 5, "min_recall": 1.0, "min_questions": 12}', encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), unittest.mock.patch.dict(os.environ, {"MEMORY_DATA_DIR": str(data),
                                                                             "EMBEDDER": "hash"}):
            self.assertEqual(regress.main([], checks_dir=strict), 1)
        self.assertIn("FAIL", out.getvalue())
        empty = run_py("-m", "memory.regress", data=self.tmp / "never-seeded")
        self.assertEqual(empty.returncode, 2)
        self.assertIn("python -m memory.seed", empty.stderr)


class SeedTests(TempDirCase):
    def test_seed_loads_three_projects_and_runs_five_jobs(self):
        ctx = make_ctx(self.tmp)
        self.addCleanup(ctx.close)
        results = seed.seed(ctx)
        self.assertEqual([r["job"] for r in results], ["harvest", "chat_embed", "projectsync", "memsync", "doc_ingest"])
        self.assertEqual({r["status"] for r in results}, {"ok"})
        from memory import db
        self.assertEqual(db.list_projects(ctx.conn), ["bakery", "bike_shop", "garden"])
        runs = ctx.conn.execute("SELECT COUNT(*) FROM job_runs WHERE job IN ('harvest','chat_embed','projectsync','memsync','doc_ingest') "
                                "AND ended_at IS NOT NULL").fetchone()[0]
        self.assertGreaterEqual(runs, 5)

    def test_seeding_twice_changes_nothing_and_embeds_nothing(self):
        ctx = make_ctx(self.tmp)
        self.addCleanup(ctx.close)
        seed.seed(ctx)
        counts = [ctx.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("bakery_decisions", "bakery_tasks", "garden_metrics", "shared_decisions", "job_schedule")]
        second = seed.seed(ctx)
        again = [ctx.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                 for t in ("bakery_decisions", "bakery_tasks", "garden_metrics", "shared_decisions", "job_schedule")]
        self.assertEqual(counts, again)
        embedded = {r["job"]: r.get("embedded", 0) for r in second}
        self.assertEqual({k: v for k, v in embedded.items() if v}, {})

    def test_the_sql_seed_only_inserts(self):
        import re
        text = (ROOT / "seed" / "sql" / "seed.sql").read_text(encoding="utf-8")
        statements = [m.group(1).upper() for m in re.finditer(r"^\s*([A-Za-z]+(?:\s+OR\s+[A-Za-z]+)?)\s+(?:INTO|TABLE|FROM|\w+)", text, re.M)
                      if m.group(1).upper().split()[0] in {"INSERT", "DELETE", "DROP", "UPDATE", "ALTER", "TRUNCATE", "REPLACE", "CREATE"}]
        self.assertTrue(statements)
        self.assertEqual(set(statements), {"INSERT OR IGNORE"})

    def test_no_jobs_option_and_cli(self):
        done = run_py("-m", "memory.seed", "--no-jobs", data=self.tmp / "a")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("harvest", done.stdout)
        full = run_py("-m", "memory", "seed", "--hash", data=self.tmp / "b")
        self.assertIn("doc_ingest", full.stdout)

    def test_main_dispatcher(self):
        out = run_py("-m", "memory", data=self.tmp)
        self.assertEqual(out.returncode, 2)
        self.assertIn("commands:", out.stdout)
        self.assertEqual(run_py("-m", "memory", "--help", data=self.tmp).returncode, 0)
        self.assertEqual(run_py("-m", "memory", "nonsense", data=self.tmp).returncode, 2)

    def test_recall_cli_json(self):
        data = self.tmp / "r"
        run_py("-m", "memory.seed", "--hash", data=data)
        out = run_py("-m", "memory.recall", "how do I feed the sourdough starter", "--json", "-k", "3", data=data)
        self.assertEqual(out.returncode, 0, out.stderr)
        hits = json.loads(out.stdout)
        self.assertEqual(len(hits), 3)
        self.assertTrue({"id", "kind", "title", "score", "via"} <= set(hits[0]))


class SchedulerTests(unittest.TestCase):
    def test_shipped_crontab_parses_and_only_runs_memory_modules(self):
        entries = scheduler.parse_crontab((ROOT / "runner" / "crontab").read_text(encoding="utf-8"))
        self.assertEqual(len(entries), 7)
        self.assertTrue(all("memory." in " ".join(e.argv) for e in entries))

    def test_every_crontab_job_has_an_expectation_in_the_seed(self):
        crontab = (ROOT / "runner" / "crontab").read_text(encoding="utf-8")
        sql = (ROOT / "seed" / "sql" / "seed.sql").read_text(encoding="utf-8")
        for entry in scheduler.parse_crontab(crontab):
            job = entry.argv[entry.argv.index("--job") + 1]
            self.assertIn(f"'{job}'", sql, job)
        for line in crontab.splitlines():
            if line.strip() and not line.startswith("#"):
                cron = " ".join(line.split()[:5])
                self.assertIn(f"'{cron}'", sql, cron)

    def test_due_picks_the_right_minute(self):
        entries = scheduler.parse_crontab("30 22 * * * python -m memory.harvest\n0 2 * * * python -m memory.doc_ingest\n")
        self.assertEqual(len(scheduler.due(entries, datetime(2026, 12, 14, 22, 30))), 1)
        self.assertEqual(scheduler.due(entries, datetime(2026, 12, 14, 22, 31)), [])

    def test_bad_lines_are_refused_with_a_line_number(self):
        cases = {
            "0 0 * * *": "line 1",
            "0 0 * * * rm -rf data": "only commands",
            "0 0 * * * python other.py": "only commands",
            "0 0 * * * python -m os": "only commands",
            "0 0 * * * python -m memory.heartbeat run --job x -- sh -c id": "only commands",
            "0 0 * * * python -m memory.heartbeat run --job x -- python other.py": "only commands",
            "0 0 * * * python -m memory.heartbeat run --job x -- python -m os": "only commands",
            "0 0 * * * python -m memory.heartbeat run --job x --": "only commands",
            "0 0 * * * python -m memory.heartbeat run --job x sh -c id": "only commands",
            "0 0 * * * python -m memory.heartbeat run --job x python -m memory.harvest": "only commands",
            "0 0 * * * python -m memory.heartbeat run --job x sh -c id -- python -m memory.harvest": "only commands",
            "0 0 * * * python -m memory.heartbeat run --job x --evil 1 -- python -m memory.harvest": "only commands",
            "0 0 * * * python -m memory.harvest -- python -m memory.x -- bash": "only commands",
            "0 0 * * * python -m memory.../../x": "only commands",
            "0 0 * * * python -m memory.Harvest;id": "only commands",
            "0 0 * * * python3 -m memory.harvest": "only commands",
            "0 0 * * * python -m memory.harvest 'unclosed": "line 1",
            "99 0 * * * python -m memory.harvest": "line 1",
            "# ok\n\n0 0 * * * python -m memory.harvest\n61 0 * * * python -m memory.harvest": "line 4",
        }
        for text, expect in cases.items():
            with self.subTest(text):
                with self.assertRaises(ValueError) as cm:
                    scheduler.parse_crontab(text)
                self.assertIn(expect, str(cm.exception))

    def test_wrapped_memory_commands_are_allowed(self):
        (e,) = scheduler.parse_crontab("0 0 * * * python -m memory.heartbeat run --job h -- python -m memory.harvest --dry-run")
        self.assertEqual(e.argv[-2:], ["memory.harvest", "--dry-run"])

    def test_comments_and_blank_lines_are_skipped(self):
        self.assertEqual(scheduler.parse_crontab("# a comment\n\n   \n"), [])

    def test_cron_matching_helpers_agree(self):
        c = cronexpr.parse("*/15 9-17 * * 1-5")
        self.assertTrue(c.matches(datetime(2026, 12, 14, 9, 30)))
        self.assertFalse(c.matches(datetime(2026, 12, 13, 9, 30)))  # Sunday


class ProtectChecksTests(unittest.TestCase):
    ROOT = str(ROOT)
    RM = "r" + "m"  # spelled apart so no tool reading this file mistakes a test string for a command

    def blocked(self, tool, **args):
        return protect_checks.decide({"tool_name": tool, "tool_input": args, "cwd": self.ROOT}, self.ROOT) is not None

    def test_edits_to_protected_paths_are_blocked(self):
        for tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            for path in ("checks/recall_golden.json", "schema/schema.sql", ".github/workflows/tests.yml",
                         "./checks/thresholds.json", "checks/../checks/x.json", "CHECKS/x.json",
                         str(ROOT / "checks" / "thresholds.json"), "checks\\thresholds.json",
                         ".claude/settings.json", ".claude/settings.local.json", "claude/hooks/protect_checks.py",
                         "memory/regress.py", "memory/recall.py", "tests/test_core.py", "tests/helpers.py",
                         ".github/CODEOWNERS", "MEMORY/Regress.py", "memory/db.py", "memory/config.py",
                         "memory_mcp/memory_vector.py", "tools/privacy_scan.py", "runner/crontab", "runner/schedule.py",
                         "examples/demo.py", ".git/config", ".git/hooks/pre-commit", ".gitleaks.toml", ".gitignore",
                         "pyproject.toml", "docker-compose.yml", ".env.example", "MEMORY/Db.py", "Memory_MCP/x.py",
                         "claude/hooks/run_hook.sh", str(ROOT / "memory" / "config.py")):
                with self.subTest(tool=tool, path=path):
                    self.assertTrue(self.blocked(tool, file_path=path))

    def test_multi_edit_list_is_checked(self):
        self.assertTrue(self.blocked("MultiEdit", file_path="memory/db.py", edits=[{"file_path": "checks/x.json"}]))

    def test_other_files_are_allowed(self):
        for path in ("README.md", "checksum.txt", "my_checks/x.json", "D:/other/checks/a", "docs/schema-notes.md",
                     "claude/CLAUDE.md", "HANDOVER.md", "PROJECT-MEMORY.md", "MEMORY-INDEX.md", "LESSONS_LEARNED.md",
                     "data/memory.db", "data/projects/bakery/memory/oven_notes.md", "projects/bakery/memory/x.md",
                     "projects/bakery/LESSONS_LEARNED.md", ".env", "memory_notes.md", "tools.md", "examples.txt",
                     "claude/skills/project-memory/SKILL.md"):
            with self.subTest(path):
                self.assertFalse(self.blocked("Edit", file_path=path))

    def test_a_path_that_escapes_with_dots_is_resolved(self):
        self.assertTrue(self.blocked("Write", file_path="memory/../checks/x.json"))
        self.assertFalse(self.blocked("Write", file_path="checks/../projects/x.md"))
        self.assertTrue(self.blocked("Write", file_path="projects/../memory/x.py"))

    def test_shell_writes_are_blocked(self):
        rm = self.RM
        for cmd in ("echo 1 > checks/x.json", "echo 1 >> schema/schema.sql", "sed -i s/a/b/ checks/thresholds.json",
                    f"{rm} -rf schema", "mv checks/a.json /tmp/a", "cp x .github/workflows/tests.yml",
                    "python -c \"open('checks/t.json','w').write('1')\"", "tee checks/x.json", "cat a | tee schema/s.sql",
                    "touch .github/x", "git checkout -- checks/", "git restore checks/thresholds.json",
                    "echo x>checks/t", "echo x 2>checks/t", "echo x 1>checks/t", "echo x &>checks/t",
                    "dd if=x of=checks/a", "curl -o checks/x https://example.com", "sed -i x .claude/settings.json",
                    f"{rm} memory/regress.py", f"{rm} claude/hooks/protect_checks.py", "echo hi > tests/x.py",
                    "Set-Content checks/x 1", "Remove-Item -Recurse tests", "Copy-Item x -Destination .claude/settings.json",
                    "sed -i s/a/b/ memory/config.py", "echo x > memory/config.py", "echo x > .git/hooks/pre-commit",
                    "cp x pyproject.toml", "echo x >> .env.example", "tee docker-compose.yml", "cp x .gitleaks.toml",
                    "python examples/demo.py > tests/x", "sed -i x runner/crontab", "echo x > tools/privacy_scan.py",
                    f"{rm} -rf memory_mcp", "echo x > ./memory/db.py", "echo x > --output=memory/x",
                    "echo x > " + str(ROOT / "memory" / "x.py"), "echo x > " + str(ROOT).replace("\\", "/") + "/memory/x.py",
                    "python -c \"open('" + str(ROOT).replace("\\", "/") + "/'+'memory/x.py','w')\"",
                    "python -c \"open('mem'+'ory/x.py','w')\"", "node -e \"require('fs').writeFileSync('tools/x','1')\"",
                    "cp x --target-directory=memory"):
            for tool in ("Bash", "PowerShell"):
                with self.subTest(cmd=cmd, tool=tool):
                    self.assertTrue(self.blocked(tool, command=cmd))

    def test_running_regress_no_longer_excuses_a_write(self):
        # The old hook skipped any command that ran memory.regress; a redirect rode along with it.
        for cmd in ("python -m memory.regress > checks/out", "python -m memory.regress && echo x > checks/t.json",
                    "python -m memory.regress; tee checks/x"):
            with self.subTest(cmd):
                self.assertTrue(self.blocked("Bash", command=cmd))

    def test_every_separator_starts_a_new_part(self):
        rm = self.RM
        for cmd in (f"cat x; {rm} checks/a", f"true & {rm} checks/a", f"cat x || {rm} tests/a",
                    f"cat x && {rm} schema/a", f"cat x\n{rm} checks/a", f"cat x | {rm} checks/a"):
            with self.subTest(cmd):
                self.assertTrue(self.blocked("Bash", command=cmd))

    def test_inline_code_variables_globs_and_xargs_are_blocked(self):
        rm = self.RM
        for cmd in ("python - <<EOF\nopen('checks/x','w')\nEOF", f"{rm} c*", f"{rm} $D/x", f"{rm} ch?cks/x",
                    f"{rm} [c]hecks/x", f"ls | xargs {rm}", f"cat $({rm} -rf checks)", f"echo `{rm} checks/a`",
                    "python -c \"import os; os.remove('che'+'cks/x')\"", "python -c \"open('sch' 'ema/x','w')\""):
            with self.subTest(cmd):
                self.assertTrue(self.blocked("Bash", command=cmd))

    def test_writes_aimed_at_a_folder_that_holds_protected_paths_are_blocked(self):
        rm = self.RM
        for cmd in (f"{rm} -rf .", "cp -r src/ .", "mv memory x", f"{rm} -rf claude", f"cd checks && {rm} thresholds.json",
                    "cd memory && sed -i x regress.py", f"cd $X && {rm} a", "git -C checks checkout .",
                    "git apply p.diff", "git reset --hard HEAD~1", "git stash", f"cd .. && cp -r x {ROOT.name}",
                    "git read-tree HEAD", "git read-tree -m -u HEAD", "git checkout-index -a -f", "git update-index --assume-unchanged x",
                    "git worktree add ../x", "git config core.hooksPath x", "git config alias.st '!sh x'"):
            with self.subTest(cmd):
                self.assertTrue(self.blocked("Bash", command=cmd))

    def test_plain_reads_and_ordinary_work_are_allowed(self):
        rm = self.RM
        for cmd in ("cat checks/thresholds.json", "ls checks | head", "git diff checks/", "grep -r k checks",
                    "python -m memory.regress", "python -m unittest discover -s tests", "python examples/demo.py",
                    "git status", "ls", "cat checks/x 2>/dev/null", "ls checks 2>&1", f"{rm} data/x.bak",
                    "sed -i s/a/b/ projects/bakery/memory/notes.md", "cd projects/bakery && sed -i x PROJECT-MEMORY.md",
                    "git add .", "git commit -m 'fix x'", "git commit -m 'update memory notes and tests'",
                    "python -m memory.recall 'oven' --project bakery", "python tools/privacy_scan.py --quiet .",
                    "echo x > projects/bakery/memory/new.md", "echo x >> HANDOVER.md", "git config --get user.name",
                    "cat memory/db.py", "python -m memory.harvest --dry-run",
                    "git checkout -b feature", "echo hello", "ls *.py", "python -m memory.seed --hash",
                    f"{rm} -rf build", "git log --oneline", "cat checksum.txt", "Get-Content checks/thresholds.json"):
            with self.subTest(cmd):
                self.assertFalse(self.blocked("Bash", command=cmd))

    def test_mcp_tools_are_blocked_when_an_argument_names_a_protected_path(self):
        self.assertTrue(self.blocked("mcp__fs__write_file", path="checks/thresholds.json", content="{}"))
        self.assertTrue(self.blocked("mcp__fs__move_file", source="x", destination=str(ROOT / "tests" / "x.py")))
        self.assertTrue(self.blocked("mcp__fs__edit_file", edits=[{"file": ".claude/settings.json"}]))
        self.assertTrue(self.blocked("mcp__fs__write_file", path="memory/x.py", content="x"))
        self.assertFalse(self.blocked("mcp__fs__write_file", path="projects/bakery/memory/x.md", content="checks are good"))

    def test_any_tool_with_a_command_string_gets_the_shell_check(self):
        rm = self.RM
        for tool in ("Monitor", "SomeFutureTool", "mcp__shell__run_command"):
            with self.subTest(tool):
                self.assertTrue(self.blocked(tool, command=f"{rm} -rf checks"))
                self.assertFalse(self.blocked(tool, command="ls checks"))
        with self.assertRaises(ValueError):
            protect_checks.decide({"tool_name": "Monitor", "tool_input": {"command": ["x"]}}, self.ROOT)

    def test_windows_aliases_of_a_path_are_folded_back(self):
        d = protect_checks.dealias
        self.assertEqual(d("\\\\?\\C:\\x\\memory"), "C:\\x\\memory")
        self.assertEqual(d("//?/C:/x/memory"), "C:/x/memory")
        self.assertEqual(d("\\\\.\\C:\\x"), "C:\\x")
        self.assertEqual(d("\\\\?\\UNC\\srv\\share\\x"), "\\\\srv\\share\\x")
        self.assertEqual(d("\\\\localhost\\C$\\x\\memory"), "C:\\x\\memory")
        self.assertEqual(d("\\\\127.0.0.1\\c$\\x"), "c:\\x")
        self.assertEqual(d("//LOCALHOST/C$/x"), "C:/x")
        self.assertEqual(d("\\\\fileserver\\C$\\x"), "\\\\fileserver\\C$\\x")  # another machine: unchanged
        self.assertEqual(d("memory/x.py"), "memory/x.py")

    def test_aliased_paths_to_protected_files_are_blocked(self):
        target = str(ROOT / "memory" / "config.py")
        aliases = ["\\\\?\\" + target, "//?/" + target.replace("\\", "/")]
        if os.name == "nt" and re.match(r"^[A-Za-z]:", target):
            drive, rest = target[0], target[2:]
            aliases += [f"\\\\localhost\\{drive}$" + rest, f"\\\\127.0.0.1\\{drive.lower()}$" + rest,
                        f"//localhost/{drive}$" + rest.replace("\\", "/")]
        for path in aliases:
            with self.subTest(path):
                self.assertTrue(self.blocked("Write", file_path=path))
        self.assertFalse(self.blocked("Write", file_path="\\\\?\\" + str(ROOT / "projects" / "x.md")))

    def test_when_a_path_cannot_be_placed_file_identity_decides(self):
        # Simulate a path form relpath cannot compare (another drive letter, a UNC path) for a real folder.
        target = str(ROOT / "memory" / "brand_new.py")
        with unittest.mock.patch.object(protect_checks.os.path, "relpath", side_effect=ValueError("different drives")):
            self.assertTrue(self.blocked("Write", file_path=target))
            self.assertFalse(self.blocked("Write", file_path=str(ROOT / "projects" / "brand_new.md")))
            self.assertFalse(self.blocked("Write", file_path=str(ROOT.parent / "elsewhere.txt")))
        # A network path that cannot be read at all is blocked on doubt; one on a missing drive is not.
        real_ident = protect_checks._ident
        offline = lambda path: None if path.replace("\\", "/").startswith("//") else real_ident(path)  # no network
        with unittest.mock.patch.object(protect_checks.os.path, "relpath", side_effect=ValueError("different drives")), \
                unittest.mock.patch.object(protect_checks, "_ident", side_effect=offline):
            self.assertTrue(protect_checks.is_protected("//no-such-host-zz/share/x.py", self.ROOT))
            self.assertFalse(protect_checks.is_protected("Q:/no/such/drive/x.py", self.ROOT))
        self.assertTrue(self.blocked("Write", file_path="a/" * 3000 + "x"))  # too long to judge: blocked

    def test_other_tools_are_ignored(self):
        self.assertFalse(self.blocked("Read", file_path="checks/thresholds.json"))
        self.assertFalse(self.blocked("Grep", pattern="x", path="checks"))

    def run_hook(self, stdin: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "CLAUDE_PROJECT_DIR": self.ROOT}
        return subprocess.run([sys.executable, str(ROOT / "claude" / "hooks" / "protect_checks.py")], input=stdin,
                              capture_output=True, text=True, env=env, timeout=30)

    def test_exit_code_two_blocks_and_zero_allows(self):
        blocked = self.run_hook(json.dumps({"tool_name": "Write", "tool_input": {"file_path": "checks/x.json"}}))
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("Blocked", blocked.stderr)
        allowed = self.run_hook(json.dumps({"tool_name": "Write", "tool_input": {"file_path": "projects/x/HANDOVER.md"}}))
        self.assertEqual(allowed.returncode, 0)

    def test_unreadable_input_fails_closed(self):
        for junk in ("", "not json", "[1, 2]", "null", '{"tool_name": "Write", "tool_input": "x"}',
                     '{"tool_name": 5, "tool_input": {}}'):
            with self.subTest(junk):
                self.assertEqual(self.run_hook(junk).returncode, 2)

    def test_any_error_inside_the_hook_fails_closed(self):
        original = protect_checks.decide

        def broken(payload, root):
            raise KeyError("surprise")

        protect_checks.decide = broken
        self.addCleanup(setattr, protect_checks, "decide", original)
        stdin = io.StringIO(json.dumps({"tool_name": "Write", "tool_input": {"file_path": "memory/x.py"}}))
        with contextlib.redirect_stderr(io.StringIO()) as err, unittest.mock.patch("sys.stdin", stdin):
            self.assertEqual(protect_checks.main(), 2)
        self.assertIn("fail closed", err.getvalue())
        deep: dict = {}
        node = deep
        for _ in range(50):
            node["a"] = {}
            node = node["a"]
        with self.assertRaises(ValueError):
            original({"tool_name": "mcp__x__y", "tool_input": deep}, self.ROOT)

    def test_settings_live_in_dot_claude_and_wire_the_hook_and_the_deny_rules(self):
        self.assertFalse((ROOT / "claude" / "settings.json").exists())
        settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
        (entry,) = settings["hooks"]["PreToolUse"]
        self.assertEqual(entry["matcher"], "*")  # every tool: any input with a "command" string is checked
        (hook,) = entry["hooks"]
        self.assertEqual(hook["onFailure"], "block")  # a hook that cannot start or crashes blocks the call
        self.assertIn("$CLAUDE_PROJECT_DIR/claude/hooks/run_hook.sh", hook["command"])
        self.assertNotIn("defaultMode", json.dumps(settings))

    def test_the_protected_lists_agree(self):
        protected = set(protect_checks.PROTECTED)
        self.assertTrue({"memory", "memory_mcp", "tools", "runner", "examples", "schema", "checks", "tests", ".github",
                         ".claude", "claude/hooks", ".git", ".gitleaks.toml", "pyproject.toml", "docker-compose.yml",
                         ".env.example"} <= protected)
        settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
        deny = {r[len("Edit(/"):-1].removesuffix("/**") for r in settings["permissions"]["deny"]}
        self.assertEqual(deny, protected)
        owners = (ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
        self.assertRegex(owners, r"(?m)^\*\s+@ginogeorge\s*$")
        listed = {m.group(1).strip("/") for m in re.finditer(r"(?m)^(/\S+)\s+@ginogeorge\s*$", owners)}
        self.assertEqual(listed, protected - {".git"})  # .git is never committed, so it needs no owner line
        limits = (ROOT / "claude" / "CLAUDE.md").read_text(encoding="utf-8").split("## Limits you cannot change")[1]
        checks_doc = (ROOT / "checks" / "README.md").read_text(encoding="utf-8")
        for path in protected:
            shown = f"`{path}/`" if path in protect_checks.PROTECTED_DIRS else f"`{path}`"
            self.assertIn(shown, limits, path)
            self.assertIn(shown, checks_doc, path)

    def test_the_hook_runner_picks_a_working_python_and_never_falls_back_after_a_decision(self):
        import shutil
        import stat
        import tempfile
        sh = shutil.which("sh")
        if not sh:
            self.skipTest("no sh on this machine")
        runner = (ROOT / "claude" / "hooks" / "run_hook.sh").as_posix()
        write_memory = json.dumps({"tool_name": "Write", "tool_input": {"file_path": "memory/x.py"}})
        write_notes = json.dumps({"tool_name": "Write", "tool_input": {"file_path": "projects/x/HANDOVER.md"}})
        real = Path(sys.executable).as_posix()

        def run(bins: dict[str, str], stdin: str) -> subprocess.CompletedProcess:
            with tempfile.TemporaryDirectory() as tmp:
                for name, body in bins.items():
                    f = Path(tmp, name)
                    f.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8", newline="\n")
                    f.chmod(f.stat().st_mode | stat.S_IEXEC)
                env = {**os.environ, "PATH": tmp, "CLAUDE_PROJECT_DIR": self.ROOT}
                return subprocess.run([sh, runner], input=stdin, capture_output=True, text=True, env=env, timeout=60)

        none = run({}, write_notes)
        self.assertEqual(none.returncode, 2)
        self.assertIn("no Python 3.11", none.stderr)
        # python3 is a stub that fails (like the Windows store alias); python is real.
        bins = {"python3": "exit 49", "python": f'exec "{real}" "$@"'}
        self.assertEqual(run(bins, write_memory).returncode, 2)
        self.assertEqual(run(bins, write_notes).returncode, 0)
        # python3 is real and blocks; a broken python must never get a second go that could allow.
        bins = {"python3": f'exec "{real}" "$@"', "python": "exit 0"}
        self.assertEqual(run(bins, write_memory).returncode, 2)

    def test_mcp_example_lists_the_three_servers_and_has_no_secrets(self):
        cfg = json.loads((ROOT / "claude" / "mcp.json.example").read_text(encoding="utf-8"))
        servers = cfg["mcpServers"]
        self.assertEqual(sorted(servers), ["memory-sql", "memory-vector", "memory-writer"])
        for s in servers.values():
            self.assertEqual(s["command"], "python")
            self.assertEqual(s["args"][:1], ["-m"])
            self.assertTrue(s["args"][1].startswith("memory_mcp."), s["args"])
            for name, value in s.get("env", {}).items():
                if any(w in name for w in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
                    self.assertEqual(value, "${" + name + "}", name)  # taken from the environment, never written here
        self.assertEqual(servers["memory-vector"]["env"]["QDRANT_API_KEY"], "${QDRANT_API_KEY}")


if __name__ == "__main__":
    unittest.main()
