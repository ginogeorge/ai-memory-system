"""A minimal MCP server over stdio: newline-delimited JSON-RPC 2.0, standard library only.

It handles ``initialize``, ``ping``, ``tools/list``, ``tools/call`` and the
``notifications/initialized`` notification. Tool arguments are checked against the tool's
input schema before the handler runs. A handler that fails returns an ``isError`` result with
a short message; an unexpected crash returns only the exception class, never a stack trace,
a path or the environment.

The stdio loop keeps serving whatever one line does: a line longer than ``MAX_LINE_CHARS``
(1 MB) is skipped with an error, and a line that crashes the parser or a handler (deeply
nested JSON, say) gets a JSON-RPC error instead of stopping the server.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from typing import Any, Callable, TextIO

DEFAULT_PROTOCOL = "2025-06-18"
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
MAX_LINE_CHARS = 1_000_000


class ToolError(Exception):
    """A failure whose message is safe to show to the model."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]


_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,),
    "array": (list,), "object": (dict,),
}


def validate(args: Any, schema: dict[str, Any], path: str = "arguments") -> Any:
    """Check ``args`` against a small JSON-Schema subset and return it with defaults filled in.

    Supported: type, properties, required, additionalProperties (false by default for objects),
    enum, minimum, maximum, minLength, maxLength, items, maxItems, default.
    """
    kind = schema.get("type")
    if kind:
        ok = isinstance(args, _TYPES[kind]) and not (kind in ("integer", "number") and isinstance(args, bool))
        if not ok:
            raise ToolError(f"invalid {path}: expected {kind}")
    if "enum" in schema and args not in schema["enum"]:
        raise ToolError(f"invalid {path}: must be one of {', '.join(map(str, schema['enum']))}")
    if isinstance(args, str):
        if len(args) < schema.get("minLength", 0):
            raise ToolError(f"invalid {path}: too short")
        if len(args) > schema.get("maxLength", 10**9):
            raise ToolError(f"invalid {path}: longer than {schema['maxLength']} characters")
    if isinstance(args, (int, float)) and not isinstance(args, bool):
        if "minimum" in schema and args < schema["minimum"]:
            raise ToolError(f"invalid {path}: must be at least {schema['minimum']}")
        if "maximum" in schema and args > schema["maximum"]:
            raise ToolError(f"invalid {path}: must be at most {schema['maximum']}")
    if isinstance(args, list):
        if len(args) > schema.get("maxItems", 10**6):
            raise ToolError(f"invalid {path}: more than {schema['maxItems']} items")
        if "items" in schema:
            args = [validate(v, schema["items"], f"{path}[{i}]") for i, v in enumerate(args)]
    if isinstance(args, dict) and kind == "object":
        props = schema.get("properties", {})
        extra = sorted(set(args) - set(props))
        if extra and schema.get("additionalProperties", False) is False:
            raise ToolError(f"invalid {path}: unknown field {extra[0]!r}")
        out = dict(args)
        for name in schema.get("required", []):
            if name not in args:
                raise ToolError(f"invalid {path}: missing required field {name!r}")
        for name, sub in props.items():
            if name in args:
                out[name] = validate(args[name], sub, f"{path}.{name}")
            elif "default" in sub:
                out[name] = sub["default"]
        return out
    return args


def _text_result(value: Any, is_error: bool = False) -> dict[str, Any]:
    text = value if isinstance(value, str) else json.dumps(value, indent=2, default=str)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


class Server:
    """Dispatches JSON-RPC messages to registered tools."""

    def __init__(self, name: str, version: str, tools: list[Tool]) -> None:
        self.name, self.version = name, version
        self.tools = {t.name: t for t in tools}
        self._closers: list[Callable[[], None]] = []

    def on_close(self, fn: Callable[[], None]) -> None:
        """Register something to release when the server stops (a database connection, say)."""
        self._closers.append(fn)

    def close(self) -> None:
        for fn in self._closers:
            fn()
        self._closers.clear()

    # -- protocol --------------------------------------------------------------------------
    def handle(self, message: Any) -> dict[str, Any] | None:
        """Handle one decoded message; return the response, or None for a notification."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return self._error(message.get("id") if isinstance(message, dict) else None, INVALID_REQUEST,
                               "not a JSON-RPC 2.0 request")
        method, rid, params = message["method"], message.get("id"), message.get("params") or {}
        is_notification = "id" not in message
        if is_notification:
            return None  # notifications/initialized, notifications/cancelled, ...
        if method == "initialize":
            wanted = params.get("protocolVersion") if isinstance(params, dict) else None
            return self._ok(rid, {"protocolVersion": wanted if isinstance(wanted, str) and wanted else DEFAULT_PROTOCOL,
                                  "capabilities": {"tools": {}},
                                  "serverInfo": {"name": self.name, "version": self.version}})
        if method == "ping":
            return self._ok(rid, {})
        if method == "tools/list":
            return self._ok(rid, {"tools": [{"name": t.name, "description": t.description, "inputSchema": t.schema}
                                            for t in self.tools.values()]})
        if method == "tools/call":
            return self._call(rid, params if isinstance(params, dict) else {})
        return self._error(rid, METHOD_NOT_FOUND, f"method not found: {method}")

    def _call(self, rid: Any, params: dict[str, Any]) -> dict[str, Any]:
        tool = self.tools.get(str(params.get("name")))
        if tool is None:
            return self._error(rid, INVALID_PARAMS, f"unknown tool: {params.get('name')}")
        try:
            args = validate(params.get("arguments") or {}, tool.schema)
            return self._ok(rid, _text_result(tool.handler(args)))
        except ToolError as err:
            return self._ok(rid, _text_result(f"error: {err}", True))
        except Exception as err:  # noqa: BLE001 - never leak a trace, a path or the environment
            print(f"{self.name}: tool {tool.name} crashed: {type(err).__name__}", file=sys.stderr)
            return self._ok(rid, _text_result(f"error: internal error ({type(err).__name__})", True))

    @staticmethod
    def _ok(rid: Any, result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    @staticmethod
    def _error(rid: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}

    # -- transport -------------------------------------------------------------------------
    def handle_line(self, line: str) -> str | None:
        """One line in, one line out (or None). Nothing a line contains stops the server."""
        if not line.strip():
            return None
        if len(line) > MAX_LINE_CHARS:
            return json.dumps(self._error(None, INVALID_REQUEST, f"request longer than {MAX_LINE_CHARS} characters"))
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            return json.dumps(self._error(None, PARSE_ERROR, "parse error"))
        rid = message.get("id") if isinstance(message, dict) else None
        try:
            response = self.handle(message)
            return None if response is None else json.dumps(response)
        except (RecursionError, Exception) as err:  # noqa: BLE001 - keep serving; never leak details
            print(f"{self.name}: request failed: {type(err).__name__}", file=sys.stderr)
            rid = rid if isinstance(rid, (str, int)) and not isinstance(rid, bool) else None
            return json.dumps(self._error(rid, INTERNAL_ERROR, f"internal error ({type(err).__name__})"))

    @staticmethod
    def _lines(stdin: TextIO):
        """Yield lines, but never hold more than MAX_LINE_CHARS + 1 characters of one line in memory."""
        while True:
            line = stdin.readline(MAX_LINE_CHARS + 1)
            if not line:
                return
            if len(line) > MAX_LINE_CHARS and not line.endswith("\n"):
                while True:  # drop the rest of the oversized line
                    rest = stdin.readline(MAX_LINE_CHARS + 1)
                    if not rest or rest.endswith("\n"):
                        break
            yield line

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        """Read lines until end of input."""
        stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
        try:
            for line in self._lines(stdin):
                out = self.handle_line(line)
                if out is not None:
                    stdout.write(out + "\n")
                    stdout.flush()
        finally:
            self.close()
