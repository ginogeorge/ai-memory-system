"""The demo must run offline, quickly, and tell the story it promises."""
import subprocess
import sys
import time
import unittest

from helpers import ROOT  # sets up sys.path first


class DemoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        start = time.monotonic()
        cls.proc = subprocess.run([sys.executable, str(ROOT / "examples" / "demo.py")], capture_output=True, text=True,
                                  cwd=ROOT, timeout=60)
        cls.seconds = time.monotonic() - start

    def test_exits_cleanly_and_fast(self):
        self.assertEqual(self.proc.returncode, 0, self.proc.stderr)
        self.assertLess(self.seconds, 10)
        self.assertEqual(self.proc.stderr.strip(), "")

    def test_all_seven_sections_are_there(self):
        for n in range(1, 8):
            self.assertRegex(self.proc.stdout, rf"(?m)^{n}\. ")

    def test_the_story_it_tells(self):
        out = self.proc.stdout
        self.assertIn("0 embeddings on the second night", out)
        self.assertIn("[REDACTED:api_token]", out)
        self.assertIn("key present in SQL or vectors       : no", out)
        self.assertIn("this server is read-only", out)
        self.assertIn("1 problem: doc_ingest", out)
        self.assertIn("PASS", out)

    def test_output_is_plain_ascii_so_any_terminal_shows_it(self):
        self.proc.stdout.encode("ascii")


if __name__ == "__main__":
    unittest.main()
