# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""Every process a server starts stays under control: strays are found and stopped, one supervisor only."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import FAKE_PID, Clock, Recorder, calls, fake_proc, wait_for
from rouseabout import procscan
from rouseabout import supervisor as sv
from rouseabout.activation import open_file, save_open

PROC = Path("/proc")
pytestmark = pytest.mark.usefixtures("server_launch")


class Tracked:
    """Stands in for the Popen of a running server."""

    def __init__(self, pid):
        self.pid = pid

    def poll(self):
        return 0


# -- procscan -------------------------------------------------------------------------
def test_process_table_env_and_alive(tmp_path):
    proc = tmp_path / "proc"
    fake_proc(proc, 10, ["claude", "rc"], "/p", 1, sid=10, env={"A": "1", "OWNER": "/run/x"})
    fake_proc(proc, 11, ["zombie"], "/p", 10, sid=10, state="Z")
    (proc / "12").mkdir()  # gone while scanning
    (proc / "13").mkdir()
    (proc / "13" / "stat").write_text("13 (x) S")  # unreadable fields
    (proc / "self").mkdir()
    table = procscan.process_table(proc)
    assert table == {10: procscan.ProcInfo(1, 10, 10, "S"), 11: procscan.ProcInfo(10, 10, 10, "Z")}
    assert procscan.has_env(10, "OWNER", "/run/x", proc) and not procscan.has_env(10, "OWNER", "/run", proc)
    assert not procscan.has_env(11, "OWNER", "/run/x", proc)  # no environ
    assert procscan.env_of(10, ("OWNER", "A", "MISSING"), proc) == {"OWNER": "/run/x", "A": "1"}
    assert procscan.env_of(11, ("OWNER",), proc) == {}
    (proc / "10" / "environ").write_bytes(b"A=1\0A=2\0novalue\0OWNER=/run/x=y\0")  # the first one counts
    assert procscan.env_of(10, ("OWNER", "A", "novalue"), proc) == {"A": "1", "OWNER": "/run/x=y"}
    assert procscan.alive(10, proc) and not procscan.alive(11, proc) and not procscan.alive(99, proc)


def test_marked_servers_are_never_taken_for_manual_ones(tmp_path):
    proc = tmp_path / "proc"
    fake_proc(proc, 20, ["claude", "remote-control"], "/p/a", 1, sid=20, env={"OWNER": "/run/x"})
    fake_proc(proc, 21, ["claude", "remote-control"], "/p/b", 1, sid=21, env={"OWNER": "/run/other"})
    found = procscan.find_external_servers({Path("/p/a"), Path("/p/b")}, 5, proc, ("OWNER", "/run/x"))
    assert found == {Path("/p/b"): 21}


# -- which processes are strays ------------------------------------------------------
@pytest.fixture
def sup(env, load, fake_claude, tmp_path):
    script, _ = fake_claude
    made = []

    def _make(proc_root, extra=""):
        cfg = load(f'[supervisor]\nclaude_bin = "{script}"\nstop_timeout = "1s"\n{extra}')
        s = sv.Supervisor(cfg, env={**os.environ, **env}, log=Recorder(), clock=Clock(), wall=time.time,
                          proc_root=proc_root)
        made.append(s)
        return s
    yield _make
    for s in made:
        s.stop_children([c for c in s.children.values() if not isinstance(c.proc, Tracked)])


def test_strays_by_server_mark(sup, tmp_path, home):
    proc = tmp_path / "proc"
    s = sup(proc)
    s.sync()
    live = s.children[home / ".local"] = sv.Child(home / ".local", s.cfg.defaults, proc=Tracked(FAKE_PID + 100),
                                                  server_id="live")
    stopped = s.children[home / ".cache"] = sv.Child(home / ".cache", s.cfg.defaults, server_id="stopped")
    mark = {sv.OWNER_VAR: s.owner, sv.SERVER_VAR: "live"}
    gone = {sv.OWNER_VAR: s.owner, sv.SERVER_VAR: "gone"}
    rc, n = ["claude", "remote-control"], FAKE_PID
    # A running server and what it started, wherever it went: all left alone.
    fake_proc(proc, n + 100, rc, "/p", 1, sid=n + 100, env=mark)
    fake_proc(proc, n + 101, ["claude", "--print"], "/p", n + 100, sid=n + 100, env=mark)  # its session
    fake_proc(proc, n + 102, ["bash", "-c", "make"], "/p", n + 101, sid=n + 102, env=mark)  # a command of it
    fake_proc(proc, n + 103, ["npm", "run", "dev"], "/p", 1, sid=n + 199, env=mark)  # left by a command (shell gone)
    fake_proc(proc, n + 104, ["tmux"], "/p", 1, sid=n + 104, env=mark)  # detached by a session
    # A server that is gone (killed, or its supervisor died): everything with its mark.
    fake_proc(proc, n + 200, rc, "/p", 1, sid=n + 200, env=gone)  # still up, but nobody tracks it
    fake_proc(proc, n + 201, ["claude", "--print"], "/p", n + 200, sid=n + 200, env=gone)
    fake_proc(proc, n + 202, ["bash", "-c", "make"], "/p", 1, sid=n + 202, env=gone)  # leads its session, alive
    fake_proc(proc, n + 203, ["sleep"], "/p", 1, sid=n + 299, env=gone)
    fake_proc(proc, n + 204, ["zombie"], "/p", 1, sid=n + 200, env=gone, state="Z")
    fake_proc(proc, n + 300, ["sleep"], "/p", 1, sid=n + 300, env={sv.OWNER_VAR: s.owner})  # no server mark at all
    fake_proc(proc, n + 301, ["sleep"], "/p", 1, sid=n + 301, env={**mark, sv.SERVER_VAR: "stopped"})
    # Not this supervisor's.
    fake_proc(proc, n + 400, ["vim"], "/p", 1, sid=n + 400)
    fake_proc(proc, n + 500, rc, "/p", 1, sid=n + 500, env={sv.OWNER_VAR: "/run/other", sv.SERVER_VAR: "gone"})
    fake_proc(proc, os.getpid(), ["rouseabout"], "/p", 1, sid=n + 300, env=gone)  # the supervisor itself
    assert s.marks()[n + 102] == ("live", n + 102)
    assert list(s.strays()) == [n + 200, n + 201, n + 202, n + 203, n + 300, n + 301]
    assert s.strays()[n + 200] == "gone" and s.strays()[n + 300] == ""
    live.server_id = ""  # no mark to go by (never the case for a started server): nothing is its own
    assert n + 300 in s.strays() and n + 101 in s.strays()
    assert stopped.proc is None


# -- with real processes ------------------------------------------------------------------
def spawn(args, env, **kwargs):
    return subprocess.Popen(args, env={"PATH": "/usr/bin:/bin", **env}, stdout=subprocess.PIPE, text=True,
                            start_new_session=True, **kwargs)


def background(script, env):
    """A process whose session leader (a shell) has already exited, like what a command leaves behind."""
    shell = spawn(["sh", "-c", f"{script} >/dev/null & echo $!"], env)
    pid = int(shell.stdout.readline())
    shell.wait()
    shell.stdout.close()
    return pid


def test_stop_strays_real_processes(sup, tmp_path, home):
    s = sup(PROC)
    gone = {sv.OWNER_VAR: s.owner, sv.SERVER_VAR: "gone"}
    live = {sv.OWNER_VAR: s.owner, sv.SERVER_VAR: "live"}
    server = spawn([sys.executable, "-c", "import time; time.sleep(60)"], gone)  # a server nobody tracks
    session = background("sleep 60", gone)
    stubborn = background("(trap '' TERM; exec sleep 60)", gone)
    command = spawn(["sleep", "60"], gone)  # leads its own session, alive: a command whose session was killed
    running = spawn(["sleep", "60"], live)  # a running server...
    s.children[home / ".local"] = sv.Child(home / ".local", s.cfg.defaults, proc=Tracked(running.pid),
                                           server_id="live")
    its_command = spawn(["sleep", "60"], live)  # ...its command, in a session of its own
    its_background = background("sleep 60", live)  # ...and what a command of it left behind
    unmarked = background("sleep 60", {})
    foreign = background("sleep 60", {sv.OWNER_VAR: "/run/other", sv.SERVER_VAR: "gone"})
    keep = [running.pid, its_command.pid, its_background, unmarked, foreign]
    try:
        started = time.monotonic()
        assert s.stop_strays() == sorted([server.pid, session, stubborn, command.pid])
        assert time.monotonic() - started >= 1  # the stubborn one waited for stop_timeout, then SIGKILL
        assert wait_for(lambda: not any(procscan.alive(p) for p in (server.pid, session, stubborn, command.pid)))
        assert all(procscan.alive(p) for p in keep)
        assert s.stop_strays() == []
        assert any("stopping 4 process(es) left by servers that are gone" in m for m in s.log.messages())
    finally:
        for pid in keep:
            os.kill(pid, signal.SIGKILL)
        for proc in (server, command, running, its_command):
            proc.wait()
            proc.stdout.close()


@pytest.mark.parametrize("new_owner", ["not ours", "a running server's"])
def test_a_pid_taken_by_another_process_is_not_killed(sup, tmp_path, monkeypatch, new_owner):
    """Between SIGTERM and SIGKILL a stray may exit and its number go to another process: one that is
    not ours, or one that a running server of this supervisor started (same owner, another server id)."""
    proc = tmp_path / "proc"
    s = sup(proc)
    monkeypatch.setattr(sv, "STRAY_KILL_WAIT", 0.05)
    s.cfg.supervisor.stop_timeout = 0.05
    fake_proc(proc, FAKE_PID + 1, ["sleep"], "/p", 1, sid=FAKE_PID + 1,
              env={sv.OWNER_VAR: s.owner, sv.SERVER_VAR: "gone"})
    taken = b"" if new_owner == "not ours" else f"{sv.OWNER_VAR}={s.owner}\0{sv.SERVER_VAR}=live\0".encode()
    sent = []

    def kill(pid, sig):
        sent.append((pid, sig))
        (proc / str(pid) / "environ").write_bytes(taken)  # the number now belongs to something else

    monkeypatch.setattr(sv.os, "kill", kill)
    monkeypatch.setattr(s, "strays", lambda: {FAKE_PID + 1: "gone"} if not sent else {})
    assert s.stop_strays() == [FAKE_PID + 1] and sent == [(FAKE_PID + 1, signal.SIGTERM)]


def test_what_strays_start_while_stopped_is_stopped_too(sup, tmp_path, monkeypatch):
    """Each pass signals the strays it found: one more pass takes what they started meanwhile."""
    s = sup(tmp_path / "proc")
    monkeypatch.setattr(sv, "STRAY_KILL_WAIT", 0.0)
    s.cfg.supervisor.stop_timeout = 0.0
    rounds = iter([{FAKE_PID + 1: "gone"}, {FAKE_PID + 1: "gone", FAKE_PID + 2: "gone"}, {FAKE_PID + 2: "gone"}])
    monkeypatch.setattr(s, "strays", lambda: next(rounds))
    sent = []
    monkeypatch.setattr(sv.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    assert s.stop_strays() == [FAKE_PID + 1, FAKE_PID + 2]
    assert [pid for pid, sig in sent if sig == signal.SIGTERM] == [FAKE_PID + 1, FAKE_PID + 2]  # once each
    # A few passes only: what keeps starting more is left to the next cleanup.
    endless = iter(range(FAKE_PID + 10, FAKE_PID + 20))
    monkeypatch.setattr(s, "strays", lambda: {next(endless): "gone"})
    assert len(s.stop_strays()) == sv.STRAY_ROUNDS


def started(log, key):
    return next(c[key] for c in calls(log) if key in c)


def test_server_killed_alone_takes_what_it_started_along(sup, fake_claude, projects, home):
    _, log = fake_claude
    alpha = projects.add("alpha")
    s = sup(PROC)
    s.env["FAKE_SESSION"] = "command"
    save_open(open_file(s.cfg.paths.state_file), {alpha: 1.0})
    s.opened = {alpha: 1.0}
    s.sync()
    s.hub_child.next_start = float("inf")
    s.step()
    child = s.children[alpha]
    assert wait_for(lambda: any("command" in c for c in calls(log)))
    session, command, left, helper = (started(log, key) for key in ("session", "command", "background", "helper"))
    table = procscan.process_table()
    assert table[session].sid == table[helper].sid == child.proc.pid  # in their server's process session
    assert table[command].sid == command and table[left].sid not in table  # as Claude Code runs commands
    # While the server runs, whatever it started stays, and the server counts as working.
    assert s.stop_strays() == [] and all(procscan.alive(p) for p in (session, command, left, helper))
    assert s.idle_for(child) is None and s.close_path(alpha, force=False).startswith("its sessions are working")
    os.kill(command, signal.SIGKILL)
    os.kill(left, signal.SIGKILL)
    assert wait_for(lambda: s.idle_for(child) is not None)  # the helper alone is no work
    again = subprocess.Popen(["sleep", "60"], start_new_session=True,
                             env={sv.OWNER_VAR: s.owner, sv.SERVER_VAR: child.server_id})
    first = child.proc
    for pid in (first.pid, session):  # an OOM kill, say: nothing is left to stop the session's command
        os.kill(pid, signal.SIGKILL)
    first.wait()
    assert procscan.alive(again.pid) and procscan.alive(helper)
    s.reap()
    assert wait_for(lambda: again.poll() is not None and not procscan.alive(helper))
    assert child.proc is None and child.last_error.startswith("exited with code -9")
    assert any("process(es) left by servers that are gone" in m for m in s.log.messages())
    s.clock.now = child.next_start
    s.step()
    assert child.proc is not None and child.proc is not first


def test_closing_a_server_stops_a_session_that_ignores_sigterm(sup, fake_claude, projects):
    _, log = fake_claude
    alpha = projects.add("alpha")
    s = sup(PROC)
    s.env["FAKE_SESSION"] = "stubborn"
    s.open_path(alpha)
    s.sync()
    s.hub_child.next_start = float("inf")
    s.step()
    assert wait_for(lambda: any("ready" in c for c in calls(log)))  # it ignores SIGTERM by now
    session = started(log, "session")
    began = time.monotonic()
    s.close(s.children[alpha], "closed for the test")
    assert not procscan.alive(session) and time.monotonic() - began >= 1  # SIGKILL after stop_timeout
    assert alpha not in s.children


def test_closing_a_server_stops_what_its_sessions_started(sup, fake_claude, projects):
    _, log = fake_claude
    alpha = projects.add("alpha")
    s = sup(PROC)
    s.env["FAKE_SESSION"] = "command"
    s.open_path(alpha)
    s.sync()
    s.hub_child.next_start = float("inf")
    s.step()
    assert wait_for(lambda: any("command" in c for c in calls(log)))
    everything = [started(log, key) for key in ("session", "command", "background", "helper")]
    assert s.close_path(alpha, force=True) is None
    assert wait_for(lambda: not any(procscan.alive(p) for p in everything))


# -- one supervisor per state folder ---------------------------------------------------------
def test_one_supervisor_per_state_folder(tmp_path):
    folder = tmp_path / "state"
    folder.mkdir(mode=0o700)
    fd = sv.acquire_lock(folder)
    try:
        assert (folder / sv.LOCK_NAME).read_text() == f"{os.getpid()}\n"
        assert (folder / sv.LOCK_NAME).stat().st_mode & 0o777 == 0o600
        with pytest.raises(sv.AlreadyRunning, match=f"another supervisor \\(pid {os.getpid()}\\) already uses"):
            sv.acquire_lock(folder)
    finally:
        os.close(fd)
    os.close(sv.acquire_lock(folder))  # free again
    (folder / sv.LOCK_NAME).unlink()
    (folder / sv.LOCK_NAME).symlink_to(tmp_path / "elsewhere")
    with pytest.raises(OSError):
        sv.acquire_lock(folder)


# -- the whole supervisor, killed and started again -----------------------------------------
def supervisor_process(env, config):
    return subprocess.Popen([sys.executable, "-P", "-m", "rouseabout", "--config", str(config), "run"],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def test_supervisor_killed_then_started_again(env, load, fake_claude, projects, tmp_path):
    script, log = fake_claude
    alpha = projects.add("alpha")
    config = tmp_path / "rc.toml"
    config.write_text(f'[discovery]\nroots = ["~/projects"]\n[supervisor]\nclaude_bin = "{script}"\n'
                      'stop_timeout = "2s"\n[defaults]\nlaunch = "server"\n')
    cfg = load(None)
    full_env = {**os.environ, **env, "FAKE_SESSION": "command", "FAKE_LOG": str(log),
                "PYTHONPATH": str(Path(sv.__file__).parents[1])}
    save_open(open_file(cfg.paths.state_file), {alpha: 1.0})

    def servers():
        """Every fake claude server, session and process started by a session that is alive now."""
        return {c[key]: c for c in calls(log) for key in ("pid", "session", "server", "command", "background",
                                                          "helper")
                if key in c and isinstance(c[key], int) and procscan.alive(c[key])}

    first = supervisor_process(full_env, config)
    try:
        assert wait_for(lambda: len({c["command"] for c in calls(log) if "command" in c}) == 2, timeout=30)
        old = set(servers())
        assert len(old) == 10  # the hub and alpha, each with a session, its command and helper, and a leftover
        second = supervisor_process(full_env, config)  # while the first runs: refused
        assert second.wait(20) == 75 and "already uses" in second.stdout.read()
        second.stdout.close()
        first.kill()  # no shutdown at all
        first.wait()
        first.stdout.close()
        assert all(procscan.alive(p) for p in old)  # left running: nothing outside systemd stops them
        third = supervisor_process(full_env, config)
        assert wait_for(lambda: not any(procscan.alive(p) for p in old), timeout=30)
        assert wait_for(lambda: len({c["command"] for c in calls(log) if "command" in c}) == 4, timeout=30)
        new = set(servers())
        assert len(new) == 10 and not new & old
        state = json.loads(cfg.paths.state_file.read_text())
        assert sorted(p["name"] for p in state["projects"] if p["status"] == "running") == ["alpha", "hub"]
        third.send_signal(signal.SIGTERM)
        output = third.communicate(timeout=30)[0]
        assert third.returncode == 0, output
        assert "process(es) left by servers that are gone" in output
        assert not any(procscan.alive(p) for p in new)  # a clean stop leaves nothing
    finally:
        for pid in servers():
            os.kill(pid, signal.SIGKILL)
        if first.poll() is None:
            first.kill()
