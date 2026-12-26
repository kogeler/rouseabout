# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
import json
import os
import sys
import time
from pathlib import Path

import pytest

from rouseabout.config import ServerOptions, load_config
from rouseabout.discovery import encode_project_path

# A Claude session of the fake server. FAKE_SESSION=stubborn ignores SIGTERM. FAKE_SESSION=command
# runs what a working session of Claude Code runs: a command in a process session of its own, a
# process that an earlier command left in the background (its shell is gone), and a helper (an
# MCP server) in the session's own process session.
FAKE_SESSION = """
import json, os, signal, subprocess, time
mode = os.environ["FAKE_SESSION"]
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode == "command":
    command = subprocess.Popen(["sleep", "60"], start_new_session=True)
    shell = subprocess.Popen(["sh", "-c", "sleep 61 >/dev/null & echo $!"], start_new_session=True,
                             stdout=subprocess.PIPE, text=True)
    background = int(shell.stdout.readline())
    shell.wait()
    helper = subprocess.Popen(["sleep", "62"])
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps({"command": command.pid, "background": background, "helper": helper.pid}) + "\\n")
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"ready": os.getpid()}) + "\\n")
time.sleep(60)
"""

# The login file of Claude Code once its refresh token was refused.
LOGIN_GONE = json.dumps({"claudeAiOauth": {"accessToken": "", "refreshToken": "", "expiresAt": 0}})

FAKE_CLAUDE = """#!{python}
import json, os, signal, sys, time
if sys.argv[1:] == ["--version"]:  # the file's name stands for the version
    print(os.path.basename(os.path.realpath(sys.argv[0])) + " (Claude Code)")
    sys.exit(0)
if sys.argv[1:3] == ["auth", "status"]:
    login = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR", ""), ".credentials.json")
    gone = os.path.exists(login) and not json.load(open(login))["claudeAiOauth"]["refreshToken"]
    if os.environ.get("FAKE_LOGIN") == "refused":  # it cannot renew it: it says yes, and removes the login
        open(login, "w").write({gone!r})
    print(json.dumps({{"loggedIn": os.environ.get("FAKE_LOGIN", "yes") != "no" and not gone}}))
    sys.exit(0)
if sys.argv[1:2] == ["-p"]:  # the hub's tool probe: tools, less the ones its settings deny
    if os.environ.get("FAKE_PROBE") == "silent":
        time.sleep(60)
    login = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], ".credentials.json")
    if os.environ.get("FAKE_PROBE") == "renews":  # SIGTERM comes while it renews its login: it saves it first
        def renewed(*_):
            time.sleep(0.3)
            open(login, "w").write("renewed")
            sys.exit(143)
        signal.signal(signal.SIGTERM, renewed)
    if os.environ.get("FAKE_PROBE") == "refused":
        open(login, "w").write({gone!r})
    if os.environ.get("FAKE_PROBE") == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    deny = json.load(open(sys.argv[sys.argv.index("--settings") + 1]))["permissions"]["deny"]
    tools = os.environ.get("FAKE_TOOLS", "Bash,Read,SendMessage,EndConversation,Ghost,mcp__other__x,"
                           "mcp__rouseabout__list_projects,mcp__rouseabout__start_session,"
                           "mcp__rouseabout__list_sessions,mcp__rouseabout__list_chats,mcp__rouseabout__stop_session,"
                           "mcp__rouseabout__restart_session,mcp__rouseabout__restart_hub").split(",")
    keep = os.environ.get("FAKE_UNDENIABLE", "").split(",")
    print(json.dumps({{"type": "system", "subtype": "session_state_changed"}}))
    print("not json")
    print(json.dumps({{"type": "system", "subtype": "init", "cwd": os.getcwd(),
                      "tools": [t for t in tools if t not in deny or t in keep]}}), flush=True)
    time.sleep(60)
if sys.argv[1:] and sys.argv[1].startswith("--remote-control="):  # one chat (launch = "chat")
    from pathlib import Path
    from rouseabout.discovery import encode_project_path
    how = os.environ.get("FAKE_CHAT", "")
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps({{"chat": sys.argv[1:], "cwd": os.getcwd(), "pid": os.getpid(), "sid": os.getsid(0),
                             "tty": os.isatty(0) and os.isatty(1), "term": os.environ.get("TERM"),
                             "mcp_url": os.environ.get("ROUSEABOUT_MCP_URL"),
                             "shell": os.environ.get("CLAUDE_CODE_SHELL_PREFIX")}}) + "\\n")
    if how == "fail":
        print("\\x1b[1mWorkspace\\x1b[0m not trusted\\n\\n", flush=True)
        sys.exit(1)
    if how.endswith("ask"):
        if how == "stubborn-ask":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print(os.environ.get("FAKE_SCREEN", "Yes, I accept?"), flush=True)
    else:
        print("x" * 200000, flush=True)  # more than a terminal holds: someone must read it
        flag = "--resume" if "--resume" in sys.argv else "--session-id"
        session = sys.argv[sys.argv.index(flag) + 1]
        config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path(os.environ["HOME"]) / ".claude")
        transcript = config / "projects" / encode_project_path(os.getcwd()) / (session + ".jsonl")
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.touch()
        if how == "screen":  # a version that records nothing
            print("\\x1b[1m/remote-control\\x1b[3Cis active", flush=True)
        else:
            born = open("/proc/self/stat").read().rsplit(")", 1)[1].split()[19]
            (config / "sessions").mkdir(exist_ok=True)
            record = config / "sessions" / (str(os.getpid()) + ".json")
            record.with_suffix(".tmp").write_text(json.dumps({{"sessionId": session, "cwd": os.getcwd(),
                "procStart": born, "bridgeSessionId": "session_x",
                "status": os.environ.get("FAKE_STATUS", "idle")}}))
            record.with_suffix(".tmp").replace(record)
    signal.signal(signal.SIGUSR2, lambda *_: sys.exit(0))  # /exit
    if how == "command":  # it leaves two commands behind, one of them deaf to SIGTERM
        import subprocess
        for script in ("sleep 60", "trap '' TERM; while :; do sleep 1; done"):
            left = subprocess.Popen(["sh", "-c", script], start_new_session=True)
            with open(os.environ["FAKE_LOG"], "a") as f:
                f.write(json.dumps({{"left": left.pid}}) + "\\n")
    if how == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(60)
mode = os.environ.get("FAKE_MODE", "sleep")
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "pid": os.getpid(),
                         "extra": os.environ.get("EXTRA_VAR"), "mcp_url": os.environ.get("ROUSEABOUT_MCP_URL"),
                         "mcp_token": os.environ.get("ROUSEABOUT_MCP_TOKEN"),
                         "claudeai": os.environ.get("ENABLE_CLAUDEAI_MCP_SERVERS"),
                         "config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
                         "notify": os.environ.get("NOTIFY_SOCKET"),
                         "tool_search": os.environ.get("ENABLE_TOOL_SEARCH")}}) + "\\n")
print("\\x1b[1A\\x1b[J· Ready · demo", flush=True)
print("\\x1b[1A\\x1b[J· Ready · demo", flush=True)
print("", flush=True)
if os.environ.get("FAKE_SESSION"):  # a Claude session: a child in the server's process session
    import subprocess
    session = subprocess.Popen([sys.executable, "-c", {session}])
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps({{"session": session.pid, "server": os.getpid()}}) + "\\n")
if mode == "exit":
    sys.exit(3)
if mode == "nologin":
    print("Error: You must be logged in to use Remote Control.", flush=True)
    sys.exit(1)
if mode == "ignore":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(60)
"""


# Tests that start the fake claude as real processes (servers, sessions, what they start: PIDs,
# signals, process tracking) run in the podman harness only (make test-system, which sets this):
# on a workstation, only the tests of the Python code itself run.
SYSTEM_TESTS = os.environ.get("ROUSEABOUT_SYSTEM_TESTS") == "1"
SYSTEM_MODULES = ("test_tracking",)


def pytest_configure(config):
    config.addinivalue_line("markers", "system: starts the fake claude as real processes; runs in the podman "
                                       "harness (make test-system)")


def pytest_collection_modifyitems(config, items):
    skip = pytest.mark.skip(reason="starts real processes: runs in the podman harness (make test-system)")
    for item in items:
        if "fake_claude" in getattr(item, "fixturenames", ()) or item.module.__name__ in SYSTEM_MODULES:
            item.add_marker(pytest.mark.system)
            if not SYSTEM_TESTS:
                item.add_marker(skip)


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    (h / "projects").mkdir(parents=True)
    (h / ".claude" / "projects").mkdir(parents=True)
    return h


@pytest.fixture
def env(home, tmp_path):
    return {"HOME": str(home), "USER": "tester", "PATH": "/usr/bin:/bin",
            "XDG_RUNTIME_DIR": str(tmp_path / "run"), "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
            "XDG_STATE_HOME": str(tmp_path / "data")}


@pytest.fixture
def config_file(env):
    path = Path(env["XDG_CONFIG_HOME"]) / "rouseabout" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


class Projects:
    """Builds ~/.claude.json and transcripts for test projects."""

    def __init__(self, home: Path):
        self.home = home
        self.data: dict[str, dict] = {}
        self.remote = True  # Remote Control enabled in this configuration (answered once)

    def add(self, name, trust=True, transcripts=True, age=0.0, root=None):
        path = (root or self.home / "projects") / name
        path.mkdir(parents=True, exist_ok=True)
        if transcripts:
            folder = self.home / ".claude" / "projects" / encode_project_path(str(path))
            folder.mkdir(parents=True, exist_ok=True)
            transcript = folder / "s.jsonl"
            transcript.write_text("{}")
            stamp = time.time() - age
            os.utime(transcript, (stamp, stamp))
        if trust is not None:
            self.data[str(path)] = {"hasTrustDialogAccepted": trust}
        self.write()
        return path

    def write(self):
        (self.home / ".claude.json").write_text(json.dumps({"projects": self.data, "remoteDialogSeen": self.remote}))


@pytest.fixture
def projects(home):
    p = Projects(home)
    p.write()
    return p


@pytest.fixture
def load(env, config_file):
    def _load(text: str | None = None):
        if text is not None:
            config_file.write_text(text)
        return load_config(None, env)
    return _load


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir()
    script.write_text(FAKE_CLAUDE.format(python=sys.executable, session=repr(FAKE_SESSION), gone=LOGIN_GONE))
    script.chmod(0o755)
    log = tmp_path / "fake.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    return script, log


@pytest.fixture
def server_launch(monkeypatch):
    """`launch = "server"` unless the configuration says otherwise: `claude remote-control` servers,
    which the tests written before chats were the default are about."""
    init = ServerOptions.__init__
    monkeypatch.setattr(init, "__defaults__", ("server", *init.__defaults__[1:]))


def calls(log):
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def wait_for(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class Recorder:
    def __init__(self):
        self.records = []

    def __call__(self, message, project=None, level="info"):
        self.records.append((level, project, message))

    def messages(self, project=None):
        return [m for _, p, m in self.records if project is None or p == project]


class FakeRun:
    """Stands in for subprocess.run and hub.run_claude: maps argv prefixes to (code, stdout). Refuses the
    arguments the latter does not take."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.calls = []

    def __call__(self, argv, *, timeout=None, capture_output=False, **kwargs):
        import inspect
        import subprocess
        inspect.signature(subprocess.Popen).bind(argv, **kwargs)
        self.calls.append(list(argv))
        for prefix, answer in self.answers.items():
            if tuple(argv[:len(prefix)]) == prefix:
                if isinstance(answer, Exception):
                    raise answer
                code, stdout = answer
                return subprocess.CompletedProcess(argv, code, stdout, "")
        return subprocess.CompletedProcess(argv, 0, "", "")


# Pids of made-up processes carrying rouseabout's marks: above any real pid (pid_max is at most
# 2**22), so that code which stops marked processes can never signal a real one.
FAKE_PID = 9_000_000


def fake_proc(root: Path, pid: int, argv, cwd, ppid, sid=0, env=None, state="S"):
    d = root / str(pid)
    d.mkdir(parents=True)
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    os.symlink(cwd, d / "cwd")
    (d / "stat").write_text(f"{pid} (cl aude) {state} {ppid} {sid} {sid}")
    if env is not None:
        (d / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")


def fake_lock(root: Path, lock_file: Path, pid: int) -> None:
    """A flock() held by `pid` on `lock_file`, as /proc/locks reports it."""
    info = os.stat(lock_file)
    where = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    with open(root / "locks", "a") as f:
        f.write(f"1: POSIX  ADVISORY  WRITE 1 00:00:1 0 EOF\n2: FLOCK  ADVISORY  WRITE {pid} {where} 0 EOF\n")
