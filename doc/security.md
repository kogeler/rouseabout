# Security

rouseabout starts the official Claude Code (`claude --remote-control`, `claude remote-control`) for your own user, on your own machine. It never reads, stores or forwards Claude credentials or session tokens: `rouseabout login` runs `claude auth login`, which stores the hub's login in the hub's own configuration folder. To report a vulnerability, see [SECURITY.md](../SECURITY.md).

## What can be reached

- Sessions run on this machine with your user's rights. Anyone who can use your Claude account can use them.
- Projects get a server only on request, through the hub (or `rouseabout open`). The hub is the gate: whoever controls the account can start any project it lists. Narrow `roots`, `project_marker`, `allow` and `deny` to what may be started.
- A project's chats (`launch = "chat"`) run as Claude Code does in your terminal: they use your own `gh`, tokens and network. With full access (`bypassPermissions`, the default for projects started from the hub), rouseabout answers Claude Code's one-time confirmation of that mode for them, through its `skipDangerousModePermissionPrompt` setting, in a settings file of theirs alone. `[hub].permission_mode` sets another mode.
- The supervisor checks every request against discovery itself: the hub cannot name a folder that is not listed.
- `list_chats` shows the hub the title and the first message (200 characters) of each conversation in the projects it lists, those rouseabout did not run included, and `resume_chat` starts one of these again, in its project's permission mode. Only conversations that began in the project's folder are shown, and only a chat found there can be brought back: never an arbitrary id or path. What they say is not trusted: the hub is told not to follow it, and has only its tools.
- The hub cannot stop itself or rouseabout. `restart_hub` restarts its own server, or with `service` the whole service, which systemd starts again. That one is refused when rouseabout does not run as that service, when what systemd would start fails `config check`, and while a project's sessions work unless `force`, as `stop_session` is.

## The hub

Restricted with Claude Code's own options, not with systemd, which would also restrict the projects it starts. Details in [The hub](hub.md#how-it-is-locked-down).

- It runs in `~/.local/state/rouseabout/hub`, owned by rouseabout, read-only, rewritten at every start.
- It has its own Claude configuration (`CLAUDE_CONFIG_DIR`, mode 0700): its own login, and none of your settings, allow rules, hooks, plugins, skills or MCP servers. rouseabout writes the trust of the hub folder there, never in your `~/.claude.json`.
- Its sessions run with `--permission-mode dontAsk` and deny rules for every tool Claude Code reports but `Read`, `EndConversation` and its MCP tools, checked before each start (and again if Claude Code changed on disk meanwhile); hooks and bypass mode are disabled, claude.ai connectors are off. The check is a print-mode session killed as soon as it lists its tools (in about 0.2 s): it has no time to work.
- What you type yourself is not held back by its rules in one case: Claude Code attaches a file you name as `@/path` to your message, also outside the hub's folder, whichever way the hub runs. Commands typed after `!` do not run (`CLAUDE_CODE_SHELL_PREFIX`).
- Its folder, configuration and settings have one writer at a time (a lock): the supervisor while it prepares or runs the hub, `login` while it sets it up. A Remote Control started by hand in its folder is never taken for the hub.
- The MCP server listens on `127.0.0.1` only and needs a token generated at every start, kept in memory and given to the hub's server and its tool checks alone; other servers never get it, nor the hub's configuration folder or systemd's notification socket, and `[defaults].env` cannot set them. Foreign `Host` and `Origin` headers are refused (DNS rebinding), and a refused request closes its connection, so that nothing after it is read as a request. Any local user can connect to the port: a connection silent for 30 s is closed, and at most 64 are open at once. Processes of your own user can read the token from `/proc`, like everything else of yours; sessions of other projects already have your rights.

## `rouseabout mcp`

The same tools over stdio, for the MCP clients you run on the machine. Details in [The hub](hub.md#the-same-tools-for-mcp-clients-on-the-machine).

- It is a command of yours, with your rights and no more: it reads the supervisor's state file and leaves requests in its runtime folder, as `open` and `close` do. It opens no port and never gets the token of the hub's MCP server.
- The supervisor checks each of its requests against discovery, as it does for the hub: it can only start a project that is listed, and never stops the hub.
- The client that runs it is not the hub: it keeps whatever other tools it has, and what the tools return (the names and paths of your projects, also of the folders that cannot be started, the titles and first messages of their conversations) reaches it.
- Add it where you want it. Added to your own Claude configuration for every project (user scope), the sessions of your projects get it too: one that may use it can start and stop your other projects. With a shell it could already (`rouseabout open`); without one, this is new to it.
- `uvx rouseabout mcp`, as the MCP Registry lists it, runs the latest release from PyPI with your rights each time the client starts it. The installed `rouseabout mcp`, or a pinned `uvx rouseabout@X.Y.Z mcp`, runs what you chose.

## Projects' servers

- Leaving `permission_mode` empty keeps whatever your Claude Code settings say, exactly as if you had typed `claude rc` yourself. Approval prompts appear in the Claude app.
- Projects started through the MCP tools (the hub, `rouseabout mcp`) run in `[hub].permission_mode` unless the person asks for another mode: `bypassPermissions` by default, full access without prompts, as the person who drives them from the phone would grant. Whoever can talk to the hub (your Claude account) or run `rouseabout mcp` (your user) can choose any mode. Set `[hub].permission_mode` to another mode, or to `""` for `[defaults]`, to keep prompts; `doctor` shows the mode in use.
- In `[defaults]`, `bypassPermissions` is refused unless `allow_bypass = true`, and `doctor` reports it. The same goes for `extra_args`: without `allow_bypass`, they may only hold flags that cannot change permissions or what sessions load, so `--permission-mode` or `--settings` there cannot skip the checks made on the matching keys.
- `settings` files are passed with `--settings`: keep them outside the projects (sessions could edit them) and not writable by other users; `doctor` checks both.
- `env` values reach the server and every session, which can read them: keep secrets out of it. `config show`, the `--json` outputs and the state file show the variable names only.
- `trust` never writes `~/.claude.json`: it runs `claude` in a terminal, where you accept the prompt yourself.

## The configuration and the service

- The configuration file is trusted: protect it like your shell profile. `on_failure` runs a command (without a shell), and `doctor` lists every option that runs code or changes what sessions may do: `extra_args`, `env` (names only), `settings`, `on_failure` and a custom `claude_bin`.
- Servers and sessions look programs up in the `PATH` written into the unit (or set in `env`). `service install` and `doctor` warn about empty or relative entries and about folders that another user owns or can write to: they could choose the programs that sessions run.
- Claude Code is run by its absolute path; a file that another user owns or can write to is refused.
- The service runs Python with `-P`, so modules in its working folder (your home folder) are never imported.
- The runtime folder must be a real folder owned by you; rouseabout refuses any other and closes it to other users. Only one supervisor uses it at a time. The CLI only signals the pid that holds its lock (as `/proc/locks` reports it): never a pid a dead supervisor's state file names.
- The supervisor signals a server's own process group (only its descendants can be in it), and otherwise only processes of your own user that carry its marks in their environment (`ROUSEABOUT_OWNER=<state folder>`, and `ROUSEABOUT_SERVER=<id>` of a server that is gone), checked again before SIGKILL: a pid reused meanwhile, even by a process of a running server, is left alone. A process can set the marks itself, which only exposes it to being stopped. One that clears its environment, or whose environment cannot be read, escapes the tracking once it leaves its server's process group.
- `uninstall --purge` removes nothing while a supervisor still runs, and is refused from a session the service runs.
- Before the hub starts, its folder is emptied of anything but rouseabout's two files; `login` refuses a setup folder that is not empty, since Claude Code would load what is there with your own configuration.
- The service logs the servers' output to your user journal, which can include Remote Control links: do not share those logs.

## Installation

- `install.py` (the one-command installer) downloads over HTTPS only (redirects too), from the repository's GitHub releases: the executable of a release, checked against that release's `SHA256SUMS.txt` and against the version it reports before it replaces anything. It writes only under your home folder, never uses `sudo`, and leaves alone what it did not install (a `uv` or `pipx` installation, a file that is not rouseabout). The checksums come from the same release as the executable: they catch a broken download, not a compromised release. Read it before running it; it is one file.
- The standalone executables are built in CI from the tagged commit, with PyInstaller pinned by hash, and smoke-tested before they are published; check them against the release's `SHA256SUMS.txt`. Programs they start get the caller's `LD_LIBRARY_PATH`, not the libraries unpacked from the executable.

## Known limits

Everything rouseabout trusts (configuration, user unit, installation) lives in your home folder, so anything running as you can change it, for example a session after a prompt injection. A layout owned by root is an [open item](../TODO.md).
