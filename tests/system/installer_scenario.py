#!/usr/bin/env python3
# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""The installer, end to end, as a person runs it: in a throwaway container of the podman harness
(scripts/test_system.py), as a user whose systemd user manager runs.

Every run is the one-line command of the README, `curl ... | python3 -`, against releases served on
127.0.0.1 from --releases (laid out as GitHub serves them). In a terminal (a pseudo-terminal that
this script types into, as a person would), or without one. Claude Code is the fake of
tests/system/fake_claude.py: logging in asks for a code, Remote Control asks its question.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import http.server
import json
import os
import pty
import select
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

HOME = Path.home()
BIN = HOME / ".local" / "bin"
ROUSEABOUT = BIN / "rouseabout"
UNIT = HOME / ".config" / "systemd" / "user" / "rouseabout.service"
COMPLETION = HOME / ".local" / "share" / "bash-completion" / "completions" / "rouseabout"
RECORD = HOME / ".local" / "share" / "rouseabout" / "installer.json"
LEGACY_VENV = HOME / ".local" / "share" / "rouseabout" / "venv"
CONFIG = HOME / ".config" / "rouseabout"
STATE = HOME / ".local" / "state" / "rouseabout"
HUB_CONFIG = STATE / "claude"
LOGINS = [("Paste the code from your browser here:", "hub-code\r"),  # the hub's login
          ("Paste the code from your browser here:", "my-code\r"),  # yours
          ("Enable Remote Control? (y/n)", "y\r")]  # in your configuration (the hub's is answered for it)


def check(condition: bool, what: str) -> None:
    if not condition:
        raise SystemExit(f"FAIL: {what}")
    print(f"ok   {what}", flush=True)


def step(title: str) -> None:
    print(f"\n== {title}", flush=True)


class Releases(http.server.SimpleHTTPRequestHandler):
    """GitHub's layout: /install.py (the raw file), /releases/latest (a redirect to the latest tag),
    /releases/download/vX.Y.Z/<asset>."""

    latest = ""

    def send_head(self):
        if self.path == "/releases/latest":
            self.send_response(302)
            self.send_header("Location", f"/releases/tag/v{self.latest}")
            self.end_headers()
            return None
        return super().send_head()

    def log_message(self, *args):
        pass


def serve(root: Path, latest: str) -> str:
    Releases.latest = latest
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Releases, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


class Installer:
    def __init__(self, url: str):
        self.url = url
        self.env = {**os.environ, "ROUSEABOUT_RELEASES": f"{url}/releases",
                    "PATH": f"{BIN}:{os.environ.get('PATH', '/usr/bin:/bin')}"}

    def command(self, args: list[str]) -> list[str]:
        """The README's command, with this server's address."""
        return ["bash", "-c", f"set -o pipefail; curl -fsSL {self.url}/install.py | python3 - " + shlex.join(args)]

    def plain(self, *args: str) -> tuple[int, str]:
        """Without a terminal (no controlling terminal at all: /dev/tty cannot be opened)."""
        done = subprocess.run(self.command(list(args)), env=self.env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, start_new_session=True, timeout=600)
        return self.show(args, done.returncode, done.stdout + done.stderr)

    def terminal(self, *args: str, answers=()) -> tuple[int, str]:
        """In a terminal: answers each expected question, in order, once it appears."""
        pid, fd = pty.fork()
        if pid == 0:  # pragma: no cover - the child only runs the command
            command = self.command(list(args))
            os.execvpe(command[0], command, self.env)
        output, pending, seen, deadline = "", list(answers), 0, time.monotonic() + 600
        while time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.5)
            if ready:
                try:
                    data = os.read(fd, 4096)
                except OSError:  # the child is gone
                    break
                if not data:
                    break
                output += data.decode(errors="replace")
            if pending and pending[0][0] in output[seen:]:
                seen = output.index(pending[0][0], seen) + len(pending[0][0])
                os.write(fd, pending.pop(0)[1].encode())
        os.close(fd)
        _, status = os.waitpid(pid, 0)
        result = self.show(args, os.waitstatus_to_exitcode(status), output.replace("\r\n", "\n"))
        check(not pending, f"every expected question was asked ({[q for q, _ in pending]} left)")
        return result

    @staticmethod
    def show(args, code: int, output: str) -> tuple[int, str]:
        print(f"$ install.py {shlex.join(args)}  -> exit {code}")
        print("".join(f"   | {line}\n" for line in output.rstrip().splitlines()), end="", flush=True)
        return code, output


def version() -> str | None:
    done = subprocess.run([str(ROUSEABOUT), "--version"], capture_output=True, text=True)
    return done.stdout.split()[-1] if done.returncode == 0 else None


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def unit() -> dict[str, str]:
    done = subprocess.run(["systemctl", "--user", "show", "rouseabout.service", "-p", "ActiveState",
                           "-p", "MainPID", "-p", "UnitFileState"], capture_output=True, text=True)
    return dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)


def hub_running(timeout: float = 90) -> bool:
    """The hub's server up (the fake is connected): the service can run it, so the login took."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        done = subprocess.run([str(ROUSEABOUT), "status", "--json"], capture_output=True, text=True)
        try:
            projects = json.loads(done.stdout)["projects"]
        except (ValueError, KeyError):
            projects = []
        # Its chat connected, when it runs one (not the older release, whose hub is a server)
        if any(p.get("hub") and p.get("status") == "running" and p.get("pid")
               and (p.get("chats") is None or [c["connected"] for c in p["chats"]] == [True]) for p in projects):
            return True
        time.sleep(1)
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--releases", type=Path, required=True)
    parser.add_argument("--latest", required=True, help="the version of the latest release")
    parser.add_argument("--old", required=True, help="an older published release")
    parser.add_argument("--fake-claude", type=Path, required=True)
    args = parser.parse_args()
    run = Installer(serve(args.releases, args.latest))
    latest, old = args.latest, args.old

    step("Claude Code is needed first")
    code, out = run.plain()
    check(code == 1 and "Claude Code (claude) is not installed" in out and "claude.ai/install.sh" in out,
          "refused, with how to install Claude Code")
    check(not ROUSEABOUT.exists(), "nothing installed")
    BIN.mkdir(parents=True, exist_ok=True)
    shutil.copy(args.fake_claude, BIN / "claude")
    (BIN / "claude").chmod(0o755)

    step("the README's command in a terminal: logs in, then installs and starts the service")
    code, out = run.terminal(answers=LOGINS)
    check(code == 0, "it succeeds")
    check(version() == latest and json.loads(RECORD.read_text())["version"] == latest, f"rouseabout {latest}")
    check(COMPLETION.exists() and "complete" in COMPLETION.read_text(), "its bash completion")
    check((HUB_CONFIG / ".fake-credentials").exists() and (HOME / ".claude" / ".fake-credentials").exists(),
          "the hub and you are logged in to Claude")
    check(json.loads((HOME / ".claude.json").read_text()).get("remoteDialogSeen") is True,
          "Remote Control is enabled in your configuration (you answered)")
    check("Step 1/3" in out and "Step 3/3" in out and "service started" in out, "login ran before the service")
    state = unit()
    check(state.get("ActiveState") == "active" and state.get("UnitFileState") == "enabled", "the service runs, enabled")
    check(hub_running(), "the service runs the hub")
    started = state["MainPID"]

    step("again, without a terminal: nothing to do")
    code, out = run.plain()
    check(code == 0 and f"rouseabout {latest} is already installed" in out, "already installed")
    check("rouseabout login --check" in out and "left alone" in out, "login checked, service left alone")
    check(unit()["MainPID"] == started, "the service was not restarted")

    step("an older release, pinned, in a terminal: replaces it and restarts the service")
    code, out = run.terminal("--version", old)
    check(code == 0 and version() == old, f"rouseabout {old}")
    check("service restarted on the new executable" in out and unit()["MainPID"] != started, "restarted")
    check(hub_running(), "the service runs the hub again")

    step("the latest one again, without a terminal")
    before = unit()["MainPID"]
    code, out = run.plain("--version", "latest")
    check(code == 0 and version() == latest and unit()["MainPID"] != before, f"rouseabout {latest}, restarted")
    check(hub_running(), "the service runs the hub again")

    step("--no-service --no-login: only the executable")
    before = unit()["MainPID"]
    code, out = run.plain("--version", old, "--no-service", "--no-login")
    check(code == 0 and version() == old, f"rouseabout {old} in place")
    check("not logging in (--no-login)" in out and "service left alone (--no-service)" in out, "says what it skipped")
    check(unit()["MainPID"] == before, "the service was not touched")
    code, out = run.plain()
    check(code == 0 and version() == latest and unit()["MainPID"] != before, "back to the latest, restarted")

    step("a release whose executable does not match its SHA256SUMS.txt")
    digest, before = sha256(ROUSEABOUT), unit()["MainPID"]
    code, out = run.plain("--version", "0.0.1")
    check(code == 1 and "does not match its SHA256SUMS.txt" in out, "refused")
    check(sha256(ROUSEABOUT) == digest and unit()["MainPID"] == before, "nothing changed")

    step("a release that does not exist")
    code, out = run.plain("--version", "9.9.9")
    check(code == 1 and "no release 9.9.9" in out, "refused")

    step("no terminal, and the hub logged out: stops before the service")
    (HUB_CONFIG / ".fake-credentials").rename(HOME / "hub-credentials")
    code, out = run.plain()
    check(code == 1 and "no terminal to log in with" in out and "missing: the hub's Claude login" in out,
          "refused, with what is missing")
    (HOME / "hub-credentials").rename(HUB_CONFIG / ".fake-credentials")

    step("installed with uv: left to uv")
    managed = HOME / ".local" / "share" / "uv" / "tools" / "rouseabout" / "bin" / "rouseabout"
    managed.parent.mkdir(parents=True)
    ROUSEABOUT.rename(managed)
    ROUSEABOUT.symlink_to(managed)
    code, out = run.plain()
    check(code == 1 and "installed with uv" in out and ROUSEABOUT.is_symlink(), "refused, link left alone")
    ROUSEABOUT.unlink()
    managed.rename(ROUSEABOUT)
    shutil.rmtree(HOME / ".local" / "share" / "uv")

    step("an install.sh installation (a virtual environment, linked): replaced")
    legacy = LEGACY_VENV / "bin" / "rouseabout"
    legacy.parent.mkdir(parents=True)
    ROUSEABOUT.rename(legacy)
    ROUSEABOUT.symlink_to(legacy)
    subprocess.run([str(legacy), "service", "install"], check=True, capture_output=True)  # runs from the venv
    check(str(legacy) in UNIT.read_text(), "the service runs the virtual environment's")
    code, out = run.plain()
    check(code == 0 and not ROUSEABOUT.is_symlink() and version() == latest, "the executable replaced the link")
    check(not LEGACY_VENV.exists() and "removed install.sh's virtual environment" in out, "the environment is gone")
    check(str(ROUSEABOUT) in UNIT.read_text() and unit()["ActiveState"] == "active", "the service runs it")
    check(hub_running(), "the service runs the hub")

    step("--uninstall keeps the configuration and the hub's login")
    subprocess.run([str(ROUSEABOUT), "config", "init"], check=True, capture_output=True)
    code, out = run.plain("--uninstall")
    check(code == 0 and "rouseabout uninstalled" in out, "uninstalled")
    check(not UNIT.exists() and unit().get("ActiveState") != "active", "the service is gone")
    check(not ROUSEABOUT.exists() and not COMPLETION.exists() and not RECORD.exists(), "the executable is gone")
    check((CONFIG / "config.toml").exists() and (HUB_CONFIG / ".fake-credentials").exists(), "the rest is kept")
    code, out = run.plain("--uninstall")
    check(code == 0, "again: nothing to do")

    step("reinstalled without a terminal (still logged in), then purged")
    code, out = run.plain()
    check(code == 0 and unit()["ActiveState"] == "active" and hub_running(), "installed and running")
    code, out = run.plain("--uninstall", "--purge")
    check(code == 1 and "add --yes" in out and ROUSEABOUT.exists(), "--purge needs a confirmation")
    code, out = run.plain("--uninstall", "--purge", "--yes")
    check(code == 0 and not ROUSEABOUT.exists() and not UNIT.exists(), "uninstalled")
    check(not CONFIG.exists() and not STATE.exists(), "the configuration, the state and the hub's login are gone")

    print("\ninstaller scenario passed", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
