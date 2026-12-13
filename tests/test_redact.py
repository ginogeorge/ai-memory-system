"""The secret scanner: what it must catch, what it must leave alone, and that it never repeats a value."""
import unittest

import helpers as h  # sets up sys.path first
from helpers import (fake_api_key, fake_aws_key, fake_github_token, fake_jwt, fake_password_line,
                     fake_password_value, fake_private_key)

from memory import redact


def kinds(text: str) -> list[str]:
    return [f.kind for f in redact.scan(text)]


class CatchTests(unittest.TestCase):
    def test_private_key_block(self):
        text = f"before\n{fake_private_key()}\nafter"
        self.assertEqual(kinds(text), ["private_key"])
        out, _ = redact.clean(text)
        self.assertEqual(out, "before\n[REDACTED:private_key]\nafter")

    def test_unterminated_private_key_is_redacted_to_the_end(self):
        self.assertEqual(kinds(h.fake_unterminated_key()), ["private_key"])

    def test_github_token(self):
        self.assertEqual(kinds(f"use {fake_github_token()} to push"), ["api_token"])

    def test_generic_sk_key_with_digits(self):
        self.assertEqual(kinds(f"key is {fake_api_key()}"), ["api_token"])

    def test_aws_key(self):
        self.assertEqual(kinds(f"aws {fake_aws_key()} here"), ["aws_key"])

    def test_jwt(self):
        self.assertEqual(kinds(f"Authorization: Bearer {fake_jwt()}"), ["jwt"])

    def test_password_assignment_forms(self):
        for line in h.fake_assignment_lines():
            with self.subTest(line):
                self.assertEqual(kinds(line), ["secret_assignment"])

    def test_assignment_redacts_only_the_value(self):
        out, found = redact.clean(fake_password_line())
        self.assertEqual(out, "pass" "word = [REDACTED:secret_assignment]")
        self.assertEqual(len(found), 1)

    def test_url_with_credentials(self):
        text = "connect to " + h.fake_url_with_password()
        out, found = redact.clean(text)
        self.assertEqual([f.kind for f in found], ["url_credentials"])
        self.assertEqual(out, "connect to postgres://[REDACTED:url_credentials]@db.example.com/app")

    def test_long_random_string_next_to_a_key_word(self):
        text, _ = h.fake_random_near_key()
        self.assertEqual(kinds(text), ["high_entropy"])

    def test_a_random_string_right_after_an_equals_sign_is_caught(self):
        _, value = h.fake_random_near_key()
        out, found = redact.clean("signingkey=" + value)
        self.assertEqual([f.kind for f in found], ["high_entropy"])
        self.assertNotIn(value, out)

    def test_findings_have_line_numbers_and_no_values(self):
        text = "line one\nline two\n" + fake_password_line() + "\n"
        (finding,) = redact.scan(text)
        self.assertEqual(finding.line, 3)
        self.assertNotIn(fake_password_value()[:7], repr(finding))

    def test_several_findings_in_one_text(self):
        text = f"a {fake_github_token()} b {fake_aws_key()} c"
        out, found = redact.clean(text)
        self.assertEqual(len(found), 2)
        self.assertEqual(out, "a [REDACTED:api_token] b [REDACTED:aws_key] c")


class ShapeTests(unittest.TestCase):
    """Every shape the security review listed. Each value must be gone from the cleaned text."""

    def gone(self, text: str, value: str, kind: str) -> None:
        out, found = redact.clean(text)
        self.assertIn(kind, [f.kind for f in found], text)
        self.assertNotIn(value, out)

    def test_env_style_lines(self):
        for line in h.fake_env_lines():
            with self.subTest(line):
                value = line.split("=", 1)[-1] if "=" in line else line.split(":", 1)[-1]
                self.gone(line, value.strip().strip("'"), "secret_assignment")

    def test_env_style_lines_leave_numbers_and_placeholders(self):
        for line in ("MAX_TOKENS=4096", "PAPERLESS_TOKEN=change-me", "QDRANT_API_KEY=", "VOYAGE_API_KEY=change-me  # x",
                     "API_KEY=${API_KEY}", "the TOKEN budget is tight"):
            with self.subTest(line):
                self.assertEqual(redact.scan(line), [])

    def test_private_key_blocks_of_every_kind(self):
        for block in (h.fake_pgp_key(), h.fake_openssh_key(), h.fake_putty_key(), fake_private_key()):
            with self.subTest(block[:20]):
                out, found = redact.clean(f"before\n{block}\nafter")
                self.assertEqual([f.kind for f in found], ["private_key"])
                self.assertEqual(out, "before\n[REDACTED:private_key]\nafter")

    def test_quoted_values_with_spaces_are_fully_redacted(self):
        text, value = h.fake_quoted_password()
        self.gone(text, value, "secret_assignment")
        for word in value.split():
            self.assertNotIn(word, redact.clean(text)[0])

    def test_azure_account_key_and_sas(self):
        text, key = h.fake_azure_connection()
        self.gone(text, key, "azure_key")
        self.gone(h.fake_azure_sas(), "AbCdEf123456", "azure_key")

    def test_slack_and_discord_webhooks(self):
        for url in (h.fake_slack_webhook(), h.fake_discord_webhook()):
            with self.subTest(url[:30]):
                self.gone(f"post to {url} please", url.rsplit("/", 1)[-1], "webhook_url")

    def test_google_oauth_token(self):
        self.gone(f"token {h.fake_google_oauth()} expires", h.fake_google_oauth(), "api_token")

    def test_telegram_bot_token(self):
        url, token = h.fake_telegram_url()
        self.gone(url, token, "api_token")
        self.gone("bare " + token, token, "api_token")

    def test_twilio_api_key(self):
        self.gone(f"twilio {h.fake_twilio_key()} ok", h.fake_twilio_key(), "api_token")

    def test_basic_and_bearer_authorization_headers(self):
        for text, value in (h.fake_basic_auth(), h.fake_bearer()):
            with self.subTest(text[:20]):
                self.gone(text, value, "auth_header")

    def test_mysql_password_on_the_command_line(self):
        text, value = h.fake_mysql_command()
        self.gone(text, value, "cli_password")
        self.assertEqual(redact.scan("mysql -u root -p shop"), [])  # -p alone asks for the password

    def test_connection_string_without_a_scheme(self):
        text, cred = h.fake_connection_string()
        self.gone(text, cred, "url_credentials")
        self.assertEqual(redact.scan("write to someone@example.com about 10:30"), [])

    def test_full_width_and_zero_width_tricks_are_seen_through(self):
        token = fake_github_token()
        wide = "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in token)
        split = token[:6] + "\u200b" + token[6:12] + "\u2060" + token[12:]
        for disguised in (wide, split):
            with self.subTest(disguised[:4]):
                text = f"use {disguised} to push"
                out, found = redact.clean(text)
                self.assertEqual([f.kind for f in found], ["api_token"])
                self.assertEqual(out, "use [REDACTED:api_token] to push")

    def test_every_invisible_character_is_seen_through(self):
        token = fake_github_token()
        invisible = ["\u200e", "\u2062", "\u00ad", "\U000e0041", "\ufe0f", "\ufe00", "\U000e0100", "\U000e01ef",
                     "\u3164", "\uffa0", "\u115f", "\u1160", "\u180e", "\u061c", "\u2066"]
        for ch in invisible:
            with self.subTest(hex(ord(ch))):
                text = f"use {token[:7]}{ch}{token[7:14]}{ch}{token[14:]} to push"
                out, found = redact.clean(text)
                self.assertEqual([f.kind for f in found], ["api_token"])
                self.assertEqual(out, "use [REDACTED:api_token] to push")


class SpeedTests(unittest.TestCase):
    """No rule may take more than linear time: 100 KB of hostile text must not stall a job."""

    N = 100_000
    INPUTS = {
        "KEY": "KEY", "KEY=": "KEY=", "sk-": "sk-", "a": "a", "eyJ-": "eyJ-", "mysql ": "mysql ",
        "hex": "0123456789abcdef", "a:": "a:", "a:b@": "a:b@", "x://": "x://", "token ": "token ",
        "password=": "password=", "bearer ": "bearer ", "a.": "a.", "1:": "1234567890:", "AccountKey=": "AccountKey=",
        "authorization: basic ": "authorization: basic ", "A_": "A_", "key aaa": "key " + "a" * 23 + " ",
        "-----BEGIN": "-----BEGIN RSA " + "PRIVATE KEY-----", "PuTTY": "PuTTY-User-Key-File-2:", "-----END ": "-----END ",
    }

    def inputs(self):
        for name, unit in self.INPUTS.items():
            yield name, unit * (self.N // len(unit) + 1)
        yield "a then scheme", "a" * self.N + "://"
        yield "env line", "A_KEY= " + "x " * (self.N // 2)
        yield "mysql then spaces", "mysql " + " a" * (self.N // 2)

    def test_every_rule_finishes_fast_on_hostile_input(self):
        import time
        rules = list(redact._BLOCK_RULES) + list(redact._RULES) + [redact._Rule("near", redact._NEAR_KEYWORD)]
        for name, text in self.inputs():
            for i, rule in enumerate(rules):
                t0 = time.perf_counter()
                for _ in rule.rx.finditer(text):
                    pass
                with self.subTest(input=name, rule=i):
                    self.assertLess(time.perf_counter() - t0, 0.5)

    def test_clean_finishes_fast_on_hostile_input(self):
        import time
        for name, text in self.inputs():
            t0 = time.perf_counter()
            redact.clean(text)
            with self.subTest(name):
                self.assertLess(time.perf_counter() - t0, 1.5)

    def test_every_windowed_rule_has_a_bounded_match_length(self):
        import re._parser as parser  # Python 3.11+
        for rule in list(redact._RULES) + [redact._Rule("near", redact._NEAR_KEYWORD)]:
            with self.subTest(rule.rx.pattern[:40]):
                low, high = parser.parse(rule.rx.pattern, rule.rx.flags).getwidth()
                self.assertLess(high, redact.OVERLAP)

    def test_secrets_on_and_around_every_window_edge_are_found(self):
        token = fake_github_token()
        step = redact.WINDOW - redact.OVERLAP
        for edge in (redact.WINDOW, step, step + redact.WINDOW, 2 * step + redact.WINDOW):
            for shift in (-len(token) - 1, -len(token) // 2, -1, 0, 1):
                pos = edge + shift
                text = "word " * (pos // 5) + " " * (pos % 5) + token + " tail " * 50
                with self.subTest(edge=edge, shift=shift):
                    out, found = redact.clean(text)
                    self.assertNotIn(token, out)
                    self.assertEqual([f.kind for f in found], ["api_token"])

    def test_a_private_key_longer_than_a_window_is_redacted_whole(self):
        head, foot = "-----BEGIN " + "OPENSSH PRIVATE KEY-----", "-----END " + "OPENSSH PRIVATE KEY-----"
        body = "\n".join("QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo" for _ in range(3000))
        out, found = redact.clean(f"before\n{head}\n{body}\n{foot}\nafter")
        self.assertEqual(out, "before\n[REDACTED:private_key]\nafter")


class LeaveAloneTests(unittest.TestCase):
    def test_plain_prose(self):
        self.assertEqual(redact.scan("We repaired the oven in September and the loaves are fine."), [])

    def test_placeholders_are_not_secrets(self):
        for line in ("PAPERLESS_TOKEN=change-me", "api_key = ${API_KEY}", "token = os.environ['X']", "password: <your password>",
                     "QDRANT_API_KEY=", "secret: none", "token = getenv(name)"):
            with self.subTest(line):
                self.assertEqual(redact.scan(line), [])

    def test_words_that_only_contain_a_key_word(self):
        for line in ("max_tokens = 1000", "the token budget is tight", "a secret garden", "the password manager holds it",
                     "tokens_used: 123456"):
            with self.subTest(line):
                self.assertEqual(redact.scan(line), [])

    def test_a_hash_with_no_key_word_nearby(self):
        self.assertEqual(redact.scan("content_hash is 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"), [])

    def test_sk_prefix_inside_a_word(self):
        self.assertEqual(redact.scan("the task-management-system-overview-2026 page"), [])

    def test_version_strings_and_short_values(self):
        self.assertEqual(redact.scan(h.fake_short_password_line()), [])

    def test_clean_is_idempotent(self):
        once, _ = redact.clean(f"{fake_password_line()} and {fake_github_token()}")
        twice, found = redact.clean(once)
        self.assertEqual(once, twice)
        self.assertEqual(found, [])

    def test_clean_all_counts(self):
        out, n = redact.clean_all(["fine", f"x {fake_aws_key()}"])
        self.assertEqual(n, 1)
        self.assertEqual(out[0], "fine")


if __name__ == "__main__":
    unittest.main()
