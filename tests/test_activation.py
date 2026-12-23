# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
import json
from pathlib import Path

import pytest

from rouseabout import activation
from rouseabout.discovery import discover, labels


def test_open_file_round_trip(tmp_path):
    path = tmp_path / "data" / "rouseabout" / "open.json"
    assert activation.load_open(path) == {}  # no folder yet
    activation.save_open(path, {Path("/p/b"): 2.0, Path("/p/a"): 1.5})
    assert activation.load_open(path) == {Path("/p/a"): 1.5, Path("/p/b"): 2.0}
    assert path.stat().st_mode & 0o777 == 0o600
    assert list(json.loads(path.read_text())) == ["/p/a", "/p/b"]
    path.with_name("open.json.tmp").write_text("left by a crash")
    activation.save_open(path, {})
    assert activation.load_open(path) == {} and not path.with_name("open.json.tmp").exists()


@pytest.mark.parametrize("text", ["broken", "[]", '{"rel": 1}', '{"/a": "x"}', '{"/a": true}'])
def test_load_open_ignores_broken_content(tmp_path, text):
    path = tmp_path / "open.json"
    path.write_text(text)
    assert activation.load_open(path) == {}


def test_load_open_missing_file(tmp_path):
    assert activation.load_open(tmp_path / "open.json") == {}


def test_labels():
    paths = [Path("/h/projects/work/api"), Path("/h/projects/personal/api"), Path("/h/projects/work/web")]
    assert labels(paths) == {paths[0]: "work/api", paths[1]: "personal/api", paths[2]: "web"}
    # Only the paths of `among` make a label longer.
    assert labels(paths, [paths[0], paths[2]]) == {paths[0]: "api", paths[1]: "personal/api", paths[2]: "web"}
    same = [Path("/a/x"), Path("/a/x/a/x")]
    assert labels(same) == {same[0]: "/a/x", same[1]: "x/a/x"}


@pytest.fixture
def tree(load, projects, home):
    root = home / "projects"
    found = {
        "api": projects.add("api", root=root / "work"),
        "api2": projects.add("api", root=root / "personal", transcripts=False),
        "web": projects.add("web", root=root / "work"),
        "raw": projects.add("raw", root=root / "work", trust=False),
    }
    cfg = load('[discovery]\nroots = ["~/projects"]\ndepth = 2\nmin_depth = 2\n')
    return cfg, found


def test_resolve(tree, home, tmp_path):
    cfg, found = tree
    candidates = discover(cfg)
    resolve = activation.resolve
    assert resolve("web", candidates, home, tmp_path).path == found["web"]
    assert resolve("work/api", candidates, home, tmp_path).path == found["api"]
    assert resolve(str(found["web"]), candidates, home, tmp_path).path == found["web"]
    assert resolve("~/projects/work/web", candidates, home, tmp_path).path == found["web"]
    assert resolve("./web", candidates, home, found["web"].parent).path == found["web"]
    # A name means the same from any folder: an existing folder of that name here does not choose.
    with pytest.raises(activation.ResolveError, match="api names several projects"):
        resolve("api", candidates, home, found["web"].parent)
    assert resolve("./api", candidates, home, found["web"].parent).path == found["api"]
    link = tmp_path / "link"
    link.symlink_to(found["web"])
    assert resolve(str(link), candidates, home, tmp_path).path == found["web"]
    with pytest.raises(activation.ResolveError, match="api names several projects: personal/api, work/api"):
        resolve("api", candidates, home, tmp_path)
    with pytest.raises(activation.ResolveError, match=r"raw cannot be started: untrusted: run `rouseabout trust"):
        resolve("raw", candidates, home, tmp_path)
    with pytest.raises(activation.ResolveError, match="unknown project: nope"):
        resolve("nope", candidates, home, tmp_path)
    with pytest.raises(activation.ResolveError, match="unknown project: /"):
        resolve("/", candidates, home, tmp_path)  # a folder, but no candidate
    with pytest.raises(activation.ResolveError, match=r"unknown project: \./missing"):
        resolve("./missing", candidates, home, tmp_path)
    with pytest.raises(activation.ResolveError, match="unknown project: "):
        resolve("", candidates, home, tmp_path)
    gone = found["web"]
    for f in gone.iterdir():
        f.unlink()
    gone.rmdir()
    with pytest.raises(activation.ResolveError, match="web cannot be started: missing directory"):
        resolve("web", discover(cfg), home, tmp_path)


# -- enabling Remote Control (a pseudo-terminal) ----------------------------------------
FAKE_REMOTE = """#!/bin/sh
case "$FAKE_RC" in
    ask) printf 'Press Ctrl+C to stop.\\n\\033[1mEnable Remote Control? (y/n)\\033[0m '
         read answer; [ "$answer" = y ] || exit 3
         echo "$answer" > "$FAKE_ANSWER"; printf 'starting\\n'; exec sleep 30 ;;
    ready) printf '\\033[32m·✔︎· Ready · hub\\033[0m\\n'; exec sleep 30 ;;
    other) printf 'Do you want to proceed? (y/n) '; read answer; exit 0 ;;
    quit) printf 'bye\\n'; exit 1 ;;
    silent) trap '' INT TERM; exec sleep 30 ;;
esac
"""


@pytest.fixture
def fake_remote(tmp_path, monkeypatch):
    from rouseabout import hub
    monkeypatch.setattr(hub, "REAP_WAIT", 0.3)
    script = tmp_path / "claude-rc"
    script.write_text(FAKE_REMOTE)
    script.chmod(0o755)
    return script


def remote(fake_remote, tmp_path, mode, **kwargs):
    import io

    from rouseabout import hub
    answer = tmp_path / "answer"
    out = io.StringIO()
    env = {"PATH": "/usr/bin:/bin", "FAKE_RC": mode, "FAKE_ANSWER": str(answer)}
    done = hub.enable_remote([str(fake_remote)], tmp_path, env, out, recorded=answer.exists, timeout=20, **kwargs)
    return done, answer.exists(), out.getvalue()


@pytest.mark.parametrize("mode, done, answered", [
    ("ask", True, True),  # done once the answer is recorded, whatever claude prints then
    ("ready", True, False),  # already enabled: claude says it is up
    ("other", False, False), ("quit", False, False)])
def test_enable_remote_answered_by_rouseabout(fake_remote, tmp_path, mode, done, answered):
    result, recorded, shown = remote(fake_remote, tmp_path, mode)
    assert (result, recorded) == (done, answered)
    assert ('answering y to Claude Code\'s "Enable Remote Control?"' in shown) is (mode == "ask")
    assert ("unexpected question from claude" in shown) is (mode == "other")


def test_enable_remote_timeout_kill_and_cancel(fake_remote, tmp_path, monkeypatch):
    clock = iter([0.0, 0.0, 100.0])
    assert remote(fake_remote, tmp_path, "silent", clock=lambda: next(clock, 100.0))[0] is False

    def interrupted(*args):
        raise KeyboardInterrupt

    import select
    monkeypatch.setattr(select, "select", interrupted)
    done, _, shown = remote(fake_remote, tmp_path, "ask")
    assert done is False and shown.endswith("cancelled\n")


@pytest.mark.parametrize("mode, typed, done", [("ask", b"y\r", True), ("ask", b"n\r", False), ("ready", b"", True)])
def test_enable_remote_answered_by_the_person(fake_remote, tmp_path, mode, typed, done):
    """The person's terminal (a pseudo-terminal here): keys go to claude, claude's screen to them."""
    import os
    import termios
    master, slave = os.openpty()
    before = termios.tcgetattr(slave)
    os.write(master, typed)
    try:
        result, recorded, shown = remote(fake_remote, tmp_path, mode, stdin=slave)
        assert termios.tcgetattr(slave) == before  # the terminal is given back as it was
    finally:
        os.close(master)
        os.close(slave)
    assert result is done and recorded is (done and mode == "ask")
    assert ("Enable Remote Control? (y/n)" in shown) is (mode == "ask")
    assert "answering y" not in shown  # the person answered, not rouseabout


def test_enable_remote_input_ends(fake_remote, tmp_path):
    import os
    read_end, write_end = os.pipe()  # not a terminal: nothing to switch to cbreak
    os.close(write_end)
    try:
        assert remote(fake_remote, tmp_path, "ready", stdin=read_end)[0] is True
    finally:
        os.close(read_end)


def test_remote_enabled(tmp_path):
    from rouseabout import hub
    assert not hub.remote_enabled(tmp_path)
    (tmp_path / ".claude.json").write_text('{"remoteDialogSeen": true}')
    assert hub.remote_enabled(tmp_path)
    (tmp_path / ".claude.json").write_text("[]")
    assert not hub.remote_enabled(tmp_path)


def test_the_open_file_of_a_version_before_is_read_until_there_is_a_new_one(load):
    paths = load("").paths
    old = activation.old_open_file(paths)
    assert paths.open_file.parent == paths.data_dir and old.parent == paths.state_file.parent
    assert activation.saved_open(paths) == paths.open_file
    activation.save_open(old, {Path("/p/a"): 1.0})
    assert activation.saved_open(paths) == old
    activation.save_open(paths.open_file, {})
    assert activation.saved_open(paths) == paths.open_file


def test_open_file_keeps_modes_and_kept_projects(tmp_path):
    """A project's entry is its time alone, unless it has a permission mode or is kept open."""
    path = tmp_path / "open.json"
    a, b, c, d = (Path(f"/p/{n}") for n in "abcd")
    activation.save_open(path, {a: 1.0, b: 2.0, c: 3.0, d: 4.0}, modes={b: "plan", c: "auto"}, kept={c, d})
    assert json.loads(path.read_text()) == {"/p/a": 1.0, "/p/b": {"at": 2.0, "mode": "plan"},
                                            "/p/c": {"at": 3.0, "mode": "auto", "keep": True},
                                            "/p/d": {"at": 4.0, "keep": True}}
    assert activation.load_open(path) == {a: 1.0, b: 2.0, c: 3.0, d: 4.0}
    assert activation.load_modes(path) == {b: "plan", c: "auto"}
    assert activation.load_kept(path) == {c, d}
    # Only `true` keeps a project open, and only an entry with a time counts.
    path.write_text(json.dumps({"/p/a": {"at": 1.0, "keep": "yes"}, "/p/b": {"keep": True}, "/p/c": 5.0}))
    assert activation.load_kept(path) == set() and activation.load_open(path) == {Path("/p/a"): 1.0, c: 5.0}
