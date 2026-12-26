# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""Configuration: schema, validation, defaults and paths."""

from __future__ import annotations

import json
import os
import re
import stat
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from importlib import resources
from pathlib import Path
from typing import Any

from rouseabout.units import parse_duration, parse_size

PERMISSION_MODES = ("default", "acceptEdits", "auto", "dontAsk", "plan", "bypassPermissions")
# The only flags extra_args may hold without allow_bypass = true (from `claude remote-control --help`): none of
# them changes permissions or what sessions load. Others, such as --permission-mode or --settings (whose file
# can set the mode too), would skip the checks made on the matching keys; an allow-list also covers new flags.
SAFE_EXTRA_FLAGS = ("--verbose", "-v", "--debug", "-d", "--debug-file", "--remote-control-session-name-prefix",
                    "--create-session-in-dir", "--no-create-session-in-dir")
SPAWN_MODES = ("same-dir", "worktree")
# How a project runs: interactive chats (`claude --remote-control`), or a `claude remote-control` server.
LAUNCH_MODES = ("chat", "server")
CHROME_MODES = ("", "on", "off")
LOG_FORMATS = ("text", "json")
UPDATE_MODES = ("idle", "off")
TEMPLATE_FIELDS = {"name": "demo", "parent": "projects", "host": "localhost"}
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
HIDDEN = "<hidden>"  # what JSON output and the state file show instead of env values
# Variables that [defaults].env may not set: rouseabout's own marks and the hub's MCP access
# (ROUSEABOUT_*), and systemd's notification socket, which the supervisor alone may use.
RESERVED_ENV_PREFIX = "ROUSEABOUT_"
RESERVED_ENV = ("NOTIFY_SOCKET", "WATCHDOG_PID", "WATCHDOG_USEC")
# Where Claude Code keeps its configuration when it is not ~/.claude.json and ~/.claude/.
CONFIG_DIR_VAR = "CLAUDE_CONFIG_DIR"
# What the bootloader of PyInstaller sets in the process of the standalone executable, for itself:
# _PYI_* (_PYI_ARCHIVE_FILE, _PYI_APPLICATION_HOME_DIR...), and _MEIPASS2 before PyInstaller 6.
BOOTLOADER_PREFIX, BOOTLOADER_VARS = "_PYI_", ("_MEIPASS2",)


class ConfigError(ValueError):
    """The configuration file is invalid."""


class UnsafeStateDir(OSError):
    """The state folder could be controlled by another user."""


def without_bootloader(env: Mapping[str, str]) -> dict[str, str]:
    """`env` without the variables of PyInstaller's bootloader: rouseabout's own environment, as what it
    starts gets it. With them, the standalone executable started from that process (a server's session
    running `rouseabout`, the `config check` of restart_hub) takes itself for the running one and runs
    the code that one unpacked: the version before an update, not the file on disk."""
    return {k: v for k, v in env.items() if not k.startswith(BOOTLOADER_PREFIX) and k not in BOOTLOADER_VARS}


@dataclass(frozen=True)
class ServerOptions:
    """Options of one project's server: a host of chats, or `claude remote-control` (see launch)."""

    launch: str = "chat"
    permission_mode: str = ""
    spawn: str = "same-dir"
    capacity: int = 32
    settings: str = ""
    chrome: str = ""
    name_template: str = "{name}"
    extra_args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    allow_bypass: bool = False
    create_session: bool = True
    memory_dir: str = ""  # a template of the folder of Claude Code's auto memory ("" = Claude Code's own)
    # The disk memory_dir is on: projects wait until it is mounted ("" = no check). Read by rouseabout alone:
    # a running server does not have to restart when it changes.
    memory_mount: str = field(default="", compare=False)

    def as_dict(self) -> dict[str, Any]:
        data = {f.name: getattr(self, f.name) for f in fields(self)}
        data["extra_args"] = list(self.extra_args)
        # env values may be secrets: `config show`, `list --json`, `status --json` and state.json get the names only.
        data["env"] = {name: HIDDEN for name, _ in self.env}
        return data


@dataclass
class HubOptions:
    port: int = 0  # MCP port on 127.0.0.1 (0 = any free port)
    name: str = "hub"  # the master's environment name in the Claude apps
    # Mode of a project started through the MCP tools (the hub, `rouseabout mcp`) without one asked
    # for ("" = [defaults].permission_mode).
    permission_mode: str = "bypassPermissions"


@dataclass
class Discovery:
    roots: list[Path] = field(default_factory=list)
    depth: int = 0  # 0 = any depth
    min_depth: int = 0  # shallowest level below a root that counts (0 = the root itself)
    project_marker: str = ""  # only folders holding this entry count ("" = any folder)
    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    interval: float = 60.0
    max_servers: int = 0


@dataclass
class SupervisorOptions:
    backoff_base: float = 5.0
    backoff_max: float = 300.0
    healthy_after: float = 600.0
    stop_timeout: float = 10.0
    min_free_memory: int = 0
    on_failure: str = ""
    on_failure_after: int = 3
    claude_bin: str = "claude"
    log_format: str = "text"
    restart_on_update: str = "idle"
    idle_after: float = 1800.0
    idle_stop: float | None = 14400.0  # close a started project idle this long (None = never)


@dataclass
class Paths:
    home: Path
    config_file: Path
    claude_json: Path
    transcripts_root: Path
    state_file: Path
    data_dir: Path  # owned by rouseabout: the hub folder and the master's Claude configuration

    @property
    def hub_dir(self) -> Path:
        """The master's working folder, read-only, rewritten at every start."""
        return self.data_dir / "hub"

    @property
    def hub_config_dir(self) -> Path:
        """The master's own CLAUDE_CONFIG_DIR: its login, its trust of the hub folder, nothing of the user's."""
        return self.data_dir / "claude"

    @property
    def hub_chats(self) -> Path:
        """The hub's chat (launch = "chat"), kept across reboots: always the same one in the Claude app."""
        return self.data_dir / "hub-chats.json"

    @property
    def chats_dir(self) -> Path:
        """The chats of each project (launch = "chat"), kept across reboots: they end only on request."""
        return self.data_dir / "chats"

    @property
    def open_file(self) -> Path:
        """The started projects, kept across reboots."""
        return self.data_dir / "open.json"

    @property
    def setup_dir(self) -> Path:
        """An empty folder of rouseabout's own, where `login` has the person enable Remote Control
        in their own Claude configuration (whatever projects they have)."""
        return self.data_dir / "setup"

    @property
    def hub_settings(self) -> Path:
        """The master's settings file (--settings), in the state folder, outside the hub folder."""
        return self.state_file.parent / "hub-settings.json"


@dataclass
class Config:
    paths: Paths
    discovery: Discovery
    defaults: ServerOptions
    supervisor: SupervisorOptions
    hub: HubOptions = field(default_factory=HubOptions)

    def hub_options(self, launch: str = "") -> ServerOptions:
        """Fixed by rouseabout (hub sessions may only use the supervisor's MCP tools), but for `launch`
        (unless given), `capacity` and `create_session`, which change no right and follow [defaults].
        A chat has tools that the hub's probe, a print-mode session, does not see: only Read is left."""
        launch = launch or self.defaults.launch
        return ServerOptions(launch=launch, permission_mode="dontAsk", spawn="same-dir",
                             capacity=self.defaults.capacity, settings=str(self.paths.hub_settings), chrome="off",
                             name_template=self.hub.name, create_session=self.defaults.create_session,
                             extra_args=("--tools=Read",) if launch == "chat" else ())

    def person_env(self, env: dict[str, str]) -> dict[str, str]:
        """The environment of the person's own Claude Code (trust, login, projects' servers): the
        configuration that discovery reads, whatever CLAUDE_CONFIG_DIR the calling shell has."""
        own = {k: v for k, v in env.items() if k != CONFIG_DIR_VAR}
        own.update((k, v) for k, v in self.defaults.env if k == CONFIG_DIR_VAR)
        return own

    def as_dict(self) -> dict[str, Any]:
        d = self.discovery
        s = self.supervisor
        return {
            "config_file": str(self.paths.config_file),
            "discovery": {
                "roots": [str(r) for r in d.roots], "depth": d.depth, "min_depth": d.min_depth,
                "project_marker": d.project_marker, "allow": d.allow, "deny": d.deny,
                "interval": d.interval, "max_servers": d.max_servers,
            },
            "defaults": self.defaults.as_dict(),
            "supervisor": {f.name: getattr(s, f.name) for f in fields(s)},
            "hub": {"port": self.hub.port, "name": self.hub.name, "permission_mode": self.hub.permission_mode,
                    "folder": str(self.paths.hub_dir),
                    "claude_config_dir": str(self.paths.hub_config_dir)},
        }


# -- paths -------------------------------------------------------------------
def default_config_path(env: dict[str, str]) -> Path:
    base = env.get("XDG_CONFIG_HOME") or str(Path(env["HOME"]) / ".config")
    return Path(base) / "rouseabout" / "config.toml"


def default_data_dir(env: dict[str, str]) -> Path:
    """The hub's folder, its own Claude configuration and login: kept across reboots and reinstalls."""
    base = env.get("XDG_STATE_HOME") or str(Path(env["HOME"]) / ".local" / "state")
    return Path(base) / "rouseabout"


RUN_USER = Path("/run/user")  # systemd keeps each user's runtime folder there, as <uid>


def default_state_file(env: dict[str, str], run_user: Path = RUN_USER) -> Path:
    runtime = env.get("XDG_RUNTIME_DIR")
    if not runtime:
        # Not every program passes the variable on (MCP clients start their servers with a handful
        # of variables): systemd's folder for this user is where the service keeps its state.
        own = run_user / str(os.getuid())
        try:
            st = os.lstat(own)
        except OSError:
            st = None
        if st is not None and stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid():
            runtime = str(own)
    if runtime:
        return Path(runtime) / "rouseabout" / "state.json"
    # One level only under /tmp: a parent folder owned by someone else could swap ours.
    return Path(f"/tmp/rouseabout-{os.getuid()}") / "state.json"


def private_dir(folder: Path, create: bool = False) -> bool:
    """True when `folder` exists as a real folder owned by this user, closed to others.

    The state folder holds the supervisor pid and its request queue: a folder another
    user controls could redirect writes through symlinks or make the CLI signal any pid.
    """
    if create:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        info = os.lstat(folder)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise UnsafeStateDir(f"{folder} is not a folder owned by you: refusing to use it")
    if info.st_mode & 0o077:
        os.chmod(folder, 0o700)
    return True


def write_private(path: Path, text: str, durable: bool = False) -> None:
    """Atomic write, mode 0600. `durable`: a power cut leaves the old text or this one, never an empty file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        if durable:
            f.flush()
            os.fsync(f.fileno())
    tmp.replace(path)


def expand(value: str, home: Path) -> Path:
    if value == "~" or value.startswith("~/"):
        return home / value[2:] if value != "~" else home
    path = Path(value)
    if not path.is_absolute():
        raise ConfigError(f"path {value!r} must be absolute or start with ~/")
    return path


def example_config() -> str:
    """The example configuration, as `config init` writes it: the person's file, without the source's license header."""
    text = resources.files("rouseabout").joinpath("config.example.toml").read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    while lines and (lines[0].startswith("# Copyright (c)") or lines[0].startswith("# SPDX-License-Identifier")):
        lines.pop(0)
    return "".join(lines)


# -- validation helpers ------------------------------------------------------
class _Table:
    """Reads keys from a TOML table, reporting errors with their full path."""

    def __init__(self, data: Any, where: str):
        if not isinstance(data, dict):
            raise ConfigError(f"{where} must be a table")
        self.data = dict(data)
        self.where = where

    def err(self, key: str, message: str) -> ConfigError:
        return ConfigError(f"{self.where}.{key}: {message}")

    def get(self, key: str, check, default=None):
        if key not in self.data:
            return default
        value = self.data.pop(key)
        try:
            return check(value)
        except (ValueError, TypeError) as exc:
            raise self.err(key, str(exc)) from None

    def done(self) -> None:
        if self.data:
            raise ConfigError(f"{self.where}: unknown key(s): {', '.join(sorted(self.data))}")


def _bool(v):
    if not isinstance(v, bool):
        raise TypeError("must be true or false")
    return v


def _int(minimum):
    def check(v):
        if isinstance(v, bool) or not isinstance(v, int) or v < minimum:
            raise TypeError(f"must be an integer >= {minimum}")
        return v
    return check


def _str(v):
    if not isinstance(v, str):
        raise TypeError("must be a string")
    return v


def _choice(options):
    def check(v):
        if v not in options:
            raise ValueError(f"must be one of {', '.join(repr(o) for o in options)}")
        return v
    return check


def _str_list(v):
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise TypeError("must be a list of strings")
    return list(v)


def _env_table(home: Path):
    def check(v):
        if not isinstance(v, dict) or not all(isinstance(x, str) for x in v.values()):
            raise TypeError("must be a table of string values")
        bad = [k for k in v if not ENV_NAME.match(k)]
        if bad:
            raise ValueError(f"invalid variable name(s): {', '.join(bad)}")
        reserved = [k for k in v if k.startswith(RESERVED_ENV_PREFIX) or k in RESERVED_ENV]
        if reserved:
            raise ValueError(f"reserved for rouseabout and systemd: {', '.join(sorted(reserved))}")
        if CONFIG_DIR_VAR in v:  # discovery and idle checks must read the configuration the servers use
            v = {**v, CONFIG_DIR_VAR: str(_abs_path(v[CONFIG_DIR_VAR], home))}
        return tuple(sorted(v.items()))
    return check


def _abs_path(v: str, home: Path) -> Path:
    try:
        return expand(v, home)
    except ConfigError as exc:
        raise ValueError(str(exc)) from None


def _settings(home: Path):
    def check(v):
        _str(v)  # relative, it would name a file in each project, and the supervisor could not watch it
        return str(_abs_path(v, home)) if v else ""
    return check


def _memory_dir(home: Path):
    def check(v):
        _template(v)  # relative, it would name a folder in each project
        return str(_abs_path(v, home)) if v else ""
    return check


def _claude_bin(v):
    _str(v)
    if not v or ("/" in v and not v.startswith(("/", "~/"))):
        raise ValueError("must be a command name (claude) or an absolute path (/... or ~/...): a relative "
                         "path would depend on the folder it is run from")
    return v


def _template(v):
    _str(v)
    try:
        v.format(**TEMPLATE_FIELDS)
    except (KeyError, IndexError, ValueError, AttributeError) as exc:
        raise ValueError(f"invalid template (fields: {{name}}, {{parent}}, {{host}}): {exc}") from None
    return v


def _size(v):
    size = parse_size(v)
    if size < 0:
        raise ValueError("must not be negative")
    return size


def _min_duration(minimum):
    def check(v):
        seconds = parse_duration(v)
        if seconds < minimum:
            raise ValueError(f"must be at least {minimum:g}s")
        return seconds
    return check


def _port(v):
    _int(0)(v)
    if v > 65535:
        raise ValueError("must be a port number (0-65535, 0 = any free port)")
    return v


def _hub_name(v):
    _template(v)
    if not v.format(**TEMPLATE_FIELDS).strip():
        raise ValueError("must not be empty")
    return v


def _mode(v):
    return v if v == "" else _choice(PERMISSION_MODES)(v)


def _marker(v):
    _str(v)
    if "/" in v or v in (".", ".."):
        raise ValueError("must be a single file or folder name")
    return v


def _server_options(table: _Table, home: Path) -> dict[str, Any]:
    out: dict[str, Any] = {}
    specs = {
        "launch": _choice(LAUNCH_MODES),
        "permission_mode": _mode,
        "spawn": _choice(SPAWN_MODES),
        "capacity": _int(1),
        "settings": _settings(home),
        "chrome": _choice(CHROME_MODES),
        "name_template": _template,
        "extra_args": lambda v: tuple(_str_list(v)),
        "env": _env_table(home),
        "allow_bypass": _bool,
        "create_session": _bool,
        "memory_dir": _memory_dir(home),
        "memory_mount": _settings(home),
    }
    for key, check in specs.items():
        if key in table.data:
            out[key] = table.get(key, check)
    return out


def _check_bypass(options: ServerOptions, where: str) -> None:
    if options.allow_bypass:
        return
    if options.permission_mode == "bypassPermissions":
        raise ConfigError(f"{where}: permission_mode = \"bypassPermissions\" also needs allow_bypass = true")
    # extra_args reach the command as they are: without this, they could set the mode past the check above.
    for arg in options.extra_args:
        flag = arg.split("=", 1)[0]
        if arg.startswith("-") and flag not in SAFE_EXTRA_FLAGS:
            raise ConfigError(f"{where}.extra_args: {flag} needs allow_bypass = true (use the matching key, such "
                              f"as permission_mode or settings; allowed without it: {', '.join(SAFE_EXTRA_FLAGS)})")


# -- loading -----------------------------------------------------------------
def load_config(path: Path | None, env: dict[str, str], required: bool = False) -> Config:
    """The configuration in `path` (default: the usual place). A missing file means the defaults,
    unless `required` (a file named on the command line)."""
    home = Path(env["HOME"])
    config_file = path or default_config_path(env)
    paths = Paths(
        home=home,
        config_file=config_file,
        claude_json=home / ".claude.json",
        transcripts_root=home / ".claude" / "projects",
        state_file=default_state_file(env),
        data_dir=default_data_dir(env),
    )
    data: dict[str, Any] = {}
    try:
        data = tomllib.loads(config_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if required:
            raise ConfigError(f"{config_file} not found") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{config_file}: {exc}") from None
    return parse_config(data, paths)


def parse_config(data: dict[str, Any], paths: Paths) -> Config:
    home = paths.home
    root = _Table(data, "config")

    d = _Table(root.get("discovery", lambda v: v, {}), "discovery")
    discovery = Discovery(
        roots=[expand(r, home) for r in d.get("roots", _str_list, ["~"])],
        depth=d.get("depth", _int(0), 0),
        min_depth=d.get("min_depth", _int(0), 0),
        project_marker=d.get("project_marker", _marker, ""),
        allow=d.get("allow", _str_list, []),
        deny=d.get("deny", _str_list, []),
        interval=d.get("interval", _min_duration(5), 60.0),
        max_servers=d.get("max_servers", _int(0), 0),
    )
    d.done()
    if discovery.depth and discovery.min_depth > discovery.depth:
        raise ConfigError("discovery.min_depth must not exceed discovery.depth")

    t = _Table(root.get("defaults", lambda v: v, {}), "defaults")
    defaults = ServerOptions(**_server_options(t, home))
    t.done()
    _check_bypass(defaults, "defaults")
    if defaults.memory_mount and not defaults.memory_dir:
        raise ConfigError("defaults.memory_mount: only with memory_dir, whose disk it is")
    if defaults.memory_mount and not Path(os.path.normpath(defaults.memory_dir)).is_relative_to(
            os.path.normpath(defaults.memory_mount)):
        raise ConfigError("defaults.memory_mount: must be the folder where the disk that holds memory_dir is mounted")
    claude_dir = dict(defaults.env).get(CONFIG_DIR_VAR)
    if claude_dir:  # the configuration the projects' servers use: trust, transcripts, Remote Control
        paths.claude_json = Path(claude_dir) / ".claude.json"
        paths.transcripts_root = Path(claude_dir) / "projects"

    s = _Table(root.get("supervisor", lambda v: v, {}), "supervisor")
    backoff = _Table(s.get("restart_backoff", lambda v: v, {}), "supervisor.restart_backoff")
    supervisor = SupervisorOptions(
        backoff_base=backoff.get("base", _min_duration(1), 5.0),
        backoff_max=backoff.get("max", _min_duration(1), 300.0),
        healthy_after=backoff.get("healthy_after", _min_duration(1), 600.0),
        stop_timeout=s.get("stop_timeout", _min_duration(1), 10.0),
        min_free_memory=s.get("min_free_memory", _size, 0),
        on_failure=s.get("on_failure", _str, ""),
        on_failure_after=s.get("on_failure_after", _int(1), 3),
        claude_bin=s.get("claude_bin", _claude_bin, "claude"),
        log_format=s.get("log_format", _choice(LOG_FORMATS), "text"),
        restart_on_update=s.get("restart_on_update", _choice(UPDATE_MODES), "idle"),
        idle_after=s.get("idle_after", _min_duration(60), 1800.0),
        idle_stop=s.get("idle_stop", lambda v: None if v == "" else _min_duration(60)(v), 14400.0),
    )
    backoff.done()
    s.done()
    if supervisor.backoff_max < supervisor.backoff_base:
        raise ConfigError("supervisor.restart_backoff: max must be >= base")

    h = _Table(root.get("hub", lambda v: v, {}), "hub")
    hub = HubOptions(port=h.get("port", _port, 0), name=h.get("name", _hub_name, "hub"),
                     permission_mode=h.get("permission_mode", _mode, "bypassPermissions"))
    h.done()
    root.done()
    return Config(paths, discovery, defaults, supervisor, hub)


def dumps_json(cfg: Config) -> str:
    return json.dumps(cfg.as_dict(), indent=2)
