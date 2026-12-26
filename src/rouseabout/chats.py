# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""The chats of a project (`launch = "chat"`): interactive Claude Code sessions with Remote Control.

`claude --remote-control` is one chat in a terminal, which the Claude app shows too. The supervisor
starts one host per project (`rouseabout _chats`, this module), which stands where a `claude
remote-control` server stands otherwise: it leads the process session, and its chats are its direct
children, each in a pseudo-terminal that nobody types in. The chats are recorded in a file, so that
they come back, as the same chats in the app, when the host starts again, after a reboot too: a chat
ends only when it is asked to. The ones that are over stay recorded there, so that they can be found
and brought back (see history). The supervisor asks for one more, or to close one, with a file in a
folder next to that one.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import pty
import re
import secrets
import select
import signal
import struct
import subprocess
import sys
import termios
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rouseabout import procscan, transcripts
from rouseabout.config import CONFIG_DIR_VAR, private_dir, write_private

COMMAND = "_chats"  # the hidden command that runs a host
SERVER_VAR = "ROUSEABOUT_SERVER"  # the id of the host's start (see supervisor)
CHAT_VAR = "ROUSEABOUT_CHAT"  # the id of a chat's start: marks what it runs, stopped once it is over
NAME_MAX = 80
CLOSED_KEPT = 200  # chats that are over kept in the file of a project, the latest ones
CONNECT_TIMEOUT = 60.0  # seconds a chat gets to connect: a question on its screen has nobody to answer it
HEALTHY_AFTER = 600.0  # seconds a chat must have run for its failures to be forgotten
RETRY_BASE, RETRY_MAX = 5.0, 300.0  # delay before a chat that failed next to others starts again
STOP_TIMEOUT = 10.0  # seconds a closed chat, or what it left, gets after SIGTERM
FORWARD_AFTER = 2.0  # seconds after which SIGTERM is passed on to chats that did not get it themselves
POLL = 0.5
SCREEN = (50, 160)  # rows, columns
SCREEN_KEPT = 8000  # characters of a chat's output kept until it is connected
SCREEN_LINES, LINE_KEPT = 6, 200  # lines of it logged when a new chat could not connect, characters of each
_ESCAPES = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]|\x1b\([A-Z0-9]|\r")
# How Claude Code's screen says it is connected, for a version that does not record it (see _record).
_CONNECTED = re.compile(r"remote-control\s+is\s+active|/rc\s+active")

# What keeps a chat from connecting, as Claude Code's own screen words it (2.1.355), and what is logged then,
# worded so that the supervisor knows it (its LOGIN_RE, REMOTE_RE); then what is logged of a screen that also
# shows a conversation, which may only speak of it: worded so that the supervisor takes no notice.
_REASONS = (
    (re.compile(r"(?:not logged in|login expired)\s*·", re.IGNORECASE), "it is not logged in to Claude",
     "a missing login"),
    (re.compile(r"Enable\s+Remote\s+Control\?"), 'it asks "Enable Remote Control?"',
     "enabling Remote Control"),
    (re.compile(r"trust\s+this\s+folder", re.IGNORECASE), "it asks whether to trust its folder",
     "trusting its folder"),
)


def load(file: Path) -> dict[str, Any]:
    """The host's file: {"project": its folder, "server": the id of the start that wrote it, "chats": [...],
    "closed": the chats that are over, "paused": when and why the project was closed, if it is}; {} when
    there is none."""
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def entries(data: dict[str, Any], key: str = "chats") -> list[dict[str, Any]]:
    """The well-formed chats of a host's file (`key`: "closed" for the ones that are over)."""
    chats = data.get(key)
    return [c for c in chats if isinstance(c, dict) and all(isinstance(c.get(k), str) for k in ("name", "id", "cwd"))
            ] if isinstance(chats, list) else []


def running(file: Path, server_id: str) -> list[dict[str, Any]] | None:
    """The chats of the host started as `server_id` ({name, cwd, connected, working}); None until it takes signals."""
    data = load(file)
    if data.get("server") != server_id:
        return None
    return [{"name": c["name"], "cwd": c["cwd"], "connected": c.get("connected") is True,
             "working": c.get("working")} for c in entries(data)]


def ready(chats: Any, wanted: int = 0) -> bool:
    """Whether a chat can be reached from the app: any of them, or, with `wanted`, the last of that many
    (the one just added). One that does not connect holds back none of the others."""
    if not isinstance(chats, list) or len(chats) < wanted:
        return False
    return any(c.get("connected") is True for c in (chats[-1:] if wanted else chats))


def name_problem(name: str) -> str | None:
    """Why a chat cannot have this name, or None."""
    if not name.strip() or len(name) > NAME_MAX or not name.isprintable():
        return f"a chat's name is one line of 1 to {NAME_MAX} characters"
    return None


def asks(file: Path) -> Path:
    """The folder of what is asked of a host, whether it runs or not (then it is done at its start)."""
    return file.with_suffix(".asks")


def ask(file: Path, what: dict[str, Any]) -> None:
    """{"add": a name, or None for the next free one}, with "resume" and "cwd" (a session's id and its
    folder) for a chat brought back, or {"close": a name}."""
    private_dir(file.parent, create=True)
    private_dir(asks(file), create=True)
    write_private(asks(file) / f"{time.time_ns():020}-{secrets.token_hex(4)}.json", json.dumps(what))


def over(file: Path, server_id: str) -> bool:
    """Whether the host started as `server_id` left no chat, and none was asked for since."""
    return running(file, server_id) == [] and not any(asks(file).glob("*.json"))


def closing(chat: dict[str, Any], why: str, now: float, root: Path) -> dict[str, Any] | None:
    """The record of a chat that is over ({name, id, cwd, last_active, closed_at, why}); None when nobody
    wrote in it. `root`: Claude Code's transcripts."""
    found = transcripts.read(transcripts.transcript(root, chat["cwd"], chat["id"]))
    return None if found is None else {"name": chat["name"], "id": chat["id"], "cwd": chat["cwd"],
                                       "last_active": found.last_active, "closed_at": now, "why": why}


def with_closed(closed: list[dict[str, Any]], more: Iterable[dict[str, Any] | None]) -> list[dict[str, Any]]:
    """The chats that are over, and `more` of them, each conversation once."""
    new = [c for c in more if c is not None]
    ids = {c["id"] for c in new}
    return [*(c for c in closed if c["id"] not in ids), *new][-CLOSED_KEPT:]


def pause(file: Path, project: Path, why: str, now: float, root: Path) -> None:
    """The project was closed, but not its chats: they come back when it starts. Its host does not run."""
    data = load(file)
    if not entries(data):
        return
    for chat in entries(data):
        found = transcripts.read(transcripts.transcript(root, chat["cwd"], chat["id"]))
        chat.update(connected=False, working=None, last_active=found.last_active if found else None)
    write_private(file, json.dumps({**data, "project": str(project), "paused": {"at": now, "why": why}},
                                   indent=2), durable=True)


def forget(file: Path, project: Path, why: str, now: float, root: Path) -> None:
    """The chats are over: the next start begins a new one. Its host does not run."""
    for old in asks(file).glob("*.json"):
        old.unlink(missing_ok=True)
    data = load(file)
    closed = with_closed(entries(data, "closed"), (closing(c, why, now, root) for c in entries(data)))
    if closed:
        write_private(file, json.dumps({"project": str(project), "chats": [], "closed": closed}, indent=2),
                      durable=True)
    else:
        file.unlink(missing_ok=True)


def free_name(name: str, taken: set[str]) -> str:
    """`name`, with a number when a chat has it."""
    names = (name if n == 1 else f"{name} {n}" for n in range(1, len(taken) + 2))
    return next(n for n in names if n not in taken)


@dataclass
class Chat:
    name: str  # as the Claude app shows it
    id: str  # Claude Code's session id
    cwd: Path
    worktree: bool = False  # start it in a git worktree of its own
    proc: subprocess.Popen | None = None
    terminal: int = -1  # our side of its pseudo-terminal
    started: float = 0.0
    connected: bool = False
    working: bool | None = None  # as Claude Code records it; None when it does not
    closing: float | None = None  # since when it is being closed
    given_up: float | None = None  # since when it is being stopped, for not connecting
    resumed: bool = False  # its screen shows a conversation
    mark: str = ""  # CHAT_VAR of its current start
    screen: str = ""
    failures: int = 0
    retry_at: float = 0.0
    born: str = field(default="", repr=False)  # its process's start time, as /proc has it


class Host:
    def __init__(self, file: Path, name: str, capacity: int, worktree: bool, command: list[str], folder: Path,
                 env: dict[str, str], log=print, clock=time.monotonic, wall=time.time):
        self.file, self.name, self.capacity, self.worktree = file, name, capacity, worktree
        self.command, self.folder, self.log, self.clock, self.wall = command, folder, log, clock, wall
        self.env = {"TERM": "xterm-256color", **env}
        self.config_dir = Path(env.get(CONFIG_DIR_VAR) or Path(env["HOME"]) / ".claude")
        self.transcripts = self.config_dir / "projects"
        self.chats: list[Chat] = []
        self.closed: list[dict[str, Any]] = []  # the chats that are over
        self.leftovers: dict[str, float] = {}  # marks of chats that are over -> when what they left is killed
        self.stopping: float | None = None  # since when
        self.saved = ""
        self.kept: Any = None  # what of it must outlive a power cut: not whether a chat works right now

    # -- the file ------------------------------------------------------------
    def restore(self) -> None:
        """The chats of the previous start, and the ones asked for since, else a new one."""
        data = load(self.file)
        if "chats" not in data and self.file.exists():  # never written over: it says which chats there were
            aside = self.file.with_suffix(".broken")
            self.file.replace(aside)
            self.log(f"the list of chats cannot be read: kept as {aside}; `claude --resume` in the folder "
                     "lists the conversations")
        self.chats = [Chat(c["name"], c["id"], Path(c["cwd"]), c.get("worktree") is True)
                      for c in entries(data)]  # all of them: a lowered capacity ends none
        self.closed = entries(data, "closed")
        self.obey()
        if not self.chats:
            self.add(None)

    def save(self) -> None:
        text = json.dumps({"project": str(self.folder), "server": self.env.get(SERVER_VAR, ""), "chats": [
            {"name": c.name, "id": c.id, "cwd": str(c.cwd), "worktree": c.worktree, "connected": c.connected,
             "working": c.working if c.proc is not None else None}
            for c in self.chats if c.closing is None],  # one being closed does not come back by itself
            "closed": self.closed}, indent=2)
        if text != self.saved:
            private_dir(self.file.parent, create=True)
            kept = [(c.name, c.id, c.cwd) for c in self.chats if c.closing is None], self.closed
            write_private(self.file, text, durable=kept != self.kept)
            self.saved, self.kept = text, kept

    def over(self, chat: Chat, why: str) -> None:
        """Record that its conversation is over here."""
        self.closed = with_closed(self.closed, [closing({"name": chat.name, "id": chat.id, "cwd": str(chat.cwd)}, why,
                                                        self.wall(), self.transcripts)])

    def add(self, name: str | None, resume: str | None = None, cwd: str = "") -> None:
        """One more chat, called `name`, else like the project (with a number, from the second one on);
        `resume`: the session it goes on with, in the folder `cwd`."""
        here = [c for c in self.chats if c.closing is None]
        taken = {c.name for c in here}
        if len(taken) >= self.capacity or name in taken or resume in {c.id for c in here}:
            # the supervisor checked: asked for twice
            self.log(f"no chat {name or self.name} added: " + ("capacity reached" if name not in taken and
                                                               len(taken) >= self.capacity else "it exists"))
            return
        name = name or free_name(self.name, taken)
        if resume is not None:
            self.closed = [c for c in self.closed if c["id"] != resume]
            self.chats.append(Chat(name, resume, Path(cwd)))
            return
        # The first one works in the project's folder, like a server's first session
        self.chats.append(Chat(name, str(uuid.uuid4()), self.folder, self.worktree and bool(self.chats)))

    def close(self, name: str) -> None:
        for chat in [c for c in self.chats if c.name == name and c.closing is None]:
            self.over(chat, "stopped on request")
            if chat.proc is None:  # waiting to start again
                self.chats.remove(chat)
            else:
                chat.closing = self.clock()
                chat.proc.terminate()

    def obey(self) -> None:
        """Do what was asked for (see ask)."""
        for file in sorted(asks(self.file).glob("*.json")):
            what = load(file)
            file.unlink(missing_ok=True)
            if "add" in what:
                self.add(what["add"], what.get("resume"), what.get("cwd", ""))
            elif "close" in what:
                self.close(what["close"])

    # -- one chat --------------------------------------------------------------
    def start(self, chat: Chat) -> None:
        if not chat.cwd.is_dir():  # its worktree was removed, and its conversation belongs there
            self.log(f"chat {chat.name}: its folder {chat.cwd} is gone, and its conversation ({chat.id}) with it: "
                     "it begins a new one in the project's folder")
            self.over(chat, "its folder is gone")
            chat.cwd, chat.id = self.folder, str(uuid.uuid4())
        if chat.id in transcripts.in_use(self.config_dir):  # two would write in one conversation
            self.log(f"chat {chat.name}: its conversation ({chat.id}) is open in another Claude Code (a terminal, an "
                     "editor): close it there, the chat starts once it is")
            self._failed(chat)
            return
        known = transcripts.transcript(self.transcripts, chat.cwd, chat.id).exists()
        cmd = [self.command[0], f"--remote-control={chat.name}", *(["--resume"] if known else ["--session-id"]),
               chat.id, *(["--worktree"] if chat.worktree and not known else []), *self.command[1:]]
        chat.connected, chat.working, chat.screen, chat.started = False, None, "", self.clock()
        chat.given_up, chat.resumed = None, known
        chat.mark = secrets.token_hex(8)
        ours, theirs = pty.openpty()
        try:
            fcntl.ioctl(theirs, termios.TIOCSWINSZ, struct.pack("HHHH", *SCREEN, 0, 0))
            # In the host's own process session and group, like the sessions of a Remote Control server
            chat.proc = subprocess.Popen(cmd, cwd=chat.cwd, env={**self.env, CHAT_VAR: chat.mark}, stdin=theirs,
                                         stdout=theirs, stderr=theirs)
        except OSError as exc:
            os.close(ours)
            self.log(f"chat {chat.name}: cannot start: {exc}")
            self._failed(chat)
            return
        finally:
            os.close(theirs)
        os.set_blocking(ours, False)
        chat.terminal, chat.born = ours, transcripts.started_at(chat.proc.pid)
        self.log(f"chat {chat.name}: " + ("started again" if known else "started"))

    def read(self, chat: Chat) -> None:
        """Take what the chat draws: it would block on a full terminal."""
        with contextlib.suppress(OSError):  # nothing left (EAGAIN), or it exited (EIO)
            while data := os.read(chat.terminal, 65536):
                if not chat.connected:
                    chat.screen = (chat.screen + data.decode(errors="replace"))[-SCREEN_KEPT:]

    def _record(self, chat: Chat) -> dict[str, Any]:
        """What Claude Code records about the chat's process (sessions/<pid>.json); {} when it is not this one's."""
        data = load(self.config_dir / "sessions" / f"{chat.proc.pid}.json")
        same = str(data["procStart"]) == chat.born if "procStart" in data else data.get("sessionId") == chat.id
        return data if same else {}

    def refresh(self, chat: Chat) -> None:
        """Follow the chat: whether it is connected, its session (/clear starts another), its folder."""
        record = self._record(chat)
        if isinstance(record.get("sessionId"), str) and isinstance(record.get("cwd"), str):
            if record["sessionId"] != chat.id:
                self.over(chat, "its chat went on with another conversation (/clear, /resume)")
                self.closed = [c for c in self.closed if c["id"] != record["sessionId"]]
            chat.id, chat.cwd = record["sessionId"], Path(record["cwd"])
        chat.working = record["status"] != "idle" if isinstance(record.get("status"), str) else None
        if chat.connected or chat.given_up is not None:
            return
        if record.get("bridgeSessionId") or _CONNECTED.search(_ESCAPES.sub(" ", chat.screen)):
            chat.connected, chat.screen = True, ""
            self.log(f"chat {chat.name}: connected")
        elif self.clock() - chat.started >= CONNECT_TIMEOUT:
            self.log(f"chat {chat.name}: not connected after {CONNECT_TIMEOUT:g}s, stopping it")
            chat.given_up = self.clock()
            chat.proc.terminate()  # not SIGKILL yet: it may be renewing its login

    def _why(self, chat: Chat) -> list[str]:
        """Why a chat did not connect, as its screen says. Of one with a conversation (resumed, or begun
        although it did not look connected), never the screen itself: that is not for the logs."""
        text = _ESCAPES.sub(" ", chat.screen)
        known = [(why, topic) for pattern, why, topic in _REASONS if pattern.search(text)]
        if chat.resumed or transcripts.transcript(self.transcripts, chat.cwd, chat.id).exists():
            speaks = f"; it speaks of {', '.join(topic for _, topic in known)}" if known else ""
            return [f"its screen is not logged, it shows the conversation{speaks}: `claude --resume {chat.id}` in "
                    f"{chat.cwd} shows what it waits for"]
        if known:
            return [why for why, _ in known]
        lines = [" ".join(line.split()) for line in text.splitlines()]
        # The end of a long one: a full-screen display comes as one line, with the question last
        return [line[-LINE_KEPT:] for line in lines if line][-SCREEN_LINES:]

    def _failed(self, chat: Chat) -> None:
        if chat.connected and self.clock() - chat.started >= HEALTHY_AFTER:
            chat.failures = 0
        chat.failures += 1
        chat.retry_at = self.clock() + min(RETRY_BASE * 2 ** min(chat.failures - 1, 16), RETRY_MAX)

    def ended(self, chat: Chat) -> None:
        code, chat.proc = chat.proc.returncode, None
        self.read(chat)  # its last words
        os.close(chat.terminal)
        if self.stopping is not None:
            return
        self.leftovers[chat.mark] = self.clock() + STOP_TIMEOUT
        self.sweep(chat.mark, signal.SIGTERM)
        # Closed on request, or /exit: Claude Code exits with 143 after SIGTERM, 129 after SIGHUP (2.1.355)
        if chat.closing is not None or (code == 0 and chat.connected):
            if chat.closing is None:
                self.over(chat, "left with /exit")
            self.chats.remove(chat)
            self.log(f"chat {chat.name}: closed")
            return
        self.log(f"chat {chat.name}: exited with code {code}")
        if not chat.connected:
            for line in self._why(chat):
                self.log(f"chat {chat.name}: {line}")
        self._failed(chat)
        chat.connected = False

    def sweep(self, mark: str, sig: int) -> bool:
        """Signal what a chat that is over left running (its commands); whether there was any."""
        found = False
        for pid, info in procscan.process_table().items():
            marks = procscan.env_of(pid, (SERVER_VAR, CHAT_VAR))
            if info.state != "Z" and marks == {SERVER_VAR: self.env.get(SERVER_VAR), CHAT_VAR: mark}:
                found = True
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, sig)
        return found

    # -- all of them -------------------------------------------------------------
    def step(self) -> int | None:
        """One round; the exit code when the host is done."""
        for chat in [c for c in self.chats if c.proc is not None]:
            self.read(chat)
            if chat.proc.poll() is None and self.stopping is None:
                self.refresh(chat)
                since = chat.closing if chat.closing is not None else chat.given_up
                if since is not None and self.clock() - since >= STOP_TIMEOUT:
                    chat.proc.kill()
            if chat.proc.poll() is not None:
                self.ended(chat)
        alive = [c for c in self.chats if c.proc is not None]
        if self.stopping is not None:
            if alive and self.clock() - self.stopping >= FORWARD_AFTER:
                self.stopping = float("inf")  # once
                for chat in alive:
                    chat.proc.terminate()
            return None if alive else 0
        self.obey()
        for mark, deadline in list(self.leftovers.items()):
            if self.clock() >= deadline:
                self.sweep(mark, signal.SIGKILL)
                del self.leftovers[mark]
        for chat in self.chats:
            if chat.proc is None and self.clock() >= chat.retry_at:
                self.start(chat)
        self.save()
        if any(c.proc is not None for c in self.chats):
            return None
        return 1 if self.chats else 0  # the supervisor starts the host again, with its own delays

    def _on_stop(self, *_) -> None:
        if self.stopping is None:
            self.stopping = self.clock()

    def run(self) -> int:
        wake_r, wake_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        signal.signal(signal.SIGTERM, self._on_stop)
        signal.signal(signal.SIGINT, self._on_stop)
        signal.signal(signal.SIGUSR1, lambda *_: None)  # something is asked for: only the wake-up
        before = signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
        try:
            self.restore()
            while (code := self.step()) is None:
                select.select([wake_r, *(c.terminal for c in self.chats if c.proc is not None)], [], [], POLL)
                with contextlib.suppress(BlockingIOError):
                    os.read(wake_r, 1 << 16)
            return code
        finally:
            signal.set_wakeup_fd(before)
            os.close(wake_r)
            os.close(wake_w)


def host_command(own: list[str], file: Path, name: str, capacity: int, worktree: bool, command: list[str]) -> list[str]:
    """The command of a host. `command`: claude, and the options every chat gets."""
    return [*own, COMMAND, f"--file={file}", f"--name={name}", f"--capacity={capacity}",
            *(["--worktree"] if worktree else []), "--", *command]


def main(argv: list[str], env: dict[str, str]) -> int:
    """`rouseabout _chats`: run by the supervisor alone, in the project's folder."""
    parser = argparse.ArgumentParser(prog=f"rouseabout {COMMAND}")
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--capacity", type=int, required=True)
    parser.add_argument("--worktree", action="store_true")
    parser.add_argument("command", nargs="+")
    args = parser.parse_args(argv)
    return Host(args.file, args.name, args.capacity, args.worktree, args.command, Path.cwd(), env,
                log=lambda line: print(line, file=sys.stdout, flush=True)).run()
