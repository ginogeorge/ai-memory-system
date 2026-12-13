"""Shared test setup: a seeded sample built once, copied per test, and fake secrets built at run time."""
from __future__ import annotations

import atexit
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for extra in (ROOT, ROOT / "claude" / "hooks", ROOT / "runner"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from memory import seed  # noqa: E402
from memory.config import Config  # noqa: E402
from memory.context import Context, open_context  # noqa: E402
from memory.embed import HashEmbedder  # noqa: E402
from memory.vector import MemoryStore  # noqa: E402

NOW = datetime(2026, 12, 14, 23, 0, 0)
_template: Path | None = None


def clock(moment: datetime = NOW):
    return lambda: moment


def make_ctx(directory: str | Path, **overrides) -> Context:
    """An empty context: schema only, in-memory vectors, hash embedder, fixed clock."""
    cfg = Config.for_dir(directory, **overrides)
    return open_context(cfg, store=MemoryStore(), embedder=HashEmbedder(), now=clock())


def _build_template() -> Path:
    global _template
    if _template is None:
        _template = Path(tempfile.mkdtemp(prefix="ams-template-"))
        atexit.register(shutil.rmtree, _template, ignore_errors=True)
        cfg = Config.for_dir(_template)
        ctx = open_context(cfg, store=MemoryStore(_template / "vectors.json"), embedder=HashEmbedder(), now=clock())
        seed.seed(ctx)
        ctx.close()
    return _template


class TempDirCase(unittest.TestCase):
    """Gives each test its own temporary folder."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ams-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)


class SeededCase(TempDirCase):
    """Each test gets its own copy of the fully seeded sample (jobs already run)."""

    def setUp(self) -> None:
        super().setUp()
        self.work = self.tmp / "data"
        shutil.copytree(_build_template(), self.work)
        cfg = Config.for_dir(self.work)
        self.ctx = open_context(cfg, store=MemoryStore(self.work / "vectors.json"), embedder=HashEmbedder(), now=clock())
        self.addCleanup(self.ctx.close)


# Fake secrets are assembled from pieces so no complete one sits in the source file.
def fake_github_token() -> str:
    return "ghp_" + "Ab1Cd2Ef3Gh4" * 3  # privacy-ok


def fake_aws_key() -> str:
    return "AKIA" + "IOSFODNN7" + "EXAMPLE"  # privacy-ok


def fake_api_key() -> str:
    return "sk-" + "demo1234" * 4  # privacy-ok


def fake_jwt() -> str:
    return "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiJkZW1vIn0" + "." + "c2lnbmF0dXJlMTIz"  # privacy-ok


def fake_private_key() -> str:
    head = "-----BEGIN RSA PRIVATE" + " KEY-----"
    foot = "-----END RSA PRIVATE" + " KEY-----"
    return f"{head}\nMIIBOgIBAAJBAKdemoDEMOdemoDEMO\n{foot}"  # privacy-ok


FAKE_KEY = "fake-" + "key-" + "for-tests"  # privacy-ok


def fake_password_line() -> str:
    return "pass" + "word = correct-" + "horse-battery"  # privacy-ok


# More fake secrets, one per shape the scanner must catch. Each is joined from pieces at run time,
# so no file holds a complete secret-shaped string; tests/helpers.py is the only file the
# secret scanners are told to skip.
def _j(*parts: str) -> str:
    return "".join(parts)


def fake_password_value() -> str:
    return _j("correct-", "horse-", "battery")


def fake_assignment_lines() -> list[str]:
    return [_j("pass", "word = ", fake_password_value()), _j("PASS", "WORD: hunter22", "hunter"),
            _j("api", '_key="abcd1234', 'efgh5678"'), _j("export MY_SEC", "RET=s3cr3t", "value99"),
            _j('{"tok', 'en": "tok_abc', 'def123456"}'), _j("pass", "wd:abc", "12345")]


def fake_env_lines() -> list[str]:
    return [_j("DB_PASS", "WORD=Tr0ub4dor", "Value"), _j("STRIPE_SEC", "RET_KEY=whsec", "Abc123Def456"),
            _j("SMTP_PASS=", "mailpass", "2026"), _j("GPG_PASS", "PHRASE: long phrase ", "here-77"),
            _j("SERVICE_TOK", "EN = 'abc def ghi 123'")]


def fake_quoted_password() -> tuple[str, str]:
    value = _j("correct horse ", "battery staple")
    return _j("pass", 'word = "', value, '"'), value


def fake_pgp_key() -> str:
    return _j("-----BEGIN PGP PRI", "VATE KEY BLOCK-----\n\nlQOYBGdemoDEMO\n=abcd\n-----END PGP PRI",
              "VATE KEY BLOCK-----")


def fake_openssh_key() -> str:
    return _j("-----BEGIN OPENSSH PRI", "VATE KEY-----\nb3BlbnNzaC1rZXktdjEdemo\n-----END OPENSSH PRI",
              "VATE KEY-----")


def fake_putty_key() -> str:
    return _j("PuTTY-User-", "Key-File-3: ssh-ed25519\nEncryption: none\nComment: demo\nPublic-Lines: 2\nAAAAC3demo\n",
              "Private-Lines: 1\nAAAAIdemoPRIVATEpart\nPrivate-MAC: ", "0a1b2c3d" * 8)


def fake_azure_connection() -> tuple[str, str]:
    key = _j("q1W2e3R4t5Y6", "u7I8o9P0aSdF", "gHjKlZxCvBnM==")
    return _j("DefaultEndpointsProtocol=https;AccountName=demo;Account", "Key=", key,
              ";EndpointSuffix=core.example.net"), key


def fake_azure_sas() -> str:
    return _j("Endpoint=sb://demo.example.net/;SharedAccess", "Signature=sv%3D2026", "%26sig%3DAbCdEf123456")


def fake_slack_webhook() -> str:
    return _j("https://hooks.", "slack.com/services/", "T0DEMO000/B0DEMO000/", "abcdefghijklmnopqrstuvwx")


def fake_discord_webhook() -> str:
    return _j("https://discord.", "com/api/webhooks/", "123456789012345678/", "AbCdEf-GhIjKl_MnOpQrStUvWxYz012345")


def fake_google_oauth() -> str:
    return _j("ya", "29.", "a0AfH6SMBdemo", "TOKEN1234567890abcdef")


def fake_telegram_url() -> tuple[str, str]:
    token = _j("123456789", ":AAH", "demoTOKENdemoTOKENdemoTOKEN12345")
    return _j("https://api.telegram.example/", "bot", token, "/sendMessage"), token


def fake_twilio_key() -> str:
    return _j("S", "K", "0123456789abcdef", "0123456789abcdef")


def fake_basic_auth() -> tuple[str, str]:
    value = _j("ZGVtbzpk", "ZW1vcGFzcw==")
    return _j("Authori", "zation: Basic ", value), value


def fake_bearer() -> tuple[str, str]:
    value = _j("opaque", "Token", "1234567890")
    return _j("Authori", "zation: Bearer ", value), value


def fake_mysql_command() -> tuple[str, str]:
    value = _j("Sup3r", "S3cret")
    return _j("mysql -u root -", "p", value, " shop"), value


def fake_connection_string() -> tuple[str, str]:
    cred = _j("admin:", "s3cret", "pw")
    return _j("connect with ", cred, "@db.example.com:5432/app"), cred


def fake_url_with_password() -> str:
    return _j("postgres://", "admin:", "s3cretpw", "@db.example.com/app")


def fake_random_near_key() -> tuple[str, str]:
    value = _j("Zk3Qp9Xv2Lm7", "Nc4Rt8Wb5Hd1", "Fs6Ja0Ye")
    return _j("the signing key is ", value, " here"), value


def fake_unterminated_key() -> str:
    return _j("note\n-----BEGIN PRI", "VATE KEY-----\nMIIabcdemo")


def fake_short_password_line() -> str:
    return _j("python 3.12.1 and pass", "word = abc")


def fake_voyage_key() -> str:
    return _j("voyage-", "fake-key-", "0000")


def fake_config_secrets() -> dict[str, str]:
    return {"VOYAGE_API_KEY": _j("not-a-", "real-key-", "123456"), "PAPERLESS_TOKEN": _j("also-fake-", "token-", "9876")}
