"""Secret scanner. It runs before anything is stored in SQL or in the vector store.

``scan()`` reports what it finds (kind and position, never the value).
``clean()`` replaces each finding with ``[REDACTED:<kind>]``.

It is a safety net, not a vault. It catches the common shapes: private key blocks (PEM,
OpenSSH, PGP, PuTTY), known token prefixes, JWTs, ``password = value`` pairs (quoted values
with spaces too), ``.env`` lines such as ``DB_PASSWORD=...``, URLs and connection strings
with a password, AWS keys, Azure account keys and SAS tokens, Slack and Discord webhook URLs,
``Authorization`` headers, ``mysql -p...`` and long random strings next to a key-like word.

Text is matched after Unicode NFKC normalisation with invisible characters removed (every
format character of category Cf, variation selectors and Hangul fillers), so a full-width or
invisibly split secret is still found; the span redacted is the original one.

Every rule runs in time linear in the text: each repeat has an upper bound, rules start only at
the beginning of a word, and long text is scanned in overlapping windows (private key blocks,
whose rule is linear on its own, are matched on the whole text).
The real rule stays the same: never put a secret in a chat or a memory file; name where it
is kept instead.
"""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Callable, NamedTuple

REDACTED_PREFIX = "[REDACTED:"
_INVISIBLE_EXTRA = frozenset("᠎ㅤﾠᅟᅠ")  # Mongolian vowel separator, Hangul fillers
WINDOW = 32_768   # characters scanned per window by the bounded rules
OVERLAP = 8_192   # longer than the longest match any bounded rule can make


class Finding(NamedTuple):
    """One thing the scanner found. It carries no part of the secret itself."""

    kind: str
    start: int
    end: int
    line: int


@dataclass(frozen=True)
class _Rule:
    kind: str
    rx: re.Pattern[str]
    group: int | str = 0
    accept: Callable[[str], bool] | None = None


def _is_placeholder(value: str) -> bool:
    """True for values that are obviously not a real secret (``change-me``, ``${VAR}``...)."""
    v = value.strip().strip("\"'").strip().lower()
    if v.startswith((REDACTED_PREFIX.lower(), "<", "${", "$", "%", "{{", "xxx", "***", "os.environ",
                     "process.env", "env.", "getenv", "your-", "your_", "example")):
        return True
    if "(" in v or v in {"change-me", "changeme", "none", "null", "true", "false", "required", "unset", ""}:
        return True
    return bool(re.fullmatch(r"[x*.\-_#]+", v))


def _real_value(v: str) -> bool:
    return not _is_placeholder(v)


def _env_value(v: str) -> bool:
    """An ``.env`` value worth redacting: not a placeholder, at least 6 characters, not just a number."""
    s = v.strip().strip("\"'")
    return _real_value(s) and len(s) >= 6 and not re.fullmatch(r"[\d.,_]+", s)


def _entropy(s: str) -> float:
    counts = {c: s.count(c) for c in set(s)}
    return -sum(n / len(s) * math.log2(n / len(s)) for n in counts.values())


def _random_looking(s: str) -> bool:
    """Long, mixed letters and digits, and not a plain word or a hex digest of ordinary data."""
    return (len(s) >= 24 and any(c.isdigit() for c in s) and any(c.isalpha() for c in s)
            and _entropy(s) >= 3.5)


_KEYWORDS = (r"(?:password|passwd|passphrase|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key"
             r"|client[_-]?secret|auth[_-]?token)")
# An .env-style name such as DB_PASSWORD or STRIPE_SECRET_KEY, starting at the beginning of a word.
_ENV_NAME = r"(?<![A-Za-z0-9_])[A-Z0-9_]{0,40}(?:KEY|SECRET|TOKEN|PASS|PASSWORD|PASSPHRASE)[A-Z0-9_]{0,40}"
_PRIVATE_KEY = r"[A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?"
_W = r"(?<![A-Za-z0-9_])"  # start of a word
_T = r"(?<![A-Za-z0-9_-])"  # start of a token run: "eyJ-eyJ-..." or "sk-sk-..." gives one start, not thousands

# Rules matched on the whole text. Each finds its block with one lazy scan, so it stays linear.
_BLOCK_RULES: tuple[_Rule, ...] = (
    _Rule("private_key", re.compile(
        r"-----BEGIN " + _PRIVATE_KEY + r"-----(?:[\s\S]*?-----END " + _PRIVATE_KEY + r"-----|[\s\S]*$)")),
    _Rule("private_key", re.compile(r"PuTTY-User-Key-File-\d{1,3}:[\s\S]*?(?:Private-MAC:[^\n]{0,200}|\Z)")),
)

# Rules matched window by window. Every repeat is bounded, so no match is longer than OVERLAP.
_RULES: tuple[_Rule, ...] = (
    _Rule("jwt", re.compile(_T + r"eyJ[A-Za-z0-9_-]{8,2048}\.[A-Za-z0-9_-]{8,2048}\.[A-Za-z0-9_-]{4,2048}")),
    _Rule("aws_key", re.compile(_W + r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])")),
    _Rule("api_token", re.compile(
        _T + r"(?:sk-ant-[A-Za-z0-9_-]{10,256}"
        r"|sk-(?=[A-Za-z0-9_-]{0,256}\d)[A-Za-z0-9_-]{24,256}"
        r"|(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{10,256}"
        r"|gh[pousr]_[A-Za-z0-9]{20,256}"
        r"|github_pat_[A-Za-z0-9_]{20,256}"
        r"|xox[abprs]-[A-Za-z0-9-]{10,256}"
        r"|glpat-[A-Za-z0-9_-]{20,256}"
        r"|AIza[0-9A-Za-z_-]{30,256}"
        r"|ya29\.[0-9A-Za-z_-]{20,2048}"
        r"|hf_[A-Za-z0-9]{30,256}"
        r"|npm_[A-Za-z0-9]{30,256}"
        r"|SK[0-9a-f]{32}(?![A-Za-z0-9]))")),
    _Rule("api_token", re.compile(_W + r"bot(?P<t>\d{6,12}:[A-Za-z0-9_-]{30,128})"), "t"),
    _Rule("api_token", re.compile(r"(?<![\w:])\d{8,12}:AA[A-Za-z0-9_-]{30,128}")),
    _Rule("webhook_url", re.compile(
        r"https?://hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9_/-]{10,512}"
        r"|https?://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d{1,30}/[A-Za-z0-9_-]{20,256}")),
    _Rule("azure_key", re.compile(
        r"(?i)" + _W + r"(?:AccountKey|SharedAccessKey|SharedAccessSignature)=(?P<v>[^;\s\"'<>]{8,1024})"),
        "v", _real_value),
    _Rule("auth_header", re.compile(
        r"(?i)" + _W + r"authorization[ \t]{0,10}[:=][ \t]{0,10}[\"']?basic[ \t]{1,10}(?P<v>[A-Za-z0-9+/=._-]{8,2048})"),
        "v"),
    _Rule("auth_header", re.compile(r"(?i)" + _W + r"bearer[ \t]{1,10}(?P<v>[A-Za-z0-9._~+/=-]{16,4096})"), "v",
          _real_value),
    _Rule("cli_password", re.compile(
        _W + r"mysql(?:dump|admin|import|show|check)?(?![A-Za-z0-9_])[^\n]{0,200}?\s(?:-p|--password=)"
        r"(?P<v>(?:\"[^\"\n]{1,256}\"|'[^'\n]{1,256}'|[^\s\"']{1,256}))"), "v", _real_value),
    _Rule("url_credentials", re.compile(
        r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{0,30}://(?P<cred>[^\s/:@]{1,256}:[^\s/@]{1,256})@"), "cred"),
    _Rule("url_credentials", re.compile(
        r"(?<![\w/:@.+%-])(?P<cred>[A-Za-z0-9._%+-]{1,64}:[^\s/@:'\"]{3,256})@[A-Za-z0-9.-]{1,253}(?::\d{2,5}|/)"),
        "cred"),
    _Rule("secret_assignment", re.compile(
        r"(?i)(?<![A-Za-z0-9])" + _KEYWORDS + r"[\"']?[ \t]{0,20}[:=][ \t]{0,20}"
        r"(?P<q>\"[^\"\n]{6,300}\"|'[^'\n]{6,300}')"), "q", _real_value),
    _Rule("secret_assignment", re.compile(
        r"(?i)(?<![A-Za-z0-9])" + _KEYWORDS + r"[\"']?[ \t]{0,20}[:=][ \t]{0,20}[\"']?(?P<v>[^\s\"'<>,;`]{6,1024})"),
        "v", _real_value),
    _Rule("secret_assignment", re.compile(
        r"(?m)" + _ENV_NAME + r"[ \t]{0,20}[:=][ \t]{0,20}"
        r"(?P<v>\"[^\"\n]{0,1024}\"|'[^'\n]{0,1024}'|[^\s\"'#](?:[^\n#]{0,1024}[^\s#])?)"),
        "v", _env_value),
)

_NEAR_KEYWORD = re.compile(
    r"(?i)(?:key|secret|token|bearer|credential|auth)[^\n]{0,30}?"
    r"(?<![A-Za-z0-9+/_-])(?P<v>[A-Za-z0-9+/_=-]{24,4096}+)")  # possessive: a long run is taken, never re-tried


_PRIORITY = {kind: i for i, kind in reversed(list(enumerate(r.kind for r in _BLOCK_RULES + _RULES)))}


def _invisible(ch: str) -> bool:
    """Format characters (Cf: zero-width spaces and joiners, soft hyphen, BOM, bidi and tag characters),
    variation selectors and Hangul fillers: they change nothing on screen but split a secret for a regex."""
    o = ord(ch)
    return (unicodedata.category(ch) == "Cf" or ch in _INVISIBLE_EXTRA or 0xFE00 <= o <= 0xFE0F
            or 0xE0100 <= o <= 0xE01EF)


def _normalise(text: str) -> tuple[str, list[int] | None]:
    """NFKC text without zero-width characters, and a map from each of its positions back to ``text``."""
    if text.isascii():
        return text, None
    out: list[str] = []
    back: list[int] = []
    for i, ch in enumerate(text):
        if _invisible(ch):
            continue
        norm = "".join(c for c in unicodedata.normalize("NFKC", ch) if not _invisible(c))
        out.append(norm)
        back.extend([i] * len(norm))
    return "".join(out), back


def _match_rules(rules: tuple[_Rule, ...], text: str, offset: int, found: set[tuple[str, int, int]]) -> None:
    for rule in rules:
        for m in rule.rx.finditer(text):
            value = m.group(rule.group)
            if value is None or (rule.accept and not rule.accept(value)):
                continue
            found.add((rule.kind, offset + m.start(rule.group), offset + m.end(rule.group)))
    if rules is _RULES:
        for m in _NEAR_KEYWORD.finditer(text):
            if _random_looking(m.group("v")) and not _is_placeholder(m.group("v")):
                found.add(("high_entropy", offset + m.start("v"), offset + m.end("v")))


def _spans(text: str) -> list[tuple[str, int, int]]:
    norm, back = _normalise(text)
    hits: set[tuple[str, int, int]] = set()
    _match_rules(_BLOCK_RULES, norm, 0, hits)
    # Bounded rules, window by window. A match is never longer than OVERLAP, so every match lies whole
    # inside at least one window; a cut-off copy at a window's end loses to the whole one below.
    step = WINDOW - OVERLAP
    pos = 0
    while True:
        _match_rules(_RULES, norm[pos:pos + WINDOW], pos, hits)
        if pos + WINDOW >= len(norm):
            break
        pos += step
    found = list(hits)
    if back is not None:
        found = [(k, back[s], back[e - 1] + 1) for k, s, e in found if e > s]
    # Earliest first, then longest, then the rule listed first (a named shape beats a high-entropy guess).
    found.sort(key=lambda s: (s[1], -(s[2] - s[1]), _PRIORITY.get(s[0], len(_PRIORITY))))
    kept: list[tuple[str, int, int]] = []
    for span in found:
        if not kept or span[1] >= kept[-1][2]:
            kept.append(span)
    return kept


def scan(text: str) -> list[Finding]:
    """Return every secret-like thing in ``text`` (kind and position only)."""
    return [Finding(kind, s, e, text.count("\n", 0, s) + 1) for kind, s, e in _spans(text)]


def clean(text: str) -> tuple[str, list[Finding]]:
    """Replace each finding with ``[REDACTED:<kind>]``; return the new text and the findings."""
    findings = scan(text)
    out = text
    for f in reversed(findings):
        out = out[:f.start] + f"{REDACTED_PREFIX}{f.kind}]" + out[f.end:]
    return out, findings


def clean_cut(text: str, limit: int, *, tail: bool = False) -> str:
    """Redact first, then keep the first (or, with ``tail``, the last) ``limit`` characters.

    Cutting first could split a secret so that the piece left over no longer matches any rule.
    """
    cleaned, _ = clean(text)
    return cleaned[-limit:] if tail else cleaned[:limit]


def clean_all(values: list[str]) -> tuple[list[str], int]:
    """Clean a list of strings; return them and the total number of redactions."""
    cleaned, total = [], 0
    for v in values:
        c, f = clean(v)
        cleaned.append(c)
        total += len(f)
    return cleaned, total
