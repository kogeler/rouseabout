# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
import json
import os
import re
from pathlib import Path

import pytest

from rouseabout import units
from rouseabout.config import (
    ConfigError,
    ServerOptions,
    default_config_path,
    default_state_file,
    dumps_json,
    example_config,
    expand,
    load_config,
    without_bootloader,
)


def test_without_bootloader():
    """What PyInstaller's bootloader sets for the standalone executable's own process stays there."""
    env = {"PATH": "/bin", "_PYI_ARCHIVE_FILE": "/x/rouseabout", "_PYI_APPLICATION_HOME_DIR": "/tmp/_MEIx",
           "_PYI_PARENT_PROCESS_LEVEL": "1", "_MEIPASS2": "/tmp/_MEIy", "MY_PYI_": "kept", "_PYI": "kept"}
    assert without_bootloader(env) == {"PATH": "/bin", "MY_PYI_": "kept", "_PYI": "kept"}
    assert "_PYI_ARCHIVE_FILE" in env  # a copy: what it was given is left as it is


# -- units -------------------------------------------------------------------
@pytest.mark.parametrize("value, seconds", [(90, 90.0), (1.5, 1.5), ("90s", 90), ("5m", 300), ("1.5h", 5400),
                                            ("30d", 2592000), ("1w", 604800), ("250ms", 0.25), (" 2 M ", 120)])
def test_parse_duration(value, seconds):
    assert units.parse_duration(value) == seconds


@pytest.mark.parametrize("value", [True, "5", "5x", "", None, [1], float("nan"), float("inf"), "9" * 400 + "s"])
def test_parse_duration_rejects(value):
    with pytest.raises((ValueError, TypeError)):
        units.parse_duration(value)


@pytest.mark.parametrize("value, size", [(0, 0), (512, 512), ("1GiB", 2**30), ("512MiB", 2**29),
                                         ("2G", 2 * 10**9), ("10kb", 10000), ("7", 7)])
def test_parse_size(value, size):
    assert units.parse_size(value) == size


@pytest.mark.parametrize("value", [False, "1 parsec", 1.5, None])
def test_parse_size_rejects(value):
    with pytest.raises((ValueError, TypeError)):
        units.parse_size(value)


@pytest.mark.parametrize("seconds, text", [(42, "42s"), (125, "2m 5s"), (3700, "1h 1m"), (90000, "1d 1h")])
def test_format_duration(seconds, text):
    assert units.format_duration(seconds) == text


# -- paths ---------------------------------------------------------------------
def test_default_paths(home, tmp_path):
    env = {"HOME": str(home)}
    assert default_config_path(env) == home / ".config" / "rouseabout" / "config.toml"
    assert default_state_file(env).name == "state.json"
    assert default_config_path({"HOME": "/h", "XDG_CONFIG_HOME": "/x"}) == Path("/x/rouseabout/config.toml")
    assert default_state_file({"XDG_RUNTIME_DIR": "/run/u"}) == Path("/run/u/rouseabout/state.json")
    # Without the variable (an MCP client passes few on): systemd's folder of this user when there is
    # one, where the service keeps its state; else a folder of its own under /tmp.
    fallback = Path(f"/tmp/rouseabout-{os.getuid()}/state.json")
    run_user = tmp_path / "run-user"
    assert default_state_file({"XDG_RUNTIME_DIR": ""}, run_user) == fallback
    own = run_user / str(os.getuid())
    own.parent.mkdir()
    own.write_text("")  # not a folder
    assert default_state_file({}, run_user) == fallback
    own.unlink()
    own.symlink_to(tmp_path)  # nor a link to one
    assert default_state_file({}, run_user) == fallback
    own.unlink()
    own.mkdir()
    assert default_state_file({}, run_user) == own / "rouseabout" / "state.json"
    assert default_state_file({"XDG_RUNTIME_DIR": "/run/u"}, run_user) == Path("/run/u/rouseabout/state.json")


def test_private_dir(tmp_path, monkeypatch):
    from rouseabout.config import UnsafeStateDir, private_dir
    folder = tmp_path / "run" / "state"
    assert private_dir(folder) is False and not folder.exists()
    assert private_dir(folder, create=True) is True
    assert oct(folder.stat().st_mode & 0o777) == "0o700"
    folder.chmod(0o777)  # ours but open: closed again
    assert private_dir(folder) is True and oct(folder.stat().st_mode & 0o777) == "0o700"
    link = tmp_path / "link"
    link.symlink_to(folder)
    plain = tmp_path / "file"
    plain.write_text("")
    for bad in (link, plain):
        with pytest.raises(UnsafeStateDir):
            private_dir(bad)
    monkeypatch.setattr(os, "getuid", lambda: 12345)  # owned by someone else
    with pytest.raises(UnsafeStateDir, match="not a folder owned by you"):
        private_dir(folder, create=True)


def test_expand(home):
    assert expand("~", home) == home
    assert expand("~/a", home) == home / "a"
    assert expand("/abs", home) == Path("/abs")
    with pytest.raises(ConfigError, match="must be absolute"):
        expand("relative", home)


# -- loading -------------------------------------------------------------------
def test_defaults_without_file(env, home):
    cfg = load_config(None, env)
    assert cfg.discovery.roots == [home] and cfg.discovery.depth == 0
    assert cfg.defaults == ServerOptions() and cfg.supervisor.claude_bin == "claude"
    assert cfg.paths.hub_dir == Path(env["XDG_STATE_HOME"]) / "rouseabout" / "hub"
    plain = load_config(None, {k: v for k, v in env.items() if k != "XDG_STATE_HOME"})
    assert plain.paths.hub_config_dir == home / ".local" / "state" / "rouseabout" / "claude"
    assert cfg.paths.hub_settings == cfg.paths.state_file.parent / "hub-settings.json"
    assert cfg.paths.claude_json == home / ".claude.json"


def test_example_config_matches_defaults(load):
    cfg = load(example_config())
    assert cfg.defaults == ServerOptions()
    assert cfg.hub.port == 0 and cfg.hub.name == "hub" and cfg.supervisor.min_free_memory == 0


def test_full_config(load, home):
    cfg = load("""
[discovery]
roots = ["~/projects", "/srv/code"]
depth = 2
min_depth = 1
project_marker = ".git"
allow = ["a*"]
deny = ["*-old"]
interval = "2m"
max_servers = 4

[defaults]
permission_mode = "acceptEdits"
spawn = "worktree"
capacity = 4
settings = "~/rc.json"
chrome = "off"
name_template = "{host}-{name}"
extra_args = ["--verbose"]
env = { B = "2", A = "1" }
create_session = false
memory_dir = "~/memory/{parent}-{name}"
memory_mount = "~/memory"

[hub]
port = 4567
name = "{host}-hub"
permission_mode = "plan"

[supervisor]
restart_backoff = { base = "1s", max = "1m", healthy_after = "5m" }
stop_timeout = "3s"
min_free_memory = "1GiB"
on_failure = "notify {name}"
on_failure_after = 2
claude_bin = "/opt/claude"
idle_after = "10m"
idle_stop = "2h"
log_format = "json"
""")
    d = cfg.discovery
    assert d.roots == [home / "projects", Path("/srv/code")] and d.depth == 2
    assert (d.min_depth, d.project_marker) == (1, ".git")
    assert (cfg.hub.port, cfg.hub.name, cfg.hub.permission_mode) == (4567, "{host}-hub", "plan")
    assert load("").hub.permission_mode == "bypassPermissions"  # full access, without allow_bypass
    assert load('[hub]\npermission_mode = ""\n').hub.permission_mode == ""
    assert cfg.supervisor.idle_stop == 7200
    assert load('[supervisor]\nidle_stop = ""\n').supervisor.idle_stop is None
    assert (d.allow, d.deny, d.interval, d.max_servers) == (["a*"], ["*-old"], 120.0, 4)
    assert cfg.defaults.env == (("A", "1"), ("B", "2")) and cfg.defaults.extra_args == ("--verbose",)
    assert cfg.defaults.create_session is False and cfg.defaults.spawn == "worktree"
    assert cfg.defaults.memory_dir == str(home / "memory" / "{parent}-{name}")
    assert cfg.defaults.memory_mount == str(home / "memory") and load("").defaults.memory_mount == ""
    assert load("").defaults.memory_dir == ""  # Claude Code's own place
    s = cfg.supervisor
    assert (s.backoff_base, s.backoff_max, s.healthy_after, s.stop_timeout) == (1, 60, 300, 3)
    assert (s.min_free_memory, s.on_failure_after, s.log_format, s.idle_after) == (2**30, 2, "json", 600)
    dumped = dumps_json(cfg)
    assert '"permission_mode": "acceptEdits"' in dumped and '"A": "<hidden>"' in dumped and '"1"' not in dumped
    assert json.loads(dumped)["hub"] == {"port": 4567, "name": "{host}-hub", "permission_mode": "plan",
                                         "folder": str(cfg.paths.hub_dir),
                                         "claude_config_dir": str(cfg.paths.hub_config_dir)}


@pytest.mark.parametrize("text, message", [
    ("nope = 1", "config: unknown key(s): nope"),
    ("discovery = 1", "discovery must be a table"),
    ("[discovery]\nroots = \"~\"", "discovery.roots: must be a list"),
    ("[discovery]\nroots = [\"rel\"]", "must be absolute"),
    ("[discovery]\ndepth = -1", "discovery.depth: must be an integer >= 0"),
    ("[supervisor]\nidle_stop = \"30s\"", "supervisor.idle_stop: must be at least 60s"),
    ("[hub]\npath = \"~/hub\"", "hub: unknown key(s): path"),
    ("[hub]\nname = \"\"", "hub.name: must not be empty"),
    ("[hub]\nname = \"{x}\"", "hub.name: invalid template"),
    ("[hub]\nport = 70000", "hub.port: must be a port number"),
    ("[hub]\nport = -1", "hub.port: must be an integer >= 0"),
    ("[hub]\nfoo = 1", "hub: unknown key(s): foo"),
    ("[hub]\npermission_mode = \"yolo\"", "hub.permission_mode"),
    ("[hub]\npermission_mode = 1", "hub.permission_mode"),
    ("[discovery]\nmin_depth = -1", "discovery.min_depth: must be an integer >= 0"),
    ("[discovery]\ndepth = 1\nmin_depth = 2", "min_depth must not exceed discovery.depth"),
    ("[discovery]\nproject_marker = \"a/b\"", "project_marker: must be a single file or folder name"),
    ("[discovery]\nproject_marker = \"..\"", "project_marker: must be a single"),
    ("[discovery]\nproject_marker = 1", "project_marker: must be a string"),
    ("[discovery]\ninterval = \"1s\"", "must be at least 5s"),
    ("[discovery]\nmax_servers = -1", "max_servers"),
    ("[discovery]\nextra = 1", "discovery: unknown key(s): extra"),
    ("[defaults]\npermission_mode = \"yolo\"", "defaults.permission_mode"),
    ("[defaults]\npermission_mode = \"bypassPermissions\"", "allow_bypass = true"),
    ("[defaults]\nspawn = \"session\"", "defaults.spawn"),
    ("[defaults]\ncapacity = true", "defaults.capacity"),
    ("[defaults]\nsettings = 1", "must be a string"),
    ("[defaults]\nchrome = \"maybe\"", "defaults.chrome"),
    ("[defaults]\nname_template = \"{nope}\"", "invalid template"),
    ("[defaults]\nname_template = \"{\"", "invalid template"),
    ("[defaults]\nname_template = 3", "must be a string"),
    ("[defaults]\nenv = { A = 1 }", "table of string values"),
    ("[defaults]\nenv = { \"1A\" = \"x\" }", "invalid variable name"),
    ("[defaults]\ncreate_session = \"no\"", "defaults.create_session: must be true or false"),
    ("[defaults]\nfoo = 1", "defaults: unknown key(s): foo"),
    ("[supervisor]\nrestart_backoff = { base = \"10s\", max = \"5s\" }", "max must be >= base"),
    ("[supervisor]\nrestart_backoff = { jitter = 1 }", "restart_backoff: unknown key(s): jitter"),
    ("[supervisor]\nmin_free_memory = \"lots\"", "invalid size"),
    ("[supervisor]\non_failure_after = 0", "on_failure_after"),
    ("[supervisor]\nidle_after = \"30s\"", "supervisor.idle_after: must be at least 60s"),
    ("[supervisor]\nlog_format = \"xml\"", "log_format"),
    ("[supervisor]\nfoo = 1", "supervisor: unknown key(s): foo"),
    # Permissions changed through extra_args instead, as separate or `=` arguments, or hidden behind a safe flag.
    ("[defaults]\nextra_args = [\"--permission-mode\", \"bypassPermissions\"]",
     "defaults.extra_args: --permission-mode needs allow_bypass = true"),
    ("[defaults]\nextra_args = [\"--permission-mode=plan\"]", "defaults.extra_args: --permission-mode needs"),
    ("[defaults]\nextra_args = [\"--settings\", \"/tmp/s.json\"]", "defaults.extra_args: --settings needs"),
    ("[defaults]\nextra_args = [\"--debug-file\", \"--settings=/tmp/s.json\"]", "extra_args: --settings needs"),
    ("[defaults]\nextra_args = [\"--\", \"--settings\"]", "defaults.extra_args: -- needs"),
    ("[discovery\n", "config.toml"),
    # Values TOML allows that no deadline or comparison can use.
    ("[supervisor]\nidle_stop = nan", "supervisor.idle_stop: invalid duration nan: must be a finite number"),
    ("[supervisor]\nstop_timeout = inf", "supervisor.stop_timeout: invalid duration inf"),
    ("[supervisor]\nmin_free_memory = -1", "supervisor.min_free_memory: must not be negative"),
    # A relative claude_bin or settings file would depend on the folder it is used from.
    ("[supervisor]\nclaude_bin = \"bin/claude\"", "supervisor.claude_bin: must be a command name (claude) or an "
                                                 "absolute path"),
    ("[supervisor]\nclaude_bin = \"\"", "supervisor.claude_bin: must be a command name"),
    ("[defaults]\nsettings = \"rc.json\"", "defaults.settings: path 'rc.json' must be absolute or start with ~/"),
    ("[defaults]\nmemory_dir = \"{name}\"", "defaults.memory_dir: path '{name}' must be absolute or start with ~/"),
    ("[defaults]\nmemory_dir = \"~/m/{nope}\"", "defaults.memory_dir: invalid template"),
    ("[defaults]\nmemory_dir = 1", "defaults.memory_dir: must be a string"),
    ("[defaults]\nmemory_mount = \"m\"", "defaults.memory_mount: path 'm' must be absolute or start with ~/"),
    ("[defaults]\nmemory_mount = \"/m\"", "defaults.memory_mount: only with memory_dir"),
    ("[defaults]\nmemory_dir = \"/m/../n/{name}\"\nmemory_mount = \"/m\"", "defaults.memory_mount: must be the folder"),
    ("[defaults]\nmemory_dir = \"/n/{name}\"\nmemory_mount = \"/m\"", "defaults.memory_mount: must be the folder"),
    # What the supervisor alone hands out: its marks, the hub's MCP access, systemd's socket.
    ("[defaults]\nenv = { ROUSEABOUT_MCP_TOKEN = \"x\", NOTIFY_SOCKET = \"/run/n\" }",
     "defaults.env: reserved for rouseabout and systemd: NOTIFY_SOCKET, ROUSEABOUT_MCP_TOKEN"),
    ("[defaults]\nenv = { CLAUDE_CONFIG_DIR = \"rel\" }", "defaults.env: path 'rel' must be absolute"),
    ("[hub]\nname = \"{name.upper.x}\"", "hub.name: invalid template"),
])
def test_invalid_config(load, text, message):
    with pytest.raises(ConfigError, match=re.escape(message)):
        load(text)


def test_extra_args_safe_flags_and_allow_bypass(load):
    safe = ["--verbose", "-d", "--debug=api,hooks", "--debug-file", "/tmp/rc.log", "--no-create-session-in-dir",
            "--remote-control-session-name-prefix=box"]
    assert load(f"[defaults]\nextra_args = {json.dumps(safe)}\n").defaults.extra_args == tuple(safe)
    cfg = load('[defaults]\nallow_bypass = true\nextra_args = ["--settings", "/tmp/s.json"]\n')
    assert cfg.defaults.extra_args == ("--settings", "/tmp/s.json")


def test_hub_options_are_fixed(load):
    cfg = load('[defaults]\nlaunch = "server"\npermission_mode = "bypassPermissions"\nallow_bypass = true\n'
               'capacity = 4\nsettings = "/s.json"\nenv = { A = "1" }\n'
               'extra_args = ["--verbose"]\ncreate_session = false\n'
               'memory_dir = "/m/{name}"\n[hub]\nname = "{host}/hub"\n')
    # [defaults] cannot loosen the master's options.
    assert cfg.hub_options() == ServerOptions(
        launch="server", permission_mode="dontAsk", spawn="same-dir", capacity=4, chrome="off",
        name_template="{host}/hub", settings=str(cfg.paths.hub_settings), create_session=False)


def test_config_file_that_cannot_be_read(env, config_file):
    config_file.mkdir()  # a folder
    with pytest.raises(ConfigError, match="Is a directory"):
        load_config(None, env)
    config_file.rmdir()
    config_file.write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigError, match="codec can't decode"):
        load_config(None, env)
    config_file.unlink()
    assert load_config(None, env).discovery.roots  # missing: the defaults
    with pytest.raises(ConfigError, match="not found"):
        load_config(config_file, env, required=True)  # named on the command line


def test_paths_are_absolute_and_claude_config_dir_is_followed(load, home):
    cfg = load('[defaults]\nsettings = "~/rc.json"\nenv = { CLAUDE_CONFIG_DIR = "~/other" }\n'
               '[supervisor]\nclaude_bin = "~/bin/claude"\n')
    assert cfg.defaults.settings == str(home / "rc.json") and cfg.supervisor.claude_bin == "~/bin/claude"
    # Discovery, transcripts and Remote Control's answer: where the projects' servers keep them.
    assert cfg.paths.claude_json == home / "other" / ".claude.json"
    assert cfg.paths.transcripts_root == home / "other" / "projects"
    assert dict(cfg.defaults.env)["CLAUDE_CONFIG_DIR"] == str(home / "other")
    shell = {"HOME": str(home), "CLAUDE_CONFIG_DIR": "/elsewhere", "X": "1"}
    assert cfg.person_env(shell) == {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / "other"), "X": "1"}
    assert load("").person_env(shell) == {"HOME": str(home), "X": "1"}  # the shell's own is not the one used
