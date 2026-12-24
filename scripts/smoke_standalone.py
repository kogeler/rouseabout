#!/usr/bin/env python3
# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""Smoke-test a built standalone executable: it runs the hub, starts a project on request and stops cleanly.

Never starts a real `claude`: a fake one (a shell script) stands in for it. Every
mode uses its own temporary home folder, configuration and state.

    smoke_standalone.py EXECUTABLE --version X.Y.Z [--systemd] [--service]

  (always)    --version, --help, `config init` and `config check`; then `run` in the
              foreground: the hub runs in its read-only folder with its own configuration,
              `open` and `close` start and stop a project (whose session runs a command in a
              process session of its own, as Claude Code does), a killed server or supervisor
              leaves nothing behind, SIGTERM stops everything; then the hub's MCP tools (with
              the token the fake hub received) start and stop a project, and so do the same
              tools over stdio (`rouseabout mcp`, as an MCP client of the machine runs it);
  --systemd   `run` as a transient notify unit with a watchdog (systemd-run --user), and a
              configuration reload through the unit's main process;
  --service   `service install` writes and starts the real rouseabout.service of this
              user, which is removed afterwards. Only in a throwaway container of the podman
              harness (scripts/test_system.py): it also writes ~/.claude.json and
              ~/.local/state/rouseabout there.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

# The MCP tools, in the order the hub and `rouseabout mcp` list them.
TOOLS = ("list_projects", "start_session", "list_sessions", "list_chats", "stop_session", "restart_session",
         "restart_hub")
FAKE_CLAUDE = """#!/bin/sh
LOG={log}
case "$1" in
    --version) echo "9.9.9 (Claude Code)"; exit 0 ;;
    remote-control) ;;
    --remote-control=*)  # a chat: it records that it is connected, as Claude Code does
        name="$(printf '%s' "${{1#--remote-control=}}" | tr ' ' '_')"; id=""; flag=""
        conf="${{CLAUDE_CONFIG_DIR:-$HOME/.claude}}"; own=ROUSEABOUT_MCP
        [ "$name" = hub ] && own=NOTHING
        for arg in "$@"; do
            case "$flag" in --session-id|--resume) id="$arg" ;; esac
            flag="$arg"
        done
        transcripts="$conf/projects/$(printf '%s' "$PWD" | tr -c 'A-Za-z0-9' '-')"
        mkdir -p "$transcripts" "$conf/sessions"
        : >> "$transcripts/$id.jsonl"
        printf 'CHAT %s %s %s %s [%s]\\n' "$$" "$name" "$2" "$id" \
            "$(env | grep -e '^_PYI_' -e '^_MEIPASS2=' -e '^LD_LIBRARY_PATH=' -e "^$own" \
                | tr '\\n' ' ')" >> "$LOG"
        printf '{{"sessionId": "%s", "cwd": "%s", "bridgeSessionId": "s"}}' "$id" "$PWD" \
            > "$conf/sessions/$$.json"
        exec sleep 300 ;;
    -p) printf '%s' '{{"type": "system", "subtype": "init", "tools": ["Read", "EndConversation", '
        printf '%s' '"mcp__rouseabout__list_projects", "mcp__rouseabout__start_session", '
        printf '%s' '"mcp__rouseabout__list_sessions", "mcp__rouseabout__list_chats", "mcp__rouseabout__stop_session", '
        printf '%s' '"mcp__rouseabout__restart_session", '
        printf '%s\\n' '"mcp__rouseabout__restart_hub"]}}'
        exec sleep 300 ;;
    *) echo '{{"loggedIn": true}}'; exit 0 ;;
esac
printf '%s\\n' "$*" >> "$LOG"
printf 'LD_LIBRARY_PATH=%s\\n' "${{LD_LIBRARY_PATH-<unset>}}" >> "$LOG"
printf 'BOOTLOADER=%s\\n' "$(env | grep -e '^_PYI_' -e '^_MEIPASS2=' | cut -d= -f1 | tr '\\n' ' ')" >> "$LOG"
printf 'MCP %s %s %s %s\\n' "$PWD" "${{ROUSEABOUT_MCP_URL-<unset>}}" "${{ROUSEABOUT_MCP_TOKEN-<unset>}}" \
    "${{CLAUDE_CONFIG_DIR-<unset>}}" >> "$LOG"
printf '\\033[1A\\033[J· Ready · smoke\\n'
# Its "session": a child in the server's process session, like Claude Code's. It runs a "command"
# as Claude Code runs each one: as its own child, in a process session of its own.
(
    setsid sleep 301 &
    printf 'COMMAND %s %s\\n' "$$" "$!" >> "$LOG"
    exec sleep 300
) &
printf 'SESSION %s %s\\n' "$$" "$!" >> "$LOG"
wait
"""


def fail(message: str) -> None:
    print(f"FAIL: {message}", file=sys.stderr)
    raise SystemExit(1)


def wait_for(what: str, check, timeout: float = 30.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(0.2)
    fail(f"timed out waiting for {what}")


def alive(pid: int) -> bool:
    """Running, not a zombie. A process that exits while it is looked at is gone."""
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (ProcessLookupError, FileNotFoundError):
        return False
    return "Z" not in stat.split()[2]


def run(cmd: list, **kwargs) -> subprocess.CompletedProcess:
    result = subprocess.run(cmd, capture_output=True, text=True, **kwargs)
    if result.returncode != 0:
        fail(f"{' '.join(map(str, cmd))} exited with {result.returncode}:\n{result.stdout}{result.stderr}")
    return result


class Sandbox:
    """A home folder with a trusted project under the root, a fake claude and a configuration."""

    def __init__(self, root: Path, home: Path | None = None, launch: str = 'launch = "server"'):
        self.root = root
        self.home = home or root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.log = root / "fake.log"
        self.claude = root / "bin" / "claude"
        self.claude.parent.mkdir()
        self.claude.write_text(FAKE_CLAUDE.format(log=shlex.quote(str(self.log))))
        self.claude.chmod(0o755)
        self.projects = root / "projects"
        self.config = root / "config.toml"
        self.configure(launch)
        self.runtime = root / "run"
        self.runtime.mkdir(mode=0o700)
        # What `rouseabout login` leaves: Remote Control's question answered in both configurations.
        hub_config = self.root / "data" / "rouseabout" / "claude"
        hub_config.mkdir(parents=True, mode=0o700)
        hub_config.parent.chmod(0o700)
        (hub_config / ".claude.json").write_text('{"remoteDialogSeen": true}')
        self.add_project("smoke-app")

    def configure(self, launch: str) -> None:
        self.config.write_text(f'[discovery]\nroots = ["{self.projects}"]\ndepth = 1\n\n[defaults]\n{launch}\n\n'
                               f'[supervisor]\nclaude_bin = "{self.claude}"\nstop_timeout = "5s"\n')

    def add_project(self, name: str, parent: Path | None = None) -> Path:
        """A trusted project folder (what `rouseabout trust` leads to)."""
        project = (parent or self.projects) / name
        project.mkdir(parents=True)
        claude_json = self.home / ".claude.json"
        data = json.loads(claude_json.read_text()) if claude_json.exists() else {"remoteDialogSeen": True}
        data.setdefault("projects", {})[str(project)] = {"hasTrustDialogAccepted": True}
        claude_json.write_text(json.dumps(data))
        return project

    def env(self) -> dict[str, str]:
        return {"HOME": str(self.home), "USER": os.environ.get("USER", "runner"), "PATH": "/usr/bin:/bin",
                "XDG_RUNTIME_DIR": str(self.runtime), "XDG_CONFIG_HOME": str(self.root / "cfg"),
                "XDG_STATE_HOME": str(self.root / "data"), "LANG": "C.UTF-8"}

    def cli(self, exe: Path, env: dict[str, str], *args: str) -> str:
        return run([exe, "--config", self.config, *args], env=env).stdout.strip()

    def served_pid(self, exe: Path, env: dict[str, str], name: str = "smoke-app") -> int:
        """Wait until the fake claude runs for the project (or the hub); return its pid."""
        def check():
            status = subprocess.run([exe, "--config", self.config, "status", "--json"], env=env,
                                    capture_output=True, text=True)
            if status.returncode != 0 or not self.log.exists():
                return None
            projects = json.loads(status.stdout)["projects"]
            running = [p for p in projects if p["name"] == name and p["status"] == "running" and p.get("pid")]
            return running[0]["pid"] if running else None
        pid = wait_for(f"{name} to be served", check)
        log = self.log.read_text()
        if "remote-control" not in log:
            fail(f"the fake claude was not started as a Remote Control server:\n{log}")
        if "LD_LIBRARY_PATH=<unset>" not in log:
            fail(f"the bundled libraries leaked into the server's environment:\n{log}")
        leaked = [line for line in log.splitlines() if line.startswith("BOOTLOADER=") and line != "BOOTLOADER="]
        if leaked or "BOOTLOADER=" not in log.splitlines():
            fail(f"the variables of PyInstaller's bootloader leaked into the server's environment: {leaked}")
        print(f"ok {name} served by pid {pid}")
        return pid

    def mcp_lines(self) -> dict[str, list[str]]:
        """Folder -> the MCP URL, token and CLAUDE_CONFIG_DIR its server got."""
        found = {}
        for line in self.log.read_text().splitlines():
            if line.startswith("MCP "):
                folder, url, token, config_dir = line[4:].split(" ")
                found[folder] = [url, token, config_dir]
        return found


def started(box: Sandbox) -> dict[int, tuple[int, int]]:
    """Server pid -> its session and that session's command, for every fake server started so far."""
    found: dict[str, dict[int, int]] = {"SESSION": {}, "COMMAND": {}}
    for line in box.log.read_text().splitlines():
        kind, _, rest = line.partition(" ")
        if kind in found:
            server, pid = map(int, rest.split())
            found[kind][server] = pid
    return {server: (session, found["COMMAND"][server]) for server, session in found["SESSION"].items()
            if server in found["COMMAND"]}


def gone(box: Sandbox, server: int) -> bool:
    """True once the server, its session and the session's command have all stopped."""
    return not any(alive(pid) for pid in (server, *started(box).get(server, ())))


def stop(supervisor: subprocess.Popen) -> None:
    if supervisor.returncode is not None:  # already gone: what failed is reported instead
        return
    supervisor.send_signal(signal.SIGTERM)
    try:
        output, _ = supervisor.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        supervisor.kill()
        fail("the supervisor did not stop within 30 s of SIGTERM")
    if supervisor.returncode != 0:
        fail(f"the supervisor exited with {supervisor.returncode}:\n{output}")


def basics(exe: Path, version: str, root: Path) -> None:
    out = run([exe, "--version"]).stdout.strip()
    if out != f"rouseabout {version}":
        fail(f"--version printed {out!r}, expected 'rouseabout {version}'")
    print(f"ok {out}")
    run([exe, "--help"])
    run([exe, "completion", "bash"])
    example = root / "example" / "config.toml"
    env = {"HOME": str(root), "PATH": "/usr/bin:/bin"}
    run([exe, "--config", example, "config", "init"], env=env)
    run([exe, "--config", example, "config", "check"], env=env)
    print("ok help, completion, config init and config check")


def start_supervisor(exe: Path, box: Sandbox, env: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen([exe, "--config", box.config, "run"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def foreground(exe: Path, root: Path) -> None:
    """The hub always runs; `open` starts a project, `close` stops it; nothing is lost when a
    server or the supervisor is killed; SIGTERM stops everything."""
    box = Sandbox(root)
    env = box.env()
    supervisor = start_supervisor(exe, box, env)
    try:
        hub_pid = box.served_pid(exe, env, "hub")
        names = [p["name"] for p in json.loads(box.cli(exe, env, "status", "--json"))["projects"]]
        if names != ["hub"]:
            fail(f"only the hub must run before a project is started: {names}")
        hub_dir = root / "data" / "rouseabout" / "hub"
        if sorted(os.listdir(hub_dir)) != [".mcp.json", "CLAUDE.md"] or os.stat(hub_dir).st_mode & 0o222:
            fail(f"the hub folder is not rouseabout's read-only folder: {sorted(os.listdir(hub_dir))}")
        print(box.cli(exe, env, "open", "smoke-app"))
        pid = box.served_pid(exe, env)
        lines = box.mcp_lines()
        if lines[str(hub_dir)][2] != str(root / "data" / "rouseabout" / "claude"):
            fail(f"the hub does not run with its own Claude configuration: {lines[str(hub_dir)]}")
        if lines[str(box.projects / "smoke-app")] != ["<unset>"] * 3:
            fail(f"a project's server got the hub's environment: {lines}")

        # A server killed alone (an OOM kill, say): its session and what that one runs go too,
        # the server comes back.
        session, command = wait_for("the server's session", lambda: started(box).get(pid))
        if Path(f"/proc/{command}/stat").read_text().rsplit(")", 1)[1].split()[3] != str(command):
            fail("the fake command does not lead a process session of its own")
        os.kill(pid, signal.SIGKILL)
        wait_for("what the killed server started to be stopped", lambda: not alive(session) and not alive(command))
        pid = wait_for("smoke-app to come back", lambda: (p := box.served_pid(exe, env)) != pid and p)
        print("ok a server killed alone: its session and its command were stopped, the server started again")

        # The supervisor killed outright: a new one stops what the old one left, then starts again.
        wait_for("the new server's session", lambda: started(box).get(pid))
        before = {hub_pid, pid, *started(box)[hub_pid], *started(box)[pid]}
        # The supervisor itself, from the state file: with the one-file executable, the process
        # started here is its bootloader, and killing that alone leaves the supervisor running.
        state = json.loads((box.runtime / "rouseabout" / "state.json").read_text())
        os.kill(state["pid"], signal.SIGKILL)
        supervisor.communicate(timeout=30)
        if not all(alive(p) for p in before):
            fail("the servers were expected to outlive a killed supervisor")
        supervisor = start_supervisor(exe, box, env)
        wait_for("the old servers and sessions to be stopped", lambda: not any(alive(p) for p in before))
        hub_pid = wait_for("the hub to come back", lambda: (p := box.served_pid(exe, env, "hub")) not in before and p)
        pid = wait_for("smoke-app to come back", lambda: (p := box.served_pid(exe, env)) not in before and p)
        print("ok a killed supervisor: its servers, sessions and commands were stopped, the started ones came back")
        refused = start_supervisor(exe, box, env)  # one supervisor per state folder
        try:
            code, output = refused.wait(30), refused.communicate()[0]
        except subprocess.TimeoutExpired:
            refused.kill()
            fail("a second supervisor ran next to the first one")
        if code != 75 or "already uses" not in output:
            fail(f"a second supervisor was not refused as expected ({code}):\n{output}")
        print("ok a second supervisor on the same state folder is refused")

        wait_for("the project's session", lambda: started(box).get(pid))
        refusal = subprocess.run([exe, "--config", box.config, "close", "smoke-app"], env=env, capture_output=True,
                                 text=True)
        if refusal.returncode != 1 or "its sessions are working" not in refusal.stderr:
            fail(f"closing a project whose session runs a command was not refused:\n{refusal.stderr}")
        print(box.cli(exe, env, "close", "smoke-app", "--force"))
        wait_for("the project's server and what it started to stop", lambda: gone(box, pid))
    finally:
        stop(supervisor)
    wait_for("the hub and what it started to stop", lambda: gone(box, hub_pid), timeout=10)
    print("ok foreground run: the hub, open, close, and SIGTERM stopped everything")


def project_chats(exe: Path, root: Path) -> None:
    """The default: the hub is a chat and a project runs chats. One more on request, all of them back
    after a restart (the same conversations), none left after `close`. The service started again
    after `launch` changed runs everything the other way, whether it was stopped or killed."""
    box = Sandbox(root, launch="")
    env = box.env()

    def seen(name: str) -> list[tuple[int, str, str]]:
        """pid, how it was started, session id, of every chat of `name` so far, in the order of their names."""
        found = [line.split(" ", 5)[1:] for line in box.log.read_text().splitlines() if line.startswith("CHAT ")]
        if any(leaked != "[]" for *_, leaked in found):
            fail(f"a chat got what is not for it in its environment: {found}")
        return [(int(pid), flag, session) for pid, whose, flag, session, _ in found if whose == name]

    def projects() -> dict[str, dict]:
        status = subprocess.run([exe, "--config", box.config, "status", "--json"], env=env, capture_output=True,
                                text=True)
        return {p["name"]: p for p in json.loads(status.stdout)["projects"]} if status.returncode == 0 else {}

    def connected(name: str, count: int) -> bool:
        chats = projects().get(name, {}).get("chats") or []
        return len(chats) == count and all(c["connected"] for c in chats)

    names = ("hub", "smoke-app", "login_bug")

    def back(times: int, what: str, which: tuple[str, ...] = names) -> None:
        wait_for(what, lambda: connected("hub", 1) and connected("smoke-app", 2))
        for name in which:
            first, last = seen(name)[0], seen(name)[-1]
            if len(seen(name)) != times or last[1:] != ("--resume", first[2]):
                fail(f"{name}: the same chat was expected back: {seen(name)}")
            if any(alive(pid) for pid, *_ in seen(name)[:-1]):
                fail(f"{name}: a chat from before still runs: {seen(name)}")

    supervisor = start_supervisor(exe, box, env)
    try:
        wait_for("the hub's chat", lambda: connected("hub", 1))
        print(box.cli(exe, env, "open", "smoke-app"))
        print(box.cli(exe, env, "open", "smoke-app", "--chat", "login bug"))
        if [seen(name)[0][1] for name in names] != ["--session-id"] * 3:
            fail(f"three new chats were expected: {[seen(name) for name in names]}")
        box.cli(exe, env, "restart", "--all")
        wait_for("every chat to start again", lambda: all(len(seen(name)) == 2 for name in names))
        back(2, "every chat to come back")
        print("ok chats: the hub's and two in one project, the same ones back after a restart")

        stop(supervisor)
        box.configure('launch = "server"')
        supervisor = start_supervisor(exe, box, env)
        servers = [box.served_pid(exe, env, name) for name in ("hub", "smoke-app")]
        if any(p["chats"] is not None for p in projects().values()) or any(len(seen(name)) != 2 for name in names):
            fail(f"servers were expected after launch changed: {projects()}")
        if any(alive(pid) for name in names for pid, *_ in seen(name)):
            fail("chats still run next to the servers")
        print("ok launch changed to server: the hub and the project run as servers, no chat is left")

        # Back, after a supervisor killed outright: what it left is the other kind
        state = json.loads((box.runtime / "rouseabout" / "state.json").read_text())
        os.kill(state["pid"], signal.SIGKILL)
        supervisor.communicate(timeout=30)
        box.configure('launch = "chat"')
        supervisor = start_supervisor(exe, box, env)
        wait_for("the servers left behind to stop", lambda: all(gone(box, pid) for pid in servers))
        wait_for("every chat to start again", lambda: all(len(seen(name)) == 3 for name in names))
        back(3, "every chat to come back")
        print("ok launch changed back to chat after a kill: the servers are gone, the same chats are back")

        project = box.projects / "smoke-app"
        folder = box.home / ".claude" / "projects" / re.sub("[^A-Za-z0-9]", "-", str(project))
        for name in names[1:]:  # someone wrote in each of them
            (folder / f"{seen(name)[0][2]}.jsonl").write_text(json.dumps(
                {"type": "user", "cwd": str(project), "message": {"content": f"about {name}"}}) + "\n")
        print(box.cli(exe, env, "close", "smoke-app", "--chat", "login bug", "--force"))
        wait_for("one chat to close", lambda: connected("smoke-app", 1) and not alive(seen("login_bug")[-1][0]))
        if not alive(seen("smoke-app")[-1][0]):
            fail("closing one chat stopped the other")
        print(box.cli(exe, env, "close", "smoke-app", "--force"))
        if any(alive(pid) for name in names[1:] for pid, *_ in seen(name)):
            fail("a closed project left chats")
        found = json.loads(box.cli(exe, env, "chats", "smoke-app", "--json"))["chats"]
        if {(c["name"], c["state"], c["first_message"]) for c in found} != {
                ("smoke-app", "closed", "about smoke-app"), ("login bug", "closed", "about login_bug")}:
            fail(f"the closed chats are not found: {found}")
        print(box.cli(exe, env, "open", "smoke-app", "--resume", "login bug", "--resume", "smoke-app"))
        back(4, "the closed chats to come back", names[1:])
        print("ok chats: closed ones are found, and come back with their conversations")
        box.cli(exe, env, "close", "smoke-app", "--force")
    finally:
        stop(supervisor)
    wait_for("the hub's chat to stop", lambda: not alive(seen("hub")[-1][0]), timeout=10)
    print("ok chats: none left after close and stop")


def mcp_call(url: str, token: str, method: str, params: dict) -> dict:
    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=60)
    conn.request("POST", parts.path, body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}),
                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                          "Accept": "application/json, text/event-stream"})
    response = conn.getresponse()
    body = response.read()
    conn.close()
    if response.status != 200:
        fail(f"MCP {method} answered HTTP {response.status}")
    data = json.loads(body)
    if "result" not in data:
        fail(f"MCP {method} failed: {data}")
    return data["result"]


def tool(url: str, token: str, name: str, **arguments) -> dict:
    result = mcp_call(url, token, "tools/call", {"name": name, "arguments": arguments})
    value = json.loads(result["content"][0]["text"])
    if result["isError"]:
        fail(f"{name} failed: {value}")
    return value


def refused(url: str, token: str, name: str, why: str, **arguments) -> None:
    """A tool call that must fail, saying `why`."""
    result = mcp_call(url, token, "tools/call", {"name": name, "arguments": arguments})
    if not result["isError"] or why not in json.loads(result["content"][0]["text"])["error"]:
        fail(f"{name} {arguments} should have been refused ({why}): {result}")


def main_pid(unit: str) -> int:
    return int(run(["systemctl", "--user", "show", unit, "-p", "MainPID", "--value"]).stdout)


def on_demand(exe: Path, root: Path) -> None:
    """The hub's MCP tools, called with the URL and token the fake hub received."""
    box = Sandbox(root)
    env = box.env()
    supervisor = subprocess.Popen([exe, "--config", box.config, "run"], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        hub_pid = box.served_pid(exe, env, "hub")
        url, token, _ = box.mcp_lines()[str(root / "data" / "rouseabout" / "hub")]
        if not url.startswith("http://127.0.0.1:") or token == "<unset>":
            fail(f"the hub server did not get the MCP variables: {url} {token}")
        mcp_call(url, token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                            "clientInfo": {"name": "smoke", "version": "1"}})
        names = [t["name"] for t in mcp_call(url, token, "tools/list", {})["tools"]]
        if names != list(TOOLS):
            fail(f"unexpected tools: {names}")
        available = [p["name"] for p in tool(url, token, "list_projects")["projects"] if p["state"] == "available"]
        if available != ["smoke-app"]:
            fail(f"unexpected projects: {available}")
        started = tool(url, token, "start_session", project="smoke-app")
        if started["status"] != "running":
            fail(f"start_session: {started}")
        served = [s["name"] for s in tool(url, token, "list_sessions")["sessions"]]
        if served != ["hub", "smoke-app"]:
            fail(f"list_sessions: {served}")
        restarted = tool(url, token, "restart_session", project="smoke-app", force=True)["restarted"]
        if [(r["project"], r["status"]) for r in restarted] != [("smoke-app", "running")]:
            fail(f"restart_session: {restarted}")
        tool(url, token, "stop_session", project="smoke-app", force=True)
        # The hub's own server alone, a few seconds after the answer; the supervisor keeps running.
        if tool(url, token, "restart_hub")["restarting"] != "hub":
            fail("restart_hub did not say it restarts the hub")
        wait_for("the hub's server to stop", lambda: not alive(hub_pid), timeout=30)
        if box.served_pid(exe, env, "hub") == hub_pid or supervisor.poll() is not None:
            fail("restart_hub did not start the hub's server again under the same supervisor")
        # All of rouseabout, but run by hand, not by its systemd unit: nothing would start it again.
        refused(url, token, "restart_hub", "does not run as its systemd service", service=True, force=True)
        print("ok hub MCP tools: " + ", ".join(TOOLS))
        stdio_tools(exe, box, env)
    finally:
        stop(supervisor)


def stdio_tools(exe: Path, box: Sandbox, env: dict[str, str]) -> None:
    """`rouseabout mcp`: the same tools over stdio, through the running supervisor's state and requests."""
    calls = [("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                             "clientInfo": {"name": "smoke", "version": "1"}}),
             ("tools/list", {}),
             ("tools/call", {"name": "start_session", "arguments": {"project": "smoke-app"}}),
             ("tools/call", {"name": "list_sessions", "arguments": {}}),
             ("tools/call", {"name": "restart_session", "arguments": {"force": True}}),
             ("tools/call", {"name": "stop_session", "arguments": {"project": "smoke-app", "force": True}}),
             ("tools/call", {"name": "list_chats", "arguments": {"project": "smoke-app", "search": "old bug"}})]
    project = box.projects / "smoke-app"  # a conversation that a terminal left
    old = box.home / ".claude" / "projects" / re.sub("[^A-Za-z0-9]", "-", str(project)) / "old-session.jsonl"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text(json.dumps({"type": "user", "cwd": str(project), "message": {"content": "the old bug"}}) + "\n")
    lines = [json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params})
             for n, (method, params) in enumerate(calls, 1)]
    lines.insert(1, json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
    done = run([exe, "mcp", "--config", box.config], env=env, input="\n".join(lines) + "\n", timeout=120)
    answers = [json.loads(line) for line in done.stdout.splitlines()]  # nothing but MCP messages
    if [a.get("id") for a in answers] != [1, 2, 3, 4, 5, 6, 7] or done.stderr:
        fail(f"rouseabout mcp answered:\n{done.stdout}{done.stderr}")
    names = [t["name"] for t in answers[1]["result"]["tools"]]
    if names != list(TOOLS):
        fail(f"rouseabout mcp: unexpected tools: {names}")
    values = []
    for answer in answers[2:]:
        result = answer.get("result") or {}
        if result.get("isError") is not False:
            fail(f"rouseabout mcp: {answer}")
        values.append(json.loads(result["content"][0]["text"]))
    started, sessions, restarted, stopped, found = values
    if started["status"] != "running" or [s["name"] for s in sessions["sessions"]] != ["hub", "smoke-app"] \
            or [(r["project"], r["status"]) for r in restarted["restarted"]] != [("smoke-app", "running")] \
            or stopped["status"] != "stopped" \
            or [(c["id"], c["state"], c["first_message"]) for c in found["chats"]] != [
                ("old-session", "closed", "the old bug")]:
        fail(f"rouseabout mcp: {values}")
    print("ok rouseabout mcp: start_session, list_sessions, restart_session, stop_session, list_chats over stdio")


def systemd(exe: Path, root: Path) -> None:
    box = Sandbox(root)
    env = box.env()
    unit = f"rouseabout-smoke-{os.getpid()}.service"
    setenv = [f"--setenv={k}={v}" for k, v in env.items() if k != "USER"]
    # As the service runs: a notify unit with a watchdog, so readiness and the pings are checked too.
    run(["systemd-run", "--user", f"--unit={unit}", "--property=KillMode=mixed", "--property=Type=notify",
         "--property=NotifyAccess=all", "--property=WatchdogSec=30", *setenv,
         "--", exe, "--config", box.config, "run"])
    try:
        hub_pid = box.served_pid(exe, env, "hub")
        if run(["systemctl", "--user", "is-active", unit]).stdout.strip() != "active":
            fail(f"{unit} is not active")
        # What the service's ExecReload does: SIGHUP to the main process, which is the one-file
        # bootloader here; it must pass the signal on, and the supervisor then reloads. A project
        # under a new root can only be started once the supervisor has read the new root.
        main = int(run(["systemctl", "--user", "show", unit, "-p", "MainPID", "--value"]).stdout)
        other = root / "more"
        box.add_project("smoke-two", other)
        box.config.write_text(box.config.read_text().replace(f'roots = ["{box.projects}"]',
                                                             f'roots = ["{box.projects}", "{other}"]'))
        os.kill(main, signal.SIGHUP)
        time.sleep(2)
        print(box.cli(exe, env, "open", "smoke-two"))
        second = box.served_pid(exe, env, "smoke-two")
        if not alive(hub_pid):
            fail("reloading the configuration stopped the hub")
        print("ok SIGHUP to the unit's main process reloaded the configuration")
        time.sleep(35)  # longer than WatchdogSec: the pings keep the unit alive
        if run(["systemctl", "--user", "is-active", unit]).stdout.strip() != "active" or not alive(hub_pid):
            fail(f"{unit} did not survive its watchdog")
        print("ok the watchdog is fed")
    finally:
        subprocess.run(["systemctl", "--user", "stop", unit], check=False)
    result = subprocess.run(["systemctl", "--user", "show", unit, "-p", "Result", "--value"],
                            capture_output=True, text=True).stdout.strip()
    subprocess.run(["systemctl", "--user", "reset-failed", unit], capture_output=True, check=False)
    if result not in ("", "success"):
        journal = subprocess.run(["journalctl", "--user", "-u", unit, "--no-pager"], capture_output=True, text=True)
        fail(f"{unit} ended with result {result}:\n{journal.stdout}")
    wait_for("the servers to stop", lambda: not alive(hub_pid) and not alive(second), timeout=10)
    print(f"ok systemd user unit {unit}: served the hub and a project and stopped cleanly")
    systemd_kill(exe, root / "killed")


def systemd_kill(exe: Path, root: Path) -> None:
    """The unit's main process killed outright: systemd stops everything left in the unit."""
    root.mkdir()
    box = Sandbox(root)
    env = box.env()
    unit = f"rouseabout-smoke-kill-{os.getpid()}.service"
    setenv = [f"--setenv={k}={v}" for k, v in env.items() if k != "USER"]
    run(["systemd-run", "--user", f"--unit={unit}", "--property=KillMode=mixed", "--property=Type=notify",
         "--property=NotifyAccess=all", "--property=TimeoutStopSec=10", *setenv,
         "--", exe, "--config", box.config, "run"])
    try:
        hub_pid = box.served_pid(exe, env, "hub")
        print(box.cli(exe, env, "open", "smoke-app"))
        pid = box.served_pid(exe, env)
        found = wait_for("the sessions", lambda: (s := started(box)).get(hub_pid) and s.get(pid) and s)
        everything = {hub_pid, pid, *found[hub_pid], *found[pid]}
        main = int(run(["systemctl", "--user", "show", unit, "-p", "MainPID", "--value"]).stdout)
        os.kill(main, signal.SIGKILL)
        wait_for("systemd to stop what the unit left", lambda: not any(alive(p) for p in everything), timeout=30)
    finally:
        subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True, check=False)
        subprocess.run(["systemctl", "--user", "reset-failed", unit], capture_output=True, check=False)
    print("ok the unit's main process killed: systemd stopped its servers, sessions and commands")


def service(exe: Path, root: Path) -> None:
    if os.environ.get("ROUSEABOUT_THROWAWAY_MACHINE") != "1":
        fail("--service changes this user's real service, ~/.claude.json and ~/.local/share: the podman harness "
             "only (scripts/test_system.py, which sets ROUSEABOUT_THROWAWAY_MACHINE=1 in its containers)")
    box = Sandbox(root, home=Path.home())
    env = {**os.environ, "PATH": "/usr/bin:/bin"}
    try:
        print(run([exe, "--config", box.config, "service", "install", "--path", "/usr/bin:/bin"], env=env).stdout)
        unit = (Path.home() / ".config" / "systemd" / "user" / "rouseabout.service").read_text()
        if f'ExecStart="{exe}" "--config" "{box.config}" "run"' not in unit or "Type=notify" not in unit:
            fail(f"unexpected unit:\n{unit}")
        hub_pid = box.served_pid(exe, env, "hub")
        print(box.cli(exe, env, "open", "smoke-app"))
        pid = box.served_pid(exe, env)
        doctor = subprocess.run([exe, "--config", box.config, "doctor"], env=env, capture_output=True, text=True)
        print(doctor.stdout)
        if "✓ service active" not in doctor.stdout:
            fail("doctor does not see the service it installed as active")
        # restart_hub with service: the supervisor stops everything and exits, and the unit (Restart=always)
        # starts it again, the hub and the started project included. Not while the project's "command" runs,
        # unless force.
        url, token = next((u, t) for u, t, _ in box.mcp_lines().values() if u != "<unset>")
        refused(url, token, "restart_hub", "the sessions of smoke-app are working", service=True)
        main = main_pid("rouseabout.service")
        if tool(url, token, "restart_hub", service=True, force=True)["restarting"] != "rouseabout":
            fail("restart_hub did not say it restarts rouseabout")
        wait_for("systemd to start rouseabout again", lambda: main_pid("rouseabout.service") not in (0, main),
                 timeout=90)
        old = (hub_pid, pid)
        hub_pid = box.served_pid(exe, env, "hub")
        pid = box.served_pid(exe, env)
        if {hub_pid, pid} & set(old) or any(alive(p) for p in old):
            fail(f"restart_hub left servers of the old supervisor: {old} -> {(hub_pid, pid)}")
        print("ok restart_hub: systemd started rouseabout again, with the hub and the started project")
    finally:
        print(run([exe, "--config", box.config, "service", "uninstall"], env=env).stdout)
    wait_for("the servers to stop", lambda: not alive(pid) and not alive(hub_pid), timeout=10)
    print("ok service install: rouseabout.service ran the hub and a project; uninstall stopped them")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--systemd", action="store_true")
    parser.add_argument("--service", action="store_true")
    args = parser.parse_args()
    exe = args.executable.resolve()
    with tempfile.TemporaryDirectory(prefix="rouseabout-smoke-") as tmp:
        root = Path(tmp)
        for name, step, wanted in [("basics", lambda r: basics(exe, args.version, r), True),
                                   ("foreground", lambda r: foreground(exe, r), True),
                                   ("chats", lambda r: project_chats(exe, r), True),
                                   ("on-demand", lambda r: on_demand(exe, r), True),
                                   ("systemd", lambda r: systemd(exe, r), args.systemd),
                                   ("service", lambda r: service(exe, r), args.service)]:
            if wanted:
                (root / name).mkdir()
                step(root / name)
    print("standalone smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
