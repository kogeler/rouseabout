# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""Finding chats again: what Claude Code's transcripts say, the list, and which chat a request names."""

import json
import os

import pytest

from conftest import FAKE_PID, fake_proc
from rouseabout import chats, history, transcripts
from rouseabout.discovery import encode_project_path


def said(text, at="2026-12-23T10:00:00.000Z", **more):
    return {"type": "user", "timestamp": at, "message": {"role": "user", "content": text}, **more}


def write(root, folder, session, *entries, cwd=None):
    file = transcripts.transcript(root, folder, session)
    file.parent.mkdir(parents=True, exist_ok=True)
    first = {"type": "system", "cwd": str(cwd or folder)}
    file.write_text("".join(json.dumps(e) + "\n" for e in (first, *entries)))
    return file


@pytest.fixture
def root(tmp_path):
    return tmp_path / "claude" / "projects"


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "work" / "api"
    path.mkdir(parents=True)
    return history.Project("api", path, tmp_path / "api.json", False)


def started(project):
    return history.Project(project.label, project.path, project.file, True)


def record(project, *open_chats, closed=(), **more):
    def entry(c):
        return {"cwd": str(project.path), **c}
    project.file.write_text(json.dumps({"chats": [entry(c) for c in open_chats],
                                        "closed": [entry(c) for c in closed], **more}))


# -- a transcript -----------------------------------------------------------------------------
def test_a_conversation(root, tmp_path):
    file = write(root, tmp_path, "s", said("<command-name>/clear</command-name>"), said("meta", isMeta=True),
                 {"type": "user", "message": "odd"}, said(None), said([{"type": "tool_result"}, "odd"]),
                 said([{"type": "text", "text": "fix the\n login \x07bug"}, {"type": "text", "text": "<bash-input>x"}]),
                 {"type": "ai-title", "aiTitle": "Login"}, {"type": "assistant", "timestamp": "2026-12-23T11:00:00Z"},
                 {"type": "user", "timestamp": "broken"}, {"type": "assistant"})
    with open(file, "a") as f:
        f.write('[1]\n{"cut')
    found = transcripts.read(file)
    assert found == transcripts.Conversation("fix the login bug", "Login", str(tmp_path), 1798023600.0)
    with open(file, "a") as f:
        f.write('\n{"type": "custom-title", "customTitle": "Mine"}\n')
    assert transcripts.read(file).title == "Mine"
    assert transcripts.one_line("x" * 300) == "x" * 199 + "…"


def test_a_conversation_that_begins_with_a_command(root, tmp_path):
    def command(name, arguments=""):
        return said(f"<command-name>{name}</command-name>\n<command-args>{arguments}</command-args>")
    answer = {"type": "assistant", "message": {"model": "claude"}}
    local = {"type": "assistant", "message": {"model": "<synthetic>"}}
    assert transcripts.read(write(root, tmp_path, "s", command("/clear"), local)) is None
    assert transcripts.read(write(root, tmp_path, "s", command("/clear"), local, command("/review", "12"),
                                  said("Review the pull request", isMeta=True), answer)).first == "/review 12"
    assert transcripts.read(write(root, tmp_path, "s", said("<command-name>/init</command-name>"),
                                  answer)).first == "/init"


def test_no_conversation(root, tmp_path, monkeypatch):
    assert transcripts.read(root / "none.jsonl") is None
    file = write(root, tmp_path, "s", {"type": "mode"})
    assert transcripts.read(file) is None  # nobody wrote in it
    monkeypatch.setattr(transcripts, "HEAD", 10)  # too long to look for the first message
    os.utime(file, (7.0, 7.0))
    assert transcripts.read(file) == transcripts.Conversation("", "", "", 7.0)


def test_sessions_in_use(tmp_path):
    proc, sessions = tmp_path / "proc", tmp_path / "sessions"
    sessions.mkdir()
    stat = " ".join(["S", *(["0"] * 18), "77"])
    for pid in (FAKE_PID, FAKE_PID + 1, FAKE_PID + 2):
        fake_proc(proc, pid, ["claude"], tmp_path, 1)
        (proc / str(pid) / "stat").write_text(f"{pid} (claude) {stat}")
    for name, data in ((FAKE_PID, {"sessionId": "a", "procStart": "77"}), (FAKE_PID + 1, {"sessionId": "b"}),
                       (FAKE_PID + 2, {"sessionId": "reused", "procStart": "1"}), (FAKE_PID + 3, {"sessionId": "gone"}),
                       ("odd", {"sessionId": "odd"})):
        (sessions / f"{name}.json").write_text(json.dumps(data))
    (sessions / "1.json").mkdir()
    assert transcripts.in_use(tmp_path, proc) == {"a", "b"}


# -- the list -----------------------------------------------------------------------------------
def test_every_chat_is_listed(root, project, monkeypatch):
    path = project.path
    tree = path / ".claude" / "worktrees" / "fix"
    tree.mkdir(parents=True)
    (tree.parent / "file").touch()
    for session, day in (("one", 1), ("two", 2), ("three", 3), ("four", 4)):
        write(root, path, session, said(f"message {session}", f"2026-12-0{day}T10:00:00Z"))
    write(root, tree, "tree", said("in a worktree", "2026-12-05T10:00:00Z"), cwd=path)
    write(root, tree, "gone", said("in one that is gone", "2026-12-06T10:00:00Z"))
    outside = path.with_name("outside")  # a link among the worktrees leads to no worktree
    outside.mkdir()
    (tree.parent / "link").symlink_to(outside)
    write(root, tree.parent / "link", "linked", said("elsewhere"))
    # Another project whose folder has the same name there
    write(root, path, "foreign", said("secret"), cwd=path.with_name("other"))
    write(root, path, "silent")
    record(project, {"name": "api", "id": "one"}, {"name": "empty", "id": "silent"},
           closed=[{"name": "old", "id": "two", "why": "stopped on request", "closed_at": 1798020000},
                   {"name": "deleted by Claude Code", "id": "none"},
                   {"name": "removed", "id": "gone", "cwd": str(tree.with_name("gone"))}],
           paused={"at": 1798020000, "why": "closed after 4h idle"})
    file = transcripts.transcript(root, tree.with_name("gone"), "gone")
    file.parent.mkdir()
    transcripts.transcript(root, tree, "gone").rename(file)
    monkeypatch.setattr(transcripts, "in_use", lambda _config: {"one", "three"})

    found = history.listing([project], root)
    by = {c["id"]: c for c in found["chats"]}
    assert [c["id"] for c in found["chats"]] == ["gone", "tree", "four", "three", "two", "one", "silent"]
    assert found["not_shown"] == 0
    assert {i: c["state"] for i, c in by.items()} == {"gone": "closed", "tree": "closed", "four": "closed",
                                                      "three": "in_use", "two": "closed", "one": "in_use",
                                                      "silent": "paused"}
    assert by["two"]["name"] == "old" and by["two"]["first_message"] == "message two" and by["two"]["closed_at"]
    assert by["one"]["why"] == "closed after 4h idle" and by["four"]["why"] == history.FOUND
    assert "cannot_resume" in by["gone"] and "name" not in by["four"] and "last_active" not in by["silent"]
    assert {c["id"]: c["state"] for c in history.of(started(project), root, False)} == {
        "one": "open", "two": "closed", "gone": "closed", "silent": "open"}
    assert [c["id"] for c in history.listing([project], root, "MESSAGE Four")["chats"]] == ["four"]
    assert by["silent"]["empty"] is True and "empty" not in by["one"]
    assert [c["id"] for c in history.listing([project], root, state="paused")["chats"]] == ["silent"]
    monkeypatch.setattr(history, "SHOWN", 2)
    assert history.listing([project], root)["not_shown"] == 5
    last = history.listing([project], root, skip=5)
    assert [c["id"] for c in last["chats"]] == ["one", "silent"] and last["not_shown"] == 0
    assert history.listing([project], root, skip=9)["chats"] == []


def test_which_chat_comes_back(root, project, monkeypatch):
    for session, title in (("aaaaaa-1", "Login"), ("aaaaaa-2", "Docs"), ("bbbbbb-1", "T" * 150), ("cccccc-1", "")):
        write(root, project.path, session, said("hi"), {"type": "ai-title", "aiTitle": title})
    record(project, {"name": "api", "id": "cccccc-1"},
           closed=[{"name": "same", "id": "aaaaaa-1"}, {"name": "same", "id": "aaaaaa-2"},
                   {"name": "api", "id": "bbbbbb-1"}])

    def restore(wanted, name=None, of=project):
        [found] = history.restore(of, root, [wanted], name, "api")
        assert found.cwd == str(project.path)
        return found.name, found.id

    assert restore("aaaaaa-1") == ("same", "aaaaaa-1") and restore("bbbbbb") == ("api", "bbbbbb-1")
    assert restore("login") == ("same", "aaaaaa-1") and restore("aaaaaa-2", "mine") == ("mine", "aaaaaa-2")
    assert restore("cccccc-1") == ("api", "cccccc-1")
    assert restore("bbbbbb", of=started(project)) == ("api 2", "bbbbbb-1")  # its name is taken there
    several = history.restore(started(project), root, ["aaaaaa-1", "aaaaaa-2", "bbbbbb"], None, "api")
    assert [c.name for c in several] == ["same", "same 2", "api 2"]
    for wrong, why in ((["aaaaaa-1", "login"], "asked for twice"), (["aaaaaa-1", "nope"], "no chat nope")):
        with pytest.raises(history.NotRestored, match=why):
            history.restore(project, root, wrong, None, "api")
    with pytest.raises(history.NotRestored, match="chat_name names one chat"):
        history.restore(project, root, ["aaaaaa-1", "aaaaaa-2"], "mine", "api")
    for wanted, why in (("same", "several chats"), ("aaaaaa", "several chats"), ("aaa", "no chat aaa"),
                        (" ", "no chat"), ("../../etc", "no chat")):
        with pytest.raises(history.NotRestored, match=why):
            restore(wanted)
    with pytest.raises(history.NotRestored, match="chat api is open"):
        restore("cccccc-1", of=started(project))
    project.file.unlink()  # Claude Code's own, by its title or like the project
    name, _ = restore("bbbbbb")
    assert name == "T" * (chats.NAME_MAX - 5) + "…" and restore("cccccc") == ("api", "cccccc-1")
    monkeypatch.setattr(transcripts, "in_use", lambda _config: {"cccccc-1"})
    with pytest.raises(history.NotRestored, match="open in another Claude Code"):
        restore("cccccc")
    gone = project.path / "gone"
    write(root, gone, "dddddd-1", said("hi"))
    record(project, closed=[{"name": "tree", "id": "dddddd-1", "cwd": str(gone)}])
    with pytest.raises(history.NotRestored, match="folder of chat tree is gone"):
        restore("tree")


# -- the record ----------------------------------------------------------------------------------
def test_a_project_closes_and_its_chats_are_kept(root, project, monkeypatch):
    chats.pause(project.file, project.path, "x", 1.0, root)
    assert not project.file.exists()
    write(root, project.path, "one", said("hi"))
    record(project, {"name": "api", "id": "one", "connected": True}, {"name": "empty", "id": "none"}, server="s")
    chats.pause(project.file, project.path, "idle", 5.0, root)
    data = chats.load(project.file)
    assert data["paused"] == {"at": 5.0, "why": "idle"} and data["server"] == "s"
    assert [(c["connected"], c["last_active"]) for c in data["chats"]] == [(False, 1798020000.0), (False, None)]
    chats.forget(project.file, project.path, "stopped", 6.0, root)
    data = chats.load(project.file)
    assert data["chats"] == [] and [(c["id"], c["closed_at"], c["why"]) for c in data["closed"]] == [
        ("one", 6.0, "stopped")]
    monkeypatch.setattr(chats, "CLOSED_KEPT", 2)
    more = [{"id": "two"}, None, {"id": "one", "why": "again"}]
    assert chats.with_closed([{"id": "zero"}, {"id": "one"}], more) == [{"id": "two"}, {"id": "one", "why": "again"}]
    assert encode_project_path("/a/b") == encode_project_path("/a-b")  # why the folder of a conversation is checked
