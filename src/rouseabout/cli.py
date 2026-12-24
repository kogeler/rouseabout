# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""Command line interface."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

from rouseabout import __version__, chats, client, completion, doctor, history, hub, locate, mcp, service
from rouseabout.client import CliError, candidates_of, poke, read_state, state_project
from rouseabout.config import (
    CONFIG_DIR_VAR,
    Config,
    ConfigError,
    UnsafeStateDir,
    default_config_path,
    dumps_json,
    example_config,
    load_config,
    private_dir,
    without_bootloader,
)
from rouseabout.discovery import HOME_REASON, in_scope, is_trusted
from rouseabout.supervisor import (
    AlreadyRunning,
    Supervisor,
    build_command,
    request,
    server_command,
    supervisor_pid,
)
from rouseabout.units import format_duration

ALREADY_RUNNING_EXIT = 75  # EX_TEMPFAIL: systemd retries after RestartSec
HUB_LOCK_WAIT = 60.0  # seconds `login` waits for the hub's files (the supervisor may be checking the hub)
STATE_LABELS = {"available": "avail"}


def _signal_supervisor(cfg: Config, sig: int) -> bool:
    try:
        poke(read_state(cfg), sig)
    except CliError:
        return False
    return True


def find_claude(cfg: Config, env) -> str:
    """The claude to run from this command, found as the service finds it (see locate): with the
    PATH of the installed unit, else this shell's."""
    try:
        return locate.find(cfg.supervisor.claude_bin, service.installed_path(env) or env.get("PATH"), cfg.paths.home)
    except locate.NotFound as exc:
        raise CliError(str(exc)) from None


# -- commands ------------------------------------------------------------------
def cmd_run(cfg: Config, args, env, out) -> int:
    if args.dry_run:
        claude = find_claude(cfg, env)
        hub_cmd = server_command(claude, cfg.paths.hub_dir, cfg.hub_options(), cfg.paths,
                                 chats_at=cfg.paths.hub_chats)
        print(f"cd {shlex.quote(str(cfg.paths.hub_dir))} && CLAUDE_CONFIG_DIR="
              f"{shlex.quote(str(cfg.paths.hub_config_dir))} {shlex.join(hub_cmd)}", file=out)
        for c in candidates_of(cfg):
            if c.serve:
                cmd = server_command(claude, c.path, c.options, cfg.paths)
                print(f"cd {shlex.quote(str(c.path))} && {shlex.join(cmd)}", file=out)
        return 0
    try:
        Supervisor(cfg, env=env).run()
    except UnsafeStateDir as exc:
        raise CliError(str(exc), service.CONFIG_EXIT) from None
    except AlreadyRunning as exc:
        raise CliError(str(exc), ALREADY_RUNNING_EXIT) from None
    return 0


def cmd_status(cfg: Config, args, env, out, wall=time.time) -> int:
    state = read_state(cfg)
    if args.json:
        print(json.dumps(state, indent=2), file=out)
        return 0
    print(f"supervisor pid {state['pid']} · config {state.get('config_file', '?')}", file=out)
    claude = state.get("claude")
    if isinstance(claude, dict):
        print(f"Claude Code {claude.get('path')} ({claude.get('version') or 'unknown version'})" if claude.get("path")
              else f"Claude Code not found: {claude.get('error')}", file=out)
    if not state["projects"]:
        print("no server yet", file=out)
    # What the running supervisor applies, not what the configuration file says now.
    idle_stop = state.get("idle_stop", cfg.supervisor.idle_stop)
    for p in state["projects"]:
        parts = [f"{p.get('label') or p['name']:<24}", p["status"]]
        if p.get("pid"):
            parts.append(f"pid {p['pid']}")
        if p.get("since"):
            parts.append(f"up {format_duration(wall() - p['since'])}")
        if p.get("memory"):
            parts.append(f"{p['memory'] // 2**20} MiB")
        parts.append(f"{p['restarts']} restart(s)")
        if p.get("hub"):
            parts.append("hub")
        elif p.get("keep_open") and p.get("opened_at"):
            parts.append("started: kept open")
        elif p.get("opened_at"):
            parts.append("started" + (f": closes after {format_duration(idle_stop)} idle" if idle_stop else ""))
        if p.get("restart_pending"):
            parts.append("options changed: restart to apply")
        if p.get("settings_changed"):
            parts.append("settings file changed: no session starts until it is restarted")
        if p.get("outdated"):
            parts.append("older Claude Code: " + ("restarts once its sessions are idle"
                                                  if cfg.supervisor.restart_on_update == "idle"
                                                  else "restart to update"))
        if p.get("last_error"):
            parts.append(f"last: {p['last_error']}")
        print(" · ".join(parts), file=out)
    return 0


def cmd_list(cfg: Config, args, env, out) -> int:
    candidates = candidates_of(cfg)
    if args.json:
        print(json.dumps([{"path": str(c.path), "label": c.label, "state": c.state,
                           "serve": c.serve, "reason": c.reason, "last_activity": c.last_activity,
                           "options": c.options.as_dict() if c.serve and c.options else None}
                          for c in candidates], indent=2), file=out)
        return 0
    for c in candidates:
        print(f"{STATE_LABELS.get(c.state, c.state):<6} {c.path}  ({c.reason})", file=out)
    return 0


def cmd_chats(cfg: Config, args, env, out) -> int:
    found = client.list_chats(cfg, args.project, None, args.search, args.state or "", max(args.skip, 0))
    if args.json:
        print(json.dumps(found, indent=2, ensure_ascii=False), file=out)
        return 0
    for chat in found["chats"]:
        about = chat.get("title") or chat.get("first_message") or "nobody wrote in it"
        print(f"{chat['state']:<6} {chat['id']}  {chat.get('last_active', '-'):<22}  {chat['project']}: "
              f"{chat.get('name') or '-'}  ({about})" + (f"  [{chat['why']}]" if chat.get("why") else ""), file=out)
    if found["not_shown"]:
        print(f"{found['not_shown']} more: --skip {args.skip + history.SHOWN}, or --search", file=out)
    return 0


def cmd_open(cfg: Config, args, env, out, clock=time.monotonic, sleep=time.sleep, wall=time.time) -> int:
    opened = client.open_project(cfg, args.project, None if args.no_wait else args.timeout,
                                 clock=clock, sleep=sleep, wall=wall, keep=args.keep_open,
                                 new_chat=args.new_chat, chat_name=args.chat, resume=args.resume)
    label, result = opened.label, opened.project
    if args.no_wait:
        print(f"open requested for {label}", file=out)
        return 0
    if result is None:
        raise CliError(f"{label} is not running after {args.timeout:g}s: see `rouseabout service logs`")
    if result.get("status") == "served manually":
        print(f"{label} is served by a Remote Control started by hand (pid {result.get('pid')}): pick it in the "
              "Claude app under the name it was started with", file=out)
        return 0
    name = result.get("environment") or label
    if args.resume:
        names = ", ".join(f"\"{c['name']}\"" for c in result["chats"][-len(args.resume):])
        print(f"brought back {names} in {label}: in the Claude app's session list", file=out)
        return 0
    if args.chat is not None or (args.new_chat and opened.already):
        print(f"started chat \"{result['chats'][-1]['name']}\" in {label}: open it in the Claude app's session list",
              file=out)
        return 0
    print(f"{label} is already open as \"{name}\"" if opened.already else
          f"opened {label} as \"{name}\": pick it in the Claude app", file=out)
    if result.get("keep_open"):
        print("kept open: it does not close when idle (`rouseabout open --no-keep-open` to change that)", file=out)
    return 0


def cmd_close(cfg: Config, args, env, out, clock=time.monotonic, sleep=time.sleep) -> int:
    state = read_state(cfg)
    project = state_project(cfg, state, args.project)
    label = project.get("label") or project["name"]
    if project.get("hub"):
        raise CliError("the hub is never closed (use restart hub)")
    if args.chat is not None:
        client.close_chat(cfg, state, project, args.chat, args.force, clock, sleep)
        print(f"closing chat \"{args.chat}\" of {label}", file=out)
        return 0
    if not client.close_project(cfg, state, project, args.force, clock, sleep):
        raise CliError(f"{label} is still running: see `rouseabout service logs`")
    if project.get("status") == "served manually":
        print(f"closed {label}; its server was started by hand (pid {project.get('pid')}) and keeps running",
              file=out)
    else:
        print(f"closed {label}", file=out)
    return 0


def cmd_mcp(cfg: Config, args, env, out, stdin=None, stdout=None) -> int:
    """The hub's tools for the MCP clients of this machine, over stdio, until the client stops."""
    def log(message: str, level: str = "info") -> None:
        print(f"rouseabout mcp: {message}", file=sys.stderr, flush=True)

    own = stdin is None and stdout is None  # the process's own streams
    if own and (sys.stdin is None or sys.stdout is None):
        raise CliError("mcp needs its standard input and output: an MCP client starts it with both")
    if own and sys.stdin.isatty():
        log("this is an MCP server on stdio, to be started by an MCP client (claude mcp add rouseabout -- "
            "rouseabout mcp); Ctrl+D ends it")
    # The configuration is read again at every call: an MCP server may run for days, and one
    # started with a broken file says so in its answers instead of not starting.
    tools = client.LocalTools(lambda: load_config(args.config, env, required=args.config_explicit)).tools()
    try:
        mcp.serve_stdio(tools, client.INSTRUCTIONS, stdin or sys.stdin.buffer, stdout or sys.stdout.buffer, log)
    except BrokenPipeError:  # the client is gone with an answer on its way
        if own:  # nothing more may be flushed to it when Python exits
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except KeyboardInterrupt:  # Ctrl+C in the client's terminal reaches its MCP servers too
        return 130
    return 0


def folder_arg(cfg: Config, raw: str) -> Path:
    """A folder argument (absolute, ~/..., relative) other than the home folder, as an absolute path."""
    path = cfg.paths.home / raw[2:] if raw == "~" or raw.startswith("~/") else Path(raw)
    path = Path(os.path.abspath(path))
    if path == cfg.paths.home:
        raise CliError(f"{path}: {HOME_REASON}")
    if not path.is_dir():
        raise CliError(f"not a folder: {path}")
    return path


def cmd_trust(cfg: Config, args, env, out, stdin=None, run=subprocess.run) -> int:
    stdin = stdin or sys.stdin
    if not (stdin.isatty() and out.isatty()):
        raise CliError(f"no terminal: in a terminal, run `cd {shlex.quote(args.path)} && claude`, accept the "
                       "trust prompt, then quit with /exit", 2)
    path = folder_arg(cfg, args.path)
    if not in_scope(cfg, path):
        print(f"warning: {path} is not below a discovery root (at an allowed depth): trusting it will not "
              "make it a project", file=out)
    if is_trusted(cfg, path):
        print(f"{path} is already trusted", file=out)
        return 0
    claude = find_claude(cfg, env)
    print(f"starting {claude} in {path}: accept the trust prompt, then quit with /exit", file=out, flush=True)
    try:  # with the configuration discovery reads, whatever CLAUDE_CONFIG_DIR this shell has
        run([claude], cwd=path, check=False, env=cfg.person_env(env))
    except OSError as exc:
        raise CliError(f"cannot run {claude}: {exc}") from None
    if not is_trusted(cfg, path):
        raise CliError(f"{path} is still not trusted")
    print(f"{path} is trusted", file=out)
    if _signal_supervisor(cfg, signal.SIGHUP):
        print("supervisor reloaded", file=out)
    return 0


def cmd_login(cfg: Config, args, env, out, stdin=None, run=subprocess.run, enable=hub.enable_remote,
              harden=hub.harden, lock=hub.lock, clock=time.monotonic, sleep=time.sleep) -> int:
    """Log the hub in to Claude in its own configuration, and enable its Remote Control; check that you
    are logged in yourself, and that your configuration has Remote Control enabled (once per machine).
    `--check` only tells what is missing, without a terminal."""
    if args.check:
        return login_check(cfg, env, out, run)
    stdin = stdin or sys.stdin
    if not (stdin.isatty() and out.isatty()):
        raise CliError("no terminal: run rouseabout login in a terminal", 2)
    paths = cfg.paths
    config_dir = paths.hub_config_dir
    claude_env = {**env, CONFIG_DIR_VAR: str(config_dir)}
    try:
        private_dir(paths.data_dir, create=True)
        private_dir(config_dir, create=True)
    except OSError as exc:
        raise CliError(f"cannot prepare the hub: {exc}") from None
    claude = find_claude(cfg, env)
    changed = False  # whether the hub's server has to start again
    print("Step 1/3: the hub, with a Claude configuration of its own", file=out)
    logged_in = hub.logged_in(claude, config_dir, env, run)
    if logged_in:
        print(f"the hub is already logged in to Claude ({config_dir})", file=out)
    if not (logged_in and hub.remote_enabled(config_dir)):
        # The hub's files are written under their lock: the supervisor holds it while it checks or
        # runs the hub, whose server reads them once (one whose files change starts no session).
        fd = _hub_lock(paths, lock, out, clock, sleep)
        try:
            if not logged_in:
                _hub_login(claude, config_dir, claude_env, args, env, out, run)
                changed = True
            if not hub.remote_enabled(config_dir):
                _hub_remote(cfg, claude, claude_env, out, enable, harden)
                changed = True
        finally:
            os.close(fd)
    own_login(cfg, claude, env, args, out, run)
    enable_own_remote(cfg, env, out, stdin, enable, claude)
    try:
        state = read_state(cfg)
    except CliError:
        return 0
    running = any(p.get("hub") and p.get("pid") for p in state.get("projects", []) if isinstance(p, dict))
    if changed or not running:  # a hub that runs and needed nothing is left alone, with its sessions
        request(cfg.paths.state_file, {"action": "restart", "path": str(paths.hub_dir)})
        poke(state)
        print("hub restarting", file=out)
    return 0


def _hub_lock(paths, lock, out, clock, sleep) -> int:
    """The lock on the hub's files, waiting a little for the supervisor (see hub.lock)."""
    deadline, told = clock() + HUB_LOCK_WAIT, False
    while True:
        try:
            fd = lock(paths)
        except OSError as exc:
            raise CliError(f"cannot prepare the hub: {exc}") from None
        if fd is not None:
            return fd
        if clock() >= deadline:
            raise CliError("the hub's files are in use: the hub runs, or another rouseabout login does. Stop the "
                           "service (systemctl --user stop rouseabout), run rouseabout login, then start it again")
        if not told:
            print("waiting for the hub's files (the supervisor is checking the hub)", file=out, flush=True)
            told = True
        sleep(0.5)


def _own_env(cfg: Config, env: dict[str, str]) -> dict[str, str]:
    """The environment of your own Claude Code, as projects' servers get it (never the hub's MCP access)."""
    return {k: v for k, v in cfg.person_env(env).items() if k not in (hub.URL_VAR, hub.TOKEN_VAR)}


def login_check(cfg: Config, env: dict[str, str], out, run=subprocess.run) -> int:
    """`rouseabout login --check`: what `rouseabout login` would still have to do, without a terminal; 1
    when something is missing (the hub could not run, or projects could not start)."""
    try:
        claude = find_claude(cfg, env)
    except CliError as exc:
        print(f"missing: {exc}", file=out)
        return 1
    own_dir = cfg.paths.claude_json.parent
    checks = [(hub.logged_in(claude, cfg.paths.hub_config_dir, env, run), "the hub's Claude login"),
              (hub.remote_enabled(cfg.paths.hub_config_dir), "Remote Control for the hub"),
              (hub.claude_logged_in(claude, _own_env(cfg, env), run), "your own Claude login (projects use it)"),
              (hub.remote_enabled(own_dir), "Remote Control in your own Claude configuration")]
    for done, what in checks:
        print(f"ok: {what}" if done else f"missing: {what}", file=out)
    if all(done for done, _ in checks):
        return 0
    print("run `rouseabout login` in a terminal", file=out)
    return 1


def own_login(cfg: Config, claude: str, env: dict[str, str], args, out, run) -> None:
    """Step 2: your own Claude login, which projects' servers use (the hub's is its own)."""
    print("\nStep 2/3: your own Claude login (your projects' servers use it)", file=out)
    own_env = _own_env(cfg, env)
    if hub.claude_logged_in(claude, own_env, run):
        print("  already logged in", file=out)
        return
    print("  you are not logged in to Claude: logging you in (claude auth login)", file=out, flush=True)
    try:
        run([claude, "auth", "login", *(["--sso"] if args.sso else [])], env=own_env, check=False)
    except OSError as exc:
        raise CliError(f"cannot run {claude}: {exc}") from None
    if not hub.claude_logged_in(claude, own_env, run):
        raise CliError("you are still not logged in to Claude: run `claude auth login`, then rouseabout login again")
    print("  logged in", file=out)


def _hub_login(claude: str, config_dir: Path, claude_env, args, env, out, run) -> None:
    print(f"logging the hub in to Claude (its own configuration: {config_dir}); your own login is not used "
          "or changed", file=out, flush=True)
    try:
        run([claude, "auth", "login", *(["--sso"] if args.sso else [])], env=claude_env, check=False)
    except OSError as exc:
        raise CliError(f"cannot run {claude}: {exc}") from None
    if not hub.logged_in(claude, config_dir, env, run):
        raise CliError("the hub is still not logged in")
    print("the hub is logged in", file=out)


def _hub_remote(cfg: Config, claude: str, claude_env, out, enable, harden) -> None:
    paths = cfg.paths
    hub_env = {**claude_env, **hub.FIXED_ENV}
    print("enabling Remote Control for the hub (Claude Code asks once)", file=out, flush=True)
    try:  # the session it creates gets the same restricted tools as the hub's
        hub.prepare(paths)
        harden(paths, claude, hub_env)
    except (hub.HubError, OSError) as exc:
        raise CliError(f"cannot prepare the hub: {exc}") from None
    command = build_command(claude, paths.hub_dir, cfg.hub_options("server"))
    if not enable(command, paths.hub_dir, hub_env, out, recorded=lambda: hub.remote_enabled(paths.hub_config_dir)):
        variables = " ".join(f"{k}={shlex.quote(v)}" for k, v in
                             {CONFIG_DIR_VAR: str(paths.hub_config_dir), **hub.FIXED_ENV}.items())
        raise CliError(f"Remote Control could not be enabled for the hub: run `cd {shlex.quote(str(paths.hub_dir))}"
                       f" && {variables} {shlex.join(command)}` (the hub's own command), answer y, then stop it "
                       "with Ctrl+C")
    print("Remote Control is enabled for the hub", file=out)


def enable_own_remote(cfg: Config, env, out, stdin, enable, claude: str) -> None:
    """Have the person answer Claude Code's one-time question in their own configuration (projects' servers use it)."""
    own_config = cfg.paths.claude_json.parent  # the home folder, unless [defaults].env sets CLAUDE_CONFIG_DIR
    print("\nStep 3/3: Remote Control in your own Claude configuration", file=out)
    if hub.remote_enabled(own_config):
        print("  already enabled", file=out)
        return
    folder = cfg.paths.setup_dir
    try:
        private_dir(cfg.paths.data_dir, create=True)
        private_dir(folder, create=True)  # a real folder of this user
        leftover = sorted(os.listdir(folder))
        os.chmod(folder, 0o500)  # empty, and stays so (only you can read it)
    except OSError as exc:
        raise CliError(f"cannot prepare {folder}: {exc}") from None
    if leftover:  # Claude Code would load what is there (settings, CLAUDE.md...) with your own configuration
        raise CliError(f"{folder} must be empty, but holds {', '.join(leftover)}: remove it, then run rouseabout "
                       "login again")
    command = [claude, "remote-control", "--no-create-session-in-dir", "--name", "rouseabout setup"]
    print(f"""  Your projects' servers run with your own Claude configuration ({cfg.paths.claude_json}).
  Claude Code asks once per configuration whether to enable Remote Control, and these servers
  have no terminal to answer it. So rouseabout now runs Claude Code itself, once, in an empty
  folder of its own:
    cd {shlex.quote(str(folder))} && {shlex.join(command)}
  Claude Code may first ask whether you trust that folder (it is empty), then whether to enable
  Remote Control: answer yes to both. It is stopped as soon as Remote Control is enabled; Ctrl+C
  cancels.
""", file=out, flush=True)
    own_env = _own_env(cfg, env)
    done = enable(command, folder, own_env, out, recorded=lambda: hub.remote_enabled(own_config),
                  timeout=hub.ANSWER_TIMEOUT, stdin=stdin.fileno())
    if not done:  # recorded, or up ("Ready"/"Connected"): Claude Code's wording and keys change
        raise CliError("Remote Control is still not enabled in your Claude configuration, so projects cannot "
                       "start: run rouseabout login again")
    print("\n  Remote Control is enabled in your Claude configuration (Claude Code was stopped)", file=out)


def cmd_restart(cfg: Config, args, env, out) -> int:
    state = read_state(cfg)
    if args.all:
        request(cfg.paths.state_file, {"action": "restart", "all": True})
        names = "every server, the hub included"
    else:
        if not args.project:
            raise CliError("give a project name or path, or --all", 2)
        project = state_project(cfg, state, args.project)
        names = project.get("label") or project["name"]
        if project.get("status") == "served manually":
            raise CliError(f"{names} is served by a Remote Control started by hand (pid {project.get('pid')}): "
                           "restart that one yourself")
        request(cfg.paths.state_file, {"action": "restart", "path": project["path"]})
    poke(state)
    print(f"restarting {names} (work in progress in their sessions is interrupted)", file=out)
    return 0


def cmd_reload(cfg: Config, args, env, out) -> int:
    state = read_state(cfg)
    if args.apply:
        request(cfg.paths.state_file, {"action": "apply"})
        poke(state)
        print("configuration reload requested; servers with changed options will restart", file=out)
    else:
        poke(state, signal.SIGHUP)
        print("configuration reload requested; changed options apply on the next restart", file=out)
    return 0


def cmd_config(cfg: Config, args, env, out) -> int:
    if args.action == "show":
        print(dumps_json(cfg), file=out)
    elif args.action == "check":
        print(f"configuration ok: {cfg.paths.config_file}"
              + ("" if cfg.paths.config_file.exists() else " (not found, using defaults)"), file=out)
    else:
        file = cfg.paths.config_file
        if file.exists() and not args.force:
            raise CliError(f"{file} already exists (use --force to overwrite)")
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(example_config(), encoding="utf-8")
        print(f"wrote {file}", file=out)
    return 0


def cmd_doctor(cfg: Config, args, env, out) -> int:
    return doctor.report(doctor.checks(cfg, env), out)


def confirm(question: str, stdin) -> bool:
    if not stdin.isatty():
        raise CliError("confirmation needed: run it in a terminal or add --yes", 2)
    print(f"{question} [y/N] ", end="", flush=True)
    return stdin.readline().strip().lower() in ("y", "yes")


def cmd_service(cfg: Config, args, env, out, stdin=None) -> int:
    if args.action == "install":
        config = cfg.paths.config_file if args.config_explicit else None
        return service.install(env, out, path_env=args.path, config=config, start=not args.no_start)
    if args.action == "uninstall":
        if not args.purge:
            return service.uninstall(env, out)
        if service.inside_unit():  # stopping the service would end this command halfway
            raise CliError("--purge stops the service this session runs in: run it in a terminal outside the "
                           "service", 2)
        config_dir = default_config_path(env).parent
        state_dir = cfg.paths.state_file.parent
        data_dir = cfg.paths.data_dir  # the hub's folder and its Claude login
        listed = ", ".join(str(p) for p in (config_dir, state_dir, data_dir) if p.exists()) or "nothing else"
        if not args.yes and not confirm(f"Uninstall the service and remove {listed}?", stdin or sys.stdin):
            raise CliError("cancelled")
        code = service.uninstall(env, out)
        running = supervisor_pid(state_dir)  # a service that did not stop, or one run by hand
        if running:
            raise CliError(f"a supervisor still runs (pid {running}): stop it, then run this again; nothing "
                           "else was removed")
        if args.config_explicit and not cfg.paths.config_file.is_relative_to(config_dir):
            print(f"kept {cfg.paths.config_file} (outside {config_dir})", file=out)
        service.purge([config_dir, state_dir, data_dir], out)
        return code
    return service.passthrough(args.action, getattr(args, "follow", False), everything=getattr(args, "all", False))


def cmd_completion(cfg: Config, args, env, out) -> int:
    if args.names:
        try:
            if args.available:  # what `open` takes: also the started ones, which it refreshes
                names = {c.label for c in candidates_of(cfg) if c.eligible}
            else:
                names = {p.get("label") or p["name"] for p in read_state(cfg).get("projects", [])}
        except CliError:
            return 0
        print("\n".join(sorted(names)), file=out)
        return 0
    if args.shell is None:
        raise CliError("give a shell: bash or zsh", 2)
    print(completion.script(args.shell, build_parser()), file=out, end="")
    return 0


# Usable with a configuration that cannot be loaded: they only talk to the running supervisor
# (`mcp` loads the configuration itself, at every call).
STATE_ONLY_COMMANDS = ("status", "restart", "completion", "close", "mcp")

COMMANDS = {
    "run": cmd_run, "status": cmd_status, "list": cmd_list, "chats": cmd_chats,
    "restart": cmd_restart, "reload": cmd_reload, "config": cmd_config, "doctor": cmd_doctor,
    "service": cmd_service, "completion": cmd_completion, "open": cmd_open, "close": cmd_close,
    "trust": cmd_trust, "login": cmd_login, "mcp": cmd_mcp,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rouseabout",
        description="Start any of your Claude Code projects from the Claude app: one always-on Remote Control "
                    "server, the hub, starts, tracks and stops the others.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", type=Path,
                        help="configuration file (default: ~/.config/rouseabout/config.toml)")
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="command")

    p = sub.add_parser("run", help="run the supervisor in the foreground (used by the service)")
    p.add_argument("--dry-run", action="store_true", help="print the server commands and exit")
    for name, text in (("status", "show the servers run by the supervisor"),
                       ("list", "show the projects found and whether each can be started")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--json", action="store_true", help="machine-readable output")
    p = sub.add_parser("open", help="start the server of a project, like the hub does (until it is idle)")
    p.add_argument("project", help="project name (api, work/api) or path")
    p.add_argument("--keep-open", action=argparse.BooleanOptionalAction, default=None,
                   help="keep it open: never closed for being idle, nor to make room (--no-keep-open: "
                        "closes once idle again; default: as it is, a new one closes once idle)")
    p.add_argument("--new-chat", action="store_true",
                   help="start one more chat in a project that is open already (launch = \"chat\")")
    p.add_argument("--chat", metavar="NAME",
                   help="the name of the chat it starts (in a project that is open already, of one more)")
    p.add_argument("--resume", metavar="CHAT", action="append",
                   help="bring back this chat, with its conversation: its id in `rouseabout chats`, or its name "
                        "(can be given several times)")
    p.add_argument("--no-wait", action="store_true", help="return once the request is sent")
    p.add_argument("--timeout", type=float, default=30.0, metavar="SECONDS",
                   help="how long to wait for the server (default: 30)")
    p = sub.add_parser("chats", help="show the chats of a project, open or closed, and what they were about")
    p.add_argument("project", nargs="?",
                   help="project name (api, work/api) or path (default: the chats rouseabout ran in every project)")
    p.add_argument("--search", default="", metavar="WORDS",
                   help="only the ones with these words in their name, title or first message")
    p.add_argument("--state", choices=history.STATES, help="only the ones in this state")
    p.add_argument("--skip", type=int, default=0, metavar="N", help="leave out the N latest ones")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p = sub.add_parser("close", help="stop the server of a started project")
    p.add_argument("project", help="project name (api, work/api) or path")
    p.add_argument("--chat", metavar="NAME", help="close only this chat of the project")
    p.add_argument("--force", action="store_true", help="also when its sessions are working")
    sub.add_parser("mcp", help="serve the hub's tools to an MCP client of this machine, over stdio")
    p = sub.add_parser("trust", help="run claude in a folder so that you can accept its trust prompt")
    p.add_argument("path", help="project folder")
    p = sub.add_parser("login", help="set up the hub (its own Claude login) and Remote Control for your projects "
                                     "(once per machine)")
    p.add_argument("--sso", action="store_true", help="log in with SSO")
    p.add_argument("--check", action="store_true",
                   help="only tell what is missing, without a terminal (exit code 1 when something is)")
    p = sub.add_parser("restart", help="restart the server of a project")
    p.add_argument("project", nargs="?", help="project name (api, work/api) or path")
    p.add_argument("--all", action="store_true", help="restart every server")
    p = sub.add_parser("reload", help="reload the configuration and rediscover projects")
    p.add_argument("--apply", action="store_true", help="also restart servers whose options changed")
    p = sub.add_parser("config", help="show, check or create the configuration")
    p.add_argument("action", choices=("show", "check", "init"))
    p.add_argument("--force", action="store_true", help="init: overwrite an existing file")
    sub.add_parser("doctor", help="check the setup")
    p = sub.add_parser("service", help="manage the systemd user service")
    actions = p.add_subparsers(dest="action", required=True, metavar="action")
    i = actions.add_parser("install", help="write, enable and (re)start the user service")
    i.add_argument("--path", help="PATH for the service and its sessions (default: the current PATH)")
    i.add_argument("--no-start", action="store_true", help="enable without starting")
    u = actions.add_parser("uninstall", help="stop, disable and remove the user service")
    u.add_argument("--purge", action="store_true",
                   help="also remove the configuration, the runtime state and the hub's folder and login")
    u.add_argument("--yes", action="store_true", help="--purge: do not ask for confirmation")
    actions.add_parser("status", help="systemctl status")
    logs = actions.add_parser("logs", help="recent service logs")
    logs.add_argument("-f", "--follow", action="store_true")
    logs.add_argument("--all", action="store_true",
                      help="also show what the sessions' own programs log (sudo, docker...)")
    p = sub.add_parser("completion", help="print a shell completion script")
    p.add_argument("shell", nargs="?", choices=completion.SHELLS)
    p.add_argument("--names", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--available", action="store_true", help=argparse.SUPPRESS)
    _config_after_commands(parser)
    return parser


def _config_after_commands(parser: argparse.ArgumentParser) -> None:
    """--config is also taken after a command (`service install --config FILE`)."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                sub.add_argument("--config", type=Path, default=argparse.SUPPRESS,
                                 help="configuration file (default: ~/.config/rouseabout/config.toml)")
                _config_after_commands(sub)


def main(argv: list[str] | None = None, env: dict[str, str] | None = None, out=None) -> int:
    env = without_bootloader(os.environ if env is None else env)  # what it runs gets it
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == [chats.COMMAND]:  # started by the supervisor, with all it needs
        return chats.main(argv[1:], env)
    out = sys.stdout if out is None else out
    args = build_parser().parse_args(argv)
    args.config_explicit = args.config is not None
    if args.config_explicit:  # absolute: the unit runs from the home folder, where it would name another file
        args.config = Path(os.path.abspath(os.path.expanduser(args.config)))
    # A file named on the command line must exist (but for `config init`, which writes it): the
    # defaults instead of a mistyped file would quietly serve other folders.
    required = args.config_explicit and not (args.cmd == "config" and args.action == "init")
    try:
        cfg = load_config(args.config, env, required=required)
    except ConfigError as exc:
        print(f"invalid configuration: {exc}", file=sys.stderr)
        if args.cmd not in STATE_ONLY_COMMANDS:
            return service.CONFIG_EXIT
        # These commands only talk to the running supervisor: keep them usable.
        cfg = load_config(None, {**env, "XDG_CONFIG_HOME": "/nonexistent"})
        cfg.paths.config_file = args.config or default_config_path(env)
    try:
        return COMMANDS[args.cmd](cfg, args, env, out)
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code
