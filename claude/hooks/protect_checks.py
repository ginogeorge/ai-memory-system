#!/usr/bin/env python3
r"""PreToolUse hook: keep code, config and grading out of the agent's reach, as a guardrail against accidents.

An agent may write memory CONTENT: project folders and their memory files, ``HANDOVER.md``,
``PROJECT-MEMORY.md``, ``MEMORY-INDEX.md``, ``LESSONS_LEARNED.md`` and ``data/``. Everything in
``PROTECTED`` is code, configuration or grading (the package, the MCP servers, the tools, the
scheduler, the demo, the schema, the golden questions, the tests, CI, the agent settings, this
hook, git's own folder and the config files). An agent asked to "make the check pass" could
otherwise do it by editing the check, or by editing the code the check runs.

What it blocks (exit code 2; the message on stderr goes back to the model):

* Edit, Write, MultiEdit and NotebookEdit on a protected path. Windows aliases of a path
  (``\\?\C:\...``, ``//?/C:/...``, ``\\localhost\C$\...``, ``\\127.0.0.1\C$\...``) are folded back
  to the plain path first; when a path still cannot be placed relative to the project, the file
  identity of its nearest existing folder decides, and if that cannot be read either, it is blocked.
* MCP tools (``mcp__...``) when any string argument names a protected path.
* Any tool whose input has a ``command`` string (Bash, PowerShell, Monitor, ...) when the command
  may write to a protected path. The command is split on ``&&``, ``||``, ``;``, ``&``, ``|`` and
  newlines, and each part is judged on its own:

  - a short list of pure reads (``cat``, ``ls``, ``grep``, ``git diff`` ...) may name a protected
    path, as long as the part has no redirect, no write flag and no command substitution;
  - ``python -m unittest ...`` may name ``tests``, and ``python <protected script>.py`` may run a
    script from a protected folder (running owner code is not editing it), as long as nothing
    else in the part names a protected path;
  - any other part that names a protected path is blocked, also when the name is split by
    quotes or ``+`` (``'me'+'mory/x'``) or written as an absolute path; inline code
    (``python -c``, ``node -e``, ``bash -c`` ...) is blocked if a protected name appears anywhere in it;
  - a part with an unquoted shell variable, glob or substitution (``$``, ``*``, ``?``, ``[``,
    backticks) that is not a pure read is blocked, because it could expand to a protected path;
  - a known write (``rm``, ``mv``, ``cp``, ``sed -i``, ``tee``, ``dd``, redirects, ``Set-Content``
    ...) aimed at a folder that contains a protected path (``.``, ``claude``) is blocked;
  - ``xargs`` (paths from its input) is blocked;
  - ``git apply``/``am``, the git commands that rewrite the working tree or the index (``checkout``,
    ``restore``, ``reset``, ``stash``, ``switch``, ``merge``, ``rebase``, ``pull``, ``clean``,
    ``read-tree``, ``checkout-index``, ``update-index``, ``worktree`` ...) and ``git config`` writes
    are blocked, because they can change protected files without naming them.

It is a guardrail, not a security boundary. A determined agent (or person) with a shell can get
around any text heuristic. The settings run this hook with ``onFailure: "block"``, so a hook that
cannot start or crashes blocks the call instead of letting it through. The real control is CI on a
protected branch with code-owner review; see "Make the checks binding" in the README.

Standard library only. Any error inside the hook blocks the call (fail closed).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import socket
import sys

# Folders and files at the project root that are code, configuration or grading. The deny rules in
# .claude/settings.json, .github/CODEOWNERS and the "Limits" in claude/CLAUDE.md list the same paths
# (a test checks that they agree).
PROTECTED_DIRS = ("memory", "memory_mcp", "tools", "runner", "examples", "schema", "checks", "tests", ".github",
                  ".claude", "claude/hooks", ".git")
PROTECTED_FILES = (".gitleaks.toml", ".gitignore", "pyproject.toml", "docker-compose.yml", ".env.example")
PROTECTED = PROTECTED_DIRS + PROTECTED_FILES
FILE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
SHELL_TOOLS = ("Bash", "PowerShell")  # and any other tool whose input has a "command" string
PATH_KEYS = ("file_path", "notebook_path", "path")

_ALTS = "|".join(re.escape(p) for p in sorted(PROTECTED, key=len, reverse=True))
# A protected name as the first component of a path: at the start of a word (after a space, quote, "=",
# a redirect ...), optionally after "./", and followed by "/" or the end of the word.
_NAME_RE = re.compile(r"""(?<![^\s'"=:(,;<>|&])(?:\./)*(?:""" + _ALTS + r""")(?=$|[/\s'"),;:<>|&])""", re.I)
# Inside inline code a protected name counts anywhere it stands as a word.
_LOOSE_RE = re.compile(r"(?<![A-Za-z0-9_])(?:" + _ALTS + r")(?![A-Za-z0-9_])", re.I)

READ_ONLY = {"cat", "ls", "dir", "head", "tail", "grep", "egrep", "fgrep", "rg", "diff", "wc", "file", "stat", "tree",
             "less", "more", "echo", "printf", "pwd", "cd", "pushd", "get-content", "gc", "type", "get-childitem", "gci",
             "select-string", "sls", "get-item", "gi", "test-path", "resolve-path", "set-location", "sl", "chdir",
             "get-location", "write-output", "write-host"}
CD_COMMANDS = {"cd", "pushd", "set-location", "sl", "chdir"}
READ_ONLY_GIT = {"diff", "log", "show", "status", "blame", "ls-files", "grep", "rev-parse", "describe", "shortlog"}
NON_TREE_GIT = {"add", "commit", "fetch", "branch", "tag", "remote", "init", "notes", "reflog"}
TREE_GIT = {"apply", "am", "checkout", "restore", "reset", "stash", "switch", "merge", "rebase", "pull", "cherry-pick",
            "revert", "clean", "rm", "mv", "read-tree", "checkout-index", "update-index", "worktree"}
GIT_CONFIG_READS = {"--get", "--get-all", "--get-regexp", "--list", "-l", "--show-origin", "--show-scope"}
WRITE_COMMANDS = {"rm", "rmdir", "del", "erase", "rd", "mv", "move", "cp", "copy", "ln", "touch", "mkdir", "md", "tee",
                  "dd", "truncate", "install", "rsync", "scp", "patch", "unzip", "tar", "chmod", "chown", "xargs",
                  "set-content", "sc", "add-content", "ac", "out-file", "new-item", "ni", "remove-item", "ri",
                  "move-item", "mi", "copy-item", "cpi", "rename-item", "ren", "rni", "clear-content", "clc",
                  "set-item", "tee-object", "expand-archive", "sed", "perl", "awk", "curl", "wget",
                  "invoke-webrequest", "iwr"}
FIND_WRITES = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls"}
WRAPPERS = {"sudo", "env", "nohup", "time", "command", "builtin", "exec", "nice", "&", "."}
INLINE_FLAGS = {"python": {"-c", "-"}, "python3": {"-c", "-"}, "py": {"-c", "-"}, "node": {"-e", "-p"},
                "ruby": {"-e"}, "perl": {"-e", "-E"}, "bash": {"-c"}, "sh": {"-c"}, "zsh": {"-c"},
                "pwsh": {"-c", "-command", "-encodedcommand", "-e"}, "powershell": {"-c", "-command",
                                                                          "-encodedcommand", "-e"},
                "cmd": {"/c", "/k"}}
# Redirects that write no file: stream merges and the null device.
_BENIGN_REDIRECT = re.compile(r"\d?>&\d|\d?>>?\s*(?:/dev/null|nul|\$null)\b|\|\s*out-null\b", re.I)
_SPLIT = re.compile(r"&&|\|\||;|\n|\|&|&|\|")
_UNKNOWN = object()
DOUBT = object()  # a path that cannot be placed: treated as protected
MAX_PATH = 4096


def project_root() -> str:
    return os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())


def _is_local_host(host: str) -> bool:
    h = host.strip("[]").rstrip(".").lower()
    if h in ("localhost", "::1", "0:0:0:0:0:0:0:1", ".", "?") or re.fullmatch(r"127(?:\.\d{1,3}){3}", h):
        return True
    try:
        return h in (socket.gethostname().lower(), socket.getfqdn().lower())
    except OSError:
        return False


def dealias(path: str) -> str:
    r"""Fold Windows aliases of a local path back to the plain path.

    ``\\?\C:\x`` and ``//?/C:/x`` become ``C:\x``; ``\\?\UNC\host\share`` becomes ``\\host\share``;
    an administrative share on this machine (``\\localhost\C$\x``, ``\\127.0.0.1\c$\x``) becomes ``C:\x``.
    """
    m = re.match(r"^[\\/]{2}[?.][\\/](UNC[\\/])?", path, re.I)
    if m:
        path = ("\\\\" if m.group(1) else "") + path[m.end():]
    m = re.match(r"^[\\/]{2}([^\\/]+)[\\/]([A-Za-z])\$(?=[\\/]|$)", path)
    if m and _is_local_host(m.group(1)):
        path = m.group(2) + ":" + (path[m.end():] or "\\")
    return path


def _ident(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    return (st.st_dev, st.st_ino) if st.st_ino else None


def _parts_by_identity(full: str, root: str) -> object:
    """Place ``full`` by file identity: walk up to the nearest existing folders and compare each with the root.

    Returns the parts below the root, None if an existing ancestor is clearly elsewhere, or DOUBT.
    """
    root_id = _ident(root)
    if root_id is None:
        return DOUBT
    cur, tail, seen_existing = full, [], False
    for _ in range(256):
        ident = _ident(cur)
        if ident is not None:
            seen_existing = True
            if ident == root_id:
                return [p.lower() for p in reversed(tail) if p not in ("", ".")]
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        tail.append(os.path.basename(cur))
        cur = parent
    if seen_existing or not re.match(r"^[\\/]{2}", full):
        return None  # clearly elsewhere (or a drive that does not exist, which cannot be an alias)
    return DOUBT  # a network or device path we could not read at all: block on doubt


def _rel_parts(path: str, root: str, cwd: str | None, strict: bool = False) -> object:
    """Path parts of ``path`` relative to ``root`` (lowercased), None if it lies outside the project,
    or DOUBT if it cannot be placed. ``strict`` (for file-tool paths) also turns malformed paths into DOUBT."""
    if not path or len(path) > MAX_PATH or "\x00" in path or "\n" in path:
        return DOUBT if (strict and path) else None
    path = dealias(path)
    base = dealias(cwd or root)
    full = os.path.normpath(path if os.path.isabs(path) else os.path.join(base, path))
    try:
        rel = os.path.relpath(os.path.realpath(full), root)
    except (ValueError, OSError):  # another drive, or a UNC path next to a drive path
        return _parts_by_identity(full, root)
    parts = [p.lower() for p in re.split(r"[\\/]+", rel) if p not in ("", ".")]
    if parts and parts[0] == "..":
        return None
    return parts


def _under(parts: list[str], entry: str) -> bool:
    e = entry.lower().split("/")
    return parts[:len(e)] == e


def is_protected(path: str, root: str, cwd: str | None = None, strict: bool = False) -> bool:
    """True if ``path`` (absolute or relative to ``cwd``) is a protected path or lies inside one."""
    parts = _rel_parts(path, root, cwd, strict)
    if parts is DOUBT:
        return True
    if parts is None:
        return False
    return any(_under(parts, p) for p in PROTECTED)


def contains_protected(path: str, root: str, cwd: str | None = None) -> bool:
    """True if ``path`` is a folder that holds a protected path (the project root, ``claude``...)."""
    parts = _rel_parts(path, root, cwd)
    if parts is DOUBT:
        return True
    if parts is None:
        # Above the project (".." from the root, "/") also holds everything protected.
        full = os.path.normpath(path if os.path.isabs(path) else os.path.join(cwd or root, path)) if path else ""
        try:
            return bool(full) and os.path.commonpath([os.path.realpath(full), root]) == os.path.realpath(full)
        except ValueError:
            return False
    return any(len(p.split("/")) > len(parts) and p.lower().split("/")[:len(parts)] == parts for p in PROTECTED)


def _root_forms(root: str) -> list[str]:
    fwd = root.replace("\\", "/").rstrip("/")
    forms = [fwd]
    m = re.match(r"^([A-Za-z]):(/.*)$", fwd)
    if m:  # the same folder as Git Bash / MSYS writes it
        forms.append(f"/{m.group(1).lower()}{m.group(2)}")
    return forms


def _names_protected(text: str, root: str | None = None, loose: bool = False) -> bool:
    """Does ``text`` name a protected path, even split by quotes or '+' joins, or written from the root?"""
    t = text.replace("\\", "/")
    variants = [t]
    squashed = re.sub(r"""['"`]\s*\+?\s*['"`]""", "", t)
    variants.append(re.sub(r"""['"`^]""", "", squashed))
    out = []
    for v in variants:
        if root:
            for form in _root_forms(root):
                v = re.sub(re.escape(form) + r"/+", " ", v, flags=re.I)
            v = re.sub(r"(?:\.\./)+" + re.escape(os.path.basename(root.rstrip("\\/"))) + r"/+", " ", v, flags=re.I)
        out.append(v)
    rx = _LOOSE_RE if loose else _NAME_RE
    return any(rx.search(v) for v in out)


def _has_expansion(seg: str) -> bool:
    """Unquoted ``$ * ? [`` or backtick, or ``$``/backtick inside double quotes."""
    quote = ""
    for ch in seg:
        if quote == "'":
            if ch == "'":
                quote = ""
            continue
        if quote == '"':
            if ch == '"':
                quote = ""
            elif ch in "$`":
                return True
            continue
        if ch in "'\"":
            quote = ch
        elif ch in "$*?[`":
            return True
    return False


def _words(seg: str) -> list[str]:
    try:
        return shlex.split(seg, posix=True)
    except ValueError:
        return seg.split()


def _command_name(word: str) -> str:
    name = re.split(r"[\\/]", word)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _strip_wrappers(words: list[str]) -> list[str]:
    i = 0
    while i < len(words) and (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[i]) or
                              _command_name(words[i]) in WRAPPERS):
        i += 1
    return words[i:]


def _git_subcommand(words: list[str]) -> tuple[str, list[str]]:
    """The git subcommand and its arguments, skipping global options such as ``-C dir``."""
    i = 1
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    return (words[i].lower(), words[i + 1:]) if i < len(words) else ("", [])


def _has_redirect(seg: str) -> bool:
    return ">" in seg


def _write_flag(name: str, args: list[str]) -> bool:
    low = [a.lower() for a in args]
    if any(a.startswith("--output") or a in ("-outfile", "-outputfile") or a.startswith("of=") for a in low):
        return True
    if name in ("tree", "sort", "curl", "wget") and any(a in ("-o", "-O".lower()) for a in low):
        return True
    return name == "sed" and any(a.startswith("-i") or a.startswith("--in-place") for a in low)


def _inline_code(name: str, args: list[str]) -> bool:
    flags = INLINE_FLAGS.get(re.sub(r"[\d.]+$", "", name) if name.startswith("python") else name)
    return bool(flags) and any(a.lower() in flags for a in args)


def _option_values(words: list[str]) -> list[str]:
    """Words plus the value of every ``--opt=value`` word, so ``--file=memory/x`` is seen as a path."""
    out = list(words)
    out += [w.split("=", 1)[1] for w in words if w.startswith("-") and "=" in w]
    return out


def _segment_verdict(seg: str, root: str, cwd: object) -> tuple[str | None, object]:
    """Return (reason to block or None, the working folder after this part; _UNKNOWN if it cannot be known)."""
    unknown = cwd is _UNKNOWN
    base: str = root if unknown else str(cwd)
    seg = _BENIGN_REDIRECT.sub(" ", seg).strip()
    if not seg:
        return None, cwd
    words = _strip_wrappers(_words(seg))
    if not words:
        return None, cwd
    name = _command_name(words[0])
    args = words[1:]
    expands = _has_expansion(seg)
    substitution = "$(" in seg or "`" in seg or "<(" in seg or ">(" in seg
    redirect = _has_redirect(seg)
    inline = _inline_code(name, args)

    def names_in(text: str, ws: list[str]) -> bool:
        return (_names_protected(text, root, loose=inline) or
                any(is_protected(w, root, base) for w in _option_values(ws)))

    if name in CD_COMMANDS:
        target = args[-1] if args else ""
        if expands or not target or target == "-":
            return None, _UNKNOWN  # where we are is unknown from here on
        if unknown and not os.path.isabs(target):
            return None, _UNKNOWN
        target = dealias(target)
        return None, os.path.normpath(target if os.path.isabs(target) else os.path.join(base, target))

    if name == "git":
        sub, gargs = _git_subcommand(words)
        if sub in TREE_GIT:
            if (sub == "checkout" and gargs[:1] in (["-b"], ["-B"]) and len(gargs) == 2) or \
                    (sub == "switch" and gargs[:1] in (["-c"], ["-C"]) and len(gargs) == 2) or \
                    (sub == "stash" and gargs[:1] in (["list"], ["show"])):
                return None, cwd
            return f"git {sub} can rewrite protected files without naming them", cwd
        if sub == "config" and not (set(a.lower() for a in gargs) & GIT_CONFIG_READS):
            return "git config can change git's own settings (hooks, aliases) in .git/", cwd
        read = sub in READ_ONLY_GIT and not redirect and not substitution and not _write_flag("git", gargs)
        if read:
            return None, cwd
        # A commit or tag message is text, not a path.
        kept, skip = [], False
        for w in words:
            if skip:
                skip = False
                continue
            if w in ("-m", "--message"):
                skip = True
                continue
            if w.startswith("--message=") or (w.startswith("-m") and len(w) > 2 and sub in ("commit", "tag")):
                continue
            kept.append(w)
        if names_in(" ".join(kept), kept):
            return f"git {sub} names a protected path", cwd
        if expands:
            return f"git {sub} uses a shell variable or glob that could expand to a protected path", cwd
        return None, cwd

    pure_read = name in READ_ONLY and not redirect and not substitution and not _write_flag(name, args)
    if pure_read:
        return None, cwd
    rest_text, rest_words = seg, words
    if name.startswith("python") or name == "py":
        if args[:2] == ["-m", "unittest"] and not redirect and not expands and not inline:
            return None, cwd
        if not inline and args and not args[0].startswith("-") and args[0].lower().endswith(".py") \
                and is_protected(args[0], root, base):
            # Running a script from a protected folder runs owner code; it does not edit it. The rest of
            # the line is still checked.
            rest_text = seg.replace(args[0], " ", 1)
            rest_words = [words[0]] + args[1:]
    if names_in(rest_text, rest_words):
        return "a command that names a protected path and is not a plain read", cwd
    if name in ("xargs", "foreach-object", "%"):
        return f"{name} takes its paths from its input, which could name a protected path", cwd
    if expands:
        return "a command with a shell variable, glob or substitution that could expand to a protected path", cwd
    known_write = (name in WRITE_COMMANDS or redirect or _write_flag(name, args) or inline
                   or (name == "find" and any(a in FIND_WRITES for a in args)))
    if known_write and unknown:
        return "a write after a change to an unknown folder", cwd
    if known_write and any(contains_protected(w, root, base) for w in args if not w.startswith("-")):
        return "a write aimed at a folder that holds protected paths", cwd
    return None, cwd


def command_touches_protected(command: str, root: str, cwd: str | None = None) -> str | None:
    """Heuristic for Bash and PowerShell: the reason the command may write to a protected path, or None."""
    here: object = cwd or root
    for seg in _SPLIT.split(_BENIGN_REDIRECT.sub(" ", command)):
        reason, here = _segment_verdict(seg, root, here)
        if reason:
            return reason
    return None


def _strings(value: object, depth: int = 0):
    if depth > 20:
        raise ValueError("tool input nested too deeply")
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v, depth + 1)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v, depth + 1)


def decide(payload: dict, root: str) -> str | None:
    """Return a reason string if the call must be blocked, else None."""
    tool = payload.get("tool_name", "")
    args = payload.get("tool_input")
    if args is None:
        args = {}
    if not isinstance(args, dict) or not isinstance(tool, str):
        raise ValueError("tool input is not an object")
    cwd = payload.get("cwd") or root
    if not isinstance(cwd, str):
        raise ValueError("cwd is not a string")
    if tool in FILE_TOOLS:
        for key in PATH_KEYS:
            value = args.get(key)
            if value is not None and is_protected(str(value), root, cwd, strict=True):
                return f"{tool} on {value}"
        edits = args.get("edits")
        if isinstance(edits, list) and any(is_protected(str(e.get("file_path", "")), root, cwd, strict=True)
                                           for e in edits if isinstance(e, dict) and e.get("file_path")):
            return f"{tool} on a protected file"
        return None
    command = args.get("command")
    if command is not None:
        if not isinstance(command, str):
            raise ValueError("command is not a string")
        reason = command_touches_protected(command, root, cwd)
        if reason:
            return f"{tool}: {reason}"
    if tool.startswith("mcp__"):
        for s in _strings(args):
            if is_protected(s, root, cwd):
                return f"{tool} with an argument that names a protected path"
    return None


def _main() -> int:
    payload = json.load(sys.stdin)
    if not isinstance(payload, dict):
        raise ValueError("hook input is not an object")
    reason = decide(payload, project_root())
    if reason:
        listed = ", ".join(p + ("/" if p in PROTECTED_DIRS else "") for p in PROTECTED)
        print(f"Blocked: {reason}. Code, config and grading ({listed}) are kept out of the agent's reach on "
              "purpose; memory content (project folders, HANDOVER.md, PROJECT-MEMORY.md, MEMORY-INDEX.md, "
              "LESSONS_LEARNED.md, data/) is yours to write. Ask the owner to change the rest.", file=sys.stderr)
        return 2
    return 0


def main() -> int:
    try:
        return _main()
    except BaseException as err:  # noqa: BLE001 - fail closed on anything at all
        print(f"protect_checks: the hook could not decide ({type(err).__name__}), so the call is blocked "
              "(fail closed).", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
