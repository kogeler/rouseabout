# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""`rouseabout doctor`: checks that the setup can work unattended."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

from rouseabout import hub, locate, procscan
from rouseabout.activation import load_open, saved_open
from rouseabout.config import Config, UnsafeStateDir, private_dir
from rouseabout.discovery import DiscoveryError, discover
from rouseabout.service import UNIT_NAME, path_problems, unit_path, unit_path_env
from rouseabout.supervisor import LOGIN_ERROR, OWNER_VAR, server_name, supervisor_pid

SERVER_MEMORY = 200 * 2**20  # rough resident size of an idle Remote Control server


def _run(run, argv: list[str], env: dict[str, str] | None = None):
    try:
        return run(argv, capture_output=True, text=True, timeout=20, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def checks(cfg: Config, env: dict[str, str], run=subprocess.run, which=shutil.which,
           proc_root: Path = Path("/proc"), find=None) -> list[tuple[str, str]]:
    """List of (level, message) with level in ok / warning / error."""
    results: list[tuple[str, str]] = [("ok", f"configuration: {cfg.paths.config_file}"
                                       + ("" if cfg.paths.config_file.exists() else " (not found, using defaults)"))]
    try:
        unit = unit_path(env).read_text(encoding="utf-8")
    except OSError:
        unit = ""
    unit_env = unit_path_env(unit)  # where servers and their sessions look programs up
    claude = _check_claude(cfg, env, unit_env, which, find or locate.find, results)
    if claude is not None:
        version = _run(run, [claude, "--version"])
        results.append(("ok", f"claude: {claude} ({version.stdout.strip() or 'unknown version'})"))
        auth = _run(run, [claude, "auth", "status"], cfg.person_env(env))
        try:
            logged_in = json.loads(auth.stdout).get("loggedIn") is True
        except (ValueError, AttributeError):
            logged_in = False
        results.append(("ok", "logged in to Claude") if logged_in else
                       ("error", "not logged in: run `rouseabout login` (or `claude auth login`)"))
        # Claude Code asks once per configuration; projects' servers run with yours, without a terminal.
        if not hub.remote_enabled(cfg.paths.claude_json.parent):
            results.append(("warning", "Remote Control is not enabled in your Claude configuration yet (projects "
                                       "cannot start): run `rouseabout login`"))
    # Options that run code or change what sessions may do: list them so that a change is noticed.
    sup = cfg.supervisor
    if sup.claude_bin != "claude":
        results.append(("warning", f"claude_bin is {sup.claude_bin}: make sure it is Claude Code"))
    if sup.on_failure:
        results.append(("warning", f"on_failure runs a command, outside Claude's permission checks: {sup.on_failure}"))

    linger = _run(run, ["loginctl", "show-user", env.get("USER", ""), "-p", "Linger", "--value"])
    results.append(("ok", "lingering enabled") if linger.stdout.strip() == "yes" else
                   ("warning", "lingering is off: the service stops at logout (sudo loginctl enable-linger $USER)"))
    active = _run(run, ["systemctl", "--user", "is-active", UNIT_NAME])
    results.append(("ok", "service active") if active.stdout.strip() == "active" else
                   ("warning", f"service not active ({active.stdout.strip() or 'unknown'}): "
                               + "rouseabout service install"))
    for problem in path_problems(unit_env) if unit_env else []:
        results.append(("warning", f"service PATH: {problem}: rouseabout service install --path to fix"))

    results.extend(_hub_checks(cfg, env, run, claude))
    try:
        opened = set(load_open(saved_open(cfg.paths)))
        candidates = discover(cfg, opened=opened)
    except (DiscoveryError, UnsafeStateDir) as exc:
        results.append(("error", str(exc)))
        return results
    eligible = [c for c in candidates if c.eligible]
    running = [c for c in candidates if c.state == "open"]  # started: they run while the supervisor does
    results.append(("ok" if eligible else "warning",
                    f"{len(eligible)} project(s) can be started from the hub, {len(running)} started"
                    + ("" if eligible else ": trust projects under the roots with rouseabout trust <path>")))
    names: dict[str, list] = {}
    for c in eligible:
        names.setdefault(server_name(c.path, c.options), []).append(c)
    hub_name = server_name(cfg.paths.hub_dir, cfg.hub_options())
    for name, same in sorted(names.items()):
        if len(same) > 1:
            results.append(("warning", f"{len(same)} projects are shown as \"{name}\" in the Claude app: "
                                       'set name_template = "{parent}/{name}" in [defaults]'))
        if name == hub_name:
            results.append(("warning", f"{same[0].path} is shown as \"{name}\" in the Claude app, like the hub: "
                                       "set name in [hub], or name_template in [defaults]"))
    opts = cfg.defaults
    if opts.permission_mode == "bypassPermissions":
        results.append(("warning", "defaults: bypassPermissions is enabled (allow_bypass = true)"))
    hub_mode = cfg.hub.permission_mode or opts.permission_mode
    results.append(("ok", f"hub: projects it starts run in {hub_mode or 'the settings'} permission mode, unless "
                          "the person asks for another ([hub].permission_mode)"))
    if opts.extra_args:
        results.append(("warning", f"defaults: extra_args passed to claude: {shlex.join(opts.extra_args)}"))
    if opts.env:
        names_list = ", ".join(name for name, _ in opts.env)  # not the values: they may be secrets
        results.append(("warning", f"defaults: env sets {names_list} for the servers and their sessions"))
        env_path = dict(opts.env).get("PATH")  # replaces the unit's PATH: check it the same way
        for problem in path_problems(env_path) if env_path else []:
            results.append(("warning", f"defaults: env PATH: {problem}"))
    if opts.memory_mount and not procscan.mounted(Path(opts.memory_mount), proc_root):
        results.append(("warning", f"defaults: memory_mount {opts.memory_mount} is not mounted: projects wait for it"))
    if opts.settings:
        results.extend(_check_settings(Path(opts.settings).expanduser(), eligible))
    served = len(running) + 1  # and the hub

    state = _state(cfg, proc_root)  # its folder was checked with the open set above
    for p in state.get("projects", []):
        if p.get("outdated"):
            hint = ("restarts once its sessions are idle" if cfg.supervisor.restart_on_update == "idle"
                    else f"rouseabout restart {p['name']}")
            results.append(("warning", f"{p['name']}: runs an older Claude Code ({p.get('claude_version')}): {hint}"))
        if p.get("last_error") == LOGIN_ERROR and not p.get("pid"):  # not an error of the past
            results.append(("error", f"{p['name']}: {LOGIN_ERROR}"))
    external = procscan.find_external_servers({c.path for c in running} | {cfg.paths.hub_dir},
                                              _supervisor_pid(state), proc_root,
                                              (OWNER_VAR, str(cfg.paths.state_file.parent)))
    for path, pid in sorted(external.items()):
        if path == cfg.paths.hub_dir:  # never taken for the hub: it has none of the hub's restrictions
            results.append(("warning", f"a Remote Control started by hand runs in the hub folder (pid {pid}), "
                                       "without the hub's restrictions: stop it"))
        else:
            results.append(("ok", f"{path.name}: served by a Remote Control outside the service (pid {pid})"))

    measured = [p["memory"] for p in state.get("projects", []) if isinstance(p.get("memory"), int) and p["memory"] > 0]
    if measured:
        results.append(("ok", f"memory used by {len(measured)} server(s) and their sessions: "
                              f"{sum(measured) // 2**20} MiB"))
    available = procscan.mem_available(proc_root)
    if available is not None:
        # Measured servers are already counted in MemAvailable: estimate only the others.
        each = sum(measured) // len(measured) if measured else SERVER_MEMORY
        needed = max(served - len(measured), 0) * each + cfg.supervisor.min_free_memory
        level = "ok" if available >= needed else "warning"
        results.append((level, f"memory: {available // 2**20} MiB available, about {needed // 2**20} MiB more "
                               f"needed ({each // 2**20} MiB per server)"))
    return results


def _check_claude(cfg: Config, env: dict[str, str], unit_env: str, which, find, results) -> str | None:
    """The claude the service runs (its unit's PATH, else this shell's), compared with this shell's."""
    claude_bin = cfg.supervisor.claude_bin
    shell = which(claude_bin)
    try:
        service = find(claude_bin, unit_env or env.get("PATH"), cfg.paths.home)
    except locate.NotFound as exc:  # nothing is run: what this shell finds may be what was refused
        results.append(("error", f"the service cannot run Claude Code: {exc}"
                                 + (f" (this shell finds {shell})" if shell else "")))
        return None
    if shell and os.path.realpath(shell) != os.path.realpath(service):
        results.append(("warning", f"the service runs {service}, this shell runs {shell}: run `rouseabout service "
                                   "install` from this shell if it should use the same one"))
    return service


def _hub_checks(cfg: Config, env: dict[str, str], run, claude: str | None) -> list[tuple[str, str]]:
    paths = cfg.paths
    out = []
    try:  # first: claude is never run with a configuration folder that is not rouseabout's own
        private_dir(paths.data_dir)
        private_dir(paths.hub_config_dir)
    except UnsafeStateDir as exc:
        out.append(("error", str(exc)))
        return out
    logged_in = hub.logged_in(claude, paths.hub_config_dir, env, run) if claude else None
    if logged_in is None:
        out.append(("warning", "hub login unknown: claude auth status failed"))
    else:
        out.append(("ok", "hub logged in to Claude (its own configuration)") if logged_in else
                   ("error", hub.LOGIN_NEEDED))
    if logged_in and not hub.remote_enabled(paths.hub_config_dir):
        out.append(("warning", hub.REMOTE_NEEDED))
    if not os.path.lexists(paths.hub_dir):
        out.append(("ok", f"hub folder {paths.hub_dir} is written when the hub first starts"))
        return out
    try:
        problems = hub.folder_problems(paths.hub_dir)
    except UnsafeStateDir as exc:
        out.append(("error", str(exc)))
        return out
    out.extend(("warning", f"hub folder: {p}: it is rewritten when the hub starts") for p in problems)
    if not problems:
        out.append(("ok", f"hub folder read-only: {paths.hub_dir}"))
    return out


def _state(cfg: Config, proc_root: Path = Path("/proc")) -> dict:
    """The running supervisor's state; {} when none runs (a state file left behind says nothing)."""
    private_dir(cfg.paths.state_file.parent)  # UnsafeStateDir is an OSError: check it first
    try:
        state = json.loads(cfg.paths.state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(state, dict) or supervisor_pid(cfg.paths.state_file.parent, proc_root) != state.get("pid"):
        return {}
    return state


def _supervisor_pid(state: dict) -> int:
    try:
        return int(state["pid"])
    except (KeyError, ValueError, TypeError):
        return -1


def _check_settings(settings: Path, served) -> list[tuple[str, str]]:
    name = "defaults"
    if not settings.is_file():
        return [("error", f"{name}: settings file not found: {settings}")]
    out = [("warning", f"{name}: settings file {settings} applies to every session (hooks, permissions)")]
    for other in served:
        if settings.is_relative_to(other.path):
            out.append(("warning", f"{name}: settings file is inside {other.path}, sessions can edit it"))
    if settings.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        out.append(("warning", f"{name}: settings file is writable by other users: {settings}"))
    return out


def report(results: list[tuple[str, str]], out) -> int:
    icons = {"ok": "✓", "warning": "!", "error": "✗"}
    for level, message in results:
        print(f"{icons[level]} {message}", file=out)
    return 1 if any(level == "error" for level, _ in results) else 0
