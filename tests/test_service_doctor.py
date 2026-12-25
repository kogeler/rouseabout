# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import FakeRun, fake_lock, fake_proc
from rouseabout import doctor, locate, service
from rouseabout.config import load_config

LINGER = ("loginctl", "show-user")
PY = ["/py", "-P", "-m", "rouseabout"]


# -- service --------------------------------------------------------------------
def test_render_unit_quotes_and_config():
    python = service.own_command('/opt/py "3"/python', frozen=False)
    unit = service.render_unit(python, "/a b:/usr/bin", Path("/c/k.toml"))
    assert 'Environment="PATH=/a b:/usr/bin"' in unit
    assert 'ExecStart="/opt/py \\"3\\"/python" "-P" "-m" "rouseabout" "--config" "/c/k.toml" "run"' in unit
    assert "RestartPreventExitStatus=78" in unit and "KillMode=mixed" in unit
    assert '"--config"' not in service.render_unit(PY, "/bin")
    # systemd would expand %h and $HOME: both must reach the program as written.
    unit = service.render_unit(PY, "/odd%h$HOME", Path("/c/100%/$HOME.toml"))
    assert 'Environment="PATH=/odd%%h$HOME"' in unit
    assert '"--config" "/c/100%%/$$HOME.toml"' in unit


def test_standalone_executable_unit():
    assert service.own_command("/opt/rouseabout", frozen=True) == ["/opt/rouseabout"]
    unit = service.render_unit(service.own_command("/opt/rouseabout", frozen=True), "/bin", Path("/c.toml"))
    assert 'ExecStart="/opt/rouseabout" "--config" "/c.toml" "run"' in unit


@pytest.fixture
def outside(tmp_path):
    cgroup = tmp_path / "cgroup"
    cgroup.write_text("0::/user.slice/user-1000.slice/session-3.scope\n")
    return cgroup


@pytest.fixture
def inside(tmp_path):
    cgroup = tmp_path / "cgroup-in"
    cgroup.write_text(f"0::/user.slice/user@1000.service/app.slice/{service.UNIT_NAME}\n")
    return cgroup


def test_inside_unit(outside, inside, tmp_path):
    assert service.inside_unit(inside) and not service.inside_unit(outside)
    assert not service.inside_unit(tmp_path / "missing")


def test_install_writes_unit_and_starts(env, outside):
    run = FakeRun({LINGER: (0, "yes\n")})
    out = io.StringIO()
    # Its own command, as if installed to stay: wherever the tests' Python is (a cache would be refused).
    command = service.own_command("/opt/rouseabout/bin/python", frozen=False)
    assert service.own_command()[0] == sys.executable
    assert service.install(env, out, run=run, command=command, cgroup_file=outside) == 0
    unit = service.unit_path(env).read_text()
    assert 'Environment="PATH=/usr/bin:/bin"' in unit
    assert 'ExecStart="/opt/rouseabout/bin/python" "-P" "-m" "rouseabout" "run"' in unit
    assert run.calls[-1] == ["systemctl", "--user", "restart", service.UNIT_NAME]
    assert "warning" not in out.getvalue() and "installed and started" in out.getvalue()


def test_install_from_inside_the_unit_reports_before_restarting(env, inside):
    run = FakeRun({LINGER: (0, "no\n")})
    out = io.StringIO()
    assert service.install(env, out, run=run, command=PY, cgroup_file=inside) == 0
    assert run.calls[-1] == ["systemctl", "--user", "--no-block", "restart", service.UNIT_NAME]
    text = out.getvalue()
    assert text.index("lingering is off") < text.index("will disconnect, then reattach")


def test_install_without_start_warns_about_linger(env, inside):
    run = FakeRun({LINGER: (0, "no\n")})
    out = io.StringIO()
    assert service.install(env, out, run=run, command=PY, path_env="/x", start=False, cgroup_file=inside) == 0
    assert not any("restart" in c for c in run.calls)
    assert "lingering is off" in out.getvalue() and 'PATH=/x"' in service.unit_path(env).read_text()
    assert out.getvalue().endswith("service installed\n")


@pytest.mark.parametrize("failing", ["daemon-reload", "enable", "restart"])
def test_install_reports_systemctl_failures(env, failing, outside):
    run = FakeRun({("systemctl", "--user", failing): (1, ""), LINGER: (0, "yes")})
    out = io.StringIO()
    assert service.install(env, out, run=run, command=PY, cgroup_file=outside) == 1
    assert f"{failing} failed" in out.getvalue()


def test_uninstall(env, outside, inside):
    service.install(env, io.StringIO(), run=FakeRun({LINGER: (0, "yes")}), command=PY, cgroup_file=outside)
    run = FakeRun()
    out = io.StringIO()
    assert service.uninstall(env, out, run=run, cgroup_file=outside) == 0
    assert run.calls[0] == ["systemctl", "--user", "disable", "--now", service.UNIT_NAME]
    assert not service.unit_path(env).exists() and "removed" in out.getvalue()
    run = FakeRun()
    out = io.StringIO()
    assert service.uninstall(env, out, run=run, cgroup_file=inside) == 0
    assert "removed" not in out.getvalue() and "will end" in out.getvalue()
    assert run.calls[0] == ["systemctl", "--user", "disable", service.UNIT_NAME]
    assert run.calls[-1] == ["systemctl", "--user", "--no-block", "stop", service.UNIT_NAME]
    run = FakeRun()
    out = io.StringIO()
    assert service.uninstall(env, out, run=run, cgroup_file=outside) == 0  # nothing to do
    assert run.calls == [] and out.getvalue() == "the service is not installed\n"


@pytest.mark.parametrize("failing", ["disable", "daemon-reload"])
def test_uninstall_reports_systemctl_failures(env, outside, inside, failing):
    for cgroup in (outside, inside):
        service.install(env, io.StringIO(), run=FakeRun({LINGER: (0, "yes")}), command=PY, path_env="/x",
                        start=False, cgroup_file=outside)
        out = io.StringIO()
        assert service.uninstall(env, out, run=FakeRun({("systemctl", "--user", failing): (1, "")}),
                                 cgroup_file=cgroup) == 1
        assert f"systemctl {failing} failed" in out.getvalue()


def test_passthrough():
    run = FakeRun()
    service.passthrough("status", False, run=run)
    service.passthrough("logs", True, run=run)
    service.passthrough("logs", False, run=run, everything=True)
    assert run.calls[0][:4] == ["systemctl", "--user", "--no-pager", "status"]
    # Only rouseabout's own lines by default, not what the sessions' programs log (sudo...).
    assert run.calls[1][-3:] == ["-t", "rouseabout", "-f"]
    assert run.calls[2][-1] == "200"
    assert "SyslogIdentifier=rouseabout" in service.render_unit(PY, "/bin")


def test_unit_path_respects_xdg():
    assert service.unit_path({"HOME": "/h"}) == Path("/h/.config/systemd/user/rouseabout.service")


def test_unit_path_env_reads_back_what_render_unit_wrote():
    odd = '/a "q"\\b/100%h/$HOME:/usr/bin'
    assert service.unit_path_env(service.render_unit(PY, odd)) == odd
    assert service.unit_path_env("[Service]\nEnvironment=PYTHONUNBUFFERED=1\n") is None


def test_own_group(monkeypatch):
    user = SimpleNamespace(pw_name="me", pw_gid=500)
    groups = {500: SimpleNamespace(gr_name="me", gr_gid=500, gr_mem=[])}
    monkeypatch.setattr(service.pwd, "getpwuid", lambda uid: user)
    monkeypatch.setattr(service.grp, "getgrgid", lambda gid: groups[gid])
    assert service.own_group(1000) == 500
    groups[500].gr_mem = ["me", "other"]  # shared with someone else
    assert service.own_group(1000) is None
    groups[500] = SimpleNamespace(gr_name="users", gr_gid=500, gr_mem=[])  # a common group
    assert service.own_group(1000) is None
    user.pw_gid = 404  # a group missing from the group database
    assert service.own_group(1000) is None


def test_path_problems(tmp_path):
    uid, gid = os.getuid(), os.getgid()
    safe = tmp_path / "safe"
    safe.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    team = tmp_path / "team"
    team.mkdir()
    team.chmod(0o775)
    sticky = tmp_path / "sticky"
    (sticky / "mine").mkdir(parents=True)
    sticky.chmod(0o1777)
    link = tmp_path / "link"
    link.symlink_to(shared)
    (tmp_path / "safe-link").symlink_to(safe)
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    ok = [safe, safe / "missing" / "bin", sticky / "mine", tmp_path / "safe-link", tmp_path / "loop",
          "/usr/bin", "/bin"]
    assert service.path_problems(":".join(map(str, ok)), uid, gid) == []
    assert service.path_problems(f"{team}:{safe}", uid, gid) == []  # writable by the user's own group only
    assert service.path_problems(f"{team}", uid, -1) == [f"{team} is writable by other users"]
    bad = f"/usr/bin::.:bin:~/bin:{shared}:{link}:{sticky}:{sticky}/new/bin:/bin:."
    assert service.path_problems(bad, uid, gid) == [
        "an empty entry looks programs up in the current folder",
        ". is relative: programs are looked up from the current folder",
        "bin is relative: programs are looked up from the current folder",
        "~/bin is relative: programs are looked up from the current folder",  # systemd does not expand ~
        f"{shared} is writable by other users",
        f"{link}: {shared} is writable by other users",
        f"{sticky} is writable by other users",  # anyone may create files in /tmp: sticky or not
        f"{sticky}/new/bin: {sticky} is writable by other users",
    ]
    if uid != 0:  # root owns nothing that "belongs to another user"
        assert service.path_problems(str(safe), uid + 1, gid) == [f"{safe} belongs to another user (uid {uid})"]
    assert service.path_problems("/usr/bin") == []  # the user's own uid and group by default


def test_install_warns_about_an_unsafe_path(env, inside, tmp_path):
    out = io.StringIO()
    run = FakeRun({LINGER: (0, "yes")})
    assert service.install(env, out, run=run, command=PY, path_env="/usr/bin:.", start=False, cgroup_file=inside) == 0
    assert "warning: PATH: . is relative: programs are looked up from the current folder; " \
           "set a safe one with --path" in out.getvalue()


def test_cache_folder():
    env = {"HOME": "/home/me"}
    uvx = "/home/me/.cache/uv/archive-v0/AbC/bin/python"
    assert service.cache_folder(uvx, env) == Path("/home/me/.cache")
    assert service.cache_folder(uvx, {**env, "XDG_CACHE_HOME": "/var/cache/me"}) == Path("/home/me/.cache")
    assert service.cache_folder("/var/cache/me/x/python", {**env, "XDG_CACHE_HOME": "/var/cache/me"}) == \
        Path("/var/cache/me")
    assert service.cache_folder("/srv/uv/archive-v0/x/bin/python", {**env, "UV_CACHE_DIR": "/srv/uv"}) == \
        Path("/srv/uv")
    assert service.cache_folder("/home/me/.local/share/pipx/.cache/0a1b/bin/python", env) == \
        Path("/home/me/.local/share/pipx/.cache")
    # uv's cache put elsewhere on the command line (uvx --cache-dir DIR, uvx --no-cache): by its layout.
    assert service.cache_folder("/data/uv/archive-v0/AbC/bin/python", env) == Path("/data/uv")
    assert service.cache_folder("/tmp/.tmpAbC/environments-v2/x/bin/python", env) == Path("/tmp/.tmpAbC")
    for stays in ("/home/me/.local/share/uv/tools/rouseabout/bin/python", "/home/me/.local/bin/rouseabout",
                  "/home/me/.local/share/rouseabout/venv/bin/python", "/home/me/.cachefiles/python",
                  "/srv/archive-v0x/bin/python"):
        assert service.cache_folder(stays, env) is None


def test_cache_folder_of_a_relative_program(monkeypatch, tmp_path):
    cache = tmp_path / ".cache" / "uv"
    cache.mkdir(parents=True)
    monkeypatch.chdir(cache)
    assert service.cache_folder("bin/python", {"HOME": "/home/me"}) == tmp_path / ".cache"


def test_install_from_a_cache_is_refused(env, outside, home):
    out = io.StringIO()
    run = FakeRun({})
    uvx = [str(home / ".cache" / "uv" / "archive-v0" / "x" / "bin" / "python"), "-P", "-m", "rouseabout"]
    assert service.install(env, out, run=run, command=uvx, cgroup_file=outside) == 1
    assert f"runs from a cache ({home / '.cache'})" in out.getvalue() and "uv tool install rouseabout" in out.getvalue()
    assert run.calls == [] and not service.unit_path(env).exists()


# -- doctor ---------------------------------------------------------------------
@pytest.fixture(autouse=True)
def service_claude(monkeypatch):
    """The service finds the same claude as the shell (/bin/claude in these tests), unless a test says otherwise."""
    found = {"path": "/bin/claude"}

    def find(claude_bin, path_env, home):
        if found["path"] is None:
            raise locate.NotFound(claude_bin, path_env.split(":"), [])
        found["seen"] = path_env
        return found["path"]

    monkeypatch.setattr(locate, "find", find)
    return found


def healthy_run(overrides=None):
    answers = {
        ("/bin/claude", "--version"): (0, "2.1.0 (Claude Code)\n"),
        ("/bin/claude", "auth", "status"): (0, json.dumps({"loggedIn": True})),
        LINGER: (0, "yes\n"),
        ("systemctl", "--user", "is-active"): (0, "active\n"),
    }
    answers.update(overrides or {})
    return FakeRun(answers)


def levels(results):
    return {m: lvl for lvl, m in results}


def test_doctor_healthy(load, env, projects, tmp_path):
    projects.add("app")
    cfg = load("")
    (tmp_path / "meminfo").write_text("MemAvailable: 99999999 kB\n")
    service.unit_path(env).parent.mkdir(parents=True)
    service.unit_path(env).write_text(service.render_unit(PY, "/bin"))
    hub_json = cfg.paths.hub_config_dir / ".claude.json"
    hub_json.parent.mkdir(parents=True)
    hub_json.write_text('{"remoteDialogSeen": true}')  # what `login` leaves
    results = doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path)
    assert all(lvl == "ok" for lvl, _ in results), results
    # The standalone executable is no Python: its unit has no -P and needs none.
    service.unit_path(env).write_text(service.render_unit(["/opt/rouseabout"], "/bin"))
    from rouseabout import hub
    hub.prepare(cfg.paths)
    frozen = doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path)
    assert all(lvl == "ok" for lvl, _ in frozen)
    out = io.StringIO()
    assert doctor.report(frozen, out) == 0
    text = out.getvalue()
    assert "✓ logged in to Claude" in text and "✓ hub logged in to Claude (its own configuration)" in text
    assert f"✓ hub folder read-only: {cfg.paths.hub_dir}" in text
    assert "✓ 1 project(s) can be started from the hub, 0 started" in text
    projects.remote = False
    projects.write()
    results = levels(doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path))
    assert results["Remote Control is not enabled in your Claude configuration yet (projects cannot start): run "
                   "`rouseabout login`"] == "warning"
    assert hub.REMOTE_NEEDED not in results
    hub_json.write_text("{}")  # logged in, but Claude Code's question was never answered there
    results = levels(doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path))
    assert results[hub.REMOTE_NEEDED] == "warning"
    # A hub folder that is a link: the hub would refuse to start there.
    os.chmod(cfg.paths.hub_dir, 0o700)
    for entry in cfg.paths.hub_dir.iterdir():
        entry.unlink()
    cfg.paths.hub_dir.rmdir()
    cfg.paths.hub_dir.symlink_to(tmp_path)
    results = levels(doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path))
    assert results[f"{cfg.paths.hub_dir} is not a folder owned by you: the hub does not start there"] == "error"
    cfg.paths.hub_dir.unlink()
    # A project shown like the hub in the app: the two could not be told apart.
    twin = projects.add("hub")
    results = levels(doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path))
    assert results[f"{twin} is shown as \"hub\" in the Claude app, like the hub: set name in [hub], or "
                   "name_template in [defaults]"] == "warning"


def test_doctor_problems(load, env, projects, home, tmp_path):
    app = projects.add("app")
    inside = app / "rc-settings.json"
    inside.write_text("{}")
    inside.chmod(0o666)
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "meminfo").write_text("MemAvailable: 1 kB\n")
    fake_proc(proc, 42, ["claude", "rc"], str(app), 1)
    service.unit_path(env).parent.mkdir(parents=True)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    service.unit_path(env).write_text(service.render_unit(PY, f"/bin:{shared}"))  # an unsafe PATH
    cfg = load(f"""
[defaults]
permission_mode = "bypassPermissions"
allow_bypass = true
settings = "{inside}"
extra_args = ["--verbose", "--name with space"]
env = {{ TOKEN = "s3cret", PATH = "/usr/bin:{shared}" }}
[supervisor]
claude_bin = "/opt/claude"
on_failure = "notify {{name}}"
""")
    from rouseabout.activation import save_open
    save_open(cfg.paths.open_file, {app: 1.0})

    def run(argv, **kwargs):  # the user is logged in, the hub is not
        if argv[1:] == ["auth", "status"]:
            import subprocess as sp
            return sp.CompletedProcess(argv, 0, json.dumps({"loggedIn": "CLAUDE_CONFIG_DIR" not in kwargs.get(
                "env", {})}), "")
        return healthy_run({LINGER: (1, ""), ("systemctl", "--user", "is-active"): (3, "")})(argv, **kwargs)

    results = levels(doctor.checks(cfg, env, run=run, which=lambda b: "/bin/claude", proc_root=proc))
    from rouseabout import hub
    assert results[hub.LOGIN_NEEDED] == "error"
    assert results["service not active (unknown): rouseabout service install"] == "warning"
    assert any(m.startswith("lingering is off") for m in results)
    assert results["defaults: bypassPermissions is enabled (allow_bypass = true)"] == "warning"
    assert results["hub: projects it starts run in bypassPermissions permission mode, unless the person asks "
                   "for another ([hub].permission_mode)"] == "ok"
    assert results[f"defaults: settings file {inside} applies to every session (hooks, permissions)"] == "warning"
    assert results[f"defaults: settings file is inside {app}, sessions can edit it"] == "warning"
    assert results["defaults: extra_args passed to claude: --verbose '--name with space'"] == "warning"
    assert results["defaults: env sets PATH, TOKEN for the servers and their sessions"] == "warning"
    assert results[f"defaults: env PATH: {shared} is writable by other users"] == "warning"
    assert not any("s3cret" in m for m in results)
    assert results["claude_bin is /opt/claude: make sure it is Claude Code"] == "warning"
    assert results["on_failure runs a command, outside Claude's permission checks: notify {name}"] == "warning"
    assert results[f"defaults: settings file is writable by other users: {inside}"] == "warning"
    assert results["app: served by a Remote Control outside the service (pid 42)"] == "ok"
    assert results[f"service PATH: {shared} is writable by other users: "
                   "rouseabout service install --path to fix"] == "warning"
    assert any(m.startswith("memory:") and lvl == "warning" for m, lvl in results.items())
    assert doctor.report(list((lvl, m) for m, lvl in results.items()), io.StringIO()) == 1


def test_doctor_missing_settings_binary_and_state(load, env, projects, tmp_path, service_claude):
    projects.add("app")
    cfg = load('[defaults]\nsettings = "/nope/settings.json"\n')
    (tmp_path / "meminfo").write_text("")
    results = levels(doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path))
    assert results["defaults: settings file not found: /nope/settings.json"] == "error"
    assert not any(m.startswith("memory") for m in results)

    service_claude["path"] = None
    results = levels(doctor.checks(cfg, env, run=FakeRun(), which=lambda b: None, proc_root=tmp_path))
    missing = [m for m in results if m.startswith("the service cannot run Claude Code: Claude Code (claude) not found")]
    assert len(missing) == 1 and results[missing[0]] == "error" and "this shell finds" not in missing[0]
    assert results["hub login unknown: claude auth status failed"] == "warning"
    # Not on the service's PATH, but on this shell's: it says how to give the service the same one, and
    # runs neither (what this shell finds may be the very file the lookup refused).
    run = FakeRun()
    results = levels(doctor.checks(cfg, env, run=run, which=lambda b: "/opt/x/claude", proc_root=tmp_path))
    assert any(m.endswith("(this shell finds /opt/x/claude)") for m in results)
    assert not any(argv[0] == "/opt/x/claude" for argv in run.calls)
    service_claude["path"] = "/bin/claude"

    (cfg.paths.claude_json).write_text("broken")
    results = levels(doctor.checks(cfg, env, run=FakeRun(), which=lambda b: None, proc_root=tmp_path))
    assert any(m.startswith("cannot read") for m in results)


def test_doctor_no_project_and_command_errors(env, projects, tmp_path):
    cfg = load_config(None, env)
    run = FakeRun({
        ("/bin/claude", "--version"): OSError("boom"),
        ("/bin/claude", "auth", "status"): subprocess.TimeoutExpired("claude", 20),
    })
    (tmp_path / "meminfo").write_text("MemAvailable: 99999999 kB\n")
    results = levels(doctor.checks(cfg, env, run=run, which=lambda b: "/bin/claude", proc_root=tmp_path))
    assert results["claude: /bin/claude (unknown version)"] == "ok"
    assert results["0 project(s) can be started from the hub, 0 started: trust projects under the roots with "
                   "rouseabout trust <path>"] == "warning"
    assert results[f"configuration: {cfg.paths.config_file} (not found, using defaults)"] == "ok"


def test_doctor_ignores_servers_of_the_supervisor(load, env, projects, tmp_path):
    from rouseabout.activation import save_open
    app = projects.add("app")
    cfg = load("")
    save_open(cfg.paths.open_file, {app: 1.0})
    proc = tmp_path / "proc"
    fake_proc(proc, 500, ["python", "-m", "rouseabout", "run"], "/", 1)
    fake_proc(proc, 501, ["claude", "remote-control"], str(app), 500)
    cfg.paths.state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cfg.paths.state_file.write_text('{"pid": 500}')
    (cfg.paths.state_file.parent / "supervisor.lock").write_text("500\n")
    fake_lock(proc, cfg.paths.state_file.parent / "supervisor.lock", 500)
    results = doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=proc)
    assert not any("outside the service" in m for _, m in results)
    cfg.paths.state_file.write_text('{"pid": null}')
    results = doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=proc)
    assert any("outside the service (pid 501)" in m for _, m in results)
    # In the hub folder, a server started by hand is never the hub: it has none of its restrictions.
    cfg.paths.hub_dir.mkdir(parents=True)
    fake_proc(proc, 502, ["claude", "remote-control"], str(cfg.paths.hub_dir), 1)
    results = levels(doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=proc))
    assert results["a Remote Control started by hand runs in the hub folder (pid 502), without the hub's "
                   "restrictions: stop it"] == "warning"


def test_doctor_safe_settings_file(load, env, projects, tmp_path):
    projects.add("app")
    projects.add("api")
    settings = tmp_path / "rc-settings.json"
    settings.write_text("{}")
    settings.chmod(0o600)
    cfg = load(f'[defaults]\nsettings = "{settings}"\n')
    (tmp_path / "meminfo").write_text("MemAvailable: 99999999 kB\n")
    results = doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path)
    # Only the reminder that the file applies: no other settings warning.
    assert [m for _, m in results if "settings file" in m] == [
        f"defaults: settings file {settings} applies to every session (hooks, permissions)"]


def test_doctor_says_when_the_disk_of_the_memory_is_not_mounted(load, env, projects, tmp_path):
    projects.add("app")
    cfg = load('[defaults]\nmemory_dir = "/disk/{name}"\nmemory_mount = "/disk"\n')
    warning = ("warning", "defaults: memory_mount /disk is not mounted: projects wait for it")
    assert warning in doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path)
    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "mountinfo").write_text("99 29 0:50 / /disk rw - fuse.rclone r: rw\n")
    assert warning not in doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path)


def test_purge_removes_existing_folders(tmp_path):
    present, missing = tmp_path / "cfg", tmp_path / "gone"
    (present / "sub").mkdir(parents=True)
    out = io.StringIO()
    service.purge([present, missing], out)
    assert not present.exists() and out.getvalue() == f"removed {present}\n"
    # A folder kept elsewhere (a dotfiles repository) and linked: only the link goes.
    kept, link = tmp_path / "dotfiles", tmp_path / "linked"
    (kept / "sub").mkdir(parents=True)
    os.chmod(kept / "sub", 0o500)
    link.symlink_to(kept)
    out = io.StringIO()
    service.purge([link], out)
    assert not link.is_symlink() and (kept / "sub").stat().st_mode & 0o777 == 0o500
    assert out.getvalue() == f"removed {link} (a symbolic link: what it points to is kept)\n"


def test_doctor_reports_an_unsafe_state_folder(load, env, projects, tmp_path):
    projects.add("app")
    cfg = load("")
    (tmp_path / "meminfo").write_text("MemAvailable: 99999999 kB\n")
    cfg.paths.state_file.parent.parent.mkdir(parents=True)
    cfg.paths.state_file.parent.symlink_to(tmp_path)
    results = levels(doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path))
    assert any(lvl == "error" and "not a folder owned by you" in m for m, lvl in results.items())


def test_doctor_reports_outdated_servers_and_missing_login(load, env, projects, tmp_path):
    from rouseabout.supervisor import LOGIN_ERROR
    projects.add("app")
    cfg = load("")
    (tmp_path / "meminfo").write_text("MemAvailable: 99999999 kB\n")
    cfg.paths.state_file.parent.mkdir(parents=True)
    state = {"pid": 1, "projects": [
        {"name": "app", "pid": 7, "outdated": True, "claude_version": "2.1.0", "last_error": "",
         "memory": 300 * 2**20},
        {"name": "api", "pid": None, "outdated": False, "last_error": LOGIN_ERROR, "memory": None},
        {"name": "web", "pid": 8, "outdated": False, "last_error": LOGIN_ERROR, "memory": None},  # it runs again
    ]}
    cfg.paths.state_file.write_text(json.dumps(state))

    def check(c):
        return levels(doctor.checks(c, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path))

    # Left by a supervisor that is gone: it says nothing about now.
    assert not any("older Claude Code" in m or LOGIN_ERROR in m for m in check(cfg))
    (cfg.paths.state_file.parent / "supervisor.lock").write_text("1\n")
    fake_lock(tmp_path, cfg.paths.state_file.parent / "supervisor.lock", 1)
    results = check(cfg)
    assert results["app: runs an older Claude Code (2.1.0): restarts once its sessions are idle"] == "warning"
    assert results[f"api: {LOGIN_ERROR}"] == "error" and f"web: {LOGIN_ERROR}" not in results
    assert results["memory used by 1 server(s) and their sessions: 300 MiB"] == "ok"
    # app runs already: nothing more is needed; the estimate uses the measured size.
    assert results["memory: 97656 MiB available, about 0 MiB more needed (300 MiB per server)"] == "ok"
    cfg = load('[supervisor]\nrestart_on_update = "off"\n')
    assert "app: runs an older Claude Code (2.1.0): rouseabout restart app" in check(cfg)
    cfg.paths.state_file.write_text("[]")
    assert not any("older Claude Code" in m for m in check(cfg))


def test_doctor_hub_and_duplicate_names(load, env, projects, home, tmp_path):
    from rouseabout import hub
    (tmp_path / "meminfo").write_text("MemAvailable: 99999999 kB\n")
    projects.add("api", root=home / "projects" / "work")
    projects.add("api", root=home / "projects" / "personal")
    cfg = load("")

    def check():
        return levels(doctor.checks(cfg, env, run=healthy_run(), which=lambda b, path=None: "/bin/claude",
                                    proc_root=tmp_path))

    results = check()
    assert results['2 projects are shown as "api" in the Claude app: '
                   'set name_template = "{parent}/{name}" in [defaults]'] == "warning"
    assert results[f"hub folder {cfg.paths.hub_dir} is written when the hub first starts"] == "ok"
    hub.prepare(cfg.paths)
    os.chmod(cfg.paths.hub_dir, 0o700)
    assert check()[f"hub folder: {cfg.paths.hub_dir} is writable: it is rewritten when the hub starts"] == "warning"
    cfg = load('[defaults]\nname_template = "{parent}/{name}"\n')
    assert not any("shown as" in m for m in check())
    os.chmod(cfg.paths.hub_config_dir, 0o700)
    cfg.paths.hub_config_dir.rmdir() if not any(cfg.paths.hub_config_dir.iterdir()) else None
    import shutil
    shutil.rmtree(cfg.paths.hub_config_dir)
    cfg.paths.hub_config_dir.symlink_to(tmp_path)
    assert any("not a folder owned by you" in m and lvl == "error" for m, lvl in check().items())
    hub_runs = []  # claude is never run with a configuration folder that is not rouseabout's own

    def run(argv, **kwargs):
        if (kwargs.get("env") or {}).get("CLAUDE_CONFIG_DIR") == str(cfg.paths.hub_config_dir):
            hub_runs.append(argv)
        return healthy_run()(argv, **kwargs)

    doctor.checks(cfg, env, run=run, which=lambda b, path=None: "/bin/claude", proc_root=tmp_path)
    assert hub_runs == []


def test_doctor_unsafe_state_folder_for_the_open_set(load, env, projects, tmp_path):
    projects.add("app")
    cfg = load("")
    cfg.paths.state_file.parent.parent.mkdir(parents=True)
    cfg.paths.state_file.parent.symlink_to(tmp_path)
    results = levels(doctor.checks(cfg, env, run=healthy_run(), which=lambda b, path=None: "/bin/claude",
                                   proc_root=tmp_path))
    assert any("not a folder owned by you" in m and lvl == "error" for m, lvl in results.items())


def test_doctor_compares_the_service_claude_with_the_shell_one(load, env, projects, tmp_path, service_claude):
    projects.add("app")
    cfg = load("")
    (tmp_path / "meminfo").write_text("MemAvailable: 99999999 kB\n")
    service.unit_path(env).parent.mkdir(parents=True)
    service.unit_path(env).write_text(service.render_unit(PY, "/opt/svc/bin:/usr/bin"))
    results = levels(doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/usr/local/bin/claude",
                                   proc_root=tmp_path))
    assert service_claude["seen"] == "/opt/svc/bin:/usr/bin"  # the unit's PATH, not this shell's
    assert results["the service runs /bin/claude, this shell runs /usr/local/bin/claude: run `rouseabout "
                   "service install` from this shell if it should use the same one"] == "warning"
    service.unit_path(env).unlink()
    doctor.checks(cfg, env, run=healthy_run(), which=lambda b: "/bin/claude", proc_root=tmp_path)
    assert service_claude["seen"] == env["PATH"]  # no unit yet: what it would get from this shell
