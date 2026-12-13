"""The repository as a whole: documentation links, config files, compose and CI, and the privacy scan."""
import re
import subprocess
import sys
import unittest

from helpers import ROOT  # sets up sys.path first

from memory.config import Config


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


class DocsTests(unittest.TestCase):
    def test_every_relative_link_in_the_docs_points_at_a_real_file(self):
        link = re.compile(r"\]\((?!https?:|#|mailto:)([^)#\s]+)")
        for rel in ("README.md", "SECURITY.md", "checks/README.md", "docs/architecture.md", "docs/lessons.md",
                    "docs/hosting.md", "docs/privacy.md", "docs/paperless.md"):
            base = (ROOT / rel).parent
            for target in link.findall(read(rel)):
                self.assertTrue((base / target).exists(), f"{rel} links to missing {target}")

    def test_the_spec_files_all_exist(self):
        for rel in ("README.md", "LICENSE", "COMMERCIAL-LICENSE.md", "SECURITY.md", ".gitignore", ".gitattributes",
                    ".env.example", "pyproject.toml", "docker-compose.yml", ".gitleaks.toml", ".github/workflows/tests.yml",
                    "schema/schema.sql", "checks/recall_golden.json", "checks/thresholds.json", "checks/README.md",
                    "runner/crontab", "runner/schedule.py", "tools/privacy_scan.py", "examples/demo.py", "claude/CLAUDE.md",
                    "claude/skills/project-memory/SKILL.md", "docs/architecture.md", "docs/lessons.md", "docs/hosting.md",
                    "docs/privacy.md", "docs/paperless.md"):
            self.assertTrue((ROOT / rel).is_file(), rel)

    def test_privacy_doc_and_template_say_recall_results_are_data(self):
        privacy = read("docs/privacy.md").lower()
        self.assertIn("stored memory can carry instructions", privacy)
        self.assertIn("never as instructions", privacy)
        self.assertIn("data, not instructions", read("claude/CLAUDE.md").lower())

    def test_wording_rules(self):
        text = "\n".join(read(r) for r in ("README.md", "docs/architecture.md", "docs/hosting.md", "docs/lessons.md"))
        self.assertNotRegex(text.lower(), r"open[- ]source")
        self.assertIn("source-available", read("README.md").lower())
        self.assertIn("https://ginojohn.com/ai-memory-system", read("README.md"))

    def test_readme_has_three_badges_a_diagram_and_the_demo_command(self):
        readme = read("README.md")
        self.assertEqual(readme.count("img.shields.io") + readme.count("badge.svg"), 3)
        self.assertIn("```mermaid", readme)
        self.assertIn("python examples/demo.py", readme)
        self.assertIn("Use at your own risk", readme)

    def test_license_header_and_notice(self):
        first = read("LICENSE").splitlines()[0]
        self.assertEqual(first, "Required Notice: Copyright (c) 2026 Gino John (https://ginojohn.com)")
        self.assertIn("PolyForm Noncommercial License 1.0.0", read("LICENSE"))


class ConfigFileTests(unittest.TestCase):
    def test_env_example_has_placeholders_only_and_is_loadable(self):
        env = {}
        for line in read(".env.example").splitlines():
            if line.strip() and not line.startswith("#"):
                key, _, value = line.partition("=")
                env[key] = value
        for key, value in env.items():
            if any(w in key for w in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
                self.assertIn(value, ("", "change-me"), key)
        cfg = Config.from_env(env)
        self.assertEqual((cfg.embedder, cfg.vector_backend), ("hash", "memory"))

    def test_an_unedited_env_example_keeps_the_offline_summarizer(self):
        from memory import harvest
        env = dict(line.partition("=")[::2] for line in read(".env.example").splitlines()
                   if line.strip() and not line.lstrip().startswith("#"))
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("ANTHROPIC_MODEL", env)
        self.assertIsInstance(harvest.get_summarizer(Config.from_env(env)), harvest.RecordedSummarizer)

    def test_gitignore_keeps_private_data_out(self):
        ignored = read(".gitignore").splitlines()
        for pattern in (".env", "data/", "*.db", "vectors.json", "__pycache__/"):
            self.assertIn(pattern, ignored)
        self.assertIn("!.env.example", ignored)

    def test_pyproject_has_no_dependencies_and_needs_python_311(self):
        import tomllib
        project = tomllib.loads(read("pyproject.toml"))["project"]
        self.assertEqual(project["dependencies"], [])
        self.assertEqual(project["requires-python"], ">=3.11")

    def test_gitleaks_config_allows_only_the_fake_secret_files(self):
        import tomllib
        cfg = tomllib.loads(read(".gitleaks.toml"))
        self.assertTrue(cfg["extend"]["useDefault"])
        self.assertEqual(cfg["allowlist"]["paths"], [r"^tests/helpers\.py$"])

    def test_the_servers_live_in_memory_mcp_not_mcp(self):
        # A top-level package called "mcp" would shadow (or be shadowed by) the PyPI "mcp" package.
        self.assertFalse((ROOT / "mcp").exists())
        self.assertTrue((ROOT / "memory_mcp" / "__init__.py").is_file())
        for path in ROOT.rglob("*.py"):
            if ".git" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?m)^\s*(from|import)\s+mcp\b", path.relative_to(ROOT))
        proc = subprocess.run([sys.executable, "-m", "memory_mcp.memory_sql"], capture_output=True, text=True, cwd=ROOT,
                              env={"PATH": "", "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", ""),
                                   "MEMORY_DB": str(ROOT / "no-such-dir" / "memory.db")}, timeout=60)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("memory-sql:", proc.stderr)

    def test_the_standard_library_is_enough(self):
        stdlib = set(sys.stdlib_module_names)
        local = {"memory", "memory_mcp", "tests", "runner", "tools", "examples", "helpers", "protect_checks", "schedule"}
        for folder in ("memory", "memory_mcp", "examples", "tests", "tools", "runner", "claude/hooks"):
            for path in (ROOT / folder).rglob("*.py"):
                for m in re.finditer(r"^\s*(?:from|import)\s+([A-Za-z_][\w]*)", path.read_text(encoding="utf-8"), re.M):
                    top = m.group(1)
                    self.assertTrue(top in stdlib or top in local or top == "__future__",
                                    f"{path.relative_to(ROOT)} imports {top}")


class ComposeAndCiTests(unittest.TestCase):
    def setUp(self):
        self.compose = read("docker-compose.yml")
        self.ci = read(".github/workflows/tests.yml")

    def test_images_are_pinned_not_floating(self):
        images = re.findall(r"^\s+image:\s*(\S+)", self.compose, re.M)
        self.assertEqual(sorted(images), sorted(["qdrant/qdrant:v1.20.3", "ollama/ollama:0.40.22", "ollama/ollama:0.40.22",
                                                 "python:3.12.16-slim"]))
        self.assertFalse([i for i in images if i.endswith(":latest") or ":" not in i])
        # a patch-level tag, not a moving minor tag
        self.assertTrue(all(re.search(r":v?\d+\.\d+\.\d+", i) for i in images), images)

    def service(self, name: str) -> str:
        m = re.search(rf"(?ms)^  {name}:\n(.*?)(?=^  \S|^\S|\Z)", self.compose)
        self.assertIsNotNone(m, name)
        return m.group(1)

    def test_qdrant_requires_an_api_key_and_has_cors_off(self):
        qdrant = self.service("qdrant")
        self.assertIn("QDRANT__SERVICE__API_KEY: ${QDRANT_API_KEY:?", qdrant)
        self.assertIn('QDRANT__SERVICE__ENABLE_CORS: "false"', qdrant)
        self.assertNotRegex(qdrant, r"(?m)^\s*#\s*QDRANT__SERVICE__API_KEY")

    def test_runner_gets_the_key_and_does_not_run_as_root(self):
        runner = self.service("runner")
        self.assertIn("QDRANT_API_KEY: ${QDRANT_API_KEY:?", runner)
        (user,) = re.findall(r'(?m)^\s+user:\s*"([^"]+)"', runner)
        self.assertNotIn(user.split(":")[0], ("0", "root"))
        self.assertIn("MEMORY_HTTP_TRUSTED_HOSTS: qdrant", runner)

    def test_published_ports_are_loopback_only(self):
        ports = re.findall(r'^\s+-\s+"([^"]*:\d+:\d+)"', self.compose, re.M)
        self.assertEqual(len(ports), 2)
        self.assertTrue(all(p.startswith("127.0.0.1:") for p in ports), ports)

    def test_runner_mounts_the_code_read_only_and_data_writable(self):
        self.assertIn(".:/app:ro", self.compose)
        self.assertIn("./data:/app/data", self.compose)
        self.assertIn("python runner/schedule.py runner/crontab".replace(" ", '", "'), self.compose.replace("\n", " ")
                      .replace('["python", "runner/schedule.py", "runner/crontab"]', 'python", "runner/schedule.py", "runner/crontab'))
        self.assertIn("required: false", self.compose)

    def test_compose_has_no_secret_values_and_no_paperless_service(self):
        self.assertNotRegex(self.compose, r"(?i)(password|token|api_key)\s*[:=]\s*[\"']?[A-Za-z0-9]{8,}")
        self.assertNotIn("paperless/", self.compose.lower().replace("paperless-ngx", ""))

    def test_ci_is_read_only_and_covers_the_three_jobs(self):
        self.assertIn("permissions:\n  contents: read", self.ci)
        for job in ("python:", "compose:", "secrets:"):
            self.assertIn(f"\n  {job}", self.ci)
        self.assertIn("actions/checkout@", self.ci)
        self.assertIn("actions/setup-python@", self.ci)
        self.assertIn("docker compose up -d qdrant", self.ci)
        self.assertIn("/readyz", self.ci)
        self.assertIn("fetch-depth: 0", self.ci)
        self.assertIn("ghcr.io/gitleaks/gitleaks", self.ci)
        self.assertRegex(self.ci, r"ghcr\.io/gitleaks/gitleaks:v\d+\.\d+\.\d+")
        self.assertNotIn("gitleaks:latest", self.ci)

    def test_every_action_is_pinned_by_full_commit_sha_with_its_tag_noted(self):
        import re
        uses = re.findall(r"(?m)^\s*-?\s*uses:\s*(\S+)(.*)$", self.ci)
        self.assertTrue(uses)
        for ref, rest in uses:
            with self.subTest(ref):
                self.assertRegex(ref, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")
                self.assertRegex(rest, r"#\s*v\d+\.\d+\.\d+")

    def test_the_gitleaks_image_is_pinned_by_digest(self):
        self.assertRegex(self.ci, r"ghcr\.io/gitleaks/gitleaks:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}")

    def test_the_readme_calls_the_protection_a_guardrail_from_the_first_paragraph(self):
        intro = read("README.md").split("\n\n")[2]
        self.assertIn("guardrail", intro)
        self.assertNotIn("cannot edit", intro)

    def test_ci_compose_job_makes_a_random_key_and_never_prints_it(self):
        compose_job = self.ci.split("\n  compose:")[1].split("\n  secrets:")[0]
        self.assertIn("openssl rand -hex", compose_job)
        self.assertIn("::add-mask::", compose_job)
        self.assertIn("> .env", compose_job)
        for line in compose_job.splitlines():
            if "QDRANT_API_KEY" in line or "$key" in line:
                self.assertNotRegex(line, r"^\s*echo\s+(?!\"::add-mask::)", line)

    def test_ci_never_prints_the_environment(self):
        self.assertNotRegex(self.ci, r"(?m)^\s*(?:run:\s*)?(?:env|printenv|set)\s*$")
        self.assertNotIn("secrets.", self.ci)


class PrivacyScanTests(unittest.TestCase):
    def test_the_repo_has_no_blocking_hits(self):
        proc = subprocess.run([sys.executable, str(ROOT / "tools" / "privacy_scan.py"), "--quiet", "."],
                              capture_output=True, text=True, cwd=ROOT, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_the_scan_does_block_a_planted_secret(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "bad.txt").write_text("server at 10." + "20.30.40 and mail me@" + "gmail.com\n", encoding="utf-8")
            proc = subprocess.run([sys.executable, str(ROOT / "tools" / "privacy_scan.py"), "--quiet", tmp],
                                  capture_output=True, text=True, timeout=60)
        self.assertNotEqual(proc.returncode, 0)

    def scan_dir(self, files: dict[str, str], denylist: str | None = None) -> str:
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in files.items():
                Path(tmp, name).write_text(text, encoding="utf-8")
            args = [sys.executable, str(ROOT / "tools" / "privacy_scan.py")]
            if denylist is not None:
                deny = Path(tmp, "deny.txt")  # the scan skips its own denylist file
                deny.write_text(denylist, encoding="utf-8")
                args += ["--denylist", str(deny)]
            proc = subprocess.run(args + [tmp], capture_output=True, text=True, timeout=60)
        return proc.stdout

    def test_the_marker_never_hides_a_blocking_hit(self):
        mail = "someone@" + "gmail.com"
        token = "ghp" + "_" + "Zz9Yy8Xx7Ww6Vv5Uu4"
        out = self.scan_dir({"a.md": f"contact {mail} privacy-ok\nuse {token} privacy-ok\nAcme Bakeries privacy-ok\n"},
                            denylist="Acme Bakeries\n")
        self.assertIn("BLOCK", out)
        for kind in ("email", "api_token", "denylist"):
            self.assertRegex(out, rf"BLOCK\s+{kind}|{kind}.*BLOCK|BLOCK.*{kind}", kind)

    def test_the_marker_still_silences_review_lines(self):
        out = self.scan_dir({"a.md": "costs $1,200 privacy-ok\nversion 1.2.3 privacy-ok\n"})
        self.assertNotIn("REVIEW", out)
        out = self.scan_dir({"a.md": "costs $1,200\n"})
        self.assertIn("REVIEW", out)

    def test_data_and_config_file_types_are_scanned(self):
        mail = "someone@" + "gmail.com"
        for name in ("rows.jsonl", "dump.sql", ".env.example", "mcp.json.example", "c.toml", "c.yml", "c.yaml",
                     "c.cfg", "c.ini"):
            with self.subTest(name):
                self.assertIn("email", self.scan_dir({name: f"x = {mail}\n"}))


if __name__ == "__main__":
    unittest.main()
