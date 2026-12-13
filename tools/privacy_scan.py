"""Privacy and secret scan for the ai-memory-system repo (and for any article that quotes it).

Fails (exit 1) when a file contains something that should never be published:
IP addresses, e-mail addresses, private keys or API tokens, card-like digit
runs (product barcodes on a line that says barcode/EAN/UPC/GTIN are not counted), "ending NNNN"-style account tails, or any term from an optional
private denylist (company names, people, addresses, hosts) kept OUTSIDE the
public repo.

Money amounts and version strings are reported as REVIEW lines, not
failures: in this repo every amount must be an invented sample.

A line can carry the marker `privacy-ok` to silence the REVIEW lines (money,
versions) on that line only. The marker never silences a BLOCK hit: a denylist
term, an e-mail address, a key or token, an IP address or a card-like number
on a marked line still fails the scan. Build fake secrets from pieces instead.

Usage:
    python tools/privacy_scan.py [--denylist PATH] [--quiet] PATH [PATH ...]

Standard library only (Python 3.11+).
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

TEXT_SUFFIXES = {".py", ".md", ".txt", ".json", ".jsonl", ".csv", ".sql", ".yml", ".yaml", ".toml",
                 ".sh", ".svg", ".html", ".css", ".ts", ".js", ".cfg", ".ini", ".example", ".env", ""}
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "out"}
MARKER = "privacy-ok"
BARCODE_CONTEXT = re.compile(r"barcode|ean|upc|gtin", re.I)

BLOCK_PATTERNS: dict[str, re.Pattern[str]] = {
    "ipv4": re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"),
    "email": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    "private_key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "api_token": re.compile(
        r"\b(?:sk_live_|sk_test_|rk_live_|ghp_|gho_|github_pat_|xox[abp]-|AKIA)[A-Za-z0-9_\-]{8,}"
        r"|\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"
        r"|\b(?:api[_-]?key|api[_-]?secret|token|password)\s*[:=]\s*['\"][^'\"\s]{8,}['\"]", re.I),
    "card_like_number": re.compile(r"\b\d{4}[ -]?\d{4}[ -]?\d{4}[ -]?\d{1,4}\b"),
    "account_tail": re.compile(
        r"(?:\*{1,4}|x{2,4}|…|\.\.\.|\bending(?: in)?\s+|\blast\s*4\s*[:=]?\s*)\d{4}\b", re.I),
}
REVIEW_PATTERNS: dict[str, re.Pattern[str]] = {
    "money": re.compile(r"[$€£]\s?\d[\d,]*(?:\.\d{2})?"),
    "version": re.compile(r"\bv?\d+\.\d+\.\d+\b"),
}
# Example hosts and placeholders that are allowed to look like e-mail or IPs.
ALLOW = re.compile(r"(example\.(com|org|net|invalid)|\.example\b|noreply\.github\.com|0\.0\.0\.0|127\.0\.0\.1)", re.I)


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    kind: str
    level: str  # BLOCK or REVIEW
    text: str


def load_denylist(path: Path | None) -> list[re.Pattern[str]]:
    if path is None:
        return []
    terms = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        term = raw.strip()
        if not term or term.startswith("#"):
            continue
        terms.append(re.compile(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", re.I))
    return terms


def iter_files(paths: list[Path]):
    for p in paths:
        if p.is_file():
            yield p
        elif p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and not (set(f.relative_to(p).parts) & SKIP_DIRS) \
                        and f.suffix.lower() in TEXT_SUFFIXES:
                    yield f


def scan_text(name: str, text: str, deny: list[re.Pattern[str]]) -> list[Hit]:
    hits: list[Hit] = []
    for n, line in enumerate(text.splitlines(), 1):
        marked = MARKER in line
        clean = ALLOW.sub("", line)
        for kind, rx in BLOCK_PATTERNS.items():
            # A product barcode (EAN/UPC/GTIN) is a long digit run too; it is not a card number.
            if kind == "card_like_number" and BARCODE_CONTEXT.search(line):
                continue
            for m in rx.finditer(clean):
                hits.append(Hit(name, n, kind, "BLOCK", m.group(0)))
        for rx in deny:
            for m in rx.finditer(line):
                hits.append(Hit(name, n, "denylist", "BLOCK", m.group(0)))
        if marked:
            continue  # the marker silences REVIEW lines only
        for kind, rx in REVIEW_PATTERNS.items():
            for m in rx.finditer(clean):
                hits.append(Hit(name, n, kind, "REVIEW", m.group(0)))
    return hits


def scan(paths: list[Path], denylist: Path | None = None) -> list[Hit]:
    deny = load_denylist(denylist)
    out: list[Hit] = []
    for f in iter_files(paths):
        if denylist is not None and f.resolve() == denylist.resolve():
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        out.extend(scan_text(str(f), text, deny))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("paths", nargs="+", type=Path)
    ap.add_argument("--denylist", type=Path, help="private term list kept outside the public repo")
    ap.add_argument("--quiet", action="store_true", help="print BLOCK hits only")
    a = ap.parse_args(argv)
    hits = scan(a.paths, a.denylist)
    blocks = [h for h in hits if h.level == "BLOCK"]
    for h in hits:
        if a.quiet and h.level != "BLOCK":
            continue
        # Denylist hits are printed without the matched term, so the log itself stays clean.
        shown = "<denylisted term>" if h.kind == "denylist" else h.text
        print(f"{h.level:6} {h.kind:16} {h.path}:{h.line}  {shown}")
    print(f"privacy scan: {len(blocks)} blocking, {len(hits) - len(blocks)} to review")
    return 1 if blocks else 0


if __name__ == "__main__":
    sys.exit(main())
