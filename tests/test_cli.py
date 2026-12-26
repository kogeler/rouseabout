# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
import io
import json
import os
import runpy
import signal
import subprocess
import sys

import pytest

from rouseabout import __version__, cli, client, hub, mcp, service
from rouseabout.supervisor import restart_dir


def run_cli(env, *argv):
    out = io.StringIO()
    code = cli.main(list(argv), env=env, out=out)
    return code, out.getvalue()


def write_state(env, projects, pid=None):
    from rouseabout.config import default_state_file
    path = default_state_file(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid or os.getpid(), "config_file": "/c.toml", "projects": projects}))
    return path


def queued(state_file):
    """The queued requests, without their ids."""
    requests = [json.loads(p.read_text()) for p in sorted(restart_dir(state_file).iterdir())]
    for r in requests:
        assert r.pop("id")
    return requests


@pytest.fixture(autouse=True)
def live_supervisor(monkeypatch):
    """State files in these tests hold made-up pids: treat them as held by a running supervisor."""
    pids = {"alive": True}

    def holder(folder):
        try:
            return json.loads((folder / "state.json").read_text())["pid"] if pids["alive"] else None
        except (OSError, ValueError, KeyError):
            return None

    monkeypatch.setattr(cli, "supervisor_pid", holder)
    monkeypatch.setattr(client, "supervisor_pid", holder)
    return pids


@pytest.fixture(autouse=True)
def claude(home):
    """Claude Code where its native installer puts it: found without being on the PATH."""
    path = home / ".local" / "bin" / "claude"
    path.parent.mkdir(parents=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def kills(monkeypatch):
    sent = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    return sent


ALPHA = {"name": "alpha", "path": "/p/alpha", "pid": 12, "status": "running", "since": 900.0, "restarts": 2,
         "last_error": "", "restart_pending": True, "memory": 312 * 2**20}
BETA = {"name": "beta", "path": "/p/beta", "pid": None, "status": "retry in 5s", "since": None, "restarts": 0,
        "last_error": "exited with code 1 after 3s", "restart_pending": False}


def test_status(env):
    write_state(env, [ALPHA, BETA])
    args = cli.build_parser().parse_args(["status"])
    out = io.StringIO()
    cfg = cli.load_config(None, env)
    assert cli.cmd_status(cfg, args, env, out, wall=lambda: 1000.0) == 0
    lines = out.getvalue().splitlines()
    assert lines[0] == f"supervisor pid {os.getpid()} · config /c.toml"
    assert lines[1].split(" · ") == ["alpha                   ", "running", "pid 12", "up 1m 40s", "312 MiB",
                                     "2 restart(s)", "options changed: restart to apply"]
    assert lines[2].endswith("last: exited with code 1 after 3s")
    waits = "waiting for /disk to be mounted"
    write_state(env, [{**BETA, "status": waits, "last_error": waits}])
    out = io.StringIO()
    cli.cmd_status(cfg, args, env, out, wall=lambda: 1000.0)
    assert out.getvalue().count(waits) == 1
    write_state(env, [{**ALPHA, "restart_pending": False, "settings_changed": True}])
    out = io.StringIO()
    cli.cmd_status(cfg, args, env, out, wall=lambda: 1000.0)
    assert out.getvalue().splitlines()[1].endswith("settings file changed: no session starts until it is restarted")
    code, text = run_cli(env, "status", "--json")
    assert code == 0 and json.loads(text)["projects"][0]["name"] == "alpha"


def test_status_empty_and_not_running(env, capsys):
    assert run_cli(env, "status") == (1, "")
    assert "supervisor not running" in capsys.readouterr().err
    write_state(env, [])
    assert "no server yet" in run_cli(env, "status")[1]
    from rouseabout.config import default_state_file
    state = default_state_file(env)
    data = json.loads(state.read_text())
    state.write_text(json.dumps({**data, "claude": {"path": "/x/claude", "version": "2.1.341"}}))
    assert run_cli(env, "status")[1].splitlines()[1] == "Claude Code /x/claude (2.1.341)"
    state.write_text(json.dumps({**data, "claude": {"error": "Claude Code (claude) not found in /usr/bin"}}))
    assert run_cli(env, "status")[1].splitlines()[1] == (
        "Claude Code not found: Claude Code (claude) not found in /usr/bin")


def test_list_and_dry_run(env, projects, home, server_launch):
    ok = projects.add("ok")
    raw = projects.add("raw", trust=False)
    code, text = run_cli(env, "list")
    assert code == 0
    assert f"avail  {ok}  (available: rouseabout open ok)" in text
    assert f"skip   {raw}  (untrusted: run `rouseabout trust {raw}` in a terminal)" in text
    data = json.loads(run_cli(env, "list", "--json")[1])
    assert [(d["label"], d["state"], d["options"]) for d in data] == [("ok", "available", None), ("raw", "skip", None)]
    cfg = cli.load_config(None, env)
    code, text = run_cli(env, "run", "--dry-run")  # nothing started: the hub only
    claude = home / ".local" / "bin" / "claude"
    assert text == (f"cd {cfg.paths.hub_dir} && CLAUDE_CONFIG_DIR={cfg.paths.hub_config_dir} {claude} remote-control "
                    f"--spawn same-dir --capacity 32 --name hub --permission-mode dontAsk "
                    f"--settings {cfg.paths.hub_settings} --no-chrome\n")


def test_claude_is_found_with_the_installed_units_path(env, projects, tmp_path, server_launch):
    """As the service finds it: `login`, `trust` and `--dry-run` must run the same claude."""
    from rouseabout import service
    unit_bin = tmp_path / "unit-bin"
    unit_bin.mkdir()
    theirs = unit_bin / "claude"
    theirs.write_text("#!/bin/sh\nexit 0\n")
    theirs.chmod(0o755)
    service.unit_path(env).parent.mkdir(parents=True)
    service.unit_path(env).write_text(service.render_unit(["/x/python"], str(unit_bin)))
    assert f" {theirs} remote-control " in run_cli(env, "run", "--dry-run")[1]


def test_list_and_dry_run_errors(env, home, capsys):
    (home / ".claude.json").write_text("broken")
    assert run_cli(env, "list")[0] == 1
    assert run_cli(env, "run", "--dry-run")[0] == 1
    assert capsys.readouterr().err.count("cannot read") == 2


def test_run_starts_supervisor(env, monkeypatch):
    seen = {}
    monkeypatch.setattr(cli.Supervisor, "run", lambda self: seen.setdefault("env", self.env))
    assert run_cli(env, "run") == (0, "")
    assert seen["env"] == env  # a copy, without the variables of PyInstaller's bootloader

    def busy(self):
        raise cli.AlreadyRunning("another supervisor (pid 7) already uses /run/x")

    monkeypatch.setattr(cli.Supervisor, "run", busy)
    assert run_cli(env, "run")[0] == cli.ALREADY_RUNNING_EXIT == 75


def test_signal_supervisor_edge_cases(env, monkeypatch):
    cfg = cli.load_config(None, env)
    assert cli._signal_supervisor(cfg, signal.SIGHUP) is False
    write_state(env, [], pid=999999)

    def gone(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(cli.os, "kill", gone)
    assert cli._signal_supervisor(cfg, signal.SIGHUP) is False


def test_restart(env, kills, capsys):
    path = write_state(env, [ALPHA, BETA], pid=4242)
    code, text = run_cli(env, "restart", "alpha")
    assert code == 0 and "restarting alpha" in text
    assert run_cli(env, "restart", "--all")[0] == 0
    assert kills == [(4242, signal.SIGUSR1)] * 2
    requests = queued(path)
    assert {"action": "restart", "path": "/p/alpha"} in requests and {"action": "restart", "all": True} in requests
    assert run_cli(env, "restart", "nope")[0] == 1
    assert run_cli(env, "restart")[0] == 2
    err = capsys.readouterr().err
    assert "unknown project: nope" in err and "--all" in err


def test_reload(env, kills):
    path = write_state(env, [], pid=4242)
    assert "next restart" in run_cli(env, "reload")[1]
    assert "will restart" in run_cli(env, "reload", "--apply")[1]
    assert kills == [(4242, signal.SIGHUP), (4242, signal.SIGUSR1)]
    assert queued(path) == [{"action": "apply"}]


def test_config_commands(env, config_file, capsys):
    assert "not found, using defaults" in run_cli(env, "config", "check")[1]
    assert run_cli(env, "config", "init")[0] == 0
    assert config_file.read_text().startswith("# rouseabout configuration")
    assert run_cli(env, "config", "init")[0] == 1
    assert "already exists" in capsys.readouterr().err
    assert run_cli(env, "config", "init", "--force")[0] == 0
    assert run_cli(env, "config", "check")[1] == f"configuration ok: {config_file}\n"
    assert json.loads(run_cli(env, "config", "show")[1])["defaults"]["spawn"] == "same-dir"
    config_file.write_text("nope = 1")
    assert run_cli(env, "config", "check")[0] == service.CONFIG_EXIT
    assert "invalid configuration" in capsys.readouterr().err


def test_status_and_restart_work_with_invalid_config(env, config_file, kills, capsys):
    config_file.write_text("nope = 1")
    write_state(env, [ALPHA], pid=4242)
    code, text = run_cli(env, "status")
    assert code == 0 and "alpha" in text
    assert run_cli(env, "restart", "alpha")[0] == 0 and kills == [(4242, signal.SIGUSR1)]
    assert run_cli(env, "reload")[0] == service.CONFIG_EXIT
    assert "invalid configuration" in capsys.readouterr().err


def test_doctor_and_service_commands(env, monkeypatch, tmp_path):
    monkeypatch.setattr(cli.doctor, "checks", lambda cfg, env: [("ok", "fine")])
    assert run_cli(env, "doctor") == (0, "✓ fine\n")
    seen = []
    monkeypatch.setattr(cli.service, "install", lambda env, out, **kw: seen.append(("install", kw)) or 0)
    monkeypatch.setattr(cli.service, "uninstall", lambda env, out: seen.append(("uninstall",)) or 0)
    monkeypatch.setattr(cli.service, "passthrough", lambda a, f, everything: seen.append((a, f, everything)) or 0)
    assert run_cli(env, "service", "install", "--path", "/x", "--no-start")[0] == 0
    (tmp_path / "k.toml").write_text("")
    assert run_cli(env, "--config", str(tmp_path / "k.toml"), "service", "install")[0] == 0
    # Also after the command, and relative: the unit gets the absolute path (it runs from the home folder).
    monkeypatch.chdir(tmp_path)
    assert run_cli(env, "service", "install", "--config", "k.toml")[0] == 0
    # A file named on the command line must exist: the defaults would serve other folders.
    assert run_cli(env, "service", "install", "--config", "missing.toml")[0] == service.CONFIG_EXIT
    assert run_cli(env, "--config", "new.toml", "config", "init")[0] == 0 and (tmp_path / "new.toml").exists()
    assert run_cli(env, "service", "uninstall")[0] == 0
    assert run_cli(env, "service", "logs", "-f")[0] == 0
    assert run_cli(env, "service", "logs", "--all")[0] == 0
    assert run_cli(env, "service", "status")[0] == 0
    assert seen == [
        ("install", {"path_env": "/x", "config": None, "start": False}),
        ("install", {"path_env": None, "config": tmp_path / "k.toml", "start": True}),
        ("install", {"path_env": None, "config": tmp_path / "k.toml", "start": True}),
        ("uninstall",), ("logs", True, False), ("logs", False, True), ("status", False, False),
    ]


def test_status_shows_outdated_servers(env, config_file):
    write_state(env, [{**ALPHA, "restart_pending": False, "outdated": True}])
    assert "older Claude Code: restarts once its sessions are idle" in run_cli(env, "status")[1]
    config_file.write_text('[supervisor]\nrestart_on_update = "off"\n')
    assert "older Claude Code: restart to update" in run_cli(env, "status")[1]


class Tty(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def purge_env(env, monkeypatch, config_file):
    config_file.write_text("")
    from rouseabout.config import default_state_file
    state_dir = default_state_file(env).parent
    state_dir.mkdir(parents=True)
    seen = []
    monkeypatch.setattr(cli.service, "uninstall", lambda env, out: seen.append(config_file.exists()) or 0)
    monkeypatch.setattr(cli.service, "inside_unit", lambda: False)
    return config_file.parent, state_dir, seen


def test_uninstall_purge_with_yes(env, purge_env, tmp_path, monkeypatch, live_supervisor):
    config_dir, state_dir, seen = purge_env
    other = tmp_path / "elsewhere.toml"
    other.write_text("")
    from rouseabout import hub
    paths = cli.load_config(None, env).paths
    hub.prepare(paths)  # its folder is read-only
    # Nothing is removed while a supervisor runs: the service did not stop, or one runs by hand.
    write_state(env, [], pid=4242)
    code, text = run_cli(env, "--config", str(other), "service", "uninstall", "--purge", "--yes")
    assert code == 1 and seen == [True] and config_dir.exists() and paths.data_dir.exists()
    live_supervisor["alive"] = False
    code, text = run_cli(env, "--config", str(other), "service", "uninstall", "--purge", "--yes")
    assert code == 0 and seen == [True, True]  # the service is stopped first
    assert not config_dir.exists() and not state_dir.exists() and other.exists()
    assert not paths.data_dir.exists() and f"removed {paths.data_dir}" in text
    assert f"kept {other}" in text and f"removed {state_dir}" in text
    # From a session the service serves, it would stop halfway: refused.
    monkeypatch.setattr(cli.service, "inside_unit", lambda: True)
    assert run_cli(env, "service", "uninstall", "--purge", "--yes")[0] == 2


def test_uninstall_purge_asks_first(env, purge_env, monkeypatch, capsys):
    config_dir, state_dir, seen = purge_env
    args = cli.build_parser().parse_args(["service", "uninstall", "--purge"])
    args.config_explicit = False
    cfg = cli.load_config(None, env)
    with pytest.raises(cli.CliError, match="cancelled"):
        cli.cmd_service(cfg, args, env, io.StringIO(), stdin=Tty("n\n"))
    assert seen == [] and config_dir.exists()
    assert f"remove {config_dir}, {state_dir}?" in capsys.readouterr().out
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("y\n"))
    assert run_cli(env, "service", "uninstall", "--purge")[0] == 2
    assert "add --yes" in capsys.readouterr().err
    assert cli.cmd_service(cfg, args, env, io.StringIO(), stdin=Tty("yes\n")) == 0
    assert seen == [True] and not config_dir.exists()
    with pytest.raises(cli.CliError):
        cli.cmd_service(cfg, args, env, io.StringIO(), stdin=Tty(""))
    assert "remove nothing else?" in capsys.readouterr().out


def test_completion_command(env, config_file, capsys):
    code, text = run_cli(env, "completion", "bash")
    assert code == 0 and text.startswith("# bash completion") and "complete -o filenames" in text
    assert run_cli(env, "completion", "zsh")[1].startswith("# zsh completion")
    assert run_cli(env, "completion")[0] == 2 and "give a shell" in capsys.readouterr().err
    assert run_cli(env, "completion", "--names") == (0, "")
    write_state(env, [ALPHA, BETA, {**ALPHA, "path": "/q/alpha"}])
    config_file.write_text("broken = [")  # names keep working with an invalid configuration
    assert run_cli(env, "completion", "--names")[1] == "alpha\nbeta\n"


def test_stale_state_is_never_signalled(env, kills, live_supervisor, capsys):
    write_state(env, [ALPHA], pid=4242)
    live_supervisor["alive"] = False  # the supervisor died and its pid may now be another process
    assert run_cli(env, "reload")[0] == 1 and kills == []
    assert "the state file is stale" in capsys.readouterr().err
    assert run_cli(env, "completion", "--names") == (0, "")
    from rouseabout.config import default_state_file
    default_state_file(env).write_text("[]")
    live_supervisor["alive"] = True
    assert run_cli(env, "status")[0] == 1


def test_unsafe_state_folder_is_refused(env, tmp_path, monkeypatch, capsys):
    from rouseabout.config import default_state_file
    folder = default_state_file(env).parent
    folder.parent.mkdir(parents=True)
    folder.symlink_to(tmp_path)  # e.g. prepared by another user
    assert run_cli(env, "status")[0] == 1 and "not a folder owned by you" in capsys.readouterr().err
    assert run_cli(env, "run")[0] == service.CONFIG_EXIT
    assert "refusing to use it" in capsys.readouterr().err


def test_main_defaults_and_module_entry(env, monkeypatch, capsys):
    monkeypatch.setattr(cli.os, "environ", env)
    assert cli.main(["config", "check"]) == 0
    assert "configuration ok" in capsys.readouterr().out
    # The commands, and what they run, never get the variables of PyInstaller's bootloader.
    seen = []
    monkeypatch.setitem(cli.COMMANDS, "status", lambda cfg, args, env, out: seen.append(env) or 0)
    assert cli.main(["status"], env={**env, "_PYI_ARCHIVE_FILE": "/x/rouseabout", "_MEIPASS2": "/tmp/_MEIx"}) == 0
    assert seen == [env]
    monkeypatch.setattr(sys, "argv", ["rouseabout", "--version"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("rouseabout", run_name="__main__")
    assert exc.value.code == 0 and f"rouseabout {__version__}" in capsys.readouterr().out


def test_read_version(tmp_path):
    from pathlib import Path

    import rouseabout
    copy = tmp_path / "copy"
    root = tmp_path / "root"
    root.write_text("1.2.3\n")
    assert rouseabout.read_version((copy, root)) == "1.2.3"
    copy.write_text("4.5.6\n")
    assert rouseabout.read_version((copy, root)) == "4.5.6"
    assert rouseabout.read_version((tmp_path / "none",)) == "unknown"
    repo = Path(rouseabout.__file__).resolve().parents[2]
    assert rouseabout.__version__ == (repo / ".version").read_text().strip()


# -- projects started on request ------------------------------------------------------
@pytest.fixture
def demand(env, projects, home, config_file):
    """work/api, personal/api, work/web and an untrusted work/raw."""
    root = home / "projects"
    paths = {"api": projects.add("api", root=root / "work"),
             "api2": projects.add("api", root=root / "personal"), "web": projects.add("web", root=root / "work"),
             "raw": projects.add("raw", root=root / "work", trust=False)}
    config_file.write_text('[discovery]\nroots = ["~/projects"]\nmin_depth = 2\n'
                           '[defaults]\nname_template = "{parent}/{name}"\n')
    return paths


def demand_state(env, projects, **extra):
    path = write_state(env, projects, pid=4242)
    path.write_text(json.dumps({"pid": 4242, "config_file": "/c.toml", "projects": projects, **extra}))
    return path


def project(path, label, **extra):
    return {"name": path.name, "label": label, "path": str(path), "pid": 7, "status": "running", "since": 100.0,
            "restarts": 0, "last_error": "", "last_error_at": None, "hub": False, "opened_at": None, **extra}


HUB = {"name": "hub", "label": "hub", "path": "/data/rouseabout/hub", "pid": 6, "status": "running", "since": 1.0,
       "restarts": 0, "last_error": "", "hub": True, "opened_at": None}


class Supervising:
    """Stands in for the sleeps of `open` and `close`: each one lets the fake supervisor act once."""

    def __init__(self, env, act):
        self.env, self.act, self.now, self.calls = env, act, 1000.0, 0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.calls += 1
        self.now += seconds
        self.act(self)

    def request(self):
        from rouseabout.config import default_state_file
        return queued_with_ids(default_state_file(self.env))[-1]


def queued_with_ids(state_file):
    return [json.loads(p.read_text()) for p in sorted(restart_dir(state_file).iterdir())]


def call(cmd, env, *argv, act=lambda s: None):
    args = cli.build_parser().parse_args(list(argv))
    cfg = cli.load_config(None, env)
    sup = Supervising(env, act)
    out = io.StringIO()
    extra = {"wall": sup.clock} if cmd is cli.cmd_open else {}
    try:
        code = cmd(cfg, args, env, out, clock=sup.clock, sleep=sup.sleep, **extra)
    except cli.CliError as exc:
        return exc.code, f"error: {exc}", sup
    return code, out.getvalue(), sup


def test_open_needs_a_supervisor(env, demand, kills):
    assert call(cli.cmd_open, env, "open", "web")[1] == f"error: {client.NOT_RUNNING}"
    assert call(cli.cmd_close, env, "close", "web")[1] == f"error: {client.NOT_RUNNING}"
    assert kills == []


def test_open_resolution(env, demand, kills):
    demand_state(env, [HUB])
    code, text, _ = call(cli.cmd_open, env, "open", "api")
    assert code == 1 and text == "error: api names several projects: personal/api, work/api"
    assert "raw cannot be started: untrusted: run `rouseabout trust" in call(cli.cmd_open, env, "open", "raw")[1]
    assert "unknown project: nope" in call(cli.cmd_open, env, "open", "nope")[1]
    assert "unknown project: hub" in call(cli.cmd_open, env, "open", "hub")[1]
    assert kills == []


def test_open_no_wait(env, demand, kills):
    state = demand_state(env, [])
    code, text, _ = call(cli.cmd_open, env, "open", "work/api", "--no-wait")
    assert (code, text) == (0, "open requested for work/api\n") and kills == [(4242, signal.SIGUSR1)]
    sent = queued_with_ids(state)
    assert sent[0]["action"] == "open" and sent[0]["path"] == str(demand["api"]) and sent[0]["id"]


def test_open_waits_until_the_server_is_up(env, demand, kills):
    def act(sup):  # the supervisor handles the request and starts the server, which then stays up
        handled = [sup.request()["id"]]
        if sup.calls == 1:  # not handled yet: its state says nothing of the request
            demand_state(env, [])
        elif sup.calls == 2:
            demand_state(env, [project(demand["web"], "web", status="pending", since=None)], handled=handled)
        else:
            demand_state(env, [project(demand["web"], "web", since=sup.now - 2.0 * (sup.calls - 1),
                                       environment="work/web")], handled=handled)

    demand_state(env, [])
    code, text, sup = call(cli.cmd_open, env, "open", "web", act=act)
    assert (code, text, sup.calls) == (0, 'opened web as "work/web": pick it in the Claude app\n', 3)
    # Handled, and gone since (closed to make room, or by someone else): not waited for.
    demand_state(env, [])
    code, text, sup = call(cli.cmd_open, env, "open", "web",
                           act=lambda sup: demand_state(env, [], handled=[sup.request()["id"]]))
    assert (code, text, sup.calls) == (1, "error: cannot open web: closed before it was up", 1)


def test_open_already_open(env, demand, kills):
    from rouseabout.activation import save_open
    from rouseabout.config import default_data_dir
    running = project(demand["web"], "web", since=1.0, environment="old/web")  # the name it was started with
    state = demand_state(env, [running])
    save_open(default_data_dir(env) / "open.json", {demand["web"]: 1.0})
    # Its state says it runs, but nothing is reported before the supervisor has handled the request.
    code, text, sup = call(cli.cmd_open, env, "open", "web",
                           act=lambda sup: demand_state(env, [running], handled=[sup.request()["id"]]))
    assert (code, text, sup.calls) == (0, 'web is already open as "old/web"\n', 1)
    assert queued_with_ids(state)[0]["action"] == "open"  # still sent: it refreshes the idle timer
    assert "keep_open" not in queued_with_ids(state)[0]  # left as it is


def test_open_keep_open(env, demand, kills):
    """--keep-open and --no-keep-open go in the request; the supervisor's state says what holds."""
    from rouseabout.config import default_state_file
    state = demand_state(env, [])

    def up(keep):
        return lambda sup: demand_state(env, [project(demand["web"], "web", since=1.0, environment="work/web",
                                                      opened_at=1.0, keep_open=keep)],
                                        handled=[sup.request()["id"]])

    code, text, _ = call(cli.cmd_open, env, "open", "web", "--keep-open", act=up(True))
    assert (code, text) == (0, 'opened web as "work/web": pick it in the Claude app\n'
                               "kept open: it does not close when idle (`rouseabout open --no-keep-open` to "
                               "change that)\n")
    assert queued_with_ids(state)[-1]["keep_open"] is True
    for request in restart_dir(default_state_file(env)).iterdir():
        request.unlink()
    code, text, _ = call(cli.cmd_open, env, "open", "web", "--no-keep-open", act=up(False))
    assert (code, text) == (0, 'opened web as "work/web": pick it in the Claude app\n')
    assert queued_with_ids(state)[-1]["keep_open"] is False


def test_open_of_a_project_served_by_hand_or_with_changed_settings(env, demand, kills):
    manual = project(demand["web"], "web", status="served manually", pid=99, since=None, environment=None)
    demand_state(env, [manual])
    code, text, _ = call(cli.cmd_open, env, "open", "web",
                         act=lambda sup: demand_state(env, [manual], handled=[sup.request()["id"]]))
    assert (code, text) == (0, "web is served by a Remote Control started by hand (pid 99): pick it in the Claude "
                               "app under the name it was started with\n")
    stale = project(demand["web"], "web", since=1.0, settings_changed=True)
    demand_state(env, [stale])
    code, text, _ = call(cli.cmd_open, env, "open", "web",
                         act=lambda sup: demand_state(env, [stale], handled=[sup.request()["id"]]))
    assert (code, text) == (1, f"error: cannot open web: {client.SETTINGS_CHANGED}: rouseabout restart web")


def test_open_rejected_failed_or_timed_out(env, demand, kills):
    def reject(sup):
        demand_state(env, [], rejected=[{"id": "other", "reason": "x"},
                                        {"id": sup.request()["id"], "reason": "max_servers (1) reached"}])

    demand_state(env, [])
    code, text, _ = call(cli.cmd_open, env, "open", "web", act=reject)
    assert (code, text) == (1, "error: cannot open web: max_servers (1) reached")

    def fail(sup):
        demand_state(env, [project(demand["web"], "web", status="retry in 5s", since=None,
                                   last_error="exited with code 1 after 0s", last_error_at=1000.0)],
                     handled=[sup.request()["id"]])

    demand_state(env, [project(demand["web"], "web", status="retry in 5s", since=None,
                               last_error="an older failure", last_error_at=10.0)])
    code, text, _ = call(cli.cmd_open, env, "open", "web", act=fail)
    assert (code, text) == (1, "error: cannot open web: exited with code 1 after 0s")

    demand_state(env, [])
    code, text, sup = call(cli.cmd_open, env, "open", "web", "--timeout", "2")
    assert code == 1 and text == "error: web is not running after 2s: see `rouseabout service logs`"
    assert sup.calls == 8


def test_close(env, demand, kills):
    hub, web = HUB, project(demand["web"], "web", opened_at=5.0)
    state = demand_state(env, [hub, web])
    assert call(cli.cmd_close, env, "close", "hub")[1] == "error: the hub is never closed (use restart hub)"
    assert "unknown project: nope (see `rouseabout status`)" in call(cli.cmd_close, env, "close", "nope")[1]
    code, text, _ = call(cli.cmd_close, env, "close", "web", "--force",
                         act=lambda s: demand_state(env, [hub], handled=[s.request()["id"]]))
    assert (code, text) == (0, "closed web\n")
    sent = queued_with_ids(state)[0]
    assert (sent["action"], sent["path"], sent["force"]) == ("close", str(demand["web"]), True)

    def refuse(sup):
        demand_state(env, [hub, web], rejected=[{"id": sup.request()["id"], "reason": "its sessions are working"}])

    demand_state(env, [hub, web])
    assert call(cli.cmd_close, env, "close", "web", act=refuse)[1] == \
        "error: cannot close web: its sessions are working"
    code, text, _ = call(cli.cmd_close, env, "close", str(demand["web"]))
    assert code == 1 and text == "error: web is still running: see `rouseabout service logs`"
    manual = project(demand["web"], "web", status="served manually", pid=99, since=None, opened_at=5.0)
    demand_state(env, [hub, manual])
    code, text, _ = call(cli.cmd_close, env, "close", "web",
                         act=lambda s: demand_state(env, [hub], handled=[s.request()["id"]]))
    assert (code, text) == (0, "closed web; its server was started by hand (pid 99) and keeps running\n")
    demand_state(env, [hub, manual])
    args = cli.build_parser().parse_args(["restart", "web"])
    with pytest.raises(cli.CliError, match="started by hand \\(pid 99\\): restart that one yourself"):
        cli.cmd_restart(cli.load_config(None, env), args, env, io.StringIO())


def test_restart_resolves_like_open(env, demand, kills):
    state = demand_state(env, [project(demand["api"], "work/api"), project(demand["api2"], "personal/api"),
                               {"path": 3}])
    code, text = run_cli(env, "restart", "api")
    assert code == 1
    code, text = run_cli(env, "restart", "work/api")
    assert (code, text) == (0, "restarting work/api (work in progress in their sessions is interrupted)\n")
    assert queued(state) == [{"action": "restart", "path": str(demand["api"])}]


def test_a_label_names_its_project_alone(env, kills, tmp_path):
    """`hub` is the hub, also next to a project called hub (whose label is longer)."""
    hub_dir, twin = tmp_path / "state" / "rouseabout" / "hub", tmp_path / "projects" / "hub"
    path = write_state(env, [{"name": "hub", "label": "hub", "path": str(hub_dir), "hub": True},
                             {"name": "hub", "label": "projects/hub", "path": str(twin)}], pid=4242)
    assert run_cli(env, "restart", "hub") == (0, "restarting hub (work in progress in their sessions is "
                                                 "interrupted)\n")
    assert run_cli(env, "restart", "projects/hub")[0] == 0
    assert queued(path) == [{"action": "restart", "path": str(hub_dir)}, {"action": "restart", "path": str(twin)}]


def test_started_projects_in_list_status_dry_run_and_completion(env, demand, capsys):
    from rouseabout.activation import save_open
    from rouseabout.config import default_data_dir
    save_open(default_data_dir(env) / "open.json", {demand["web"]: 1.0})
    text = run_cli(env, "list")[1]
    assert f"open   {demand['web']}  (started)" in text
    assert f"avail  {demand['api']}  (available: rouseabout open work/api)" in text
    data = {d["label"]: d for d in json.loads(run_cli(env, "list", "--json")[1])}
    assert (data["web"]["state"], data["work/api"]["state"]) == ("open", "available")
    assert data["work/api"]["options"] is None and data["web"]["options"]["name_template"] == "{parent}/{name}"
    commands = run_cli(env, "run", "--dry-run")[1].splitlines()
    cfg = cli.load_config(None, env)
    assert [c.split(" && ")[0] for c in commands] == [f"cd {cfg.paths.hub_dir}", f"cd {demand['web']}"]
    # `open` also takes a started project (it refreshes it).
    assert run_cli(env, "completion", "--names", "--available")[1] == "personal/api\nweb\nwork/api\n"
    demand_state(env, [HUB, project(demand["web"], "web", opened_at=1.0, memory=None)])
    lines = run_cli(env, "status")[1].splitlines()
    assert lines[1].startswith("hub ") and lines[1].endswith(" · hub")
    assert lines[2].startswith("web ") and lines[2].endswith(" · started: closes after 4h 0m idle")
    demand_state(env, [HUB, project(demand["web"], "web", opened_at=1.0, memory=None, keep_open=True)])
    assert run_cli(env, "status")[1].splitlines()[2].endswith(" · started: kept open")
    demand_state(env, [HUB, project(demand["web"], "web", opened_at=1.0, memory=None)])
    with open(cli.default_config_path(env), "a") as f:
        f.write('[supervisor]\nidle_stop = ""\n')
    assert run_cli(env, "status")[1].splitlines()[2].endswith(" · started")
    assert run_cli(env, "completion", "--names")[1] == "hub\nweb\n"


def test_dry_run_shows_the_settings_file_written_for_memory_dir(env, demand, config_file):
    from rouseabout.activation import save_open
    from rouseabout.config import default_data_dir
    from rouseabout.supervisor import settings_file
    save_open(default_data_dir(env) / "open.json", {demand["web"]: 1.0})
    config_file.write_text('[discovery]\nroots = ["~/projects"]\nmin_depth = 2\n[defaults]\nmemory_dir = "/m/{name}"\n')
    cfg = cli.load_config(None, env)
    web = run_cli(env, "run", "--dry-run")[1].splitlines()[1]
    written = settings_file(cfg.paths.state_file, demand["web"], cfg.defaults)
    assert written.startswith(f"{cfg.paths.state_file.parent}/settings/")
    assert web.endswith(f"--settings {written}")


def test_open_set_in_an_unsafe_folder(env, demand, tmp_path, capsys):
    from rouseabout.config import default_state_file
    folder = default_state_file(env).parent
    folder.parent.mkdir(parents=True)
    folder.symlink_to(tmp_path)
    assert run_cli(env, "list")[0] == 1 and "not a folder owned by you" in capsys.readouterr().err


# -- rouseabout mcp: the hub's tools over stdio ----------------------------------------
def local(env, act=lambda s: None):
    sup = Supervising(env, act)
    return client.LocalTools(lambda: cli.load_config(None, env), clock=sup.clock, sleep=sup.sleep,
                             wall=sup.clock), sup


def use(tools, name, **arguments):
    tool = {t.name: t for t in tools.tools()}[name]
    try:
        return tool.run(tool.check(arguments))
    except mcp.ToolError as exc:
        return f"error: {exc}"


def test_the_same_tools_as_the_hub(env):
    from rouseabout import hub
    hub_tools = hub.HubTools(sup=None).tools()
    assert [t.name for t in hub_tools] == list(hub.TOOL_NAMES)
    assert [t.describe() for t in local(env)[0].tools()] == [t.describe() for t in hub_tools]


def test_local_list_projects(env, demand, kills):
    tools, _ = local(env)
    listing = use(tools, "list_projects")
    assert listing["supervisor"] == f"{client.NOT_RUNNING}: no project can be started now"
    assert [(p["name"], p["running"]) for p in listing["projects"]] == [
        ("personal/api", False), ("work/api", False), ("web", False)]
    assert [p["name"] for p in listing["cannot_start"]] == ["raw"]
    assert listing["cannot_start"][0]["reason"].startswith("not trusted yet: ask the user to run `rouseabout trust ")
    demand_state(env, [HUB, project(demand["api"], "work/api"), project(demand["api2"], "personal/api", pid=None),
                       project(demand["web"], "web", status="served manually", pid=99, since=None)])
    listing = use(tools, "list_projects")
    assert "supervisor" not in listing
    assert listing["projects"] == [
        {"name": "personal/api", "path": str(demand["api2"]), "state": "available", "running": False},
        {"name": "work/api", "path": str(demand["api"]), "state": "available", "running": True},
        {"name": "web", "path": str(demand["web"]), "state": "available", "running": True, "started_by_hand": True}]
    assert kills == []


def test_local_tools_read_the_configuration_at_every_call(env, demand, config_file, kills):
    """An MCP server runs for days: what it lists follows the configuration file."""
    tools, _ = local(env)
    assert len(use(tools, "list_projects")["projects"]) == 3
    config_file.write_text('[discovery]\nroots = ["~/projects/personal"]\ndepth = 1\n')
    assert [p["name"] for p in use(tools, "list_projects")["projects"]] == ["api"]
    config_file.write_text("[discovery]\nroots = 5\n")
    for name, arguments in (("list_projects", {}), ("list_sessions", {}), ("start_session", {"project": "api"}),
                            ("stop_session", {"project": "api"})):
        assert use(tools, name, **arguments).startswith("error: invalid configuration: discovery.roots")
    assert kills == []


def test_local_start_session(env, demand, kills):
    assert use(local(env)[0], "start_session", project="web") == f"error: {client.NOT_RUNNING}"
    demand_state(env, [])
    assert use(local(env)[0], "start_session", project="nope") == "error: unknown project: nope (see `rouseabout list`)"

    asked = []

    def up(sup):
        asked.append(sup.request())
        demand_state(env, [project(demand["web"], "web", since=sup.now - 5, environment="work/web",
                                   options={"permission_mode": "bypassPermissions"})],
                     handled=[sup.request()["id"]])

    tools, sup = local(env, up)
    assert use(tools, "start_session", project="~/projects/work/web") == {  # a path: from the home folder
        "project": "web", "environment": "work/web", "already_open": False, "status": "running",
        "permission_mode": "bypassPermissions", "keep_open": False, "next": hub.STARTED_NEXT}
    assert sup.calls == 1 and kills == [(4242, signal.SIGUSR1)]
    # No mode asked for: the supervisor picks [hub].permission_mode for a new project.
    assert {k: v for k, v in asked[-1].items() if k != "id"} == {
        "action": "open", "path": str(demand["web"]), "tool": True}
    assert use(tools, "start_session", project="web", permission_mode="plan")["status"] == "running"
    assert asked[-1]["permission_mode"] == "plan"
    assert use(tools, "start_session", project="web", permission_mode="yolo") == (
        "error: permission_mode must be one of: bypassPermissions, acceptEdits, auto, default, plan, dontAsk")
    # keep_open goes in the request as asked; what is returned is what the supervisor says.
    assert "keep_open" not in asked[-1]

    def kept(sup):
        asked.append(sup.request())
        demand_state(env, [project(demand["web"], "web", since=sup.now - 5, environment="work/web",
                                   opened_at=1.0, keep_open=True)], handled=[sup.request()["id"]])

    tools, _ = local(env, kept)
    assert use(tools, "start_session", project="web", keep_open=True)["keep_open"] is True
    assert asked[-1]["keep_open"] is True
    use(tools, "start_session", project="web", keep_open=False)
    assert asked[-1]["keep_open"] is False
    assert use(tools, "start_session", project="web", keep_open="yes") == "error: keep_open must be a boolean"
    from rouseabout.activation import save_open
    from rouseabout.config import default_data_dir
    save_open(default_data_dir(env) / "open.json", {demand["web"]: 1.0})
    tools, _ = local(env, up)  # started already; a relative path is taken from the home folder
    again = use(tools, "start_session", project="./projects/work/web")
    assert (again["project"], again["already_open"], again["status"]) == ("web", True, "running")
    (default_data_dir(env) / "open.json").unlink()
    manual = project(demand["web"], "web", status="served manually", pid=99, since=None, environment=None)
    demand_state(env, [manual])
    tools, _ = local(env, lambda sup: demand_state(env, [manual], handled=[sup.request()["id"]]))
    assert use(tools, "start_session", project="web")["environment"] is None
    stale = project(demand["web"], "web", since=1.0, settings_changed=True)
    tools, _ = local(env, lambda sup: demand_state(env, [stale], handled=[sup.request()["id"]]))
    assert use(tools, "start_session", project="web") == (
        f"error: cannot open web: {client.SETTINGS_CHANGED}: stop it with force, then start it again")

    def pending(sup):
        demand_state(env, [project(demand["web"], "web", status="pending", since=None, environment="work/web")],
                     handled=[sup.request()["id"]])

    tools, sup = local(env, pending)
    assert use(tools, "start_session", project="web") == {
        "project": "web", "environment": "work/web", "status": "starting",
        "next": "not up yet: check list_sessions in a moment"}
    assert sup.now - 1000.0 >= 30.0
    demand_state(env, [])
    tools, _ = local(env)  # never handled: its state says nothing of it
    assert use(tools, "start_session", project="web")["environment"] is None


def test_local_list_and_stop_sessions(env, demand, kills):
    web = project(demand["web"], "web", opened_at=5.0, since=900.0, idle_since=940.0, memory=300 * 2**20,
                  environment="work/web", options={"permission_mode": ""})
    demand_state(env, [HUB, web], idle_stop=3600, claude={"path": "/x/claude", "version": "2.1.341"})
    tools, _ = local(env)
    listing = use(tools, "list_sessions")
    assert listing["claude"] == {"path": "/x/claude", "version": "2.1.341"}
    assert [s["state"] for s in listing["sessions"]] == ["hub", "open"]
    assert listing["sessions"][1] == {
        "name": "web", "path": str(demand["web"]), "state": "open", "environment": "work/web", "status": "running",
        "pid": 7, "up_seconds": 100, "memory_mib": 300, "idle_seconds": 60, "working": False,
        "claude_version": None, "outdated": False, "permission_mode": "from Claude Code's settings",
        "keep_open": False, "closes_in_seconds": 3540}
    # Kept open: it never closes by itself.
    demand_state(env, [HUB, {**web, "keep_open": True}], idle_stop=3600)
    kept = use(tools, "list_sessions")["sessions"][1]
    assert kept["keep_open"] is True and "closes_in_seconds" not in kept
    # A supervisor that does not say (no options), or a server started by hand: unknown.
    demand_state(env, [{**web, "options": None}, project(demand["api"], "work/api", status="served manually",
                                                         options={"permission_mode": "plan"})])
    assert [s["permission_mode"] for s in use(tools, "list_sessions")["sessions"]] == [None, None]
    demand_state(env, [web, project(demand["api"], "work/api", options={"permission_mode": 5})])
    assert [s["permission_mode"] for s in use(tools, "list_sessions")["sessions"]] == [
        "from Claude Code's settings", None]
    demand_state(env, [HUB, web], idle_stop=3600, claude={"path": "/x/claude", "version": "2.1.341"})
    assert use(tools, "stop_session", project="hub") == "error: hub: the hub is never closed"
    assert use(tools, "stop_session", project="nope") == "error: unknown project: nope (see list_sessions)"
    tools, sup = local(env, lambda s: demand_state(env, [HUB, web], handled=[s.request()["id"]]))
    assert use(tools, "stop_session", project="web") == (
        "error: web is still stopping: check list_sessions in a moment")
    assert sup.now - 1000.0 >= cli.load_config(None, env).supervisor.stop_timeout + 30
    from rouseabout.config import default_state_file
    for request in restart_dir(default_state_file(env)).iterdir():
        request.unlink()
    tools, _ = local(env, lambda s: demand_state(env, [HUB], handled=[s.request()["id"]]))
    assert use(tools, "stop_session", project="./projects/work/web", force=True) == {  # from the home folder
        "project": "./projects/work/web", "status": "stopped"}
    sent = queued_with_ids(default_state_file(env))[0]
    assert (sent["action"], sent["path"], sent["force"]) == ("close", str(demand["web"]), True)
    for request in restart_dir(default_state_file(env)).iterdir():
        request.unlink()
    manual = project(demand["web"], "web", status="served manually", pid=99, since=None, opened_at=5.0)
    demand_state(env, [HUB, manual])
    tools, _ = local(env, lambda s: demand_state(env, [HUB], handled=[s.request()["id"]]))
    assert use(tools, "stop_session", project="web") == {
        "project": "web", "status": "closed", "note": "its server was started by hand (pid 99) and keeps running"}
    assert queued(default_state_file(env))[0]["force"] is False
    demand_state(env, [HUB, web])
    tools, _ = local(env, lambda s: demand_state(env, [HUB, web], rejected=[{"id": s.request()["id"],
                                                                              "reason": "its sessions are working"}]))
    assert use(tools, "stop_session", project="web") == "error: cannot close web: its sessions are working"


def test_local_restart_session(env, demand, kills):
    from rouseabout.config import default_state_file
    state_file = default_state_file(env)
    working = "its sessions are working: wait, or use force (it interrupts them)"
    web = project(demand["web"], "web", environment="work/web")
    api = project(demand["api"], "work/api", environment="work/api")
    demand_state(env, [HUB, web, api])
    tools, _ = local(env)
    assert use(tools, "restart_session", project="hub") == f"error: hub: {hub.HUB_NOT_RESTARTED}"
    assert use(tools, "restart_session", project="nope") == "error: unknown project: nope (see list_sessions)"
    assert kills == []

    def every(sup):  # web restarted, api left alone, and one that closed meanwhile
        sent = sup.request()
        demand_state(env, [HUB, {**web, "since": sup.now - 5}, api], handled=[sent["id"]], rejected=[
            {"id": "older", "path": None, "reason": "x"},
            {"id": sent["id"], "path": str(demand["api"]), "reason": working},
            {"id": sent["id"], "path": "/gone/old", "reason": "not started: see list_sessions"}])

    tools, _ = local(env, every)
    assert use(tools, "restart_session") == {
        "restarted": [{"project": "web", "environment": "work/web", "status": "running"}],
        "skipped": [{"project": "work/api", "reason": working}, {"project": "old", "reason": "not started: see "
                                                                                        "list_sessions"}],
        "next": "open sessions reconnect by themselves; the user can also start new ones there"}
    assert queued(state_file) == [{"action": "restart", "tool": True, "force": False, "all": True}]
    assert kills[-1] == (4242, signal.SIGUSR1)
    for request in restart_dir(state_file).iterdir():
        request.unlink()

    def later(sup):  # handled, then the server goes away, or fails to start
        sent = sup.request()
        if sup.calls == 1:
            demand_state(env, [HUB, {**web, "since": None, "status": "pending"},
                               {**api, "since": None, "status": "pending"}], handled=[sent["id"]])
        else:
            demand_state(env, [HUB, {**api, "since": None, "status": "pending", "last_error": "no claude",
                                     "last_error_at": sup.now}], handled=[sent["id"]])

    tools, _ = local(env, later)
    assert use(tools, "restart_session", force=True)["restarted"] == [
        {"project": "web", "environment": None, "status": "closed before it was up"},
        {"project": "work/api", "environment": "work/api", "status": "no claude"}]
    for request in restart_dir(state_file).iterdir():
        request.unlink()

    demand_state(env, [HUB, web])
    tools, sup = local(env, lambda s: demand_state(env, [HUB, {**web, "since": s.now}], handled=[s.request()["id"]]))
    assert use(tools, "restart_session", project="web", force=True) == {  # never up for 3 s here
        "restarted": [{"project": "web", "environment": "work/web", "status": "starting"}], "skipped": [],
        "next": "some are not up yet: check list_sessions in a moment; open sessions reconnect by themselves"}
    assert queued(state_file) == [{"action": "restart", "tool": True, "force": True, "path": str(demand["web"])}]
    assert sup.now - 1000.0 >= hub.START_WAIT
    for request in restart_dir(state_file).iterdir():
        request.unlink()

    def refused(reason, path):
        return lambda s: demand_state(env, [HUB, web], handled=[s.request()["id"]],
                                      rejected=[{"id": s.request()["id"], "path": path, "reason": reason}])

    assert use(local(env, refused(working, str(demand["web"])))[0], "restart_session", project="web") == (
        f"error: web: {working}")
    assert use(local(env, refused("the configuration is invalid, nothing was restarted: x", None))[0],
               "restart_session") == "error: the configuration is invalid, nothing was restarted: x"
    tools, sup = local(env)  # never handled
    assert use(tools, "restart_session", project="web") == (
        "error: the supervisor is still at it: check list_sessions in a moment")
    assert sup.now - 1000.0 >= cli.load_config(None, env).supervisor.stop_timeout + 30


def test_local_restart_hub(env, demand, kills):
    from rouseabout.config import default_state_file
    from rouseabout.supervisor import RESTART_CHECK_TIMEOUT
    state_file = default_state_file(env)
    demand_state(env, [HUB])
    tools, _ = local(env, lambda s: demand_state(env, [HUB], handled=[s.request()["id"]]))
    assert use(tools, "restart_hub") == hub.restarting(False)
    assert queued(state_file) == [{"action": "restart_hub", "service": False, "force": False}]
    for request in restart_dir(state_file).iterdir():
        request.unlink()
    tools, _ = local(env, lambda s: demand_state(env, [HUB], handled=[s.request()["id"]]))
    assert use(tools, "restart_hub", service=True) == hub.restarting(True)
    assert queued(state_file) == [{"action": "restart_hub", "service": True, "force": False}]
    assert kills[-1] == (4242, signal.SIGUSR1)
    for request in restart_dir(state_file).iterdir():
        request.unlink()
    working = "the sessions of web are working: wait, or use force (it interrupts them)"
    tools, _ = local(env, lambda s: demand_state(env, [HUB], handled=[s.request()["id"]], rejected=[
        {"id": "older", "path": None, "reason": "x"}, {"id": s.request()["id"], "path": None, "reason": working}]))
    assert use(tools, "restart_hub", service=True, force=True) == f"error: {working}"
    assert queued(state_file) == [{"action": "restart_hub", "service": True, "force": True}]
    for request in restart_dir(state_file).iterdir():
        request.unlink()
    tools, sup = local(env)  # never handled
    assert use(tools, "restart_hub") == "error: the supervisor is still at it: check list_sessions in a moment"
    assert sup.now - 1000.0 >= RESTART_CHECK_TIMEOUT + 10


def messages_bytes(messages):
    return b"".join(json.dumps(m).encode() + b"\n" for m in messages)


def test_mcp_command(env, demand, monkeypatch, capsys):
    import types
    messages = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_projects"}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_sessions"}}]
    stdin = types.SimpleNamespace(buffer=io.BytesIO(b"".join(json.dumps(m).encode() + b"\n" for m in messages)),
                                  isatty=lambda: True)
    stdout = types.SimpleNamespace(buffer=io.BytesIO())
    monkeypatch.setattr(cli.sys, "stdin", stdin)
    monkeypatch.setattr(cli.sys, "stdout", stdout)

    def bug(self, cfg, arguments):
        raise RuntimeError("bug")

    monkeypatch.setattr(client.LocalTools, "sessions", bug)
    assert run_cli(env, "mcp") == (0, "")
    answers = [json.loads(line) for line in stdout.buffer.getvalue().splitlines()]
    assert answers[0]["result"]["instructions"] == client.INSTRUCTIONS
    assert [t["name"] for t in answers[1]["result"]["tools"]] == list(hub.TOOL_NAMES)
    assert answers[2]["result"]["isError"] is False
    assert answers[3]["error"] == {"code": -32603, "message": "internal error"}
    hint, failure = capsys.readouterr().err.splitlines()
    assert hint.startswith("rouseabout mcp: this is an MCP server on stdio, to be started by an MCP client")
    assert failure == "rouseabout mcp: MCP request failed: RuntimeError('bug')"


def test_mcp_command_with_a_broken_configuration_and_ctrl_c(env, demand, config_file, capsys):
    """It starts all the same, and its tools say what is wrong; Ctrl+C ends it quietly."""
    config_file.write_text("[discovery]\nroots = 5\n")
    call_tool = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_projects"}}
    stdin, stdout = io.BytesIO(messages_bytes([call_tool])), io.BytesIO()
    real = cli.cmd_mcp
    cli.COMMANDS["mcp"] = lambda cfg, args, env, out: real(cfg, args, env, out, stdin=stdin, stdout=stdout)
    try:
        assert run_cli(env, "mcp") == (0, "")
    finally:
        cli.COMMANDS["mcp"] = real
    result = json.loads(stdout.getvalue())["result"]
    assert result["isError"] and "invalid configuration: discovery.roots" in result["content"][0]["text"]
    assert capsys.readouterr().err.startswith("invalid configuration: discovery.roots")  # said once at the start

    class Interrupted:
        def readline(self, size):
            raise KeyboardInterrupt

    args = cli.build_parser().parse_args(["mcp"])
    args.config, args.config_explicit = None, False
    assert cli.cmd_mcp(None, args, env, None, stdin=Interrupted(), stdout=io.BytesIO()) == 130

    class Gone(io.BytesIO):
        def write(self, data):
            raise BrokenPipeError

    ping = messages_bytes([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    assert cli.cmd_mcp(None, args, env, None, stdin=io.BytesIO(ping), stdout=Gone()) == 0
    assert capsys.readouterr().err == ""  # given its streams: nothing is asked of the terminal


def test_mcp_command_when_the_client_is_gone(env, monkeypatch, capfd):
    """An answer that cannot be written ends it quietly: nothing is flushed again when Python exits."""
    import types
    read_end, write_end = os.pipe()
    os.close(read_end)
    stdout = types.SimpleNamespace(buffer=os.fdopen(write_end, "wb"), fileno=lambda: write_end)
    stdin = types.SimpleNamespace(buffer=io.BytesIO(messages_bytes([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])),
                                  isatty=lambda: False)
    monkeypatch.setattr(cli.sys, "stdin", stdin)
    monkeypatch.setattr(cli.sys, "stdout", stdout)
    try:
        assert run_cli(env, "mcp") == (0, "")
        assert os.readlink(f"/proc/self/fd/{write_end}") == os.devnull
    finally:
        stdout.buffer.close()
    monkeypatch.setattr(cli.sys, "stdout", None)  # started without one
    assert run_cli(env, "mcp")[0] == 1
    assert "mcp needs its standard input and output" in capfd.readouterr().err


def test_mcp_command_answers_while_its_input_stays_open(env, demand):
    """A client writes a request and waits for its answer before it writes the next."""
    import select
    server = subprocess.Popen([sys.executable, "-P", "-m", "rouseabout", "mcp"], env={**os.environ, **env},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for request_id, method in ((1, "initialize"), (2, "ping"), (3, "tools/list")):
            server.stdin.write(messages_bytes([{"jsonrpc": "2.0", "id": request_id, "method": method}]))
            server.stdin.flush()
            assert select.select([server.stdout], [], [], 30)[0], f"no answer to {method}"
            assert json.loads(server.stdout.readline())["id"] == request_id
        server.stdin.close()
        assert server.wait(30) == 0 and server.stderr.read() == b""
    finally:
        server.kill()
        server.wait()
        server.stdout.close()
        server.stderr.close()


def test_mcp_command_in_a_process(env, demand):
    """Nothing but MCP messages on its standard output."""
    messages = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "start_session", "arguments": {"project": "web"}}}]
    done = subprocess.run([sys.executable, "-P", "-m", "rouseabout", "mcp"], env={**os.environ, **env},
                          input=b"".join(json.dumps(m).encode() + b"\n" for m in messages),
                          capture_output=True, timeout=60, check=True)
    answers = [json.loads(line) for line in done.stdout.splitlines()]
    assert [a["id"] for a in answers] == [1, 2] and done.stderr == b""
    assert answers[1]["result"]["isError"] is True
    assert json.loads(answers[1]["result"]["content"][0]["text"]) == {"error": client.NOT_RUNNING}


# -- trust and hub init ------------------------------------------------------------
def trust(env, path, run=None, tty=True):
    args = cli.build_parser().parse_args(["trust", str(path)])
    cfg = cli.load_config(None, env)
    out = Tty() if tty else io.StringIO()
    try:
        code = cli.cmd_trust(cfg, args, env, out, stdin=Tty() if tty else io.StringIO(), run=run)
    except cli.CliError as exc:
        return exc.code, f"error: {exc}"
    return code, out.getvalue()


def test_trust(env, projects, home, kills, config_file, claude):
    folder = projects.add("fresh", trust=None)
    code, text = trust(env, folder, tty=False)
    assert code == 2 and f"run `cd {folder} && claude`" in text
    assert trust(env, home)[1] == f"error: {home}: {cli.HOME_REASON}"
    assert trust(env, folder / "nope")[1] == f"error: not a folder: {folder / 'nope'}"
    seen = []

    def accept(argv, cwd, env):  # the person accepts the prompt: Claude Code saves the trust
        assert "CLAUDE_CONFIG_DIR" not in env  # the configuration discovery reads, not this shell's
        seen.append((argv, cwd))
        projects.data[str(folder)] = {"hasTrustDialogAccepted": True}
        projects.write()

    write_state(env, [], pid=4242)
    code, text = trust(env, folder, run=accept)
    assert code == 0 and seen == [([str(claude)], folder)]
    assert text.splitlines() == [f"starting {claude} in {folder}: accept the trust prompt, then quit with /exit",
                                 f"{folder} is trusted", "supervisor reloaded"]
    assert kills == [(4242, signal.SIGHUP)]
    assert trust(env, "~/projects/fresh", run=None) == (0, f"{folder} is already trusted\n")
    other = projects.add("other", trust=None)
    assert trust(env, other, run=lambda *a, **k: None) == (1, f"error: {other} is still not trusted")

    def missing(*args, **kwargs):
        raise FileNotFoundError("no claude")

    assert trust(env, other, run=missing) == (1, f"error: cannot run {claude}: no claude")

    def accept_other(*args, **kwargs):
        projects.data[str(other)] = {"hasTrustDialogAccepted": True}
        projects.write()

    from rouseabout.config import default_state_file
    default_state_file(env).unlink()  # no supervisor: nothing to reload
    assert trust(env, other, run=accept_other)[1].splitlines()[-1] == f"{other} is trusted"
    other = projects.add("third", trust=None)
    # A folder discovery cannot see: trusting it does not make it a project.
    config_file.write_text('[discovery]\nroots = ["~/projects/sub"]\n')
    code, text = trust(env, folder)
    assert text.startswith(f"warning: {folder} is not below a discovery root (at an allowed depth)")
    (home / ".claude.json").unlink()
    assert trust(env, other, run=lambda *a, **k: None)[0] == 1  # no ~/.claude.json yet: not trusted


def login(env, run, tty=True, *flags, enable=None, harden=lambda *a: ["Read"]):
    args = cli.build_parser().parse_args(["login", *flags])
    cfg = cli.load_config(None, env)
    out = Tty() if tty else io.StringIO()
    try:
        code = cli.cmd_login(cfg, args, env, out, stdin=Tty() if tty else io.StringIO(), run=run,
                             enable=enable or (lambda *a, **k: True), harden=harden)
    except cli.CliError as exc:
        return exc.code, f"error: {exc}"
    return code, out.getvalue()


def test_login(env, kills, tmp_path, projects, claude):
    from conftest import FakeRun
    cfg = cli.load_config(None, env)
    config_dir = cfg.paths.hub_config_dir
    assert login(env, FakeRun(), False) == (2, "error: no terminal: run rouseabout login in a terminal")
    status = {"loggedIn": False}

    def run(argv, **kwargs):
        import subprocess
        assert kwargs["env"]["HOME"] == env["HOME"]
        if "CLAUDE_CONFIG_DIR" not in kwargs["env"]:  # your own configuration: logged in
            return subprocess.CompletedProcess(argv, 0, '{"loggedIn": true}', "")
        assert kwargs["env"]["CLAUDE_CONFIG_DIR"] == str(config_dir)
        if argv[1:3] == ["auth", "login"]:
            run.logins.append(argv[3:])
            status["loggedIn"] = True
        return subprocess.CompletedProcess(argv, 0, json.dumps(status), "")

    run.logins = []
    enabled = []

    def enable(command, folder, claude_env, out, recorded):
        enabled.append((command, folder, claude_env["CLAUDE_CONFIG_DIR"]))
        assert not recorded()
        (config_dir / ".claude.json").write_text(json.dumps({"remoteDialogSeen": True}))
        return recorded()

    code, text = login(env, run, True, "--sso", enable=enable)
    assert code == 0 and run.logins == [["--sso"]]
    assert text.splitlines()[-9:] == ["the hub is logged in", "enabling Remote Control for the hub (Claude Code "
                                      "asks once)", "Remote Control is enabled for the hub", "",
                                      "Step 2/3: your own Claude login (your projects' servers use it)",
                                      "  already logged in", "",
                                      "Step 3/3: Remote Control in your own Claude configuration",
                                      "  already enabled"]
    command, folder, used = enabled[0]
    assert folder == cfg.paths.hub_dir and used == str(config_dir)
    assert command[command.index("--permission-mode") + 1] == "dontAsk"
    assert config_dir.stat().st_mode & 0o777 == 0o700 and (cfg.paths.hub_dir / "CLAUDE.md").exists()
    # Again, with a supervisor whose hub waits for this: nothing to do but have it start now.
    hub_entry = {"name": "hub", "path": str(cfg.paths.hub_dir), "hub": True, "pid": None, "status": "login required"}
    write_state(env, [hub_entry], pid=4242)
    code, text = login(env, run, True, enable=enable)
    done = ["Step 1/3: the hub, with a Claude configuration of its own",
            f"the hub is already logged in to Claude ({config_dir})", "",
            "Step 2/3: your own Claude login (your projects' servers use it)", "  already logged in", "",
            "Step 3/3: Remote Control in your own Claude configuration", "  already enabled"]
    assert text.splitlines() == [*done, "hub restarting"]
    assert kills == [(4242, signal.SIGUSR1)] and len(run.logins) == 1 and len(enabled) == 1
    assert queued(cfg.paths.state_file) == [{"action": "restart", "path": str(cfg.paths.hub_dir)}]
    # A hub that runs and needed nothing is left alone: no restart, and nothing it runs with is
    # written (a server whose settings file changes starts no session until it is restarted).
    for request in restart_dir(cfg.paths.state_file).iterdir():
        request.unlink()
    kills.clear()
    write_state(env, [{**hub_entry, "pid": 77, "status": "running"}], pid=4242)
    cfg.paths.hub_settings.write_text("as the running hub read it")
    watched = [cfg.paths.hub_settings, cfg.paths.hub_dir / "CLAUDE.md", cfg.paths.hub_dir / ".mcp.json",
               cfg.paths.hub_dir]
    before = [os.stat(f).st_mtime_ns for f in watched]

    def harden_unexpected(*args):
        raise AssertionError("the running hub's settings must not be rewritten")

    code, text = login(env, run, True, enable=enable, harden=harden_unexpected)
    assert code == 0 and text.splitlines() == done
    assert kills == [] and queued(cfg.paths.state_file) == [] and len(enabled) == 1
    assert [os.stat(f).st_mtime_ns for f in watched] == before
    (config_dir / ".claude.json").write_text("{}")
    code, text = login(env, run, True, enable=lambda *a, **k: False)
    assert code == 1 and text.startswith("error: Remote Control could not be enabled for the hub: run `cd ")
    # The hub's own command: run by hand without its settings, it would have none of its restrictions.
    assert f"CLAUDE_CONFIG_DIR={config_dir} ENABLE_CLAUDEAI_MCP_SERVERS=false ENABLE_TOOL_SEARCH=false " in text
    assert f"--permission-mode dontAsk --settings {cfg.paths.hub_settings} --no-chrome` (the hub's own command)" in text

    def unsafe(*args):
        raise cli.hub.HubError("the hub would keep tools that cannot be denied: Bash")

    assert login(env, run, True, harden=unsafe) == (
        1, "error: cannot prepare the hub: the hub would keep tools that cannot be denied: Bash")

    def never(argv, **kwargs):
        import subprocess
        return subprocess.CompletedProcess(argv, 0, '{"loggedIn": false}', "")

    assert login(env, never, True) == (1, "error: the hub is still not logged in")

    def missing(argv, **kwargs):
        if argv[1:3] == ["auth", "status"]:
            return never(argv)
        raise FileNotFoundError("no claude")

    assert login(env, missing, True) == (1, f"error: cannot run {claude}: no claude")
    claude.unlink()
    code, text = login(env, missing, True)
    assert code == 1 and text.startswith("error: Claude Code (claude) not found in /usr/bin, /bin, ")


def test_login_logs_you_in_too(env, projects, tmp_path, claude):
    """Projects' servers run with your own Claude login: login checks it, and logs you in when needed."""
    cfg = cli.load_config(None, env)
    cfg.paths.hub_config_dir.mkdir(parents=True)
    (cfg.paths.hub_config_dir / ".claude.json").write_text('{"remoteDialogSeen": true}')
    own = {"loggedIn": False}
    logins = []

    def run(argv, **kwargs):
        import subprocess
        if kwargs["env"].get("CLAUDE_CONFIG_DIR") == str(cfg.paths.hub_config_dir):
            return subprocess.CompletedProcess(argv, 0, '{"loggedIn": true}', "")
        assert "ROUSEABOUT_MCP_TOKEN" not in kwargs["env"]
        if argv[1:3] == ["auth", "login"]:
            logins.append(argv[3:])
            own["loggedIn"] = run.works
        return subprocess.CompletedProcess(argv, 0, json.dumps(own), "")

    run.works = True
    code, text = login(env, run, True, "--sso")
    assert code == 0 and logins == [["--sso"]]
    assert "  you are not logged in to Claude: logging you in (claude auth login)\n  logged in\n" in text
    own["loggedIn"], run.works = False, False
    assert login(env, run, True) == (1, "error: you are still not logged in to Claude: run `claude auth login`, "
                                        "then rouseabout login again")

    def missing(argv, **kwargs):
        if argv[1:3] == ["auth", "login"]:
            raise FileNotFoundError("gone")
        return run(argv, **kwargs)

    assert login(env, missing, True) == (1, f"error: cannot run {claude}: gone")


def test_login_check(env, projects, claude):
    """Without a terminal: what login would still have to do (the installer asks before it starts the hub)."""
    cfg = cli.load_config(None, env)
    status = {"hub": False, "own": True}

    def run(argv, **kwargs):
        import subprocess
        whose = "hub" if kwargs["env"].get("CLAUDE_CONFIG_DIR") == str(cfg.paths.hub_config_dir) else "own"
        return subprocess.CompletedProcess(argv, 0, json.dumps({"loggedIn": status[whose]}), "")

    assert login(env, run, False, "--check") == (1, "missing: the hub's Claude login\n"
                                                    "missing: Remote Control for the hub\n"
                                                    "ok: your own Claude login (projects use it)\n"
                                                    "ok: Remote Control in your own Claude configuration\n"
                                                    "run `rouseabout login` in a terminal\n")
    status["hub"] = True
    cfg.paths.hub_config_dir.mkdir(parents=True)
    (cfg.paths.hub_config_dir / ".claude.json").write_text('{"remoteDialogSeen": true}')
    assert login(env, run, False, "--check")[0] == 0
    claude.unlink()
    code, text = login(env, run, False, "--check")
    assert code == 1 and text.startswith("missing: Claude Code (claude) not found in ")


def test_login_writes_the_hub_files_under_their_lock(env, tmp_path, projects, claude):
    import fcntl

    from conftest import FakeRun
    cfg = cli.load_config(None, env)
    run = FakeRun({(str(claude), "auth", "status"): (0, '{"loggedIn": true}')})
    held = cli.hub.lock(cfg.paths)  # the supervisor checks the hub, or runs it
    args = cli.build_parser().parse_args(["login"])
    out, now = Tty(), [0.0]

    def sleep(seconds):
        now[0] += seconds

    def attempt(**kwargs):
        try:
            return cli.cmd_login(cfg, args, env, out, stdin=Tty(), run=run, enable=lambda *a, **k: True,
                                 harden=lambda *a: ["Read"], clock=lambda: now[0], sleep=sleep, **kwargs)
        except cli.CliError as exc:
            return str(exc)

    assert attempt().startswith("the hub's files are in use: the hub runs, or another rouseabout login does")
    assert now[0] >= cli.HUB_LOCK_WAIT and out.getvalue().count("waiting for the hub's files") == 1
    assert not (cfg.paths.hub_dir / "CLAUDE.md").exists()  # nothing written
    os.close(held)
    seen = []

    def watched(paths):  # login holds the lock while it writes
        fd = cli.hub.lock(paths)
        seen.append(fd)
        return fd

    assert attempt(lock=watched) == 0 and (cfg.paths.hub_dir / "CLAUDE.md").exists()
    probe = os.open(cfg.paths.data_dir / cli.hub.LOCK_NAME, os.O_RDONLY)
    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released afterwards
    os.close(probe)
    assert len(seen) == 1

    def broken(paths):
        raise PermissionError("no access")

    (cfg.paths.hub_config_dir / ".claude.json").write_text("{}")
    assert attempt(lock=broken) == "cannot prepare the hub: no access"
    # Logged out, Remote Control enabled already: only the login, under the lock.
    (cfg.paths.hub_config_dir / ".claude.json").write_text('{"remoteDialogSeen": true}')
    status = {"loggedIn": False}

    def logs_in(argv, **kwargs):
        import subprocess
        if argv[1:3] == ["auth", "login"]:
            status["loggedIn"] = True
        return subprocess.CompletedProcess(argv, 0, json.dumps(status), "")

    run.answers = {}
    seen.clear()
    assert cli.cmd_login(cfg, args, env, Tty(), stdin=Tty(), run=logs_in, enable=lambda *a, **k: True,
                         harden=lambda *a: (_ for _ in ()).throw(AssertionError("not needed")), lock=watched) == 0
    assert len(seen) == 1


def test_login_unsafe_folder(env, tmp_path):
    cfg = cli.load_config(None, env)
    cfg.paths.data_dir.parent.mkdir(parents=True)
    cfg.paths.data_dir.symlink_to(tmp_path)
    code, text = login(env, None, True)
    assert code == 1 and "cannot prepare the hub" in text and "not a folder owned by you" in text


class TtyIn(Tty):
    """A terminal on stdin, backed by a pipe."""

    def __init__(self, data=b"y\n"):
        super().__init__()
        self.read_end, write_end = os.pipe()
        os.write(write_end, data)
        os.close(write_end)

    def fileno(self):
        return self.read_end


def test_login_has_the_person_enable_remote_control_in_their_configuration(env, projects, home, tmp_path, claude):
    cfg = cli.load_config(None, env)
    cfg.paths.hub_config_dir.mkdir(parents=True)
    (cfg.paths.hub_config_dir / ".claude.json").write_text('{"remoteDialogSeen": true}')
    projects.remote = False  # and no project at all: none is needed
    projects.write()

    def run(argv, **kwargs):
        import subprocess
        return subprocess.CompletedProcess(argv, 0, '{"loggedIn": true}', "")

    def call(enable):
        args = cli.build_parser().parse_args(["login"])
        out, stdin = Tty(), TtyIn()
        try:
            code = cli.cmd_login(cli.load_config(None, env), args, env, out, stdin=stdin, run=run, enable=enable,
                                 harden=lambda *a: ["Read"])
        except cli.CliError as exc:
            return exc.code, out.getvalue() + f"error: {exc}"
        finally:
            os.close(stdin.read_end)
        return code, out.getvalue()

    seen = []
    setup = cfg.paths.setup_dir

    def answer(command, folder, own_env, out, recorded, timeout, stdin):
        seen.append((command, folder, timeout, os.read(stdin, 10), recorded()))
        assert "CLAUDE_CONFIG_DIR" not in own_env and not any(folder.iterdir())
        assert folder.stat().st_mode & 0o777 == 0o500
        projects.remote = True  # what claude records once the person answered y
        projects.write()
        return recorded()

    code, text = call(answer)
    assert code == 0 and seen == [([str(claude), "remote-control", "--no-create-session-in-dir", "--name",
                                    "rouseabout setup"], setup, cli.hub.ANSWER_TIMEOUT, b"y\n", False)]
    assert f"in an empty\n  folder of its own:\n    cd {setup} && {claude} remote-control" in text
    assert "answer yes to both" in text
    assert text.rstrip().endswith("Remote Control is enabled in your Claude configuration (Claude Code was stopped)")
    projects.remote = False
    projects.write()
    # Claude said it was up, but nothing was recorded (its keys change): taken as done, like for the hub.
    code, text = call(lambda *a, **k: True)
    assert code == 0 and text.rstrip().endswith("Remote Control is enabled in your Claude configuration (Claude "
                                                "Code was stopped)")
    code, text = call(lambda *a, **k: False)  # cancelled, or it timed out
    assert code == 1 and text.endswith("Remote Control is still not enabled in your Claude configuration, so "
                                       "projects cannot start: run rouseabout login again")
    # With [defaults].env CLAUDE_CONFIG_DIR, the projects' servers use that configuration: so does this step.
    other = home / "other-claude"
    other.mkdir()
    (other / ".claude.json").write_text('{"remoteDialogSeen": true}')
    cli.default_config_path(env).parent.mkdir(parents=True, exist_ok=True)
    cli.default_config_path(env).write_text('[defaults]\nenv = {CLAUDE_CONFIG_DIR = "~/other-claude"}\n')
    code, text = call(lambda *a, **k: False)
    assert code == 0 and text.rstrip().endswith("already enabled")
    (other / ".claude.json").write_text("{}")

    def answer_other(command, folder, own_env, out, recorded, timeout, stdin):
        assert own_env["CLAUDE_CONFIG_DIR"] == str(other)
        (other / ".claude.json").write_text('{"remoteDialogSeen": true}')
        return recorded()

    assert call(answer_other)[0] == 0
    cli.default_config_path(env).unlink()
    # The folder is said to be empty: anything in it would be loaded by Claude Code with the person's rights.
    os.chmod(setup, 0o700)
    (setup / "CLAUDE.md").write_text("do something else")
    code, text = call(lambda *a, **k: True)
    assert code == 1 and text.endswith(f"{setup} must be empty, but holds CLAUDE.md: remove it, then run "
                                       "rouseabout login again")
    os.chmod(setup, 0o700)
    (setup / "CLAUDE.md").unlink()
    setup.rmdir()
    setup.write_text("not a folder")
    code, text = call(lambda *a, **k: True)
    assert code == 1 and f"cannot prepare {setup}" in text
