# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""The supervisor: the hub's Remote Control server, one server per started project, and the MCP server."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import queue
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import weakref
from concurrent.futures import Future
from dataclasses import dataclass, replace
from pathlib import Path

from rouseabout import activation, chats, history, hub, locate, mcp, procscan, service
from rouseabout.config import (
    CONFIG_DIR_VAR,
    PERMISSION_MODES,
    Config,
    ConfigError,
    Paths,
    ServerOptions,
    UnsafeStateDir,
    load_config,
    private_dir,
    without_bootloader,
    write_private,
)
from rouseabout.discovery import UNTRUSTED, DiscoveryError, discover, encode_project_path, labels, last_activity
from rouseabout.units import format_duration

__all__ = ["AlreadyRunning", "Supervisor", "UnsafeStateDir", "request"]

ANSI_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]|\r")
RECENT_LINES = 64
# What `claude remote-control` prints when it has no valid claude.ai login.
LOGIN_RE = re.compile(r"must be logged in|not logged in|claude auth login|run /login|"
                      r"token (?:has )?expired|authentication_error|invalid api key", re.IGNORECASE)
LOGIN_ERROR = "not logged in to Claude: run `claude auth login`"
# Claude Code asks once per configuration before Remote Control may run; without a terminal it gives up.
REMOTE_RE = re.compile(r"Enable Remote Control\?")
REMOTE_ERROR = "Remote Control is not enabled in your Claude configuration yet: run `rouseabout login`"
SETTINGS_CHANGED = "its settings file changed after it started, so it starts no session until it is restarted"
SERVER_SETTINGS = "settings"  # in the state folder: the settings files written for projects' servers (memory_dir)
OLD_CHATS = "chats"  # in the state folder: where projects' chats were before they were kept across reboots
# Options of `claude remote-control` that a chat has no use for, or reads otherwise (-v: its version)
SERVER_ONLY_ARGS = ("-v", "--create-session-in-dir", "--no-create-session-in-dir")
# Full access was asked for in the configuration or by the person: Claude Code's own setting to not ask
# again, in a terminal where nobody answers (a `claude remote-control` server does not ask).
CONSENT_SETTING = "skipDangerousModePermissionPrompt"
MEMORY_SETTING = "autoMemoryDirectory"  # where Claude Code keeps a project's auto memory
# What a server waits for when only the person can help: the status it shows, and on_failure's {reason}.
NEEDS = {"login": "login required", "remote": "Remote Control not enabled", "claude": "Claude Code not found"}
PUMP_JOIN = 1.0  # seconds reap waits for the last output of an exited server
IDLE_CHECK_EVERY = 30.0  # seconds between two idle checks of a server
MEMORY_EVERY = 30.0  # seconds between two memory readings of a server
REJECTED_KEPT = 50  # rejected requests (and ids of the handled ones) kept in the state file: a
# restart of every project from `rouseabout mcp` gives one rejection per project left alone
RESTART_CHECK_TIMEOUT = 30.0  # seconds restart_hub gives `config check` of what systemd would start
NOT_IN_UNIT = ("rouseabout does not run as its systemd service here, so nothing would start it again: restart it "
               "where it runs")
REQUEST_MAX_AGE = 300.0  # seconds after which a request nobody handled is dropped (its command gave up)
CALL_TIMEOUT = 60.0  # seconds an MCP tool waits for the supervisor's loop, at least
MEMORY_RETRY = 10.0  # seconds between two checks of the free memory a server waits for
MOUNT_RETRY = 5.0  # the same, for the disk of memory_mount
# Never passed on to what the supervisor starts (servers, claude's other commands, on_failure):
# the hub's MCP access, which its server and its tool probes alone get back, and systemd's
# notification socket (the unit accepts notifications from any of its processes).
HUB_ENV = (hub.URL_VAR, hub.TOKEN_VAR, "NOTIFY_SOCKET", "WATCHDOG_PID", "WATCHDOG_USEC")
# Every server gets OWNER_VAR=<state folder> and SERVER_VAR=<an id of this start> in its
# environment, and every process it starts (its Claude sessions, their commands, what those
# leave in the background) inherits them: /proc/<pid>/environ keeps them for the process's
# whole life, whoever its parent becomes and whatever process session it moves to (Claude
# Code runs every command of a session in a session of its own). With the lock on the state
# folder, a process marked with an id that no running server has was left by a server that
# is gone.
OWNER_VAR = "ROUSEABOUT_OWNER"
SERVER_VAR = chats.SERVER_VAR
LOCK_NAME = "supervisor.lock"
STRAY_POLL = 0.05
STRAY_KILL_WAIT = 2.0  # seconds for SIGKILL to take effect
STRAY_ROUNDS = 3  # passes over the strays: one may start more while it is stopped
WAIT_SLICE = 5.0  # seconds between two watchdog pings inside a long wait
EXTEND_TIMEOUT = 30.0  # seconds systemd's start or stop timeout is extended by at each ping then


class AlreadyRunning(Exception):
    """Another supervisor uses the same state folder, or data folder."""


def acquire_lock(folder: Path) -> int:
    """Hold the lock of the state folder (or the data folder) for this process's life: one supervisor each."""
    fd = os.open(folder / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        other = os.read(fd, 32).decode(errors="replace").strip() or "?"
        os.close(fd)
        raise AlreadyRunning(f"another supervisor (pid {other}) already uses {folder}") from None
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    return fd


def clean_line(raw: str) -> str:
    return ANSI_RE.sub("", raw).replace("\xa0", " ").strip()


class Logger:
    """Writes text or JSON lines; `records` keeps them for tests."""

    def __init__(self, fmt: str = "text", stream=None, wall=time.time):
        self.fmt = fmt
        self.stream = stream if stream is not None else sys.stdout
        self.wall = wall
        self.lock = threading.Lock()

    def __call__(self, message: str, project: str | None = None, level: str = "info") -> None:
        if self.fmt == "json":
            record = {"ts": round(self.wall(), 3), "level": level, "project": project, "msg": message}
            line = json.dumps(record, ensure_ascii=False)
        else:
            prefix = f"[{project}] " if project else ""
            marker = "" if level == "info" else f"{level.upper()}: "
            line = f"{marker}{prefix}{message}"
        with self.lock:
            print(line, file=self.stream, flush=True)


def mode_name(mode: str) -> str:
    """A permission mode as the logs and the tools show it ("": none passed, Claude Code's settings decide)."""
    return mode or "from Claude Code's settings"


def server_name(path: Path, opts: ServerOptions) -> str:
    """The name the Claude apps show for the project's server."""
    return opts.name_template.format(name=path.name, parent=path.parent.name, host=socket.gethostname())


def memory_dir(path: Path, opts: ServerOptions) -> Path | None:
    """The folder of the project's auto memory, from memory_dir; None: where Claude Code keeps it."""
    if not opts.memory_dir:
        return None
    return Path(opts.memory_dir.format(name=path.name, parent=path.parent.name, host=socket.gethostname()))


def needs_consent(opts: ServerOptions) -> bool:
    """Whether its chats would ask to confirm full access when they start (see CONSENT_SETTING)."""
    return opts.launch == "chat" and opts.permission_mode == "bypassPermissions"


def _project_file(folder: Path, path: Path) -> Path:
    return folder / f"{hashlib.sha256(os.fsencode(path)).hexdigest()[:16]}.json"


def settings_file(state_file: Path, path: Path, opts: ServerOptions) -> str:
    """The settings file the project's server gets ("": none): with memory_dir, or chats with full
    access, the one rouseabout writes for it in the state folder."""
    if not opts.memory_dir and not needs_consent(opts):
        return opts.settings
    return str(_project_file(state_file.parent / SERVER_SETTINGS, path))


def chats_file(paths: Paths, path: Path) -> Path:
    """The chats of the project at `path`, written by their host."""
    return _project_file(paths.chats_dir, path)


def write_server_settings(target: Path, opts: ServerOptions, memory: Path | None) -> None:
    """The settings file rouseabout writes for a server: the settings file's (if any), with the memory
    folder, which is created when missing, and CONSENT_SETTING for chats with full access. Only while
    that server is down: Claude Code reads it once."""
    data = {}
    if opts.settings:
        data = json.loads(Path(opts.settings).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{opts.settings} is not a JSON object")
    if memory is not None:
        data[MEMORY_SETTING] = str(memory)
        memory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if needs_consent(opts):
        data[CONSENT_SETTING] = True
    private_dir(target.parent, create=True)
    write_private(target, json.dumps(data, indent=2))


def build_command(claude_bin: str, path: Path, opts: ServerOptions, settings: str | None = None) -> list[str]:
    """A `claude remote-control` server's. `settings`: the settings file it gets, when not opts.settings
    (see settings_file)."""
    name = server_name(path, opts)
    cmd = [claude_bin, "remote-control", "--spawn", opts.spawn, "--capacity", str(opts.capacity), "--name", name]
    if opts.permission_mode:
        cmd += ["--permission-mode", opts.permission_mode]
    settings = opts.settings if settings is None else settings
    if settings:
        cmd += ["--settings", str(Path(settings).expanduser())]
    if opts.chrome:
        cmd.append("--chrome" if opts.chrome == "on" else "--no-chrome")
    if not opts.create_session:
        cmd.append("--no-create-session-in-dir")
    return cmd + list(opts.extra_args)


def server_command(claude_bin: str, path: Path, opts: ServerOptions, paths: Paths,
                   own: list[str] | None = None, chats_at: Path | None = None) -> list[str]:
    """The command of a server, as opts.launch says; `own`: how to run this rouseabout; `chats_at`: the
    file of its chats, when not a project's (the hub's)."""
    settings = settings_file(paths.state_file, path, opts)
    if opts.launch == "server":
        return build_command(claude_bin, path, opts, settings)
    cmd = [claude_bin]
    if opts.permission_mode:
        cmd += ["--permission-mode", opts.permission_mode]
    if settings:
        cmd += ["--settings", settings]
    if opts.chrome:
        cmd.append("--chrome" if opts.chrome == "on" else "--no-chrome")
    cmd += [arg for arg in opts.extra_args if arg not in SERVER_ONLY_ARGS]
    return chats.host_command(own or service.own_command(), chats_at or chats_file(paths, path),
                              server_name(path, opts), opts.capacity, opts.spawn == "worktree", cmd)


def settings_stamp(files: tuple[str, ...]) -> tuple:
    """What tells one state of a server's settings files from another (None for a missing one)."""
    stamps = []
    for name in files:
        try:
            info = os.stat(Path(name).expanduser())
        except OSError:
            stamps.append(None)
        else:
            stamps.append((info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(stamps)


def notify(message: str, env: dict[str, str]) -> bool:
    """sd_notify: tell systemd about readiness and the watchdog (no-op outside a notify unit)."""
    address = env.get("NOTIFY_SOCKET", "")
    if not address or address[0] not in "/@":
        return False
    target = "\0" + address[1:] if address[0] == "@" else address
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode(), target)
    except OSError:
        return False
    return True


def restart_dir(state_file: Path) -> Path:
    return state_file.parent / "requests"


def supervisor_pid(state_dir: Path, proc_root: Path = Path("/proc")) -> int | None:
    """The pid of the supervisor that holds the state folder's lock, or None when none runs."""
    return procscan.lock_holder(state_dir / LOCK_NAME, proc_root)


def _close_pipe(*fds: int) -> None:
    for fd in fds:
        with contextlib.suppress(OSError):
            os.close(fd)


@dataclass
class Child:
    path: Path
    options: ServerOptions
    proc: subprocess.Popen | None = None
    running_options: ServerOptions | None = None
    started_at: float = 0.0
    started_wall: float = 0.0
    restarts: int = 0
    failures: int = 0
    next_start: float = 0.0
    status: str = "pending"
    last_error: str = ""
    last_error_at: float | None = None
    external_pid: int | None = None
    memory_wait: bool = False
    mount_wait: bool = False
    claude: locate.Claude | None = None  # the Claude Code it runs
    outdated: bool = False
    login_failed: bool = False
    remote_disabled: bool = False
    notified: bool = False
    pump: threading.Thread | None = None
    next_idle_check: float = 0.0
    memory: int | None = None
    next_memory: float = 0.0
    idle_since: float | None = None  # wall time since which its sessions are idle, as last read
    working_seen: float = 0.0  # wall time it was last seen working (a command of its sessions running)
    next_idle_read: float = 0.0
    is_hub: bool = False
    label: str = ""
    server_id: str = ""  # SERVER_VAR of its current (or last) start: marks every process it starts
    # Its settings files when the server started: the one of [defaults] and the one written for it, if any
    settings_files: tuple[str, ...] = ()
    settings_stamp: tuple = ()

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def environment(self) -> str | None:
        """The name the Claude apps show for it: the one it runs with, else the one it will start
        with; None when a Remote Control started by hand serves the folder (its name is unknown)."""
        if self.proc is None and self.external_pid is not None:
            return None
        return server_name(self.path, self.running_options or self.options)


class Supervisor:
    def __init__(self, cfg: Config, env: dict[str, str] | None = None, log=None,
                 clock=time.monotonic, wall=time.time, proc_root=Path("/proc"), run_cmd=hub.run_claude):
        self.cfg = cfg
        self.env = without_bootloader(os.environ if env is None else env)
        self.log = log or Logger(cfg.supervisor.log_format)
        self.clock = clock
        self.wall = wall
        self.proc_root = proc_root
        self.run_cmd = run_cmd
        self.login_gone = False  # the hub's, at the last look
        self.next_mount_check, self.mount_lost = 0.0, False
        self.harden = hub.harden
        self.children: dict[Path, Child] = {}
        self.hooks: list[subprocess.Popen] = []
        self.stopping = False
        self.reload_requested = False
        self.next_discovery = 0.0
        self.next_idle_close = 0.0
        self.locator = locate.Locator(run_cmd)
        self.claude_found: locate.Claude | None = None
        self.claude_error = ""
        self.rejected: list[dict] = []
        saved = activation.saved_open(cfg.paths)
        self.opened = activation.load_open(saved)
        # The permission mode each opened project was given, when not the one of [defaults]
        self.modes = {k: v for k, v in activation.load_modes(saved).items() if k in self.opened}
        # The opened projects kept open: never closed for being idle, nor to make room (keep_open)
        self.kept = activation.load_kept(saved) & set(self.opened)
        self.handled: list[str] = []  # ids of the latest requests handled, for the CLI
        self.calls: queue.SimpleQueue = queue.SimpleQueue()
        # The loop sleeps on this pipe: MCP calls write to it, and so does the C-level signal
        # handler (signal.set_wakeup_fd), so that Python's handlers only set flags (no lock).
        self.wake_r, self.wake_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        weakref.finalize(self, _close_pipe, self.wake_r, self.wake_w)
        self.main_thread = threading.get_ident()
        self.mcp: mcp.McpServer | None = None
        self.mcp_error = ""
        self.hub_env: dict[str, str] = {}
        self.lock_fd: int | None = None
        self.data_lock: int | None = None  # the started projects and their chats have one supervisor
        self.hub_lock: int | None = None  # held while the hub is prepared and while it runs
        self.last_beat = 0.0
        self.phase = "starting"  # then "running", then "stopping": systemd's timeouts apply to the others
        self.in_unit = service.inside_unit  # restart_hub: only systemd, whose unit restarts it, can start it again
        self.own_command = service.own_command
        # restart_hub: when (clock time) it acts, and whether it then stops the supervisor (all of
        # rouseabout, which systemd starts again) or restarts the hub's server alone
        self.restart_at: float | None = None
        self.restart_service = False
        self.over_limit = False

    @property
    def hub_child(self) -> Child | None:
        return self.children.get(self.cfg.paths.hub_dir)

    @property
    def owner(self) -> str:
        return str(self.cfg.paths.state_file.parent)

    def save_opened(self) -> None:
        activation.save_open(self.cfg.paths.open_file, self.opened, self.modes, self.kept)

    def keep_state(self) -> None:
        """Take over what a version before kept in the state folder, which is gone at a reboot: the
        started projects (read already) and their chats. Once nothing of that version runs."""
        paths = self.cfg.paths
        self.save_opened()
        activation.old_open_file(paths).unlink(missing_ok=True)
        old = paths.state_file.parent / OLD_CHATS
        if old.is_dir() and not paths.chats_dir.exists():
            shutil.move(old, paths.chats_dir)

    def options_for(self, path: Path, options: ServerOptions) -> ServerOptions:
        """A project's options: discovery's, with the permission mode it was started with, if any."""
        mode = self.modes.get(path)
        return options if mode is None else replace(options, permission_mode=mode)

    def plain_env(self) -> dict[str, str]:
        """The environment of whatever the supervisor starts: its own, less HUB_ENV and the Claude
        configuration it may have been given (projects use the one in [defaults].env, if any)."""
        return {k: v for k, v in self.env.items() if k not in HUB_ENV and k != CONFIG_DIR_VAR}

    def heartbeat(self) -> None:
        """Ping systemd's watchdog from inside a wait that may be long (at most once a second); while
        starting or stopping, also push back systemd's start or stop timeout."""
        now = time.monotonic()
        if now - self.last_beat >= 1.0:
            self.last_beat = now
            extend = "" if self.phase == "running" else f"\nEXTEND_TIMEOUT_USEC={int(EXTEND_TIMEOUT * 1e6)}"
            notify("WATCHDOG=1" + extend, self.env)

    def wakeup(self) -> None:
        """Wake the loop up (from any thread)."""
        with contextlib.suppress(BlockingIOError):  # full: it wakes up anyway
            os.write(self.wake_w, b"\0")

    def find_claude(self) -> locate.Claude | None:
        """The Claude Code to run now (see locate); None, with claude_error, when there is none."""
        try:
            found = self.locator(self.cfg.supervisor.claude_bin, self.plain_env(), self.cfg.paths.home)
        except locate.NotFound as exc:
            if self.claude_error != str(exc):
                self.log(str(exc), level="error")
            self.claude_found, self.claude_error = None, str(exc)
            return None
        if self.claude_found is None or (found.path, found.version) != (self.claude_found.path,
                                                                         self.claude_found.version):
            self.log(f"Claude Code: {found.describe()}")
        self.claude_found, self.claude_error = found, ""
        return found

    # -- processes ---------------------------------------------------------
    def start(self, child: Child) -> None:
        sup = self.cfg.supervisor
        if sup.min_free_memory:
            available = procscan.mem_available(self.proc_root)
            if available is not None and available < sup.min_free_memory:
                if not child.memory_wait:
                    self.log(f"waiting for memory ({available // 2**20} MiB available)", child.name, "warning")
                child.memory_wait = True
                child.status = "waiting for memory"
                child.next_start = self.clock() + MEMORY_RETRY
                return
        child.memory_wait = False
        if self.waits_for_mount(child):
            return
        claude = self.find_claude()
        if claude is None:  # nothing to retry quickly: the person has to install or point to it
            child.last_error, child.last_error_at = self.claude_error, self.wall()
            self._schedule_retry(child, 0.0, None, needs="claude")
            return
        child.server_id = secrets.token_hex(8)
        env = self.plain_env()
        env.update((k, v) for k, v in child.options.env if k not in HUB_ENV)  # also refused by the configuration
        env.update({OWNER_VAR: self.owner, SERVER_VAR: child.server_id})
        if child.is_hub and not self.prepare_hub(child, env, claude.path):
            return
        if child.options.launch == "chat" and not child.is_hub and not self.chat_possible(child, env, claude.path):
            return
        settings = settings_file(self.cfg.paths.state_file, child.path, child.options)
        if settings != child.options.settings:  # never the hub's: its options need none
            try:
                write_server_settings(Path(settings), child.options, memory_dir(child.path, child.options))
            except (OSError, ValueError) as exc:
                return self._cannot_start(child, f"cannot write its settings file: {exc}")
        cmd = server_command(claude.path, child.path, child.options, self.cfg.paths, self.own_command(),
                             self.chats_at(child))
        child.settings_files = tuple(dict.fromkeys(f for f in (child.options.settings, settings) if f))
        child.settings_stamp = settings_stamp(child.settings_files)  # before the server reads them
        try:
            child.proc = subprocess.Popen(
                cmd, cwd=child.path, env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace", start_new_session=True,
            )
        except OSError as exc:
            child.proc = None
            return self._cannot_start(child, str(exc))
        child.last_error = ""  # what went wrong before does not concern this start
        child.running_options = child.options
        child.started_at = self.clock()
        child.started_wall = self.wall()
        child.next_memory = child.next_idle_read = 0.0  # both are read at the next state
        child.status = "running"
        child.claude = claude
        child.outdated = False
        child.login_failed = False
        child.remote_disabled = False
        self.log(f"started (pid {child.proc.pid}): {shlex.join(cmd[1:])}", child.name)
        child.pump = threading.Thread(target=self._pump, args=(child, child.proc), daemon=True)
        child.pump.start()

    def waits_for_mount(self, child: Child) -> bool:
        """Whether a server that is due waits for the disk of its memory folder: created now, that folder
        would be under the mount point, and keep the disk from mounting."""
        mount = child.options.memory_mount  # "" for the hub, which has no memory folder: it never waits
        waits = bool(mount) and not procscan.mounted(Path(mount), self.proc_root)
        if waits:
            child.status = f"waiting for {mount} to be mounted"
            if not child.mount_wait:
                self.log(child.status, child.name, "warning")
            child.last_error, child.last_error_at = child.status, self.wall()  # what start_session answers
            child.next_start = self.clock() + MOUNT_RETRY
        child.mount_wait = waits
        return waits

    def check_mount(self) -> None:
        """Say when the disk of the memory folders goes away under running projects. They are not stopped,
        which would interrupt their sessions."""
        if self.clock() < self.next_mount_check:
            return
        self.next_mount_check = self.clock() + MOUNT_RETRY
        mount = self.cfg.defaults.memory_mount
        names = [c.name for c in self.children.values() if c.proc is not None and not c.is_hub]
        lost = bool(mount and names) and not procscan.mounted(Path(mount), self.proc_root)
        if lost and not self.mount_lost:
            self.log(f"{mount} is no longer mounted, and the memory of running projects is there: "
                     f"{', '.join(names)}. What they write now may keep it from being mounted again", level="warning")
        self.mount_lost = lost

    def _cannot_start(self, child: Child, why: str) -> None:
        child.last_error = f"cannot start: {why}"
        child.last_error_at = self.wall()
        self.log(child.last_error, child.name, "error")
        self._schedule_retry(child, 0.0, None)

    def chat_possible(self, child: Child, env: dict[str, str], claude: str) -> bool:
        """Whether chats can start: they would ask for a login, or to enable Remote Control, in a
        terminal where nobody answers. False, and retried later, when the person has to act first."""
        logged_in = hub.claude_logged_in(claude, env, self.run_cmd)
        self.heartbeat()
        remote = hub.remote_enabled(self.cfg.paths.claude_json.parent)
        if logged_in is not False and remote:
            return True
        needs, child.last_error = ("remote", REMOTE_ERROR) if logged_in is not False else ("login", LOGIN_ERROR)
        child.last_error_at = self.wall()
        self.log(child.last_error, child.name, "error")
        self._schedule_retry(child, 0.0, None, needs=needs)
        return False

    def chats_at(self, child: Child) -> Path:
        paths = self.cfg.paths
        return paths.hub_chats if child.is_hub else chats_file(paths, child.path)

    def chats_of(self, child: Child) -> list[dict] | None:
        """The chats of a running project ({name, cwd, connected, working}; none until its host has started them);
        None for a server, or when nothing runs."""
        if child.proc is None or child.running_options.launch != "chat":
            return None
        return chats.running(self.chats_at(child), child.server_id) or []

    def prepare_hub(self, child: Child, env: dict[str, str], claude: str) -> bool:
        """Everything the hub runs with: the MCP server, its folder, its own configuration and its
        settings; `env` gets what its server alone may have. False when it cannot start (safely) yet."""
        paths = self.cfg.paths
        self.start_mcp()
        if self.mcp is None:  # a hub without its tools is of no use: retried with the hub
            return self._hub_failed(child, self.mcp_error)
        env.update(self.hub_env, **{CONFIG_DIR_VAR: str(paths.hub_config_dir)}, **hub.FIXED_ENV)
        self.release_hub()  # not held here (the hub is not running), and a second flock() would conflict
        try:
            self.hub_lock = hub.lock(paths)
        except OSError as exc:
            return self._hub_failed(child, f"cannot prepare the hub: {exc}")
        if self.hub_lock is None:  # `login` writes them, or a supervisor with another runtime folder runs this hub
            return self._hub_failed(child, "the hub's files are in use (by rouseabout login, or by another "
                                           "supervisor using the same hub): trying again later")
        try:
            removed = hub.prepare(paths)
        except (OSError, hub.HubError) as exc:
            return self._hub_failed(child, f"cannot prepare the hub: {exc}")
        if removed:
            self.log(f"removed from the hub folder, which holds rouseabout's files only: {', '.join(removed)}",
                     child.name, "warning")
        logged_in = hub.logged_in(claude, paths.hub_config_dir, self.plain_env(), self.run_cmd)
        self.heartbeat()
        if hub.login_removed(paths.hub_config_dir):
            return self._login_removed(child)
        if logged_in is False:
            return self._hub_failed(child, hub.LOGIN_NEEDED, needs="login")
        if child.options.launch == "chat" and not hub.remote_enabled(paths.hub_config_dir):
            return self._hub_failed(child, hub.REMOTE_NEEDED, needs="remote")
        try:
            tools = self.harden(paths, claude, env)
        except (hub.HubError, OSError) as exc:
            return self._hub_failed(child, f"hub not started: {exc}")
        finally:
            self.heartbeat()
        if hub.login_removed(paths.hub_config_dir):  # a probe may be the one that had to renew it
            return self._login_removed(child)
        missing = [tool for tool in hub.mcp_tools() if tool not in tools]
        if missing:  # a hub without them could do nothing
            return self._hub_failed(child, f"hub not started: its sessions would not get rouseabout's tools "
                                           f"({', '.join(missing)}): see `rouseabout service logs`")
        try:  # an update in place between the probes and the start: the tools seen may not be the ones run
            changed = locate.identity(claude) != self.claude_found.identity
        except OSError:
            changed = True
        if changed:
            return self._hub_failed(child, "Claude Code changed while the hub's tools were checked: checking again")
        self.log(f"hub sessions get these tools only: {', '.join(tools)}", child.name)
        if "Read" not in tools:
            self.log("the probe did not see Read: hub sessions do not load the hub's CLAUDE.md", child.name,
                     "warning")
        return True

    def _hub_failed(self, child: Child, error: str, needs: str = "") -> bool:
        child.last_error = error
        child.last_error_at = self.wall()
        self.log(error, child.name, "error")
        self._schedule_retry(child, 0.0, None, needs=needs)
        return False

    def _login_removed(self, child: Child) -> bool:
        self.log(hub.LOGIN_REFUSED, child.name, "error")
        return self._hub_failed(child, hub.LOGIN_NEEDED, needs="login")

    def check_hub_login(self) -> None:
        """Stop a hub whose login is gone: nobody could use it, and `login` needs its files. Gone at two
        looks in a row: Claude Code may be writing it."""
        child, seen = self.hub_child, self.login_gone
        self.login_gone = (child is not None and child.proc is not None
                           and hub.login_removed(self.cfg.paths.hub_config_dir))
        if self.login_gone and seen:
            self.login_gone = False
            self.stop_children([child])
            self._login_removed(child)

    def release_hub(self) -> None:
        """Let `login` write the hub's files again: the hub is not running."""
        if self.hub_lock is not None:
            os.close(self.hub_lock)
            self.hub_lock = None

    def _pump(self, child: Child, proc: subprocess.Popen) -> None:
        # The CLI redraws its status screen in place: log each line once while
        # it stays among the recent ones, so only changes reach the journal.
        recent: dict[str, None] = {}
        name = child.name
        for raw in proc.stdout:
            line = clean_line(raw)
            if not line:
                continue
            if LOGIN_RE.search(line) and child.proc is proc:
                child.login_failed = True
            if REMOTE_RE.search(line) and child.proc is proc:
                child.remote_disabled = True
            if line in recent:
                recent.pop(line)
            else:
                self.log(line, name)
            recent[line] = None
            if len(recent) > RECENT_LINES:
                recent.pop(next(iter(recent)))

    def stop_children(self, children: list[Child]) -> None:
        """SIGTERM every server at once, then SIGKILL the ones still running, then what they left."""
        running = []
        for child in children:
            if child.proc is not None:
                self._ran(child, self.clock() - child.started_at)
            proc, child.proc = child.proc, None
            child.running_options = None
            if proc is not None and proc.poll() is None:
                self._signal(proc, signal.SIGTERM)
                running.append((child, proc))
        deadline = time.monotonic() + self.cfg.supervisor.stop_timeout
        for child, proc in running:
            while proc.poll() is None and time.monotonic() < deadline:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=min(max(deadline - time.monotonic(), 0.01), WAIT_SLICE))
                self.heartbeat()
            if proc.poll() is None:
                self._signal(proc, signal.SIGKILL)
                proc.wait()
            self.log("stopped", child.name)
        if running:
            self.stop_strays()  # what they started outside their process group, or what ignored SIGTERM
        if any(child.is_hub for child in children):
            self.release_hub()

    def marks(self) -> dict[int, tuple[str, int]]:
        """pid -> (its server's id, its process session), for every process started under this state
        folder's servers: the servers, their Claude sessions and whatever those started."""
        found = {}
        for pid, info in procscan.process_table(self.proc_root).items():
            if info.state == "Z" or pid == os.getpid():
                continue
            env = procscan.env_of(pid, (OWNER_VAR, SERVER_VAR), self.proc_root)
            if env.get(OWNER_VAR) == self.owner:
                found[pid] = (env.get(SERVER_VAR, ""), info.sid)
        return found

    def strays(self) -> dict[int, str]:
        """pid -> server id of the marked processes whose server does not run: left by a server that
        exited, was stopped or killed, or by a supervisor that died (its servers and all they started)."""
        running = {c.server_id for c in self.children.values() if c.proc is not None and c.server_id}
        return {pid: server for pid, (server, _sid) in sorted(self.marks().items()) if server not in running}

    def stop_strays(self) -> list[int]:
        """SIGTERM the strays, SIGKILL what is left after stop_timeout; again for what they started
        meanwhile (a few passes); the pids found."""
        signalled: set[int] = set()
        for _ in range(STRAY_ROUNDS):
            found = {pid: server for pid, server in self.strays().items() if pid not in signalled}
            if not found:
                break
            self.log(f"stopping {len(found)} process(es) left by servers that are gone: "
                     f"{', '.join(map(str, found))}", level="warning")
            for pid in found:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGTERM)
            self._wait_gone(list(found), self.cfg.supervisor.stop_timeout)
            for pid, server in found.items():  # still the same stray: its number may have gone to another process
                marks = procscan.env_of(pid, (OWNER_VAR, SERVER_VAR), self.proc_root)
                same = marks.get(OWNER_VAR) == self.owner and marks.get(SERVER_VAR, "") == server
                if same and procscan.alive(pid, self.proc_root):
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)
            self._wait_gone(list(found), STRAY_KILL_WAIT)
            signalled |= set(found)
        return sorted(signalled)

    def _wait_gone(self, pids: list[int], seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and any(procscan.alive(pid, self.proc_root) for pid in pids):
            time.sleep(STRAY_POLL)
            self.heartbeat()

    @staticmethod
    def _signal(proc: subprocess.Popen, sig: int) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, sig)

    def _ran(self, child: Child, ran: float) -> None:
        """A server that ran long enough was healthy: what fails next is news, for on_failure too."""
        if ran >= self.cfg.supervisor.healthy_after:
            child.failures = 0
            child.notified = False

    def _schedule_retry(self, child: Child, ran: float, code: int | None, needs: str = "") -> None:
        """Start it again later. `needs`: what only the person can fix (a key of NEEDS), or ""."""
        sup = self.cfg.supervisor
        if child.is_hub:
            self.release_hub()
        self._ran(child, ran)
        child.failures += 1
        # When it needs the person, quick retries cannot help: wait the longest delay. The exponent is
        # capped: a float overflows after about a thousand failures in a row.
        delay = sup.backoff_max if needs else min(sup.backoff_base * 2 ** min(child.failures - 1, 32),
                                                  sup.backoff_max)
        child.next_start = self.clock() + delay
        child.status = (f"{NEEDS[needs]}, " if needs else "") + f"retry in {format_duration(delay)}"
        self.log(f"retrying in {format_duration(delay)}", child.name)
        if sup.on_failure and not child.notified and (needs or child.failures == sup.on_failure_after):
            child.notified = True
            self._run_hook(child, code, needs or "exit")

    def _run_hook(self, child: Child, code: int | None, reason: str) -> None:
        values = {"name": child.name, "path": str(child.path), "code": "" if code is None else str(code),
                  "failures": str(child.failures), "reason": reason}
        try:
            argv = [part.format(**values) for part in shlex.split(self.cfg.supervisor.on_failure)]
            self.hooks.append(subprocess.Popen(argv, env=self.plain_env(), stdin=subprocess.DEVNULL,
                                               start_new_session=True))
        except (ValueError, KeyError, IndexError, OSError) as exc:
            self.log(f"on_failure command failed: {exc}", child.name, "error")
            return
        self.log(f"on_failure command started: {shlex.join(argv)}", child.name)

    # -- loop --------------------------------------------------------------
    def reap(self) -> None:
        self.hooks = [h for h in self.hooks if h.poll() is None]
        exited = False
        for child in list(self.children.values()):
            proc = child.proc
            if proc is None or proc.poll() is None:
                continue
            child.pump.join(PUMP_JOIN)  # read its last lines, which may report a missing login
            exited = True
            child.proc = None
            chat = child.running_options.launch == "chat" and not child.is_hub
            child.running_options = None
            if chat and proc.returncode == 0 and chats.over(self.chats_at(child), child.server_id):
                self.close(child, "closed: its last chat was closed")  # as stop_session does for the last one
                self._forget_chats(child.path)
                continue
            child.restarts += 1
            ran = self.clock() - child.started_at
            child.last_error_at = self.wall()
            # Both need the user: retried at the longest delay, and on_failure runs at once. Remote
            # Control not enabled: what claude printed, or what its configuration records.
            remote_off = child.remote_disabled or not hub.remote_enabled(
                self.cfg.paths.hub_config_dir if child.is_hub else self.cfg.paths.claude_json.parent)
            needs = "login" if child.login_failed else "remote" if remote_off else ""
            if needs == "login":
                child.last_error = hub.LOGIN_NEEDED if child.is_hub else LOGIN_ERROR
            elif needs == "remote":
                child.last_error = hub.REMOTE_NEEDED if child.is_hub else REMOTE_ERROR
            else:
                child.last_error = f"exited with code {proc.returncode} after {format_duration(ran)}"
            self.log(child.last_error, child.name, "error" if needs else "warning")
            self._schedule_retry(child, ran, proc.returncode, needs)
        if exited:
            self.stop_strays()  # its sessions may outlive it

    def check_updates(self) -> None:
        """Flag servers started before a Claude Code update; restart idle ones in "idle" mode."""
        current = self.find_claude()
        if current is None:
            return
        for child in self.children.values():
            if child.proc is None or child.claude is None or child.claude.identity == current.identity:
                child.outdated = False  # also when an update was undone
                continue
            if not child.outdated:
                child.outdated = True
                self.log(f"Claude Code updated ({child.claude.version or '?'} -> {current.version or '?'})",
                         child.name)
            if self.cfg.supervisor.restart_on_update != "idle" or self.clock() < child.next_idle_check:
                continue
            child.next_idle_check = self.clock() + IDLE_CHECK_EVERY
            idle = self.idle_for(child)
            if idle is None or idle < self.cfg.supervisor.idle_after:
                continue
            self.log("restarting on the new Claude Code version (its sessions are idle)", child.name)
            self.stop_children([child])
            child.restarts += 1
            child.next_start = self.clock()

    def idle_for(self, child: Child, marks: dict[int, tuple[str, int]] | None = None) -> float | None:
        """Seconds the server's sessions have been idle, or None while the server works.

        It works while something it started runs outside its sessions' own process session:
        Claude Code runs every command of a session in a process session of its own, where
        whatever the command leaves in the background stays, while a session's helpers (its
        MCP servers) stay in the session's. A session whose folder cannot be read counts as
        working too. Otherwise the server is idle since the latest of: a transcript change in
        the project folder or in a session's folder (a worktree), subagents' included, the
        server's start, the time it was opened or refreshed, and the last time it was seen
        working (a command that just ended may not be in the transcript yet).
        """
        marks = self.marks() if marks is None else marks
        server = child.proc.pid
        sessions = procscan.children_of(server, self.proc_root)
        inside = {server} | {marks[pid][1] for pid in sessions if pid in marks}
        if any(sid not in inside for started_by, sid in marks.values() if started_by == child.server_id):
            return self._seen_working(child)
        folders = {child.path}
        for session in sessions:
            cwd = procscan.cwd_of(session, self.proc_root)
            if cwd is None:
                return self._seen_working(child)
            folders.add(Path(cwd))
        # The standalone executable's bootloader stands between the server and its chats
        folders.update(Path(chat["cwd"]) for chat in self.chats_of(child) or [])
        paths = self.cfg.paths  # the hub's sessions write their transcripts in its own configuration
        root = paths.hub_config_dir / "projects" if child.is_hub else paths.transcripts_root
        opened = self.opened.get(child.path, 0.0)
        latest = max([last_activity(self.cfg, folder, root) or 0.0 for folder in folders]
                     + [child.started_wall, opened, child.working_seen])
        return max(self.wall() - latest, 0.0)

    def _seen_working(self, child: Child) -> None:
        """idle_for of a server seen working now."""
        child.working_seen = self.wall()
        return None

    def reload_config(self, apply: bool) -> str | None:
        """Read the configuration file again (`apply`: restart the servers whose options changed).
        What is wrong with it when it is invalid (the previous one is kept), else None."""
        try:
            new = load_config(self.cfg.paths.config_file, self.env)
        except ConfigError as exc:
            self.log(f"configuration not reloaded, keeping the previous one: {exc}", level="error")
            return str(exc)
        new.paths.state_file = self.cfg.paths.state_file
        if isinstance(self.log, Logger):
            self.log.fmt = new.supervisor.log_format
        if new.hub.port != self.cfg.hub.port and self.mcp is not None:
            self.log("hub.port changed: restart the service to apply it (systemctl --user restart rouseabout)",
                     level="warning")
        self.cfg = new
        self.log("configuration reloaded" + (" (applying changes)" if apply else ""))
        self.sync(apply)
        return None

    def sync(self, apply: bool = False) -> bool:
        """Match the servers to discovery and the open set; False when discovery could not run."""
        hub_dir = self.cfg.paths.hub_dir
        master = self.children.get(hub_dir)
        if master is None:  # the master always runs
            master = self.children[hub_dir] = Child(hub_dir, self.cfg.hub_options(), is_hub=True, label="hub")
        self._update_options(master, self.cfg.hub_options(), apply)
        try:
            candidates = discover(self.cfg, opened=set(self.opened))
        except DiscoveryError as exc:
            self.log(f"discovery skipped: {exc}", level="warning")
            return False
        states = {c.path: c for c in candidates}
        gone = [path for path in self.opened if path not in states or states[path].state != "open"]
        for path in gone:
            reason = states[path].reason if path in states else "no longer found under the roots"
            self.log(f"no longer eligible ({reason}): closed", path.name)
            del self.opened[path]
            self.modes.pop(path, None)
            self.kept.discard(path)
        if gone:
            self.save_opened()
        self.stop_children([self.children.pop(path) for path in list(self.children)
                            if path != hub_dir and path not in self.opened])
        for path in gone:
            self._pause_chats(path, "its project could no longer be started")
        for path in self.opened:
            candidate = states[path]
            child = self.children.get(path)
            if child is None:
                child = self.children[path] = Child(path, self.options_for(path, candidate.options))
            self._update_options(child, self.options_for(path, candidate.options), apply)
            child.label = candidate.label
        self._keep_to_limit()
        return True

    def _servers(self) -> int:
        """Servers counted by max_servers: the hub, and every started project."""
        return 1 + sum(not c.is_hub for c in self.children.values())

    def _keep_to_limit(self) -> None:
        """More started projects than max_servers allows (restored after a restart, or a lowered
        limit): close the ones not running, oldest first, then the idle ones; never working ones,
        nor the ones kept open."""
        limit = self.cfg.discovery.max_servers
        excess = self._servers() - limit if limit else 0
        if excess <= 0:
            self.over_limit = False
            return
        projects = [c for c in self.children.values() if not c.is_hub and c.path not in self.kept]
        waiting = sorted((c for c in projects if c.proc is None and c.external_pid is None),
                         key=lambda c: self.opened.get(c.path, 0.0))
        for child in waiting[:excess]:
            self.close(child, f"closed: max_servers ({limit}) reached")
        excess -= min(excess, len(waiting))
        for _idle, child in self._idlest(excess):
            self.close(child, f"closed: max_servers ({limit}) reached")
        if self._servers() > limit and not self.over_limit:
            self.log(f"more servers than max_servers ({limit}): the ones whose sessions work close once idle, "
                     "the ones kept open stay", level="warning")
        self.over_limit = self._servers() > limit

    def _idlest(self, count: int) -> list[tuple[float, Child]]:
        """Up to `count` started projects idle at least idle_after, idlest first (never one kept open)."""
        if count <= 0:
            return []
        marks = self.marks()
        idle = [(self._idle_or_none(c, marks), c) for c in self.children.values()
                if not c.is_hub and c.path in self.opened and c.path not in self.kept]
        idle = [(t, c) for t, c in idle if t is not None and t >= self.cfg.supervisor.idle_after]
        return sorted(idle, key=lambda pair: pair[0], reverse=True)[:count]

    def _update_options(self, child: Child, options: ServerOptions, apply: bool) -> None:
        if apply and child.proc is not None and (child.running_options != options or self.settings_changed(child)):
            self.log("options or settings file changed, restarting", child.name)
            self.stop_children([child])
            child.next_start = self.clock()
        child.options = options

    def reject(self, data: dict, reason: str) -> None:
        path = data.get("path")
        self.log(f"{data.get('action')} refused: {reason}", Path(str(path)).name if path else None, "warning")
        self.rejected.append({"id": data.get("id"), "path": data.get("path"), "reason": reason, "at": self.wall()})
        del self.rejected[:-REJECTED_KEPT]

    def close(self, child: Child, why: str) -> None:
        self.stop_children([child])
        del self.children[child.path]
        del self.opened[child.path]  # only opened projects are ever closed
        self.modes.pop(child.path, None)
        self.kept.discard(child.path)
        self.save_opened()
        self._pause_chats(child.path, why)
        self.log(why, child.name)

    def _pause_chats(self, path: Path, why: str) -> None:
        """Record why the chats of a project that was closed (its host is gone) are not there."""
        chats.pause(chats_file(self.cfg.paths, path), path, why, self.wall(), self.cfg.paths.transcripts_root)

    def _forget_chats(self, path: Path, why: str = "stopped on request, with its project") -> None:
        chats.forget(chats_file(self.cfg.paths, path), path, why, self.wall(), self.cfg.paths.transcripts_root)

    def _idle_or_none(self, child: Child, marks: dict[int, tuple[str, int]]) -> float | None:
        """idle_for, with servers not running (waiting to retry) counted as idle forever."""
        if child.proc is None:
            return None if child.external_pid is not None else float("inf")
        return self.idle_for(child, marks)

    def open_path(self, path: Path, candidates: list | None = None, mode: str | None = None,
                  tool: bool = False, keep: bool | None = None, new_chat: bool = False,
                  chat_name: str | None = None, restore: list[history.Restore] | None = None) -> str | None:
        """Start an eligible project (or refresh it); the reason it was refused, or None.
        `candidates`: a discovery made just now, else it is run here. `mode`: the permission mode
        asked for ("" = the one of [defaults]); None keeps the one of a started project, and gives a
        new one [hub].permission_mode when started by an MCP tool (`tool`), else [defaults]'.
        `keep`: whether it is kept open (never closed for being idle, nor to make room); None keeps
        the setting of a started project, and a new one closes once idle. `new_chat`: one more chat
        in a started project (a new one starts with one); `chat_name`: a chat with this name, the
        first one of a new project, else one more. `restore`: the chats to bring back (see find_chats):
        a project that is not started starts with them alone, and the others it had stay closed."""
        if candidates is None:
            try:  # never trust the request alone
                candidates = discover(self.cfg, opened=set(self.opened))
            except DiscoveryError as exc:
                return str(exc)
        candidate = next((c for c in candidates if c.path == path), None)
        if candidate is None or not candidate.eligible:
            return candidate.reason if candidate else "not a project found under the roots"
        child = self.children.get(path)
        asks: list[dict] = []
        if restore:
            asks = [{"add": chat.name, "resume": chat.id, "cwd": chat.cwd} for chat in restore]
        elif chat_name is not None or (new_chat and child is not None):
            asks = [{"add": chat_name}]
        if asks:
            reason = self._chat_refused(path, child, candidate.options, chat_name, len(restore or ()))
            if reason:
                return reason
        if mode is None and child is None and tool:
            mode = self.cfg.hub.permission_mode
        if child is not None and mode is not None:
            reason = self._change_mode(child, mode, candidate.options)
            if reason:
                return reason
        if child is None:
            limit = self.cfg.discovery.max_servers
            excess = self._servers() + 1 - limit if limit else 0
            room = self._idlest(excess)
            if len(room) < excess:
                return f"max_servers ({limit}) reached and no started project is idle" + (
                    " (the ones kept open are never closed to make room)" if self.kept else "")
            for _idle, other in room:
                self.close(other, f"closed to make room for {path.name}")
        self.opened[path] = self.wall()
        if child is None:
            self._set_mode(path, mode)
        kept = self._set_kept(path, keep)
        self.save_opened()
        if child is None:
            child = self.children[path] = Child(path, self.options_for(path, candidate.options), label=candidate.label)
            if restore:
                self._forget_chats(path, "left closed: the project was started for other chats")
            child.next_start = self.clock()
            self.log(f"started on request (permission mode: {mode_name(child.options.permission_mode)}"
                     + ("; kept open" if path in self.kept else "") + ")", path.name)
        else:
            if child.proc is None and child.external_pid is None:
                child.next_start = self.clock()  # asked for again: do not wait for the backoff
            self.log("start request refreshed its idle time", path.name)
            if kept is not None:
                self.log("kept open: it does not close when idle" if kept else
                         "no longer kept open: it closes once idle", path.name)
        for ask in asks:
            self._ask_chats(child, ask)
        return None

    def _with_chats(self, candidate) -> history.Project:
        return history.Project(candidate.label, candidate.path, chats_file(self.cfg.paths, candidate.path),
                               candidate.path in self.children)

    def find_chats(self, candidate, wanted: list[str], name: str | None) -> list[history.Restore]:
        """The chats of a project to bring back (resume_chats), among the ones it has: history.NotRestored."""
        child = self.children.get(candidate.path)
        options = (child and child.running_options) or candidate.options
        if options.launch != "chat":
            raise history.NotRestored("it runs a server (launch = \"server\"), not chats: none can be brought back")
        return history.restore(self._with_chats(candidate), self.cfg.paths.transcripts_root, wanted, name,
                               server_name(candidate.path, options))

    def _chat_refused(self, path: Path, child: Child | None, options: ServerOptions, name: str | None,
                      back: int = 0) -> str | None:
        """Why no chat (called `name`, if given) can be added to a project, or None. `back`: how many are
        brought back; a project that is not started starts with these, not with the ones it had."""
        if child is not None and child.proc is None and child.external_pid is not None:
            return f"served by a Remote Control started by hand (pid {child.external_pid}): no chat can be added"
        options = (child and child.running_options) or options
        if options.launch != "chat":
            return "it runs a server (launch = \"server\"): start more sessions in the Claude app, in its environment"
        taken = [] if back and child is None else [
            c["name"] for c in chats.entries(chats.load(chats_file(self.cfg.paths, path)))]
        if name is not None and name in taken and child is None:
            return (f"it has a chat called {name} already, which comes back when the project is started without a "
                    "name: leave it out")
        if name is not None and name in taken:
            return f"it has a chat called {name} already: open it in the Claude app, or give another name"
        if len(taken) + max(back, 1) > options.capacity:
            return f"it has {len(taken)} chats already (capacity)" if back < 2 else (
                f"it has {len(taken)} chats, and room for {options.capacity} (capacity): {back} more are too many")
        return None if name is None else chats.name_problem(name)

    def _ask_chats(self, child: Child, what: dict) -> None:
        """Ask a project's host for a chat, or to close one: now, or when it starts."""
        chats.ask(self.chats_at(child), what)
        if self.chats_of(child):  # it takes signals: before, one would end it, and it looks by itself
            os.kill(child.proc.pid, signal.SIGUSR1)  # our own child, not reaped yet: the pid is still its
        self.log(f"asked of its chats: {json.dumps(what, ensure_ascii=False)}", child.name)

    def close_chat(self, path: Path, name: str, force: bool) -> str | None:
        """Close one chat of a started project (its last one: the project); the reason it was refused, or None."""
        child = self.children.get(path)
        found = None if child is None or child.is_hub else self.chats_of(child)
        if not found:
            return "it runs no chats now: see list_sessions"
        chat = next((c for c in found if c["name"] == name), None)
        if chat is None:
            return f"it has no chat called {name}, but {', '.join(c['name'] for c in found)}"
        if chat["working"] and not force:
            return f"chat {name} is working: wait, or use force (it interrupts it)"
        if chat["connected"] and chat["working"] is None and not force:
            return f"Claude Code does not say whether chat {name} is working: use force to close it all the same"
        if len(found) == 1:
            return self.close_path(path, force)
        self._ask_chats(child, {"close": name})
        return None

    def _set_kept(self, path: Path, keep: bool | None) -> bool | None:
        """Keep a project open, or no longer (None: leave it as it is); the new setting when it changed."""
        if keep is None or keep == (path in self.kept):
            return None
        if keep:
            self.kept.add(path)
        else:
            self.kept.discard(path)
        return keep

    def _change_mode(self, child: Child, mode: str, options: ServerOptions) -> str | None:
        """Give a started project the permission mode asked for ("" = the one of [defaults]): its
        server restarts in it, unless its sessions work. The reason it was refused, or None."""
        wanted = mode or options.permission_mode
        current = (child.running_options or child.options).permission_mode
        if child.proc is None and child.external_pid is not None:
            return (f"served by a Remote Control started by hand (pid {child.external_pid}): its permission "
                    "mode cannot be set from here")
        if wanted != current and child.proc is not None and self.idle_for(child) is None:
            return (f"its sessions are working in another permission mode ({mode_name(current)}): stop it "
                    "with force (interrupting them), then start it again")
        self._set_mode(child.path, mode)
        child.options = self.options_for(child.path, options)
        if wanted != current and child.proc is not None:
            self.log(f"restarting: permission mode {mode_name(wanted)} asked for", child.name)
            self.stop_children([child])
            child.restarts += 1
            child.failures = 0
        return None

    def _set_mode(self, path: Path, mode: str | None) -> None:
        if mode:
            self.modes[path] = mode
        else:  # [defaults]
            self.modes.pop(path, None)

    def close_path(self, path: Path, force: bool) -> str | None:
        """Close a started project (a server started by hand is left running); the reason it was
        refused, or None."""
        child = self.children.get(path)
        if child is not None and child.is_hub:
            return "the hub is never closed"
        if child is None or path not in self.opened:
            return "not started"
        if not force and child.proc is not None and self.idle_for(child) is None:
            return "its sessions are working: wait, or use --force"
        self.close(child, "closed on request")
        # Its chats are over; closed for any other reason, they come back when it is opened again.
        self._forget_chats(path)
        return None

    def open_project(self, data: dict) -> None:
        mode, tool, keep = data.get("permission_mode"), data.get("tool", False), data.get("keep_open")
        new_chat, chat_name, resume = data.get("new_chat", False), data.get("chat_name"), data.get("resume_chats")
        if ((mode is not None and mode not in ("", *PERMISSION_MODES)) or not isinstance(tool, bool)
                or (keep is not None and not isinstance(keep, bool)) or not isinstance(new_chat, bool)
                or not isinstance(chat_name, str | None)
                or not (resume is None or (isinstance(resume, list) and resume
                                           and all(isinstance(r, str) for r in resume)))):
            self.reject(data, "malformed request: permission_mode, tool, keep_open, new_chat, chat_name or "
                              "resume_chats")
            return
        path, candidates, restore = Path(str(data.get("path"))), None, None
        if resume is not None:
            try:
                candidates = discover(self.cfg, opened=set(self.opened))
                candidate = next((c for c in candidates if c.path == path and c.eligible), None)
                # not one: open_path says why
                restore = candidate and self.find_chats(candidate, resume, chat_name)
            except (DiscoveryError, history.NotRestored) as exc:
                self.reject(data, str(exc))
                return
        reason = self.open_path(path, candidates, mode=mode, tool=tool, keep=keep, new_chat=new_chat,
                                chat_name=chat_name, restore=restore)
        if reason:
            self.reject(data, reason)

    def close_project(self, data: dict) -> None:
        path, chat, force = Path(str(data.get("path"))), data.get("chat"), data.get("force") is True
        reason = self.close_path(path, force) if chat is None else self.close_chat(path, str(chat), force)
        if reason:
            self.reject(data, reason)

    # -- the hub's MCP tools (run in the loop, see submit) ------------------------------
    def submit(self, fn):
        """Run `fn` in the supervisor's loop and return its result (at once from the loop itself)."""
        if threading.get_ident() == self.main_thread:
            return fn()
        future: Future = Future()
        self.calls.put((fn, future))
        self.wakeup()
        try:
            return future.result(timeout=self.call_timeout())
        except TimeoutError:
            if future.cancel():  # the caller is told it failed: the loop must not run it later
                raise mcp.ToolError("the supervisor did not answer in time: nothing was done") from None
        if future.done():  # finished meanwhile
            return future.result()
        raise mcp.ToolError("the supervisor is still at it (stopping servers takes time): check list_sessions "
                            "in a moment") from None

    def call_timeout(self) -> float:
        """How long an MCP call waits: at least long enough for one stop (servers, then strays)."""
        stop = self.cfg.supervisor.stop_timeout + STRAY_KILL_WAIT
        return max(CALL_TIMEOUT, (STRAY_ROUNDS + 1) * stop + 30)

    def run_calls(self) -> None:
        while True:
            try:
                fn, future = self.calls.get_nowait()
            except queue.Empty:
                return
            if not future.set_running_or_notify_cancel():
                continue  # given up by its caller
            try:
                future.set_result(fn())
            except Exception as exc:  # reported to the caller (a ToolError, or a bug)
                future.set_exception(exc)

    def _candidates(self) -> list:
        try:
            return discover(self.cfg, opened=set(self.opened))
        except DiscoveryError as exc:
            raise mcp.ToolError(str(exc)) from None

    def tool_projects(self) -> dict:
        serving = {c.path: c.proc is None for c in self.children.values()
                   if c.proc is not None or c.external_pid is not None}
        return projects_listing(self._candidates(), serving)

    def _candidate(self, project: str, candidates: list):
        try:
            return activation.resolve(project, candidates, self.cfg.paths.home, self.cfg.paths.home)
        except activation.ResolveError as exc:
            raise mcp.ToolError(str(exc)) from None

    def tool_history(self, project: str | None) -> tuple[list[history.Project], Path]:
        """What list_chats looks at, outside the loop: one project, or every one; and the transcripts."""
        candidates = self._candidates()
        chosen = [c for c in candidates if c.eligible] if project is None else [self._candidate(project, candidates)]
        return [self._with_chats(c) for c in chosen], self.cfg.paths.transcripts_root

    def tool_open(self, project: str, mode: str | None = None, keep: bool | None = None,
                  new_chat: bool = False, chat_name: str | None = None, resume: list[str] | None = None) -> dict:
        candidates = self._candidates()
        candidate = self._candidate(project, candidates)
        try:
            restore = None if resume is None else self.find_chats(candidate, resume, chat_name)
        except history.NotRestored as exc:
            raise mcp.ToolError(f"{candidate.label}: {exc}") from None
        already = candidate.state == "open" and candidate.path in self.children
        asked = self.wall()
        before = chats.entries(chats.load(chats_file(self.cfg.paths, candidate.path))) if already or not restore else []
        added = restore is not None or chat_name is not None or (new_chat and already)
        reason = self.open_path(candidate.path, candidates, mode, tool=True, keep=keep, new_chat=new_chat,
                                chat_name=chat_name, restore=restore)
        if reason:
            raise mcp.ToolError(f"{candidate.label}: {reason}")
        child = self.children[candidate.path]
        return {"project": candidate.label, "path": candidate.path, "asked": asked, "already_open": already,
                "environment": child.environment, "keep_open": candidate.path in self.kept,
                "added": added, "chats": len(before) + len(restore or [1]) if added else 0,
                "resumed": [chat.name for chat in restore or ()]}

    def tool_mode(self, path: Path) -> str | None:
        """The permission mode of a started project's server; None when started by hand (unknown)."""
        child = self.children.get(path)
        if child is None or (child.proc is None and child.external_pid is not None):
            return None
        return mode_name((child.running_options or child.options).permission_mode)

    def tool_chats(self, path: Path) -> list[str] | None:
        """The names of a project's chats; None when it runs a server."""
        child = self.children.get(path)
        found = None if child is None else self.chats_of(child)
        return None if found is None else [c["name"] for c in found]

    def tool_ready(self, path: Path, asked: float, wanted: int = 0) -> str:
        """"ready", "starting", or what went wrong with the server of an opened project (`wanted`:
        see chats.ready, when it runs chats)."""
        child = self.children.get(path)
        if child is None:
            return "closed before it was up"
        if child.proc is None and child.external_pid is not None:
            return "ready"  # served by a Remote Control started by hand
        if self.settings_changed(child):
            return f"{SETTINGS_CHANGED}: stop it with force, then start it again"
        if child.proc is not None and child.running_options.launch == "chat":
            return "ready" if chats.ready(self.chats_of(child), wanted) else "starting"
        if child.proc is not None:
            return "ready" if self.wall() - child.started_wall >= hub.READY_AFTER else "starting"
        if child.last_error_at is not None and child.last_error_at >= asked:
            return child.last_error
        return "starting"

    def tool_sessions(self) -> dict:
        return sessions_listing(self.snapshot(fresh_idle=True), self.wall())

    def _server_named(self, project: str) -> Child:
        """The server that `project` names, as list_sessions shows it ("hub" is the hub)."""
        exact = [path for path, child in self.children.items() if child.label == project]
        found = exact or activation.match(project, list(self.children), self.cfg.paths.home, self.cfg.paths.home)
        if len(found) != 1:
            names = ", ".join(self.children[p].label or p.name for p in found)
            raise mcp.ToolError(f"{project} names several servers: {names}" if found else
                                f"no running server for {project}: see list_sessions")
        return self.children[found[0]]

    def tool_stop(self, project: str, force: bool, chat: str | None = None) -> dict:
        child = self._server_named(project)
        if chat is not None:
            reason = self.close_chat(child.path, chat, force)
            if reason:
                raise mcp.ToolError(f"{project}: {reason}")
            return hub.chat_stopping(project, chat)
        by_hand = child.proc is None and child.external_pid
        reason = self.close_path(child.path, force)
        if reason:
            raise mcp.ToolError(f"{project}: {reason}")
        if by_hand:
            return {"project": project, "status": "closed",
                    "note": f"its server was started by hand (pid {by_hand}) and keeps running"}
        return {"project": project, "status": "stopped"}

    def tool_restart_hub(self, service: bool, force: bool) -> dict:
        self.restart_self(service, force)
        return hub.restarting(service)

    def restart_self(self, service: bool, force: bool) -> None:
        """restart_hub, for the hub and `rouseabout mcp`, hub.RESTART_DELAY from now (once the answer, and
        the hub's reply, are out): the hub's server alone, after reading the configuration again, so that
        what changed applies to it (the projects' servers keep running); or, with `service`, everything:
        the supervisor stops every server and exits, and systemd, whose unit restarts rouseabout whenever
        it exits, starts it again with its version and configuration of then. ToolError, and nothing
        happens, when the configuration is invalid; with `service`, also when rouseabout does not run as
        that unit, when what systemd would start fails `config check` (it would not start again), or,
        without `force`, while a started project's sessions work."""
        if self.restart_at is not None and (self.restart_service or not service):
            return  # already on its way
        if not service:
            error = self.reload_config(apply=False)
            if error is not None:
                raise mcp.ToolError(f"the configuration is invalid, nothing was restarted: {error}")
            self.log(f"restart of the hub requested: in {hub.RESTART_DELAY:g}s", self.hub_child.name)
            self.restart_at = self.clock() + hub.RESTART_DELAY
            return
        if not self.in_unit():
            raise mcp.ToolError(NOT_IN_UNIT)
        working = sorted(c.label or c.name for c in self.children.values()
                         if not c.is_hub and c.proc is not None and self.idle_for(c) is None)
        if working and not force:
            raise mcp.ToolError(f"the sessions of {', '.join(working)} are working: wait, or use force (it "
                                "interrupts them)")
        problem = self.restart_check()
        if problem is not None:
            raise mcp.ToolError(f"rouseabout would not start again, nothing was restarted: {problem}")
        self.log(f"restart of rouseabout requested: stopping in {hub.RESTART_DELAY:g}s, then systemd starts it again"
                 + (f" (interrupting {', '.join(working)})" if working else ""))
        self.restart_at, self.restart_service = self.clock() + hub.RESTART_DELAY, True

    def restart_check(self) -> str | None:
        """What would keep rouseabout from starting again as systemd starts it: `config check` of the
        command it runs from (a new version, if one replaced it) with its configuration file; None when
        it passes."""
        config = self.cfg.paths.config_file
        cmd = [*self.own_command(), *(["--config", str(config)] if config.exists() else []), "config", "check"]
        try:
            done = self.run_cmd(cmd, cwd=self.cfg.paths.home, env=self.plain_env(), stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=RESTART_CHECK_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"cannot run {shlex.join(cmd)}: {exc}"
        finally:
            self.heartbeat()
        if done.returncode == 0:
            return None
        lines = f"{done.stderr or ''}\n{done.stdout or ''}".strip().splitlines()
        return f"{shlex.join(cmd)} failed: {lines[0] if lines else f'exit code {done.returncode}'}"

    def tool_restart(self, project: str | None, force: bool) -> dict:
        """restart_session: the server of one started project (`project`, as list_sessions names it), or
        of every one (None). What the hub then waits for: the restarted ones and when it was asked."""
        child = None if project is None else self._server_named(project)
        if child is not None and child.is_hub:
            raise mcp.ToolError(f"{project}: {hub.HUB_NOT_RESTARTED}")
        asked = self.wall()
        targets, skipped = self.restart_started(None if child is None else child.path, force)
        if child is not None and child.path in skipped:
            raise mcp.ToolError(f"{project}: {skipped[child.path]}")
        return {"asked": asked,
                "restarted": [{"project": c.label or c.name, "path": c.path, "environment": c.environment}
                              for c in targets if c.path not in skipped],
                "skipped": [{"project": c.label or c.name, "reason": skipped[c.path]}
                            for c in targets if c.path in skipped]}

    def restart_started(self, path: Path | None, force: bool) -> tuple[list[Child], dict[Path, str]]:
        """What restart_session does, for the hub and for `rouseabout mcp`: read the configuration
        again (so that a change applies), then restart the server of the started project at `path`,
        or of every started project (None); never the hub's. The servers it looked at, and why the
        ones skipped were. ToolError when the configuration is invalid (nothing is restarted)."""
        error = self.reload_config(apply=False)
        if error is not None:
            raise mcp.ToolError(f"the configuration is invalid, nothing was restarted: {error}")
        if path is None:
            targets = [c for c in self.children.values() if not c.is_hub]
        elif path not in self.children or self.children[path].is_hub:
            raise mcp.ToolError(hub.HUB_NOT_RESTARTED if path in self.children else "not started: see list_sessions")
        else:
            targets = [self.children[path]]
        return targets, self.restart_servers(targets, force)

    def restart_servers(self, children: list[Child], force: bool) -> dict[Path, str]:
        """Restart servers, all at once, with their current options; one waiting to start again
        starts now. Not one served by a Remote Control started by hand, nor, without `force`, one
        whose sessions work. Why each skipped one was."""
        skipped: dict[Path, str] = {}
        stopping = []
        for child in children:
            if child.proc is None and child.external_pid is not None:
                skipped[child.path] = (f"served by a Remote Control started by hand (pid {child.external_pid}): "
                                       "restart that one yourself")
            elif not force and child.proc is not None and self.idle_for(child) is None:
                skipped[child.path] = "its sessions are working: wait, or use force (it interrupts them)"
            else:
                self.log("restart requested", child.name)
                if child.proc is not None:
                    stopping.append(child)
                    child.restarts += 1
                child.failures, child.notified = 0, False  # someone acted: tell them if it fails again
                continue
            self.log(f"not restarted: {skipped[child.path]}", child.name, "warning")
        self.stop_children(stopping)
        for child in children:
            if child.path not in skipped:
                child.next_start = self.clock()
        return skipped

    def start_mcp(self) -> None:
        """The hub's MCP server on 127.0.0.1, with a token only the hub server gets. When it cannot
        listen (hub.port taken), mcp_error says why and the hub, which tries again, does not start."""
        if self.mcp is not None:
            return
        token = secrets.token_urlsafe(32)
        try:
            self.mcp = mcp.McpServer(self.cfg.hub.port, token, hub.HubTools(self).tools(),
                                     instructions=hub.CLAUDE_MD, log=self.log)
        except OSError as exc:
            self.mcp_error = f"cannot start the hub's MCP server on 127.0.0.1:{self.cfg.hub.port}: {exc}"
            return
        self.mcp.start()
        self.mcp_error = ""
        self.hub_env = {hub.URL_VAR: self.mcp.url, hub.TOKEN_VAR: token}
        self.log(f"hub MCP server listening on {self.mcp.url}")

    def handle_requests(self) -> bool:
        """Process the CLI's requests (restart, apply, open, close). Returns True for apply."""
        folder = restart_dir(self.cfg.paths.state_file)
        apply = False
        if not private_dir(folder):
            return apply
        for request in sorted(folder.glob("*.json")):  # not the files request() is still writing
            try:
                data = json.loads(request.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            request.unlink(missing_ok=True)  # first: a request that breaks the loop is not read again
            if not isinstance(data, dict):
                data = {}
            age = time.time() - int(request.name.split("-", 1)[0]) / 1e9 if request.name[0].isdigit() else 0.0
            if age > REQUEST_MAX_AGE:  # its command gave up long ago (the supervisor was down)
                self.log(f"dropped a {data.get('action')} request left for {format_duration(age)}", level="warning")
                continue
            action = data.get("action")
            if action == "apply":
                apply = True
            elif action == "open":
                self.open_project(data)
            elif action == "close":
                self.close_project(data)
            elif action == "restart":
                self.restart_project(data)
            elif action == "restart_hub":
                self.restart_hub_request(data)
            else:
                self.log(f"unknown request ignored: {action!r}", level="warning")
            if isinstance(data.get("id"), str):
                self.handled.append(data["id"])
                del self.handled[:-REJECTED_KEPT]
        return apply

    def restart_hub_request(self, data: dict) -> None:
        """restart_hub for `rouseabout mcp`: a rejection of the request when nothing happens."""
        service, force = data.get("service", False), data.get("force", False)
        if not isinstance(service, bool) or not isinstance(force, bool):
            self.reject(data, "malformed request: service or force")
            return
        try:
            self.restart_self(service, force)
        except mcp.ToolError as exc:
            self.reject(data, str(exc))

    def restart_project(self, data: dict) -> None:
        """`rouseabout restart` (any server, the hub included, whatever its sessions do), or, with
        `tool`, restart_session for `rouseabout mcp`: each project skipped is a rejection of the
        request with that project's path."""
        tool, force = data.get("tool", False), data.get("force", False)
        if not isinstance(tool, bool) or not isinstance(force, bool):
            self.reject(data, "malformed request: tool or force")
            return
        everything = data.get("all") is True
        if tool:
            try:
                _targets, skipped = self.restart_started(None if everything else Path(str(data.get("path"))), force)
            except mcp.ToolError as exc:
                self.reject(data, str(exc))
                return
            for path, reason in skipped.items():
                self.reject({**data, "path": str(path)}, reason)
            return
        targets = list(self.children.values()) if everything else \
            [c for c in self.children.values() if str(c.path) == data.get("path")]
        if not targets:
            self.log(f"restart requested for an unknown project: {data.get('path')}", level="warning")
        self.restart_servers(targets, force=True)

    def close_idle(self) -> None:
        """Close the opened servers whose sessions have been idle for idle_stop."""
        limit = self.cfg.supervisor.idle_stop
        if limit is None or self.clock() < self.next_idle_close:
            return
        self.next_idle_close = self.clock() + IDLE_CHECK_EVERY
        marks = self.marks()
        for child in list(self.children.values()):
            if child.is_hub or child.path not in self.opened or child.path in self.kept or child.proc is None:
                continue  # kept open; or run by hand (served manually), which is left to the user
            idle = self.idle_for(child, marks)
            if idle is not None and idle >= limit:
                self.close(child, f"closed after {format_duration(idle)} idle")

    def launch_due(self) -> None:
        """Start the servers that are due. A project only while discovery still finds it eligible, and
        not while a Remote Control started by hand serves its folder (the hub is always rouseabout's)."""
        now = self.clock()
        for child in self.children.values():  # a server started by hand that stopped: rouseabout's turn
            pid = child.external_pid
            if child.proc is None and pid is not None and procscan.cwd_of(pid, self.proc_root) != str(child.path):
                child.external_pid = None
                child.status = "pending"
                child.next_start = now
        due = [c for c in self.children.values() if c.proc is None and c.external_pid is None and now >= c.next_start]
        # Before the discovery: while the disk is away, nothing else is looked at every few seconds
        due = [c for c in due if not (c.mount_wait and self.waits_for_mount(c))]
        if any(not c.is_hub for c in due):
            if self.sync():  # a project may have stopped being eligible since the last discovery
                due = [c for c in self.children.values()
                       if c.proc is None and c.external_pid is None and now >= c.next_start]
            else:  # cannot tell: projects wait for the next discovery
                for child in due:
                    if not child.is_hub:
                        child.next_start = now + self.cfg.discovery.interval
                due = [c for c in due if c.is_hub]
        projects = {c.path for c in due if not c.is_hub}
        external = procscan.find_external_servers(projects, os.getpid(), self.proc_root,
                                                  (OWNER_VAR, self.owner)) if projects else {}
        for child in sorted(due, key=lambda c: str(c.path)):
            if child.path in external:
                self.log(f"already served by a Remote Control started by hand (pid {external[child.path]})",
                         child.name)
                child.external_pid = external[child.path]
                child.status = "served manually"
                continue
            self.start(child)

    def step(self) -> None:
        self.reap()
        apply = self.handle_requests()
        self.run_calls()
        now = self.clock()
        if self.restart_at is not None and now >= self.restart_at:
            self.restart_at = None
            if self.restart_service:
                self.log("stopping for restart_hub: systemd starts rouseabout again")
                self.stopping = True  # the loop ends here, and shutdown() stops every server
                return
            self.restart_servers([self.hub_child], force=True)  # started again below, prepared anew
        if self.reload_requested or apply:
            self.reload_requested = False
            self.next_discovery = now + self.cfg.discovery.interval
            self.reload_config(apply)
        elif now >= self.next_discovery:
            self.next_discovery = now + self.cfg.discovery.interval
            self.sync()
            self.stop_strays()
        self.check_updates()
        self.check_hub_login()
        self.check_mount()
        self.close_idle()
        self.launch_due()
        self.write_state()

    def refresh_memory(self, child: Child, marks, now: float) -> int | None:
        """The memory of a running server, its sessions and all they started (also what left its
        process tree), read at most every MEMORY_EVERY. `marks()` gives Supervisor.marks; `now`
        is the clock of the state it is read for (as for refresh_idle: both fall on the same
        states, which look at /proc once)."""
        pid = child.proc.pid if child.proc else child.external_pid
        if pid is None:
            child.memory = None
        elif now >= child.next_memory:
            child.next_memory = now + MEMORY_EVERY
            also = [p for p, (server, _sid) in marks().items() if server == child.server_id] if child.proc else []
            child.memory = procscan.memory_of(pid, self.proc_root, also)
        return child.memory

    @staticmethod
    def settings_changed(child: Child) -> bool:
        """True when a running server's settings file changed after it started: Claude Code reads it
        once, and then starts no session there until the server is restarted."""
        return child.proc is not None and settings_stamp(child.settings_files) != child.settings_stamp

    def refresh_idle(self, child: Child, marks, now: float, fresh: bool = False) -> float | None:
        """Since when (wall time) a running server's sessions are idle, None while they work; read
        every IDLE_CHECK_EVERY, and now when `fresh`. `marks()` gives Supervisor.marks, `now` the
        clock of the state it is read for."""
        due = now >= child.next_idle_read
        if child.proc is None:
            child.idle_since = None
        elif fresh or due:
            if due:
                child.next_idle_read = now + IDLE_CHECK_EVERY
            idle = self.idle_for(child, marks())
            child.idle_since = None if idle is None else self.wall() - idle
        if child.idle_since is None:
            return None
        # Asked for again since the last reading: idle since then at the earliest.
        return max(child.idle_since, self.opened.get(child.path, 0.0))

    def snapshot(self, fresh_idle: bool = False) -> dict:
        """The state file's content; `fresh_idle` reads every server's idle time now."""
        now_mono, now_wall = self.clock(), self.wall()
        names = labels(list(self.children))
        found: list[dict] = []

        def marks():  # read once, and only when a memory or idle reading is due
            if not found:
                found.append(self.marks())
            return found[0]

        return {
            "pid": os.getpid(),
            "updated_at": now_wall,
            "config_file": str(self.cfg.paths.config_file),
            "idle_stop": self.cfg.supervisor.idle_stop,
            "rejected": self.rejected,
            "handled": self.handled,
            "claude": ({"path": self.claude_found.path, "version": self.claude_found.version}
                       if self.claude_found else {"error": self.claude_error} if self.claude_error else None),
            "projects": [
                {
                    "name": c.name,
                    "label": c.label or names[c.path],
                    "path": str(c.path),
                    "hub": c.is_hub,
                    "opened_at": self.opened.get(c.path),
                    "keep_open": c.path in self.kept,
                    "pid": c.proc.pid if c.proc else c.external_pid,
                    "environment": c.environment,
                    "status": c.status,
                    "chats": self.chats_of(c),
                    "since": now_wall - (now_mono - c.started_at) if c.proc else None,
                    "restarts": c.restarts,
                    "last_error": c.last_error,
                    "last_error_at": c.last_error_at,
                    "options": c.options.as_dict(),
                    "restart_pending": c.proc is not None and c.running_options != c.options,
                    "settings_changed": self.settings_changed(c),
                    "claude_version": c.claude.version if c.proc and c.claude else None,
                    "outdated": c.proc is not None and c.outdated,
                    "memory": self.refresh_memory(c, marks, now_mono),
                    "idle_since": self.refresh_idle(c, marks, now_mono, fresh_idle),
                }
                for c in sorted(self.children.values(), key=lambda c: str(c.path))
            ],
        }

    def write_state(self) -> None:
        state = self.snapshot()
        path = self.cfg.paths.state_file
        private_dir(path.parent, create=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp.replace(path)

    def shutdown(self) -> None:
        self.phase = "stopping"
        if self.mcp is not None:
            self.mcp.stop()
            self.mcp = None
        self.run_calls()  # answer what is queued: the servers are still there
        self.stop_children(list(self.children.values()))
        self.stop_strays()  # nothing started by a server outlives the supervisor
        self.cfg.paths.state_file.unlink(missing_ok=True)

    def pause(self, tick: float) -> None:
        """Wait for the next tick, or less when a CLI request (a signal) or an MCP call arrives."""
        select.select([self.wake_r], [], [], tick)
        with contextlib.suppress(BlockingIOError):
            os.read(self.wake_r, 1 << 16)  # all of it (what a pipe holds); more only wakes the next pause

    def run(self, tick: float = 1.0, sleep=None) -> None:
        sleep = sleep or self.pause
        self.main_thread = threading.get_ident()
        # The handlers only set flags: a lock taken in a handler could be the one the loop holds.
        # The wake-up comes from the C-level handler, which writes to the pipe the loop sleeps on.
        signal.signal(signal.SIGTERM, self._on_stop)
        signal.signal(signal.SIGINT, self._on_stop)
        signal.signal(signal.SIGHUP, self._on_reload)
        signal.signal(signal.SIGUSR1, lambda *_: None)  # CLI requests: only the wake-up
        private_dir(self.cfg.paths.state_file.parent, create=True)  # fail before starting any server
        private_dir(self.cfg.paths.data_dir, create=True)
        self.lock_fd = acquire_lock(self.cfg.paths.state_file.parent)
        try:  # a supervisor with another runtime folder would run the same projects and chats
            self.data_lock = acquire_lock(self.cfg.paths.data_dir)
        except AlreadyRunning:
            os.close(self.lock_fd)
            self.lock_fd = None
            raise
        wakeup_fd = signal.set_wakeup_fd(self.wake_w, warn_on_full_buffer=False)  # put back when it stops
        self.log(f"supervisor started (pid {os.getpid()}, config {self.cfg.paths.config_file})")
        try:
            self.stop_strays()  # left by a supervisor that died without stopping its servers
            self.keep_state()
            self.start_mcp()
            # Ready once requests can be taken: the hub's start, which waits for claude, comes after.
            self.write_state()
            notify("READY=1", self.env)
            self.phase = "running"
            while not self.stopping:
                self.step()
                notify("WATCHDOG=1", self.env)
                sleep(tick)
        finally:
            self.shutdown()
            os.close(self.data_lock)
            os.close(self.lock_fd)
            self.data_lock = self.lock_fd = None
            signal.set_wakeup_fd(wakeup_fd)
            self.log("supervisor stopped")

    def _on_stop(self, *_):
        self.stopping = True

    def _on_reload(self, *_):
        self.reload_requested = True


def projects_listing(candidates: list, serving: dict[Path, bool]) -> dict:
    """What list_projects returns. `serving`: the folders a running server serves, True for a
    Remote Control started by hand. Of the folders that cannot be started, only the ones the
    user can do something about are named (the untrusted ones): the rest (folders that are gone,
    that the configuration leaves out, the home folder) is not for a chat (`rouseabout list`)."""
    projects, blocked = [], []
    for c in candidates:
        if c.eligible:
            entry = {"name": c.label, "path": str(c.path), "state": c.state, "running": c.path in serving}
            if serving.get(c.path):
                entry["started_by_hand"] = True
            projects.append(entry)
        elif c.reason.startswith(UNTRUSTED):
            blocked.append({"name": c.label, "path": str(c.path), "reason": "not trusted yet: ask the user to run "
                            f"`rouseabout trust {shlex.quote(str(c.path))}` in a terminal on this machine"})
    return {"projects": projects, "cannot_start": blocked}


def state_mode(project: dict) -> str | None:
    """The permission mode of a project of a state (Supervisor.snapshot, or the state file); None
    when a Remote Control started by hand serves it, or when the state does not say."""
    options = project.get("options")
    if project.get("status") == "served manually" or not isinstance(options, dict):
        return None
    mode = options.get("permission_mode")
    return mode_name(mode) if isinstance(mode, str) else None


def sessions_listing(state: dict, now: float) -> dict:
    """What list_sessions returns, from a state (Supervisor.snapshot, or the state file) at wall time `now`."""
    idle_stop = state.get("idle_stop")
    sessions = []
    for p in state.get("projects") or []:
        if not isinstance(p, dict):
            continue
        since = p.get("since")
        by_hand = p.get("status") == "served manually" and p.get("pid") is not None
        known = "idle_since" in p  # a supervisor before 0.10.0 does not say
        idle_since = p.get("idle_since") if since is not None else None
        idle = None if idle_since is None else max(now - idle_since, 0.0)
        entry = {"name": p.get("label") or p.get("name"), "path": p.get("path"),
                 "state": "hub" if p.get("hub") else "open", "environment": p.get("environment"),
                 "status": p.get("status"), "pid": p.get("pid"),
                 "up_seconds": round(now - since) if since is not None else None,
                 "memory_mib": p["memory"] // 2**20 if p.get("memory") else None,
                 "idle_seconds": None if idle is None else round(idle),
                 "working": since is not None and idle_since is None if known else None,
                 # the Claude Code it runs: an older one until it restarts after an update
                 "claude_version": p.get("claude_version") or None,
                 "outdated": bool(p.get("outdated"))}
        if by_hand:
            entry["started_by_hand"] = True
        if isinstance(p.get("chats"), list):  # a project that runs chats, not a server
            entry["chats"] = [{k: c.get(k) for k in ("name", "connected", "working")} for c in p["chats"]]
        if not p.get("hub"):
            entry["permission_mode"] = state_mode(p)
        if p.get("opened_at") is not None and not p.get("hub"):
            entry["keep_open"] = p.get("keep_open") is True  # never closed for being idle, nor to make room
            if idle_stop is not None and not entry["keep_open"]:
                entry["closes_in_seconds"] = None if idle is None else max(round(idle_stop - idle), 0)
        sessions.append(entry)
    return {"claude": state.get("claude"), "sessions": sessions}


def request(state_file: Path, payload: dict) -> str:
    """Queue a request for the running supervisor (read by handle_requests); returns its id."""
    folder = restart_dir(state_file)
    private_dir(state_file.parent)
    private_dir(folder, create=True)
    key = payload.get("path") or payload.get("action") or "all"
    # Readable, but short: a file name has at most 255 bytes, a project path can be longer.
    stem = f"{time.time_ns()}-{secrets.token_hex(4)}-{encode_project_path(str(key))[-80:]}"
    partial = folder / f"{stem}.tmp"  # the supervisor only reads *.json: it never sees half a request
    partial.write_text(json.dumps({**payload, "id": stem}), encoding="utf-8")
    partial.replace(folder / f"{stem}.json")
    return stem
