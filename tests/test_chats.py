# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""Projects that run chats (`launch = "chat"`, the default): their host, and what the supervisor does with it."""

import json
import os
import shutil
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import Clock, FakeRun, Recorder, calls, wait_for
from rouseabout import chats, cli, client, hub, procscan, service, transcripts
from rouseabout import supervisor as sv
from rouseabout.activation import old_open_file, save_open
from rouseabout.config import ConfigError, ServerOptions
from rouseabout.discovery import encode_project_path
from rouseabout.mcp import ToolError

OWN = ["rouseabout"]


# -- what is started ---------------------------------------------------------------------
def test_the_default_is_chats_and_an_option_brings_the_server_back(load):
    assert load("").defaults.launch == "chat"
    cfg = load('[defaults]\nlaunch = "server"\n')
    assert cfg.defaults.launch == "server" and cfg.hub_options().launch == "server"
    assert cfg.hub_options().extra_args == ()
    assert load("").hub_options().launch == "chat"  # the hub runs as the projects do
    assert load("").hub_options().extra_args == ("--tools=Read",)
    assert load("").hub_options("server") == cfg.hub_options()
    with pytest.raises(ConfigError, match="launch"):
        load('[defaults]\nlaunch = "tmux"\n')


def test_commands(load):
    paths, path = load("").paths, Path("/p/work/api")
    file = sv.chats_file(paths, path)
    assert file.parent == paths.data_dir / "chats"  # not in the runtime folder, which a reboot empties
    assert sv.server_command("claude", path, ServerOptions(), paths, OWN) == [
        "rouseabout", "_chats", f"--file={file}", "--name=api", "--capacity=32", "--", "claude"]
    opts = ServerOptions(permission_mode="plan", spawn="worktree", capacity=2, settings="/s.json", chrome="on",
                         name_template="{parent}/{name}",
                         extra_args=("-v", "--verbose", "--no-create-session-in-dir", "--create-session-in-dir"))
    assert sv.server_command("claude", path, opts, paths, OWN) == [
        "rouseabout", "_chats", f"--file={file}", "--name=work/api", "--capacity=2", "--worktree", "--", "claude",
        "--permission-mode", "plan", "--settings", "/s.json", "--chrome", "--verbose"]
    assert sv.server_command("claude", path, ServerOptions(chrome="off"), paths)[:len(service.own_command())] \
        == service.own_command()
    assert "--no-chrome" in sv.server_command("claude", path, ServerOptions(chrome="off"), paths)
    assert sv.server_command("claude", path, ServerOptions(launch="server"), paths)[1] == "remote-control"


def test_full_access_does_not_wait_for_a_confirmation(tmp_path):
    """Claude Code asks to confirm it in a terminal: nobody would answer there."""
    state, path = tmp_path / "state.json", Path("/p/api")
    full = ServerOptions(permission_mode="bypassPermissions")
    target = Path(sv.settings_file(state, path, full))
    assert target.parent == tmp_path / "settings"
    sv.write_server_settings(target, full, None)
    assert json.loads(target.read_text()) == {"skipDangerousModePermissionPrompt": True}
    # Only then, and only for chats
    assert sv.settings_file(state, path, ServerOptions(permission_mode="plan")) == ""
    assert sv.settings_file(state, path, ServerOptions(launch="server", permission_mode="bypassPermissions")) == ""


def test_dry_run(env, projects, load, tmp_path):
    app = projects.add("app")
    claude = tmp_path / "claude"
    claude.write_text("#!/bin/sh\n")
    claude.chmod(0o755)
    cfg = load(f'[supervisor]\nclaude_bin = "{claude}"\n')
    save_open(cfg.paths.open_file, {app: 1.0})
    import io
    out = io.StringIO()
    assert cli.main(["run", "--dry-run"], env, out) == 0
    assert f"cd {app} && " in out.getvalue() and f"--name=app --capacity=32 -- {claude}\n" in out.getvalue()


# -- the file ------------------------------------------------------------------------------
def test_the_file_and_readiness(tmp_path):
    file = tmp_path / "c.json"
    assert chats.load(file) == {} and chats.running(file, "one") is None
    file.write_text("[]")
    assert chats.load(file) == {}
    file.write_text(json.dumps({"server": "one", "chats": [
        {"name": "a", "id": "1", "cwd": "/p", "connected": True}, {"name": "broken"}, 5]}))
    assert chats.running(file, "one") == [{"name": "a", "cwd": "/p", "connected": True, "working": None}]
    assert chats.running(file, "two") is None  # written by an earlier start
    assert chats.entries({"chats": 5}) == []
    chats.ask(file, {"add": "b"})
    assert [json.loads(f.read_text()) for f in chats.asks(file).iterdir()] == [{"add": "b"}]
    chats.forget(file, tmp_path, "x", 1.0, tmp_path)  # nor does what was asked for come back with the next start
    chats.forget(file, tmp_path, "x", 1.0, tmp_path)
    assert not file.exists() and list(chats.asks(file).iterdir()) == []
    up, down = {"connected": True}, {"connected": False}
    assert chats.ready([up]) and chats.ready([up, up], 2)
    assert chats.ready([down, up]) and chats.ready([down, up], 2)  # one that fails holds back no other
    assert not (chats.ready([up], 2) or chats.ready([up, down], 2) or chats.ready([down]) or chats.ready([])
                or chats.ready(None))


# -- a host ----------------------------------------------------------------------------------
@pytest.fixture
def host(env, projects, fake_claude, tmp_path, monkeypatch):
    script, _ = fake_claude
    folder = projects.add("app")
    made = []

    def _host(capacity=3, worktree=False, how="", server="one"):
        lines, clock = [], Clock()
        h = chats.Host(tmp_path / "run" / "chats" / "c.json", "app", capacity, worktree,
                       [str(script), "--permission-mode", "plan"], folder,
                       {**os.environ, **env, "ROUSEABOUT_SERVER": server, "FAKE_CHAT": how}, lines.append, clock)
        h.lines = lines
        made.append(h)
        return h

    yield _host
    for h in made:
        for chat in h.chats:
            if chat.proc is not None:
                chat.proc.kill()
                chat.proc.wait()


def until(h, check, timeout=10.0):
    """Run the host's rounds until `check()`; what the last one returned."""
    end = time.time() + timeout
    while time.time() < end:
        code = h.step()
        if check():
            return code
        time.sleep(0.02)
    raise AssertionError(f"timed out: {h.lines}")


def connected(h, n=1):
    return lambda: len(h.chats) == n and all(c.connected for c in h.chats)


def more(h, name=None):
    chats.ask(h.file, {"add": name})


def end(h):
    for chat in h.chats:
        chat.proc.terminate()
    h._on_stop()
    h._on_stop()  # a second signal changes nothing
    code = None
    limit = time.time() + 10
    while code is None and time.time() < limit:
        code = h.step()
        time.sleep(0.02)
    return code


def test_a_chat_starts_connects_and_comes_back(host, fake_claude):
    h = host()
    h.restore()
    until(h, connected(h))
    first = h.chats[0]
    call = calls(fake_claude[1])[0]
    assert call["chat"] == ["--remote-control=app", "--session-id", first.id, "--permission-mode", "plan"]
    assert call["tty"] and call["term"] and call["sid"] == os.getsid(0) and call["cwd"] == str(h.folder)
    assert chats.running(h.file, "one") == [{"name": "app", "cwd": str(h.folder), "connected": True, "working": False}]
    assert h.file.stat().st_mode & 0o777 == 0o600
    assert end(h) == 0

    again = host(server="two")
    again.restore()
    until(again, connected(again))
    assert calls(fake_claude[1])[1]["chat"][:3] == ["--remote-control=app", "--resume", first.id]
    assert "chat app: started again" in again.lines


def test_more_chats_up_to_capacity(host, fake_claude):
    h = host(capacity=2, worktree=True)
    h.restore()
    until(h, connected(h))
    more(h)
    more(h)
    until(h, connected(h, 2))
    assert [c.name for c in h.chats] == ["app", "app 2"]
    assert "no chat app added: capacity reached" in h.lines
    first, second = [c["chat"] for c in calls(fake_claude[1])]
    assert "--worktree" not in first and "--worktree" in second  # the first one works in the folder
    # The person closes the first one: the other stays, and its name is free again
    os.kill(h.chats[0].proc.pid, signal.SIGUSR2)
    until(h, lambda: len(h.chats) == 1)
    assert "chat app: closed" in h.lines
    more(h)
    until(h, connected(h, 2))
    assert [c.name for c in h.chats] == ["app 2", "app"]


def test_names(host, fake_claude):
    """The person's name for a chat, or the project's with a number; never twice the same."""
    h = host(capacity=9)
    more(h, "login bug")  # asked for before the host started: it is the first one
    h.restore()
    assert [(c.name, c.worktree) for c in h.chats] == [("login bug", False)]
    for name in ("Обзор PR", None, "login bug", None):
        more(h, name)
    h.obey()
    assert [c.name for c in h.chats] == ["login bug", "Обзор PR", "app", "app 2"]
    assert "no chat login bug added: it exists" in h.lines
    until(h, connected(h, 4))
    assert {c["chat"][0] for c in calls(fake_claude[1])} == {
        "--remote-control=login bug", "--remote-control=Обзор PR", "--remote-control=app", "--remote-control=app 2"}
    assert chats.name_problem("login bug") is None
    assert all(chats.name_problem(name) for name in ("", "  ", "a\nb", "x" * 81, "\x1b[1m"))


def test_one_chat_is_closed_with_what_it_left(host, fake_claude):
    h = host(how="command")
    h.restore()
    until(h, connected(h))
    h.env["FAKE_CHAT"] = ""
    more(h, "other")
    until(h, connected(h, 2))
    assert wait_for(lambda: len([c for c in calls(fake_claude[1]) if "left" in c]) == 2)
    left = [c["left"] for c in calls(fake_claude[1]) if "left" in c]
    chats.ask(h.file, {"close": "app"})
    chats.ask(h.file, {"close": "app"})
    chats.ask(h.file, {"what": 1})
    until(h, lambda: [c.name for c in h.chats] == ["other"])
    assert wait_for(lambda: not procscan.alive(left[0])) and procscan.alive(left[1])
    h.clock.now += chats.STOP_TIMEOUT
    until(h, lambda: not procscan.alive(left[1]))
    assert h.leftovers == {} and h.chats[0].proc.poll() is None  # the other one goes on


def test_a_chat_being_closed_when_the_host_stops_does_not_come_back(host):
    h = host(how="stubborn")
    h.restore()
    more(h)
    until(h, connected(h, 2))
    chats.ask(h.file, {"close": "app"})
    h.step()
    assert len(h.chats) == 2  # it still runs, and its name is free
    h._on_stop()
    again = host()
    again.restore()
    assert [c.name for c in again.chats] == ["app 2"]


def test_a_lowered_capacity_ends_no_chat(host):
    h = host()
    h.restore()
    more(h)
    h.obey()
    h.save()
    again = host(capacity=1)
    again.restore()
    more(again)
    again.obey()
    assert [c.name for c in again.chats] == ["app", "app 2"] and "no chat app added: capacity reached" in again.lines


def test_closing_a_chat_that_does_not_stop_or_does_not_run(host):
    h = host(how="stubborn")
    h.restore()
    until(h, connected(h))
    chats.ask(h.file, {"close": "app"})
    h.step()
    h.step()
    assert h.chats[0].proc is not None
    h.clock.now += chats.STOP_TIMEOUT
    assert until(h, lambda: not h.chats) == 0
    waiting = host(how="fail")
    waiting.file = h.file.with_name("other.json")
    waiting.restore()
    until(waiting, lambda: waiting.chats[0].failures and waiting.chats[0].proc is None)
    chats.ask(waiting.file, {"close": "app"})
    assert waiting.step() == 0 and waiting.chats == []


def test_the_last_chat_closed_ends_the_host(host):
    h = host()
    h.restore()
    until(h, connected(h))
    os.kill(h.chats[0].proc.pid, signal.SIGUSR2)
    assert until(h, lambda: not h.chats) == 0
    assert chats.running(h.file, "one") == []  # the next start begins a new one


def test_a_chat_that_fails_says_why(host):
    h = host(how="fail")
    h.restore()
    h.step()
    assert until(h, lambda: h.chats[0].proc is None) == 1
    assert "chat app: exited with code 1" in h.lines and "chat app: Workspace not trusted" in h.lines
    assert chats.running(h.file, "one") == [{"name": "app", "cwd": str(h.folder), "connected": False, "working": None}]


def test_a_chat_that_fails_next_to_another_starts_again(host):
    h = host()
    h.restore()
    more(h)
    until(h, connected(h, 2))
    h.clock.now += chats.HEALTHY_AFTER
    second = h.chats[1]
    second.failures = 4  # forgotten: it ran well
    second.proc.kill()
    until(h, lambda: second.proc is None)
    assert second.failures == 1 and second.retry_at == h.clock.now + chats.RETRY_BASE
    assert not any("xxx" in line for line in h.lines)  # never what a connected chat showed
    h.clock.now += chats.RETRY_BASE
    until(h, connected(h, 2))


def test_a_question_nobody_answers(host):
    h = host(how="ask")
    h.restore()
    until(h, lambda: "accept" in h.chats[0].screen)
    h.clock.now += chats.CONNECT_TIMEOUT
    assert until(h, lambda: h.chats[0].proc is None) == 1
    assert "chat app: not connected after 60s, stopping it" in h.lines and "chat app: Yes, I accept?" in h.lines


def test_a_conversation_is_not_logged(host, monkeypatch):
    """A resumed chat draws its conversation, in one line as the logs see it: they only get what is known to
    keep it from connecting."""
    secret = "what we talked about " * 300
    shown = "its screen is not logged, it shows the conversation"
    login = "\x1b[2CNot logged in\x1b[1C· Please run /login"
    for screen, why in ((secret, f"{shown}: `claude --resume"),
                        (secret + login, f"{shown}; it speaks of a missing login:"),
                        (secret + "Enable Remote Control? (y/n)", f"{shown}; it speaks of enabling Remote Control:"),
                        (secret + "Do you trust this folder?", f"{shown}; it speaks of trusting its folder:")):
        monkeypatch.setenv("FAKE_SCREEN", screen)
        h = host(how="ask")
        h.restore()
        transcripts.transcript(h.transcripts, h.folder, h.chats[0].id).parent.mkdir(parents=True, exist_ok=True)
        say(h, h.chats[0], "hello")
        until(h, lambda h=h: "talked" in h.chats[0].screen)
        h.clock.now += chats.CONNECT_TIMEOUT
        assert until(h, lambda h=h: h.chats[0].proc is None) == 1
        assert any(line.startswith(f"chat app: {why}") for line in h.lines)
        assert not any("talked" in line for line in h.lines)
        # The conversation may be about a login: the supervisor must not take that for the reason
        assert not any(sv.LOGIN_RE.search(line) or sv.REMOTE_RE.search(line) for line in h.lines)
        h.file.unlink()


def test_what_a_new_chat_asks_is_logged(host, monkeypatch):
    for screen, why in (("Not logged in · Please run /login", "it is not logged in to Claude"),
                        ("Enable Remote Control? (y/n)", 'it asks "Enable Remote Control?"'),
                        ("Do you trust this folder?", "it asks whether to trust its folder")):
        monkeypatch.setenv("FAKE_SCREEN", screen)
        h = host(how="ask")
        h.restore()
        until(h, lambda h=h: h.chats[0].screen.strip())
        h.clock.now += chats.CONNECT_TIMEOUT
        until(h, lambda h=h: h.chats[0].proc is None)
        assert h.lines[-1] == f"chat app: {why}"
        h.file.unlink()


def test_a_new_chat_someone_wrote_in_is_not_logged(host, monkeypatch):
    """Connected in a way the host does not know: its screen shows a conversation too."""
    monkeypatch.setenv("FAKE_SCREEN", "what we talked about")
    h = host(how="ask")
    h.restore()
    until(h, lambda: "talked" in h.chats[0].screen)
    transcripts.transcript(h.transcripts, h.folder, h.chats[0].id).parent.mkdir(parents=True, exist_ok=True)
    say(h, h.chats[0], "hello")
    h.clock.now += chats.CONNECT_TIMEOUT
    until(h, lambda: h.chats[0].proc is None)
    assert "its screen is not logged" in h.lines[-1] and not any("talked" in line for line in h.lines)


def test_a_new_chat_logs_short_lines(host, monkeypatch):
    monkeypatch.setenv("FAKE_SCREEN", "odd " * 1000 + "Accept?")
    h = host(how="ask")
    h.restore()
    until(h, lambda: "odd" in h.chats[0].screen)
    h.clock.now += chats.CONNECT_TIMEOUT
    until(h, lambda: h.chats[0].proc is None)
    assert max(map(len, h.lines)) <= len("chat app: ") + chats.LINE_KEPT
    assert h.lines[-1].endswith("odd Accept?")  # the question comes last


def test_a_chat_that_does_not_connect_is_asked_to_stop_first(host):
    """Killed at once, it could lose a login it is renewing."""
    h = host(how="stubborn-ask")
    h.restore()
    until(h, lambda: "accept" in h.chats[0].screen)
    chat = h.chats[0]
    h.clock.now += chats.CONNECT_TIMEOUT
    for _ in range(3):
        h.step()
        time.sleep(0.1)
    assert chat.proc is not None and h.lines.count("chat app: not connected after 60s, stopping it") == 1
    h.clock.now += chats.STOP_TIMEOUT
    assert until(h, lambda: chat.proc is None) == 1 and "chat app: exited with code -9" in h.lines


def test_a_chat_that_ends_before_it_connects_is_not_over(host):
    """Only a chat someone could write in was left with /exit; at a boot, the network may not be up yet."""
    h = host(how="ask")
    h.restore()
    until(h, lambda: "accept" in h.chats[0].screen)
    time.sleep(0.2)  # its handler is in place
    os.kill(h.chats[0].proc.pid, signal.SIGUSR2)
    assert until(h, lambda: h.chats[0].proc is None) == 1
    assert "chat app: exited with code 0" in h.lines and len(chats.entries(chats.load(h.file))) == 1


def test_connected_as_the_screen_says(host):
    h = host(how="screen")
    h.restore()
    until(h, connected(h))


def say(h, chat, text, at="2026-12-23T10:00:00Z"):
    """Someone writes in a chat: its transcript has a conversation."""
    file = transcripts.transcript(h.transcripts, chat.cwd, chat.id)
    file.write_text(json.dumps({"type": "user", "cwd": str(chat.cwd), "timestamp": at,
                                "message": {"content": text}}) + "\n")


def test_what_is_over_is_recorded_and_comes_back(host, fake_claude, tmp_path):
    """Stopped, left with /exit or /clear, its folder gone: each with why; one nobody wrote in is nothing."""
    h = host(capacity=9)
    h.wall = lambda: 5.0
    h.restore()
    for name in ("stopped", "left", "cleared", "empty"):
        more(h, name)
    until(h, connected(h, 5))
    by = {c.name: c for c in h.chats}
    ids = {n: c.id for n, c in by.items()}
    for name in ("stopped", "left", "cleared"):
        say(h, by[name], f"about {name}")
    for name in ("stopped", "stopped", "empty"):
        chats.ask(h.file, {"close": name})
    os.kill(by["left"].proc.pid, signal.SIGUSR2)
    until(h, lambda: {c.name for c in h.chats} == {"app", "cleared"})
    record = h.config_dir / "sessions" / f"{by['cleared'].proc.pid}.json"
    record.write_text(json.dumps({**json.loads(record.read_text()), "sessionId": "new"}))
    h.step()
    gone = chats.Chat("tree", "t", tmp_path / "tree")
    gone.cwd.mkdir()
    transcripts.transcript(h.transcripts, gone.cwd, "t").parent.mkdir()
    say(h, gone, "in a worktree")
    gone.cwd.rmdir()
    h.chats.append(gone)
    until(h, connected(h, 3))
    closed = {c["name"]: c for c in chats.entries(chats.load(h.file), "closed")}
    assert {n: (c["id"], c["why"]) for n, c in closed.items()} == {
        "stopped": (ids["stopped"], "stopped on request"), "left": (ids["left"], "left with /exit"),
        "cleared": (ids["cleared"], "its chat went on with another conversation (/clear, /resume)"),
        "tree": ("t", "its folder is gone")}
    assert closed["left"]["closed_at"] == 5.0 and closed["left"]["last_active"] == 1798020000.0
    # Brought back, in its folder, with its conversation; asked for twice, once
    for _ in range(2):
        chats.ask(h.file, {"add": "again", "resume": ids["left"], "cwd": closed["left"]["cwd"]})
    until(h, connected(h, 4))
    assert calls(fake_claude[1])[-1]["chat"][:3] == ["--remote-control=again", "--resume", ids["left"]]
    assert "no chat again added: it exists" in h.lines
    assert ids["left"] not in {c["id"] for c in chats.entries(chats.load(h.file), "closed")}


def test_a_conversation_open_elsewhere_is_not_opened_twice(host, monkeypatch, fake_claude):
    h = host()
    h.restore()
    chat, used = h.chats[0], {h.chats[0].id}
    monkeypatch.setattr(transcripts, "in_use", lambda _config: used)
    assert h.step() == 1 and chat.proc is None and "is open in another Claude Code" in h.lines[0]
    assert not calls(fake_claude[1])
    used.clear()  # closed there
    h.clock.now += chats.RETRY_BASE
    until(h, connected(h))


def test_a_waiting_chat_is_closed_with_its_conversation(host):
    h = host(how="fail")
    h.restore()
    transcripts.transcript(h.transcripts, h.folder, "x").parent.mkdir(exist_ok=True)
    say(h, h.chats[0], "hello")
    until(h, lambda: h.chats[0].proc is None and h.chats[0].failures)
    h.close("app")
    assert not h.chats and [c["why"] for c in h.closed] == ["stopped on request"]


def test_it_follows_the_chat(host, tmp_path):
    """/clear starts another session, a worktree another folder: both are what comes back."""
    h = host()
    h.restore()
    until(h, connected(h))
    chat = h.chats[0]
    os.write(chat.terminal, b"echoed\n")  # what a connected chat shows is read, and not kept
    time.sleep(0.1)
    h.step()
    assert chat.screen == ""
    record = h.config_dir / "sessions" / f"{chat.proc.pid}.json"
    data = json.loads(record.read_text())
    record.write_text(json.dumps({**data, "sessionId": "new", "cwd": str(tmp_path)}))
    h.step()
    assert (chat.id, chat.cwd) == ("new", tmp_path)
    record.write_text(json.dumps({**data, "sessionId": "other", "procStart": "1"}))  # a pid reused
    h.step()
    assert chat.id == "new"
    del data["procStart"]
    record.write_text(json.dumps({**data, "sessionId": "other"}))
    h.step()
    assert chat.id == "new"


def test_a_removed_worktree(host, tmp_path):
    h = host()
    h.file.parent.mkdir(parents=True, mode=0o700)
    h.file.write_text(json.dumps({"chats": [{"name": "app 2", "id": "old", "cwd": str(tmp_path / "gone")}]}))
    h.restore()
    until(h, connected(h))
    assert h.chats[0].name == "app 2" and h.chats[0].cwd == h.folder and h.chats[0].id != "old"
    assert any("is gone, and its conversation (old) with it" in line for line in h.lines)


def test_a_list_that_cannot_be_read_is_not_written_over(tmp_path):
    lines = []
    h = chats.Host(tmp_path / "c.json", "app", 3, False, ["claude"], tmp_path, {"HOME": str(tmp_path)}, lines.append)
    for broken in ("", '{"chats": [{"na', "[]"):
        h.file.write_text(broken)
        h.restore()
        h.save()
        assert h.file.with_suffix(".broken").read_text() == broken and "cannot be read" in lines.pop()
        assert [c["name"] for c in chats.entries(chats.load(h.file))] == ["app"]
        h.saved = ""
    h.restore()
    assert not lines


def test_claude_cannot_run(host, tmp_path):
    h = host()
    h.command = [str(tmp_path / "gone")]
    h.restore()
    assert h.step() == 1 and "chat app: cannot start" in h.lines[0]


def test_a_stop_is_passed_on(host):
    h = host()
    h.restore()
    until(h, connected(h))
    h._on_stop()  # only the host got the signal
    assert h.step() is None
    h.clock.now += chats.FORWARD_AFTER
    code = None
    limit = time.time() + 10
    while code is None and time.time() < limit:
        code = h.step()
        time.sleep(0.02)
    assert code == 0 and h.chats[0].proc is None


def test_the_command(host, env, monkeypatch, capsys, fake_claude):
    """`rouseabout _chats`, as the supervisor runs it."""
    h = host()
    monkeypatch.chdir(h.folder)
    full = {**os.environ, **env, "ROUSEABOUT_SERVER": "cmd"}
    argv = chats.host_command([], h.file, "app", 2, True, [str(fake_claude[0])])
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGUSR1)}

    def drive():
        wait_for(lambda: chats.ready(chats.running(h.file, "cmd")))
        chats.ask(h.file, {"add": None})
        os.kill(os.getpid(), signal.SIGUSR1)
        wait_for(lambda: chats.ready(chats.running(h.file, "cmd"), 2))
        for call in calls(fake_claude[1]):
            os.kill(call["pid"], signal.SIGTERM)
        os.kill(os.getpid(), signal.SIGTERM)

    thread = threading.Thread(target=drive)
    thread.start()
    try:
        assert cli.main(argv, full) in (0, 1)  # 1: the chats were seen gone before the signal
    finally:
        thread.join()
        for sig, handler in saved.items():
            signal.signal(sig, handler)
    assert "chat app 2: connected" in capsys.readouterr().out


# -- the supervisor -----------------------------------------------------------------------------
@pytest.fixture
def sup(env, load, projects, fake_claude, tmp_path):
    """A supervisor whose projects run chats, with real processes (the hub does not start)."""
    app = projects.add("app")
    created = []

    def _sup(extra="", run_cmd=None):
        cfg = load(f'[supervisor]\nclaude_bin = "{fake_claude[0]}"\nstop_timeout = "5s"\n{extra}')
        s = sv.Supervisor(cfg, env={**os.environ, **env}, log=Recorder(), clock=Clock(),
                          **({"run_cmd": run_cmd} if run_cmd else {}))
        s.sync()
        s.hub_child.next_start = float("inf")
        created.append(s)
        return s, app

    yield _sup
    for s in created:
        s.stop_children(list(s.children.values()))


def all_connected(s, app, count):
    found = s.chats_of(s.children[app]) or []
    return len(found) == count and all(c["connected"] for c in found)


@pytest.mark.parametrize("killed", [False, True])
def test_a_reboot_ends_no_chat(sup, fake_claude, killed):
    """The runtime folder is empty then: the started projects start by themselves, each of their chats
    goes on where it was, and only one that was stopped is over."""
    s, app = sup()
    assert s.open_path(app, mode="plan", keep=True) is None
    s.launch_due()
    assert wait_for(lambda: all_connected(s, app, 1))
    for number, name in enumerate(("login bug", "docs"), 2):
        assert s.open_path(app, chat_name=name) is None
        assert wait_for(lambda count=number: all_connected(s, app, count))
    assert s.close_chat(app, "docs", False) is None
    assert wait_for(lambda: s.tool_chats(app) == ["app", "login bug"])
    before = {c["name"]: c["id"] for c in chats.entries(chats.load(sv.chats_file(s.cfg.paths, app)))}
    if killed:  # the power went: nobody stopped anything
        for call in calls(fake_claude[1]):
            if "pid" in call and procscan.alive(call["pid"]):
                os.kill(call["pid"], signal.SIGKILL)
        s.children[app].proc.kill()
        s.children[app].proc.wait()
    else:
        s.shutdown()
    shutil.rmtree(s.cfg.paths.state_file.parent, ignore_errors=True)

    started = len(calls(fake_claude[1]))
    again, _ = sup()
    assert again.modes == {app: "plan"} and again.kept == {app}
    again.launch_due()  # nobody asked for it
    assert wait_for(lambda: all_connected(again, app, 2))
    after = {c["name"]: c["id"] for c in chats.entries(chats.load(sv.chats_file(again.cfg.paths, app)))}
    assert after == before and set(after) == {"app", "login bug"}
    resumed = [c["chat"][:3] for c in calls(fake_claude[1])[started:] if "chat" in c]
    assert sorted(resumed) == sorted([f"--remote-control={n}", "--resume", i] for n, i in before.items())


def test_what_a_version_before_kept_is_taken_over(sup):
    s, app = sup()
    paths = s.cfg.paths
    old = paths.state_file.parent / "chats"
    save_open(old_open_file(paths), {app: 1.0})
    old.mkdir(mode=0o700)
    file = old / sv.chats_file(paths, app).name
    file.write_text('{"chats": []}')
    s, _ = sup()
    assert s.opened == {app: 1.0}
    s.keep_state()
    assert not old_open_file(paths).exists() and str(app) in paths.open_file.read_text()
    assert not old.exists() and sv.chats_file(paths, app).read_text() == '{"chats": []}'
    s.keep_state()  # nothing left to take
    assert sv.chats_file(paths, app).exists()


def test_open_add_restart_and_close(sup, fake_claude, projects):
    s, app = sup("[defaults]\ncapacity = 2\n")
    tools = hub.HubTools(s)
    file = sv.chats_file(s.cfg.paths, app)
    opened = s.tool_open("app")
    assert opened["chats"] == 0 and not opened["added"] and s.tool_chats(app) is None
    assert s.tool_ready(app, opened["asked"]) == "starting"
    s.launch_due()
    child = s.children[app]
    assert wait_for(lambda: s.tool_ready(app, 0) == "ready")
    result = tools.start({"project": "app"})
    assert result["chats"] == ["app"] and result["next"] == hub.CHAT_NEXT
    assert result["permission_mode"] == "bypassPermissions" and result["environment"] == "app"
    settings = calls(fake_claude[1])[0]["chat"]
    assert json.loads(Path(settings[settings.index("--settings") + 1]).read_text())[sv.CONSENT_SETTING] is True

    added = tools.start({"project": "app", "chat_name": "login bug"})
    assert added["chats"] == ["app", "login bug"] and added["new_chat"] == "login bug" and "new_chat" not in result
    with pytest.raises(ToolError, match="has a chat called login bug already"):
        tools.start({"project": "app", "chat_name": "login bug"})
    with pytest.raises(ToolError, match="2 chats already"):
        tools.start({"project": "app", "new_chat": True})
    listed = next(e for e in s.tool_sessions()["sessions"] if e["name"] == "app")
    assert listed["chats"] == [{"name": n, "connected": True, "working": False} for n in ("app", "login bug")]
    assert s.idle_for(child) is not None  # connected chats that do nothing are idle

    ids = [c["id"] for c in chats.entries(chats.load(file))]
    s.restart_servers([child], force=True)
    s.launch_due()
    assert wait_for(lambda: all_connected(s, app, 2))
    assert [c["id"] for c in chats.entries(chats.load(file))] == ids

    pids = [c["pid"] for c in calls(fake_claude[1])]
    s.close(child, "closed for being idle")
    assert file.exists()  # they come back when it is opened again
    assert "comes back when the project is started" in s.open_path(app, chat_name="login bug")
    assert not any(Path(f"/proc/{pid}").exists() for pid in pids)
    s.open_path(app)
    s.launch_due()
    assert wait_for(lambda: all_connected(s, app, 2))
    assert s.close_path(app, force=True) is None
    assert not file.exists()  # stopped on request: over
    # A name for the first chat of a project; asked for once more before it runs
    assert s.open_path(app, chat_name=" ") and s.open_path(app, chat_name="a\nb")
    assert app not in s.children
    assert s.tool_open("app", chat_name="review")["added"] and s.open_path(app, new_chat=True) is None
    s.launch_due()
    assert wait_for(lambda: s.tool_ready(app, 0, 2) == "ready")
    assert s.tool_chats(app) == ["review", "app"]


def test_one_chat_is_stopped(sup, fake_claude, monkeypatch):
    s, app = sup("[defaults]\ncapacity = 3\n")
    stop = next(t for t in hub.HubTools(s).tools() if t.name == "stop_session").run
    assert s.close_chat(app, "x", False) == "it runs no chats now: see list_sessions"
    s.open_path(app)
    s.launch_due()
    assert wait_for(lambda: s.tool_ready(app, 0) == "ready")
    s.open_path(app, chat_name="b")
    assert wait_for(lambda: s.tool_ready(app, 0, 2) == "ready")
    with pytest.raises(ToolError, match="app: it has no chat called c, but app, b"):
        stop({"project": "app", "chat": "c"})
    found = s.chats_of(s.children[app])
    monkeypatch.setattr(s, "chats_of", lambda child: [{**c, "working": True} for c in found])
    s.close_project({"path": str(app), "chat": "b"})
    assert "chat b is working" in s.rejected[-1]["reason"]
    monkeypatch.undo()
    assert stop({"project": "app", "chat": "b"}) == {"project": "app", "chat": "b", "status": "stopping"}
    assert wait_for(lambda: s.tool_chats(app) == ["app"])
    s.close_project({"path": str(app), "chat": "app", "force": True})  # the last one: the project
    assert app not in s.children


def test_leaving_the_last_chat_closes_the_project(sup, fake_claude):
    s, app = sup()
    s.open_path(app, keep=True)
    s.launch_due()
    assert wait_for(lambda: s.tool_ready(app, 0) == "ready")
    child, file = s.children[app], sv.chats_file(s.cfg.paths, app)

    def leave():
        os.kill(next(c["pid"] for c in reversed(calls(fake_claude[1])) if "chat" in c), signal.SIGUSR2)
        assert wait_for(lambda: child.proc.poll() is not None)

    leave()
    chats.ask(file, {"add": "next"})  # asked for just then: it is what comes next
    s.reap()
    assert s.children[app] is child and child.proc is None
    child.next_start = 0.0
    s.launch_due()
    assert wait_for(lambda: s.tool_ready(app, 0) == "ready") and s.tool_chats(app) == ["next"]
    leave()
    s.reap()
    assert app not in s.children and app not in s.opened and app not in s.kept and not file.exists()


def test_a_chat_that_may_be_working_is_not_closed(sup, monkeypatch):
    s, app = sup()
    s.open_path(app)
    found = [{"name": n, "cwd": str(app), "connected": True, "working": None} for n in ("app", "b")]
    monkeypatch.setattr(s, "chats_of", lambda child: found)
    asked = []
    monkeypatch.setattr(s, "_ask_chats", lambda child, what: asked.append(what))
    assert "does not say whether chat b is working" in s.close_chat(app, "b", False) and not asked
    assert s.close_chat(app, "b", True) is None and asked == [{"close": "b"}]
    found[1]["connected"] = False  # it waits to start again: nothing to interrupt
    assert s.close_chat(app, "b", False) is None
    monkeypatch.undo()


def test_no_chat_can_be_added(sup, projects):
    s, app = sup('[defaults]\nlaunch = "server"\n')
    s.open_project({"path": str(app), "new_chat": "yes"})
    assert "malformed request" in s.rejected[-1]["reason"] and app not in s.children
    s.open_project({"path": str(app), "new_chat": True})  # a new project: it starts with what it starts with
    child = s.children[app]
    s.open_project({"path": str(app), "chat_name": 5})
    assert "malformed request" in s.rejected[-1]["reason"]
    s.open_project({"path": str(app), "new_chat": True})
    assert "it runs a server" in s.rejected[-1]["reason"] and s.chats_of(child) is None
    child.external_pid = 5
    assert "started by hand (pid 5)" in s.open_path(app, new_chat=True)
    child.external_pid = None
    assert s.tool_chats(Path("/nope")) is None


def test_chats_are_found_and_brought_back(sup, fake_claude, tmp_path):
    """All of it through the hub's tools: idle, stopped, picked by name, renamed, from a terminal."""
    s, app = sup("[defaults]\ncapacity = 2\n")
    tools = {t.name: t.run for t in hub.HubTools(s).tools()}
    root, file = s.cfg.paths.transcripts_root, sv.chats_file(s.cfg.paths, app)

    def write(session, text):
        transcripts.transcript(root, app, session).write_text(json.dumps(
            {"type": "user", "cwd": str(app), "timestamp": "2026-12-23T10:00:00Z", "message": {"content": text}}))

    def found(**arguments):
        return {c.get("name", c["id"]): c for c in tools["list_chats"](arguments)["chats"]}

    def start(**arguments):
        asked = s.tool_open("app", new_chat=arguments.get("new_chat", False), chat_name=arguments.get("chat_name"),
                            resume=arguments.get("resume_chats"))
        s.launch_due()
        assert wait_for(lambda: s.tool_ready(app, 0, asked["chats"]) == "ready")
        return asked

    write("terminal", "from a terminal")
    start(chat_name="login bug")
    start(chat_name="docs")
    ids = {c["name"]: c["id"] for c in chats.entries(chats.load(file))}
    for name, session in ids.items():
        write(session, f"about {name}")
    assert {n: c["state"] for n, c in found(project="app").items()} == {
        "login bug": "open", "docs": "open", "terminal": "closed"}
    with pytest.raises(ToolError, match="app: chat docs is open"):
        tools["start_session"]({"project": "app", "resume_chats": ["docs"]})
    with pytest.raises(ToolError, match="2 chats already"):
        tools["start_session"]({"project": "app", "resume_chats": ["terminal"]})

    s.close(s.children[app], "closed after 4h 0m idle")  # overnight
    listed = found()  # nobody remembers the project
    assert set(listed) == {"login bug", "docs"} and listed["docs"]["state"] == "paused"
    assert listed["docs"]["why"] == "closed after 4h 0m idle" and listed["docs"]["project"] == "app"
    assert found(search="LOGIN about").keys() == {"login bug"}

    assert start(resume_chats=["login bug"])["resumed"] == ["login bug"]  # that one alone
    assert s.tool_chats(app) == ["login bug"]
    assert calls(fake_claude[1])[-1]["chat"][:3] == ["--remote-control=login bug", "--resume", ids["login bug"]]
    assert found()["docs"]["state"] == "closed" and "other chats" in found()["docs"]["why"]
    result = tools["start_session"]({"project": "app", "resume_chats": [ids["docs"]], "chat_name": "manual"})
    assert result["resumed_chats"] == ["manual"] and result["chats"] == ["login bug", "manual"]

    tools["stop_session"]({"project": "app", "force": True})
    assert {c["state"] for c in found().values()} == {"closed"} and "with its project" in found()["manual"]["why"]
    s.open_project({"path": str(app), "resume_chats": ["terminal"]})  # as `rouseabout mcp` asks
    s.launch_due()
    assert wait_for(lambda: s.tool_ready(app, 0, 1) == "ready") and s.tool_chats(app) == ["app"]
    assert calls(fake_claude[1])[-1]["chat"][:3] == ["--remote-control=app", "--resume", "terminal"]
    s.open_project({"path": str(app), "resume_chats": ["nope"]})
    assert "no chat nope is known" in s.rejected[-1]["reason"]
    for wrong in (5, "docs", [], [5]):
        s.open_project({"path": str(app), "resume_chats": wrong})
        assert "malformed request" in s.rejected[-1]["reason"]
    tools["stop_session"]({"project": "app", "force": True})
    with pytest.raises(ToolError, match="0 chats, and room for 2"):
        tools["start_session"]({"project": "app", "resume_chats": [*ids.values(), "terminal"]})
    asked = start(resume_chats=list(ids.values()))  # all of them at once
    assert set(asked["resumed"]) == set(s.tool_chats(app)) == {"login bug", "manual"}
    s.open_project({"path": str(tmp_path), "resume_chats": ["docs"]})
    assert "not a project" in s.rejected[-1]["reason"]


def test_a_server_brings_no_chat_back(sup):
    s, _ = sup('[defaults]\nlaunch = "server"\n')
    with pytest.raises(ToolError, match="not chats: none can be brought back"):
        s.tool_open("app", resume=["x"])


def test_what_only_the_person_can_do(sup, projects, fake_claude):
    """A chat would ask in its terminal: checked before, from what Claude Code records."""
    run = FakeRun({(str(fake_claude[0]), "auth"): (0, '{"loggedIn": false}')})
    s, app = sup(run_cmd=run)
    s.open_path(app)
    s.launch_due()
    child = s.children[app]
    assert child.proc is None and child.status.startswith("login required") and child.last_error == sv.LOGIN_ERROR
    run.answers = {(str(fake_claude[0]), "auth"): (0, '{"loggedIn": true}')}
    projects.remote = False
    projects.write()
    child.next_start = 0.0
    s.launch_due()
    assert child.proc is None and child.status.startswith("Remote Control not enabled")


def hub_ready(s):
    config = s.cfg.paths.hub_config_dir
    config.mkdir(parents=True, mode=0o700, exist_ok=True)
    s.cfg.paths.data_dir.chmod(0o700)
    (config / ".claude.json").write_text('{"remoteDialogSeen": true}')
    s.hub_child.next_start = 0.0



def test_the_hub_is_a_chat_locked_down(sup, fake_claude):
    s, _ = sup()
    s.hub_child.next_start = 0.0
    s.launch_due()  # its question about Remote Control would wait in a terminal nobody sees
    assert s.hub_child.proc is None and s.hub_child.last_error == hub.REMOTE_NEEDED
    hub_ready(s)
    s.launch_due()
    assert wait_for(lambda: chats.ready(s.chats_of(s.hub_child)))
    call = next(c for c in calls(fake_claude[1]) if "chat" in c)
    paths = s.cfg.paths
    assert call["chat"][0] == "--remote-control=hub" and call["cwd"] == str(paths.hub_dir)
    assert call["chat"][3:] == ["--permission-mode", "dontAsk", "--settings", str(paths.hub_settings), "--no-chrome",
                                "--tools=Read"]
    assert call["mcp_url"] == s.mcp.url and call["shell"] == "/bin/false"
    config = json.loads((paths.hub_config_dir / ".claude.json").read_text())
    assert config["hasCompletedOnboarding"] is True  # no first-run screen waits for an answer
    assert paths.hub_chats.exists() and paths.hub_chats.parent == paths.data_dir  # the same one after a reboot
    s.mcp.stop()


@pytest.mark.parametrize("killed", [False, True])
@pytest.mark.parametrize("first,second", [("chat", "server"), ("server", "chat")])
def test_the_service_starts_again_after_launch_changed(sup, fake_claude, first, second, killed):
    """The hub and the started projects run the new way, and nothing of the old one is left, whether
    the supervisor stopped or died; back again, the same chats are there."""
    log = fake_claude[1]

    def up(s, app, launch):
        for child in (s.hub_child, s.children[app]):
            if child.running_options.launch != launch:
                return False
            if (s.chats_of(child) is None) != (launch == "server"):
                return False
            if launch == "chat" and not chats.ready(s.chats_of(child)):
                return False
        return True

    def begin(launch):
        s, app = sup(f'[defaults]\nlaunch = "{launch}"\n')
        s.stop_strays()  # as run() does first
        hub_ready(s)
        if app not in s.opened:
            assert launch == first and s.open_path(app) is None
        s.children[app].next_start = 0.0
        before = len(calls(log))
        s.launch_due()
        assert wait_for(lambda: up(s, app, launch) and len([c for c in calls(log)[before:] if "pid" in c]) == 2)
        return s, app, calls(log)[before:]

    def finish(s):
        if killed:  # nothing is stopped; only its locks go with it
            s.release_hub()
        else:
            s.shutdown()
        s.mcp and s.mcp.stop()

    def kinds(started):
        return {"chat" if "chat" in c else "server" for c in started}

    one, app, started_one = begin(first)
    file = sv.chats_file(one.cfg.paths, app)
    ids = [c["id"] for f in (file, one.cfg.paths.hub_chats) for c in chats.entries(chats.load(f))]
    finish(one)
    two, _, started_two = begin(second)
    assert kinds(started_one) == {first} and kinds(started_two) == {second}
    assert not any(procscan.alive(c["pid"]) for c in started_one) and all(procscan.alive(c["pid"]) for c in started_two)
    finish(two)
    three, _, started_three = begin(first)
    assert kinds(started_three) == {first} and not any(procscan.alive(c["pid"]) for c in started_two)
    if first == "chat":
        assert ids == [c["id"] for f in (file, three.cfg.paths.hub_chats) for c in chats.entries(chats.load(f))]
        assert all("--resume" in c["chat"] for c in started_three)
    finish(three)


# -- the clients -----------------------------------------------------------------------------------
def test_a_state_entry_with_chats():
    up = {"status": "running", "since": 0, "chats": [{"name": "app", "connected": True}]}
    assert client.server_state(up, 0, 1) == "running" and client.server_state(up, 0, 1, wanted=2) == "starting"
    assert client.chat_names(up) == ["app"] and client.chat_names({}) is None


def test_open_one_more_chat(env, projects, load, tmp_path, monkeypatch):
    app = projects.add("app")
    cfg = load("")
    save_open(cfg.paths.open_file, {app: 1.0})
    entry = {"name": "app", "label": "app", "path": str(app), "status": "running", "since": 1.0, "pid": 5,
             "environment": "app", "chats": [{"name": "app", "connected": True}]}
    state = {"pid": 4242, "projects": [entry], "handled": []}
    monkeypatch.setattr(client, "read_state", lambda _cfg: state)

    def poke(_state, _sig=None):
        sent = json.loads(next(sv.restart_dir(cfg.paths.state_file).iterdir()).read_text())
        assert sent["new_chat"] is True
        state["handled"] = [sent["id"]]
        entry["chats"] = [*entry["chats"], {"name": "app 2", "connected": True}]

    monkeypatch.setattr(client, "poke", poke)
    import io
    out = io.StringIO()
    assert cli.main(["open", "app", "--new-chat"], env, out) == 0
    assert out.getvalue() == "started chat \"app 2\" in app: open it in the Claude app's session list\n"
    shutil.rmtree(sv.restart_dir(cfg.paths.state_file))
    entry["chats"] = entry["chats"][:1]
    tools = {t.name: t for t in client.LocalTools(lambda: cfg).tools()}
    found = tools["start_session"].run({"project": "app", "new_chat": True})
    assert found["chats"] == ["app", "app 2"] and found["next"] == hub.CHAT_NEXT and found["new_chat"] == "app 2"


def test_chats_by_name_from_the_clients(env, projects, load, monkeypatch):
    import io
    app = projects.add("app")
    cfg = load("")
    save_open(cfg.paths.open_file, {app: 1.0})
    entry = {"name": "app", "label": "app", "path": str(app), "status": "running", "since": 1.0, "pid": 5,
             "environment": "app", "chats": [{"name": "app", "connected": True}]}
    state = {"pid": 4242, "projects": [entry], "handled": [], "rejected": []}
    sent, answer = [], {"reason": None, "handled": True}
    monkeypatch.setattr(client, "read_state", lambda _cfg: state)

    def poke(_state, _sig=None):
        file = next(sv.restart_dir(cfg.paths.state_file).iterdir())
        sent.append(json.loads(file.read_text()))
        file.unlink()
        if answer["handled"]:
            state["handled"] = [sent[-1]["id"]]
        if answer["reason"]:
            state["rejected"] = [{"id": sent[-1]["id"], "reason": answer["reason"]}]
        if "chat_name" not in sent[-1]:
            back = sent[-1].get("resume_chats", [])
            entry["chats"] = [*entry["chats"], *({"name": n, "connected": True} for n in back)]
        else:
            entry["chats"] = [*entry["chats"], {"name": sent[-1]["chat_name"], "connected": True}]

    monkeypatch.setattr(client, "poke", poke)
    monkeypatch.setattr(cli, "read_state", client.read_state)
    out = io.StringIO()
    assert cli.main(["open", "app", "--chat", "login bug"], env, out) == 0
    assert out.getvalue().startswith('started chat "login bug" in app') and "new_chat" not in sent[-1]
    assert cli.main(["close", "app", "--chat", "login bug"], env, out) == 0
    assert 'closing chat "login bug" of app' in out.getvalue() and sent[-1]["chat"] == "login bug"
    ticks = iter(range(0, 10000, 30))
    tools = {t.name: t for t in client.LocalTools(lambda: cfg, clock=lambda: next(ticks),
                                                  sleep=lambda _: None).tools()}
    assert tools["stop_session"].run({"project": "app", "chat": "b"})["status"] == "stopping"
    back = tools["start_session"].run({"project": "app", "resume_chats": ["abc"], "chat_name": "old one"})
    assert sent[-1]["resume_chats"] == ["abc"] and back["resumed_chats"] == ["old one"]
    file = sv.chats_file(cfg.paths, app)
    chats.ask(file, {})  # makes its folder
    file.write_text(json.dumps({"chats": [{"name": "old one", "id": "abc", "cwd": str(app)}]}))
    assert [c["state"] for c in tools["list_chats"].run({"project": "app"})["chats"]] == ["open"]
    with pytest.raises(ToolError, match="unknown project"):
        tools["list_chats"].run({"project": "nope"})
    out = io.StringIO()
    assert cli.main(["open", "app", "--resume", "abc", "--resume", "def"], env, out) == 0
    assert sent[-1]["resume_chats"] == ["abc", "def"] and out.getvalue().startswith('brought back "abc", "def" in app')
    write = cfg.paths.transcripts_root / encode_project_path(str(app))
    write.mkdir(parents=True, exist_ok=True)
    for n in range(31):
        (write / f"s{n}.jsonl").write_text(json.dumps({"type": "user", "cwd": str(app), "message": {"content": "hi"}}))
    out = io.StringIO()
    assert cli.main(["chats", "app"], env, out) == 0
    text = out.getvalue()
    assert "app: -  (hi)  [not recorded" in text and text.endswith("2 more: --skip 30, or --search\n")
    out = io.StringIO()
    assert cli.main(["chats", "app", "--state", "open", "--skip", "-1"], env, out) == 0
    assert out.getvalue() == f"open   abc  {'-':<22}  app: old one  (nobody wrote in it)\n"
    out = io.StringIO()
    assert cli.main(["chats", "--json"], env, out) == 0 and json.loads(out.getvalue())["chats"][0]["empty"] is True
    monkeypatch.setattr(client, "read_state", lambda _cfg: (_ for _ in ()).throw(client.CliError("down")))
    assert [c["state"] for c in tools["list_chats"].run({})["chats"]] == ["paused"]
    monkeypatch.setattr(client, "read_state", lambda _cfg: state)
    answer["reason"] = "it has no chat called b"
    with pytest.raises(ToolError, match="app: it has no chat called b"):
        tools["stop_session"].run({"project": "app", "chat": "b"})
    answer["handled"] = False
    with pytest.raises(ToolError, match="still at it"):
        tools["stop_session"].run({"project": "app", "chat": "b"})


def test_main_reads_the_process_arguments(env, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["rouseabout", "config", "check"])
    assert cli.main(None, env) == 0 and "configuration ok" in capsys.readouterr().out
