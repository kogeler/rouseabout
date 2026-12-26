# Changelog

## 0.19.0

The hub's login survives more restarts, and projects wait for the disk their memory is on.

- The check of the hub's tools, at each of its starts, no longer kills Claude Code outright: killed while it renewed the hub's login, it left a refresh token that was no longer valid, and the hub was logged out at its next start. It is asked to stop first, and so are a login check that takes too long and a chat that does not connect. One case is left, in Claude Code itself: it takes about 2 s at most to finish when it is stopped, so a renewal that is slower than that is still lost.
- A hub whose login Claude Code removed is noticed at once, when it starts or while it runs: it is stopped, the logs say that its refresh token was refused, `status` asks for `rouseabout login`, and `on_failure` runs with the reason `login`, also when it already ran for an earlier failure that was solved since. Before, `claude auth status` could still say yes, and the hub was tried for a minute first.
- `[defaults].memory_mount`: where the disk that holds `memory_dir` is mounted, for a network disk (rclone, sshfs, NFS) that may come up after rouseabout. Projects wait until it is mounted, and say so; the hub starts without waiting. Before, rouseabout created the memory folders under the empty mount point, and rclone then refused to mount there. `doctor` warns while the disk is missing, and the logs when it goes away under running projects. Older versions refuse the key: remove it before going back to one.
- The logs no longer get a piece of a conversation when a chat cannot connect: a resumed chat draws it on its screen, whose last lines were logged. They now say the exit code and what is known to keep it from connecting; of a new chat that shows something else, the end of its screen.

## 0.18.0

No chat is lost any more: the hub finds the ones that were closed, and brings back the ones you want.

- `list_chats`, a seventh MCP tool (the hub's, and `rouseabout mcp`'s): the chats of a project, open or not, each with its name, title, first message, when it was last active, and when and why it was closed. Also the conversations of the project that rouseabout never ran (a terminal, an editor, a version before), from what Claude Code keeps on disk. Without a project, the chats rouseabout ran in all of them ("what was closed overnight?"); `search` looks for words, `state` keeps the open, paused, closed or in-use ones, and `skip` shows the ones after the first 30. In a terminal: `rouseabout chats [project]`.
- `resume_chats`, a new argument of `start_session`: brings back the chats you pick, one or several, with their conversations, whether they were closed for being idle, stopped, left with `/exit` or `/clear`, or never run by rouseabout. `chat_name` gives a single one another name. A project that is not started starts with these alone; without `resume_chats` it brings back all the chats it was closed with, as before. In a terminal: `rouseabout open api --resume CHAT`.
- Stopping a chat or its project no longer forgets it: rouseabout records the last 200 chats that are over of each project (project, name, session id, last activity, when and why). A conversation that another Claude Code has open (a terminal, an editor) is not opened a second time, also when its project starts: the chat waits until it is closed there.
- The hub's instructions tell it to look there before it says that it does not know a chat.

## 0.17.0

Projects run as ordinary Claude Code chats by default, so that their agents can read any GitHub repository your own `gh` can.

- `[defaults].launch`: `"chat"`, the new default, runs a project as chats of an interactive Claude Code (`claude --remote-control`); `"server"` brings back the one `claude remote-control` server per project of the versions before. The sessions of such a server get Claude Code's instructions for cloud sessions and, in a folder with a GitHub remote, are told to read and write no other GitHub repository: they refused to look at a public upstream project. Chats are not told so.
- The hub follows `launch` too: it is one chat, `hub`, the same one after a restart or a reboot. It stays locked down: of Claude Code's own tools it has only `Read` and `EndConversation` (`--tools=Read`), and what is typed after `!` does not run (`CLAUDE_CODE_SHELL_PREFIX`).
- What changes in the Claude app: a started project is a chat in the session list (`api`), not an environment to start sessions in. For one more, ask the hub ("one more chat in api": `new_chat`, a new argument of `start_session`) or run `rouseabout open api --new-chat`.
- Chats have names: "one more in api called login bug" (`chat_name`; `rouseabout open api --chat "login bug"`) is `login bug` in the app; without one they are `api`, `api 2`… `list_sessions` names a project's chats and says which ones work, and `stop_session` with `chat` (`rouseabout close api --chat "login bug"`) ends one of them, with what its commands left running.
- A chat ends only when you stop it (or its project), or leave it with `/exit`. After anything else (a restart, an update, a crash, a reboot, a project closed for being idle and opened again) the same chats come back, each with its history. A chat that cannot start holds back none of the others. Leaving the last chat of a project with `/exit` closes the project, as stopping it does.
- The started projects start again after a reboot too, whatever `launch` is, with their permission mode and `keep_open`: before, only the hub did. They are now recorded in `~/.local/state/rouseabout` (`open.json`, `chats/`), and what the runtime folder holds is taken over at the first start. One supervisor per user: a second one with another runtime folder does not start.
- With full access (`bypassPermissions`), chats get Claude Code's `skipDangerousModePermissionPrompt` setting: nobody could answer the confirmation in their terminal. A chat that does not connect within 60 s is stopped, and the logs show what it asked.
- To keep the previous behaviour: `launch = "server"` in `[defaults]`, then restart the service (or `rouseabout reload --apply`). It works both ways: the hub and the started projects run the new way, and nothing of the old one keeps running; the chats are kept for when you go back to them. Before going back to an older version, remove the key, which it refuses; it does not know the started projects either: start them again.

## 0.16.1

`rouseabout` run in a project's session runs the file on disk, not the running service's copy.

- The standalone executable passed the variables of PyInstaller's bootloader (`_PYI_ARCHIVE_FILE`, `_PYI_APPLICATION_HOME_DIR`…) to everything it started: the servers, their sessions and what those run, and the `config check` of `restart_hub`. A `rouseabout` started there took itself for the running one and ran the code that one had unpacked. After an update, `rouseabout --version`, `doctor` and the other commands run in a session were the old version until the service restarted, and `restart_hub` with `service` checked the configuration with the old version, not the new one. The supervisor no longer passes them on, nor does the CLI to what it runs.

## 0.16.0

A project can stay open until you stop it, and the hub knows that one project's server serves several sessions at once.

- `keep_open`, an optional argument of `start_session` (the hub's, and `rouseabout mcp`'s), and `rouseabout open --keep-open`: the project's server never closes for being idle (`idle_stop`) nor to make room under `max_servers`; it runs until it is stopped or stops being eligible, and still moves to a new Claude Code once idle. `keep_open: false` (`--no-keep-open`) lets it close once idle again; without either, a started project keeps its setting. It survives a service restart with the project (`open.json` keeps it; older versions read the file as before and ignore it). `start_session` returns it, `list_sessions` says `keep_open` (and gives no `closes_in_seconds` for such a project), `status` says `kept open`. The hub's instructions say to pass it only when the user asks.
- Several sessions in one project: the hub's instructions, the tools' descriptions and `start_session`'s answer say that a project's server serves several sessions side by side, which the user starts in the app, in the same environment, without asking the hub again; that the tools see servers, not sessions; and that stopping or restarting a server affects every session in it. [The hub](https://github.com/kogeler/rouseabout/blob/main/doc/hub.md#several-sessions-in-one-project) explains how to keep a session's edits apart from the others in a git worktree of its own.

## 0.15.0

The hub restarts itself when you ask it to, from the phone: its own Claude Code, so that a change to its settings applies, or all of rouseabout, after an update.

- `restart_hub`, a sixth MCP tool (the hub's, and `rouseabout mcp`'s). By default it restarts the hub's own server a few seconds after it answers, after reading the configuration again (refused, with nothing restarted, if it is invalid); the conversation disconnects for a moment and reconnects, and the projects' servers keep running. With `service`, it restarts all of rouseabout: the supervisor stops every server and exits, and systemd starts it again with its version and configuration of then, the started projects included. That is refused unless rouseabout runs as its systemd service, when what systemd would start fails `rouseabout config check`, and while a started project's sessions work, unless `force`. The hub's instructions say to use it only when asked.
- The unit already restarts rouseabout after any exit but an invalid configuration (`Restart=always`, since 0.9.0): installed services need no change.
- Pull requests: CI writes the changelog section of the version a pull request releases at the end of its body (`pr-body.yml`, at every push and edit); the rest of the body is its author's.

## 0.14.0

Each project's sessions can keep their auto memory in a folder of your choice, such as a synced one, and a session whose subagents work is no longer taken for idle.

- `[defaults].memory_dir`: the folder of each project's Claude Code auto memory, e.g. `"~/claude-memory/{name}"` (fields `{name}`, `{parent}`, `{host}`), created when missing; `""` (the default) leaves it where Claude Code keeps it. Claude Code gets it as `autoMemoryDirectory` in a settings file that rouseabout writes for each server before it starts, in its runtime folder (`settings/`), with the contents of `[defaults].settings` if set, since `claude remote-control` takes one settings file. The hub never gets one. `status` flags a server when either file changed since it started, and `run --dry-run` shows the file each server gets.
- Idle: subagents' transcripts count (Claude Code keeps them in `<session>/subagents/`, and the session's own transcript stays silent while they work, for over an hour at times), and so does the last time a server was seen working, so that a command that just ended is not taken for an idle stretch since the last transcript. A session whose subagents work is no longer restarted after a Claude Code update, or closed to make room under `max_servers`.

## 0.13.0

rouseabout installs in one command and logs the hub in right away; the hub restarts the servers of started projects, so a change to the configuration applies from the phone; everything that starts processes is tested in throwaway containers.

- `restart_session`, a fifth MCP tool (the hub's, and `rouseabout mcp`'s): restarts the server of one started project, or of every started project, after reading the configuration again. Open sessions reconnect by themselves. A project whose sessions work is left alone unless `force`, and so is a server started by hand; the answer says which, and why. The hub is never restarted by a tool (`rouseabout restart hub` does it), and its instructions say to restart only when asked.
- The configuration reference and Troubleshooting explain the 400K context the Claude apps show on 1M models (Claude Code's `auto` auto-compact window) and how to use the full window: `[defaults] env = { CLAUDE_CODE_AUTO_COMPACT_WINDOW = "1000000" }`. rouseabout sets nothing by default.
- `install.py`, the one-command installer: `curl -fsSL https://raw.githubusercontent.com/kogeler/rouseabout/main/install.py | python3 -`. It installs the standalone executable of the latest release (or `--version`, a pull request's candidate too), checked against the release's `SHA256SUMS.txt` and the version it reports, with its bash completion; runs `rouseabout login` in your terminal, since the service cannot run the hub without it (without a terminal, `rouseabout login --check` must pass); then installs and starts the user service, restarting it only when its executable or its unit changed, and not while sessions work unless you say so (`--yes`). Run again, it does only what is missing. `--no-login`, `--no-service`, `--bin-dir`, `--uninstall [--purge]`. It replaces an `install.sh` installation and leaves `uv` and `pipx` ones to their tools. `install.sh` is gone.
- `rouseabout login` also logs you in to Claude when you are not (projects' servers use your login), as its second step; `--check` tells what is missing without a terminal (exit code 1 when something is).
- The README leads with what rouseabout is: one always-on Claude Code that starts, tracks, restarts and stops the others, with Claude Code's own Remote Control; and with the one-command install.
- Tests: on your machine only the tests of the Python code run (`make test`). Everything that starts the fake `claude` as real processes, the standalone executable with its user service, and the installer run in a podman harness on Ubuntu 26.04 and Debian 13, systemd included (`make test-system`; in CI on amd64 and arm64), which also holds the 100% coverage gate. A Makefile drives both.

## 0.12.0

Projects started from the hub run with full access by default: a session driven from the phone no longer asks before every command.

- `[hub].permission_mode` (default `"bypassPermissions"`): the permission mode of a project started through the MCP tools (the hub's, or `rouseabout mcp`) when none is asked for; `""` uses `[defaults].permission_mode`. `rouseabout open` keeps `[defaults]`.
- `start_session` takes an optional `permission_mode`: `bypassPermissions`, `acceptEdits`, `auto`, `default`, `plan` or `dontAsk`, each described to the model; the hub is told to pass one only when the person asks. A project already started keeps its mode unless another is asked for: its server then restarts in it once its sessions are idle (refused while they work, and for a server started by hand).
- `start_session` and `list_sessions` say which permission mode a project's sessions run in; `doctor` shows the mode the hub gives.
- The mode survives a service restart with the project (`open.json` keeps it; the older format still loads).
- The MCP server checks the allowed values of a tool's arguments.

## 0.11.0

- `list_projects` names, besides the projects, only the folders that are not trusted yet: folders that are gone, left out by the configuration or the home folder no longer reach the hub (`rouseabout list` shows them).
- The hub's instructions: it always runs and cannot stop itself or rouseabout, never offers to stop a project (started ones close by themselves once idle), says whose server it means, and says nothing about the disk beyond what its tools return.

## 0.10.0

rouseabout is on PyPI and in the MCP Registry, and gives its four tools to the MCP clients of the machine.

- `rouseabout mcp`: the hub's four tools (`list_projects`, `start_session`, `list_sessions`, `stop_session`) over stdio, for the MCP clients you run on the machine (`claude mcp add rouseabout -- rouseabout mcp`). It works as `open` and `close` do, through the running supervisor's state file and requests, with your rights: it never gets the token of the hub's MCP server, and the supervisor checks its requests against discovery.
- PyPI: `uv tool install rouseabout` (or `pipx install rouseabout`), then `rouseabout service install`. Each release also carries the wheel and the sdist, listed in `SHA256SUMS.txt`, and PyPI holds their provenance attestations.
- The MCP Registry lists `io.github.kogeler/rouseabout`; MCP clients run it as `uvx rouseabout mcp`.
- `service install` refuses to write a unit that runs rouseabout from a cache (`uvx`, also with its cache put elsewhere, `pipx run`): the service would stop starting once the cache is cleaned.
- The state file says since when each server is idle (read every 30 seconds); `list_sessions` over stdio answers from it.
- `open` and `start_session` say at once that a project was closed before it was up (to make room under `max_servers`, or by someone else) instead of waiting for it. A server started by hand that stopped is no longer shown as served by hand while rouseabout cannot start its own yet.
- The MCP server answers batches of messages (the 2025-03-26 revision has them) and refuses input that is not JSON (`NaN`, nesting too deep) without failing.
- Without `XDG_RUNTIME_DIR` (MCP clients pass their servers few variables), the commands look for the supervisor's state in systemd's folder of your user, `/run/user/<uid>`, before `/tmp/rouseabout-<uid>`.
- Releases publish the GitHub release first (checked as a draft before it goes public), then its wheel and sdist on PyPI (trusted publishing, no stored token), then the MCP Registry entry (GitHub OIDC). Every push to `main` does what is still missing of these, each once: a step that failed is completed by re-running its job or by the next push. CI builds and smoke-tests the wheel and the sdist, and validates the registry entry; the standalone smoke test also drives `rouseabout mcp`.

## 0.9.0

rouseabout runs one Remote Control server all the time, the hub, and starts the projects' servers only on request.

- The hub: a server that rouseabout always runs, in its own read-only folder (`~/.local/state/rouseabout/hub`, rewritten at every start, anything else in it removed) with its own Claude configuration (`CLAUDE_CONFIG_DIR`: its own login, none of your settings, hooks, plugins or MCP servers). Its sessions may only use four tools of an MCP server that the supervisor runs on `127.0.0.1` (`list_projects`, `start_session`, `list_sessions`, `stop_session`): they run with `dontAsk` and a settings file that denies every other tool Claude Code reports (no shell, no file access outside the hub folder, no web), disables hooks and bypass mode, and turns claude.ai connectors off. The MCP server needs a token given to the hub alone and refuses foreign `Host` and `Origin` headers.
- Projects: any folder below the `roots` that Claude Code trusts can be started, by name (`api`, or `work/api` when two projects share a name), without Claude history. A started project closes after `idle_stop` (default 4 hours) without activity and survives a service restart. `max_servers` counts running servers, the hub included, and makes room by closing the started project idle longest.
- Commands: `login` (once: logs the hub in, in its own configuration, and has you enable Remote Control in your own configuration if you never did: Claude Code runs once in an empty folder of rouseabout's own and you answer its questions yourself; a hub that already runs is left alone when there is nothing to do), `open` and `close` (what the hub does, over SSH), `trust` (runs `claude` in a folder so that you accept its trust prompt; it never writes `~/.claude.json`).
- Discovery: `min_depth` and `project_marker` (e.g. `".git"`) for layouts such as `~/projects/{work,personal}/<project>`.
- Nothing a server starts escapes the supervisor: every server is marked in its environment with the state folder and an id of its start, inherited by its Claude sessions, their commands (which Claude Code runs in process sessions of their own) and what those leave in the background; whatever a server that is gone left is stopped, also what a supervisor killed outright left (at the next start). One supervisor per state folder: a second one exits with code 75. `service uninstall --purge` also removes the hub's folder and login.
- Claude Code is found the same way everywhere (servers, the hub, `login`, `trust`, `doctor`): in the service's `PATH`, then in its installers' places (`~/.local/bin`, `~/.claude/local`), and run by its absolute path; a file that another user owns or can write to is refused. `status`, `doctor` and the hub's `list_sessions` show which one runs and its version; `doctor` warns when the service would run another one than your shell, and every error says where it looked and what to do. Updates are noticed also when the installer replaces the file in place.
- The service is a systemd notify unit with a watchdog: a hung supervisor is restarted. It is ready as soon as it takes requests, and pings the watchdog during long waits too.
- `list` shows `open`, `avail` or `skip` for each project; `status` shows the memory of each server and its sessions; `doctor` checks both logins and the hub folder, reports the memory used, and warns when two projects would show the same name in the app. `restart` takes the same names as `open`; an ambiguous one is an error.
- `create_session = false` passes `--no-create-session-in-dir`. A server is idle (for `restart_on_update = "idle"` and `idle_stop`) only once nothing happened since it started and nothing its sessions started still runs (a session's own MCP servers do not count).
- Claude Code reads a `--settings` file once: `status` flags a server whose file changed since it started, `open` and `start_session` report it, and `reload --apply` restarts it.
- The hub's files have one writer at a time: the supervisor while it prepares or runs the hub, `login` while it sets it up. The hub does not start without its four MCP tools, nor when Claude Code changed on disk while its tools were checked. A Remote Control started by hand in its folder is never taken for the hub; in a project's folder, `status`, `open`, `close`, `restart` and the hub's tools say what it is.
- `open` and `close` wait until the supervisor has handled their request; a request nobody handled within 5 minutes is dropped, and an unknown one never restarts anything. The CLI signals only the pid that holds the supervisor's lock. `max_servers` also holds after a restart and when lowered.
- A project's server is started only after a fresh discovery; a folder reached through a symbolic link must pass the rules as the folder it leads to too. Names mean the same from any folder. `[defaults].env` may set `CLAUDE_CONFIG_DIR` (discovery, idle checks, `trust` and `login` follow it) but not rouseabout's or systemd's variables; `settings` and `claude_bin` must be absolute (or a command name); `--config` must name an existing file, and is also taken after the command.
- Robustness: a configuration that cannot be read keeps the previous one on reload; durations must be finite; the restart delay no longer overflows after days of failures; signal handlers only set flags; systemd's start and stop timeouts are extended while servers stop; a refused MCP request closes its connection, idle connections time out and their number is bounded; `uninstall --purge` removes nothing while a supervisor runs; `install.sh --uninstall` leaves another installation's unit and the hub's data alone, and its purge also removes the runtime state. The release check also compares a raised version with the latest published one.
