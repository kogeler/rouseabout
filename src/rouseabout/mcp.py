# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""A minimal MCP server, standard library only, with two transports.

- Streamable HTTP (JSON responses) on 127.0.0.1, for the hub's sessions: one JSON-RPC message
  per POST, answered with one JSON object. Every request must carry the bearer token that the
  supervisor gave the hub server, and come for 127.0.0.1 or localhost (no other Host or Origin:
  DNS rebinding).
- stdio (`rouseabout mcp`), for the MCP clients of this machine: one JSON-RPC message per line,
  on the standard input and output of the process that the client started.
"""

from __future__ import annotations

import hmac
import json
import threading
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, BinaryIO

from rouseabout import __version__

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_BODY = 64 * 1024
PATH = "/mcp"
READ_TIMEOUT = 30.0  # seconds a connection may stay silent (any local process can connect)
MAX_CONNECTIONS = 64  # open at once: hub sessions keep theirs open; more are closed at once


class ToolError(Exception):
    """A tool call that failed: reported to the model with isError, not as a protocol error."""


class Tool:
    def __init__(self, name: str, description: str, properties: dict[str, Any], required: tuple[str, ...],
                 run: Callable[[dict[str, Any]], Any]):
        self.name, self.description, self.run = name, description, run
        self.schema = {"type": "object", "properties": properties, "required": list(required),
                       "additionalProperties": False}

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "inputSchema": self.schema}

    def check(self, arguments: Any) -> dict[str, Any]:
        if not isinstance(arguments, dict):
            raise ToolError("arguments must be an object")
        unknown = set(arguments) - set(self.schema["properties"])
        missing = [k for k in self.schema["required"] if k not in arguments]
        if unknown or missing:
            raise ToolError(f"unknown arguments: {sorted(unknown)}" if unknown else f"missing arguments: {missing}")
        for key, value in arguments.items():
            spec = self.schema["properties"][key]
            kind = spec["type"]
            if kind == "array":  # of strings
                if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
                    raise ToolError(f"{key} must be a list of strings, not empty")
            elif kind == "integer":
                if type(value) is not int or value < 0:  # not a boolean, which Python takes for one
                    raise ToolError(f"{key} must be a number, 0 or more")
            elif not isinstance(value, {"string": str, "boolean": bool}[kind]):
                raise ToolError(f"{key} must be a {kind}")
            if "enum" in spec and value not in spec["enum"]:
                raise ToolError(f"{key} must be one of: {', '.join(spec['enum'])}")
        return arguments


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle(message: Any, tools: dict[str, Tool], instructions: str = "") -> dict[str, Any] | None:
    """The response to one JSON-RPC message, or None for a notification."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return _error(None, -32600, "invalid request")
    method, request_id = message["method"], message.get("id")
    if "id" not in message:
        return None  # notifications (initialized, cancelled...) need no answer
    params = message.get("params")
    params = {} if params is None else params
    if not isinstance(params, dict):
        return _error(request_id, -32602, "params must be an object")
    if method == "initialize":
        asked = params.get("protocolVersion")
        result: dict[str, Any] = {
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "rouseabout", "version": __version__},
        }
        if instructions:
            result["instructions"] = instructions
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [tool.describe() for tool in tools.values()]}
    elif method == "tools/call":
        tool = tools.get(params.get("name"))  # type: ignore[arg-type]
        if tool is None:
            return _error(request_id, -32602, f"unknown tool: {params.get('name')}")
        try:
            arguments = params.get("arguments")
            value, failed = tool.run(tool.check({} if arguments is None else arguments)), False
        except ToolError as exc:
            value, failed = {"error": str(exc)}, True
        result = {"content": [{"type": "text", "text": json.dumps(value, indent=2)}], "isError": failed}
    else:
        return _error(request_id, -32601, f"method not found: {method}")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def parse(data: bytes | str) -> Any:
    """A JSON message; ValueError when it is not one. NaN and Infinity, which Python reads, would
    come back in an answer that no JSON parser takes; nesting too deep for Python is no message."""
    try:
        return json.loads(data, parse_constant=_refuse_constant)
    except RecursionError:
        raise ValueError("nested too deep") from None


def _answer_one(message: Any, tools: dict[str, Tool], instructions: str, log) -> dict[str, Any] | None:
    try:
        return handle(message, tools, instructions)
    except Exception as exc:  # a bug must not end the server silently: report it to the caller
        if log:
            log(f"MCP request failed: {exc!r}", level="error")
        return _error(message.get("id") if isinstance(message, dict) else None, -32603, "internal error")


def answer(message: Any, tools: dict[str, Tool], instructions: str = "",
           log=None) -> dict[str, Any] | list[dict[str, Any]] | None:
    """The answer to a message, or None when it needs none. A batch (the 2025-03-26 revision has
    them) is answered message by message, with the list of the answers due."""
    if not isinstance(message, list):
        return _answer_one(message, tools, instructions, log)
    if not message:
        return _error(None, -32600, "invalid request")
    answers = [a for a in (_answer_one(item, tools, instructions, log) for item in message) if a is not None]
    return answers or None


def serve_stdio(tools: list[Tool], instructions: str, inp: BinaryIO, out: BinaryIO, log=None) -> None:
    """Answer the JSON-RPC messages read from `inp`, one per line, on `out`, until the input ends
    (the client stopped or closed it). Nothing else may be written to `out`. One message at a
    time: a call that waits (start_session, up to 30 s) delays the next answer. BrokenPipeError
    when the client stopped reading."""
    by_name = {tool.name: tool for tool in tools}
    while line := inp.readline(MAX_BODY + 1):
        if len(line) > MAX_BODY:  # as over HTTP; the rest of the line is skipped
            while not line.endswith(b"\n") and (line := inp.readline(MAX_BODY + 1)):
                pass
            response: Any = _error(None, -32600, "message too large")
        elif not line.strip():
            continue
        else:
            try:
                response = answer(parse(line), by_name, instructions, log)
            except ValueError:
                response = _error(None, -32700, "parse error")
        if response is not None:
            out.write(json.dumps(response).encode() + b"\n")
            out.flush()


class McpServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, token: str, tools: list[Tool], instructions: str = "", log=None):
        super().__init__(("127.0.0.1", port), _Handler)
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.token = token
        self.tools = {tool.name: tool for tool in tools}
        self.instructions = instructions
        self.log = log
        self.hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        self.thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}{PATH}"

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):  # too many open: this one is closed unanswered
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def start(self) -> None:
        self.thread = threading.Thread(target=self.serve_forever, args=(0.1,), name="mcp", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    server: McpServer
    protocol_version = "HTTP/1.1"
    timeout = READ_TIMEOUT

    def log_message(self, format, *args):
        pass  # the journal gets the supervisor's own lines only

    def _send(self, status: int, body: dict[str, Any] | list[dict[str, Any]] | None = None) -> None:
        data = json.dumps(body).encode() if body is not None else b""
        # Refused before its body was read: the rest of the connection cannot be trusted to be a request.
        close = status >= 400
        if close:
            self.close_connection = True
        try:
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if close:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
        except OSError:  # the client went away (it may close while still sending a refused body)
            self.close_connection = True

    def _allowed(self) -> bool:
        if self.path != PATH:
            self._send(HTTPStatus.NOT_FOUND)
            return False
        origin = self.headers.get("Origin")
        if self.headers.get("Host") not in self.server.hosts or (
                origin is not None and origin.removeprefix("http://") not in self.server.hosts):
            self._send(HTTPStatus.FORBIDDEN)
            return False
        given = self.headers.get("Authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {self.server.token}".encode()):
            self._send(HTTPStatus.UNAUTHORIZED)
            return False
        return True

    def do_GET(self):  # no server-sent event stream
        if self._allowed():
            self._send(HTTPStatus.METHOD_NOT_ALLOWED)

    do_DELETE = do_GET

    def do_POST(self):
        if not self._allowed():
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._send(HTTPStatus.LENGTH_REQUIRED)
        if not 0 <= length <= MAX_BODY:
            return self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        try:
            message = parse(self.rfile.read(length))
        except ValueError:
            return self._send(HTTPStatus.BAD_REQUEST, _error(None, -32700, "parse error"))
        except OSError:  # silent for READ_TIMEOUT, or gone
            self.close_connection = True
            return None
        response = answer(message, self.server.tools, self.server.instructions, self.server.log)
        if response is None:
            return self._send(HTTPStatus.ACCEPTED)
        return self._send(HTTPStatus.OK, response)
