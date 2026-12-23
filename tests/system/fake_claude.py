#!/usr/bin/env python3
# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""A stand-in for Claude Code in the installer's containers: what `rouseabout login`, `doctor` and
the service run, with state kept where Claude Code keeps it (CLAUDE_CONFIG_DIR, else ~/.claude.json
and ~/.claude/). `auth login` and the Remote Control question need a terminal and an answer, as
the real ones do: the scenario types them."""

import http.client
import itertools
import json
import os
import signal
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

args = sys.argv[1:]
home = Path(os.environ["HOME"])
config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
settings = Path(config_dir) / ".claude.json" if config_dir else home / ".claude.json"
credentials = (Path(config_dir) if config_dir else home / ".claude") / ".fake-credentials"


def recorded() -> dict:
    try:
        return json.loads(settings.read_text())
    except (OSError, ValueError):
        return {}


def record(**values) -> None:
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({**recorded(), **values}))


def mcp_tools() -> list[str]:
    """The tools of the MCP server the hub's .mcp.json names, as Claude Code lists them: whatever
    version of rouseabout serves them."""
    url, token = os.environ.get("ROUSEABOUT_MCP_URL"), os.environ.get("ROUSEABOUT_MCP_TOKEN")
    if not url:
        return []
    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=30)
    conn.request("POST", parts.path, body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                          "Accept": "application/json, text/event-stream"})
    tools = json.loads(conn.getresponse().read())["result"]["tools"]
    conn.close()
    return [f"mcp__rouseabout__{tool['name']}" for tool in tools]


if args == ["--version"]:
    print("2.1.999 (Claude Code)")
elif args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": credentials.exists()}))
elif args[:2] == ["auth", "login"]:
    if not sys.stdin.isatty():
        print("Error: claude auth login needs a terminal", file=sys.stderr)
        sys.exit(1)
    code = input("Paste the code from your browser here: ").strip()
    if not code:
        sys.exit(1)
    credentials.parent.mkdir(parents=True, exist_ok=True)
    credentials.write_text(code)
    print("Login successful.")
elif args[:1] == ["-p"]:  # the hub's tool probe: it reads the init event, then stops this
    deny = json.loads(Path(args[args.index("--settings") + 1]).read_text())["permissions"]["deny"]
    tools = [t for t in ["Read", "EndConversation", "Bash", "WebFetch", *mcp_tools()] if t not in deny]
    print(json.dumps({"type": "system", "subtype": "init", "cwd": os.getcwd(), "tools": tools}), flush=True)
    time.sleep(300)
elif args and args[0].startswith("--remote-control="):  # a chat: it asks in its terminal, where nobody answers
    if not (credentials.exists() and recorded().get("remoteDialogSeen") and recorded().get("hasCompletedOnboarding")):
        print("Choose the text style that looks best with your terminal", flush=True)
        time.sleep(3600)
    session = next(after for flag, after in itertools.pairwise(args) if flag in ("--session-id", "--resume"))
    sessions = credentials.parent / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / f"{os.getpid()}.json").write_text(json.dumps(
        {"sessionId": session, "cwd": os.getcwd(), "bridgeSessionId": "fake"}))
    while True:
        time.sleep(60)
elif args[:1] == ["remote-control"]:
    if not credentials.exists():
        print("Error: You must be logged in to use Remote Control.", flush=True)
        sys.exit(1)
    if not recorded().get("remoteDialogSeen"):
        if not sys.stdin.isatty():
            print("Enable Remote Control? (y/n)", flush=True)
            sys.exit(1)
        if input("Enable Remote Control? (y/n) ").strip().lower() != "y":
            sys.exit(1)
        record(remoteDialogSeen=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print("· Ready · fake", flush=True)
    while True:
        time.sleep(60)
else:
    print(f"fake claude: unexpected arguments {args}", file=sys.stderr)
    sys.exit(2)
