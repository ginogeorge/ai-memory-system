"""``python -m memory <command> ...`` runs one of the package's tools."""
from __future__ import annotations

import importlib
import sys

COMMANDS = {
    "seed": "memory.seed", "harvest": "memory.harvest", "chat_embed": "memory.chat_embed",
    "projectsync": "memory.projectsync", "memsync": "memory.memsync", "doc_ingest": "memory.doc_ingest",
    "heartbeat": "memory.heartbeat", "hygiene": "memory.hygiene", "recall": "memory.recall",
    "regress": "memory.regress",
}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help") or args[0] not in COMMANDS:
        print("usage: python -m memory <command> [options]\n\ncommands: " + ", ".join(COMMANDS))
        return 0 if args and args[0] in ("-h", "--help") else 2
    return int(importlib.import_module(COMMANDS[args[0]]).main(args[1:]) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
