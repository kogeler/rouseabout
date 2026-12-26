# How it works

## The pieces

One process, `rouseabout run`, started by the systemd user unit:

- **the supervisor loop**: discovery, starting and restarting servers, idle and update checks, process tracking, the state file; it wakes every second, or at once on a request;
- **the MCP server**: a thread serving the hub's tools on `127.0.0.1`; every call runs in the loop;
- **the servers**: one per started project (a host of its chats, or a `claude remote-control`), plus the hub's, each a child process leading its own process session.

The CLI talks to it through the runtime folder (`$XDG_RUNTIME_DIR/rouseabout`): it reads `state.json`, drops requests into `requests/` and wakes the loop with `SIGUSR1`. `SIGHUP` reloads the configuration. Before it signals anything, the CLI checks that the pid in `state.json` holds the folder's lock: a state file left by a supervisor that died may name a pid reused since.

- `open` and `close` wait until the supervisor has handled their request (`state.json` lists the latest ids), then for its outcome: nothing they show comes from before the request.
- A request nobody handled within 5 minutes (the supervisor was down) is dropped; an unknown or malformed one is ignored, never taken for a restart.
- `rouseabout mcp` (the hub's tools over stdio, for the MCP clients of the machine) works the same way: it is a client of the supervisor like the CLI, not of the hub's MCP server.

## Discovery

A project is a folder that Claude Code trusts, listed in `~/.claude.json` below a root (with a `depth` above 0, the folders found under the roots are listed too, the roots themselves when `min_depth` is 0). [Configuration](configuration.md#discovery-which-folders-are-projects) narrows it. Discovery runs every `interval`, on `reload`, on every start request, and before a project's server is started or started again: a request from the hub or `open` is never trusted alone. The started projects are recorded in `open.json`; one that stops being eligible is closed.

A folder reached through a symbolic link must pass the rules as the folder it leads to as well (the home folder, rouseabout's own folders, `deny`, `allow`): the server runs there. A name (`api`, `work/api`) means the same from any folder; only a path (`./api`, `~/…`, `/…`) is read from the current one.

## Chats or a server

`[defaults] launch` says how the hub and every project run.

| | `"chat"` (default) | `"server"` |
| --- | --- | --- |
| Command | `claude --remote-control=<name>`, one per chat | `claude remote-control`, one per project |
| In the app | Each chat is in the session list, as `<name>`, `<name> 2`…, or the name you gave it | One environment, in which you start sessions |
| One more session | Ask the hub (`new_chat`, or `chat_name` for a name of your choice), or `rouseabout open --new-chat` (`--chat NAME`) | Start it in the app |
| After a restart | The same chats come back (`--resume`) | Sessions reattach |
| GitHub | What your own `gh` and tokens reach | Claude Code tells its sessions that they run in a cloud environment and, in a folder with a GitHub remote, to read and write no other repository, not even a public one (seen with 2.1.355): they refuse to look at an upstream project |

With `"chat"`, the supervisor starts one host per project, and one for the hub (`rouseabout _chats`), which stands where the `claude remote-control` server stands otherwise.

- Each chat runs in a pseudo-terminal of 50 × 160 characters that nobody types in. What it draws is read and dropped; only when a chat could not connect do its last lines go to the journal.
- A chat is up when Claude Code records its connection (`sessions/<pid>.json` in its configuration folder), or, failing that, when its screen says so. One that is not connected after 60 s is stopped: it probably asks something. What it is known to ask is dealt with before it starts: the login and Remote Control are checked, and with `permission_mode = "bypassPermissions"` its settings file holds Claude Code's own `skipDangerousModePermissionPrompt`, as you asked for full access in the configuration or from the hub.
- The chats are recorded in `~/.local/state/rouseabout/chats/`, each with its own session: a restart, an update, a crash, a reboot, or opening a project again after it closed for being idle brings the same conversations back. A chat ends only on request: `stop_session` or `close` with its name, `/exit` in it, or stopping its project, which ends all of them; the next start then begins a new one. The ones that are over stay in the same file, with when and why, and can be [brought back](hub.md#finding-a-chat-again). Its transcript stays where Claude Code keeps it (`claude --resume` in the folder lists it). A lowered `capacity` ends none: it only stops new ones. Leaving the last chat with `/exit` closes the project (the hub begins a new chat). A list that cannot be read is set aside (`.broken`), never written over, and the logs say so; so do they when a chat's folder (a removed worktree) is gone, and the chat begins a new conversation in the project's folder.
- Each chat starts, fails and is retried by itself: a project is ready once one of its chats is connected, and a chat just asked for once that one is.
- The hub is one chat, recorded in `~/.local/state/rouseabout/hub-chats.json`: it is the same one after a reboot too.
- **Changing it.** After a restart of the service, or `reload --apply`, the hub and the started projects run the new way, and nothing of the old one is left, also when the supervisor was killed: what a server or a host started carries the same marks ([Nothing escapes it](#nothing-escapes-it)). A plain `reload` changes a project at its next start, and `status` says that its options changed. Conversations stay where they are: the sessions of a server do not become chats, nor chats sessions. Going back brings the same chats back.
- The supervisor asks a host for one more chat, or to close one, with a file next to the chats' (`chats/*.asks/`) and `SIGUSR1`. What a chat runs carries a third mark, `ROUSEABOUT_CHAT`: when the chat is over, the host stops what it left (SIGTERM, then SIGKILL after 10 s).
- A chat that fails while others run is started again by the host, with the same delays as a server; when none runs, the host exits and the supervisor starts it again.

## A server's life

- **Command.** With `launch = "server"`: `claude remote-control --spawn <mode> --capacity <n> --name <name> [...]`, in the project folder, with the service's environment and `[defaults]`. The service's own `CLAUDE_CONFIG_DIR`, if any, is not passed on: projects use the Claude configuration that discovery reads (`~/.claude.json`, or `[defaults].env`'s `CLAUDE_CONFIG_DIR`). Nor are the variables that the standalone executable's bootloader (PyInstaller) sets for its own process (`_PYI_*`): with them, `rouseabout` run in a session would run the service's unpacked copy, the version before an update, instead of the file on disk. Its output goes to the journal, each line once (Claude Code redraws its screen in place).
- **Restarts.** A server that exits is started again after 5 s, then 10 s, 20 s… up to 5 minutes; the delay resets after 10 minutes of healthy run. After `on_failure_after` failures in a row, `on_failure` runs once.
- **Needs you.** A missing or expired login, Remote Control not enabled (Claude Code asks, or its configuration has no answer recorded), or no usable `claude`: the server waits at the longest delay, `status` and `doctor` say what to do, and `on_failure` runs at once with `{reason}` set to `login`, `remote` or `claude`.
- **Started by hand.** If you run `claude rc` yourself in a project folder rouseabout would start, it is left alone: `status` says `served manually`, `open` reports it, `close` forgets the project but leaves that server running, `restart` refuses it. rouseabout takes over when it exits. The hub's folder is the exception: a server started there by hand is never taken for the hub (`doctor` warns about it).
- **Memory.** A server waiting for `min_free_memory` checks again every 10 s.
- **The memory folder's disk.** With `memory_mount`, a project waits until that disk is mounted, for as long as it takes, and checks again every 5 s. `status`, `list_sessions` and `start_session` say what it waits for. The kernel's mount table is read, not the disk, so one that hangs holds nothing back here. The hub has no memory folder and starts at once. If the disk goes away later, the logs warn, and running projects go on.
- **Stopping.** SIGTERM to its process group (the server and what stayed in it), SIGKILL after `stop_timeout`, then what it started elsewhere (see below).
- **Logins.** Claude Code renews its login from time to time, and the refresh token it had is no longer valid then: killed before it saves the new one, it is logged out at its next start. So whatever rouseabout stops, the tool probes and a login check that takes too long included, is asked to stop and gets time to finish first. Claude Code itself gives up after about 2 s (2.1.355): if the network is slower than that right when it stops, the login is lost all the same. Once the hub's login is gone (at two looks in a row), the hub is stopped, the logs say why, and `on_failure` runs with the reason `login`.
- **What is logged of a chat.** Never its conversation. Of one that cannot connect: its exit code and the known reason (no login, Remote Control not enabled, an untrusted folder); the end of its screen only when it is a new chat, with no conversation yet. Of one with a conversation, which may itself speak of logins, the logs say what its screen mentions, and `status` does not take it for the reason.

## Idle

A server is idle when nothing its sessions started still runs, and nothing changed, since it started, was last asked for or was last seen working (checked every 30 s), in the transcripts of its project or of its sessions' folders (worktrees), their subagents' included (Claude Code keeps those in `<session>/subagents/`, and the session's own transcript stays silent while they work). Claude Code runs each command of a session in a process session of its own, where what the command leaves in the background stays too: any of them running means work. A session's helpers (its MCP servers) stay in the session's own process session and do not count. Transcripts are read by folder: a Claude Code session that rouseabout did not start (in a terminal, an editor) keeps the project's server from being idle too. Idle time drives:

- `idle_stop`: a started project idle this long is closed (checked every 30 s), unless it is kept open (`keep_open`, `open --keep-open`);
- `restart_on_update = "idle"`: after a Claude Code update, a server moves to the new version once idle for `idle_after`;
- `max_servers`: only a project idle for `idle_after` (or one waiting to start again), and not kept open, can be closed to make room. When more projects are started than the limit allows (restored after a restart, or a lowered limit), the ones waiting to start go first, oldest first, then idle ones; working ones stay until they are idle.

## Claude Code

- **Which one.** `claude_bin` is looked up the same way everywhere: in the service's `PATH` (written into the unit by `service install`), then in `~/.local/bin` and `~/.claude/local`, where Claude Code's installers put it; an absolute path is used as it is. The service never runs your login shell to learn a `PATH`: that would run your shell start-up files at every start.
- **Updates.** Each server remembers the Claude Code it started with: the file (also when an update replaces it in place) and its `--version`. After an update, `status` and `doctor` flag the servers still on the old one; idle sessions reattach on their own after the restart.
- **Settings files.** Claude Code reads a server's `--settings` file once, when it starts, and starts no session after the file changes until the server restarts. `status` flags such a server, `open` and `start_session` report it instead of "ready", and `reload --apply` restarts it.
- **Names.** The environment name `open`, `start_session`, `list_sessions` and `status` show is the one the server was started with, also after a reload changed `name_template`; for a server started by hand it is unknown.

## Nothing escapes it

- Every server leads its own process session and carries two marks in its environment: `ROUSEABOUT_OWNER=<state folder>` and `ROUSEABOUT_SERVER=<an id of this start>`. Everything it starts inherits them, wherever it goes: its Claude sessions, their commands (which Claude Code runs in process sessions of their own), what those leave in the background.
- A marked process whose server does not run any more is stopped (SIGTERM, then SIGKILL after `stop_timeout` if it still carries the same server's mark: its pid may have been reused): when a server dies alone, when one is stopped or closed, every `interval`, at shutdown, and at startup, for what a supervisor killed outright left behind. That includes a program a session detached on purpose (a `tmux` server, say): it lives as long as its project's server. Up to three passes take what the stopped processes start meanwhile; anything after that, the next cleanup.
- Signals go to two kinds of processes only: a server's own process group (only its descendants can be in it), and processes that carry this state folder's mark.
- The marks are environment variables, so the tracking has limits: a program that clears its environment (`env -i`), or one whose environment cannot be read (a setuid program such as `sudo`), is not seen once it leaves its server's process group. Memory counts the server's process tree and every process with its mark.
- One supervisor per state folder: a lock there, and a second `run` exits with code 75. One per user too: `~/.local/state/rouseabout`, which holds the hub, the started projects and their chats, has a lock of its own, so that a second supervisor with another runtime folder (another `XDG_RUNTIME_DIR`) exits the same way.

## The service

- A systemd notify unit with a watchdog: the supervisor reports readiness as soon as it takes requests (before the hub has started), then pings every second, also during long waits (stopping servers and what they left). While it starts and while it stops, each ping also extends systemd's start or stop timeout, which knows nothing of `stop_timeout`. Checking the hub's tools takes two short `claude` runs of at most 30 s each (and 4 s to stop), well within the watchdog's 120 s. If it hangs, systemd restarts it, with its servers.
- The loop sleeps on a pipe: an MCP call writes to it, and so do signals (Python's `signal.set_wakeup_fd`), whose handlers only set flags.
- Stopping it stops every server and what they started. An invalid configuration at startup exits with code 78, and systemd does not restart it in a loop.
- The unit restarts it whenever it exits otherwise, also with code 0: `restart_hub` with `service` stops every server and exits, and systemd starts it again 15 s later (`RestartSec`). Before it agrees, it runs `config check` with the command and configuration file systemd would start.
- Started projects are restored after a restart of the service and after a reboot. One whose folder is not there yet at that time (a disk mounted later) is no longer started; its chats come back when it is opened.

## State

| File | What |
| --- | --- |
| `$XDG_RUNTIME_DIR/rouseabout/state.json` | What `status` and `rouseabout mcp` show (each server's idle time as read every 30 seconds); written every second, removed at a clean stop |
| `$XDG_RUNTIME_DIR/rouseabout/hub-settings.json` | The hub's settings (its tools), written before each start of the hub |
| `$XDG_RUNTIME_DIR/rouseabout/settings/` | With `memory_dir`, or chats with full access: each project's server's settings file, written before each of its starts |
| `$XDG_RUNTIME_DIR/rouseabout/requests/` | Requests from the CLI and `rouseabout mcp` |
| `$XDG_RUNTIME_DIR/rouseabout/supervisor.lock` | One supervisor at a time; the CLI checks who holds it |
| `~/.local/state/rouseabout/` | The hub's folder, its Claude configuration and login, the setup folder |
| `~/.local/state/rouseabout/open.json` | The started projects: when each was last asked for, the permission mode it was given (if any), whether it is kept open |
| `~/.local/state/rouseabout/chats/` | With `launch = "chat"`: each project's chats (name, session id, folder, whether connected), and the last 200 that are over (also when each was last active, when and why it closed), written by their host, or by the supervisor once the project is closed |
| `~/.local/state/rouseabout/supervisor.lock` | One supervisor per user |
| `~/.local/state/rouseabout/hub-chats.json` | With `launch = "chat"`: the hub's chat |
| `~/.local/state/rouseabout/hub.lock` | Who may write the hub's files now: the supervisor while it prepares or runs the hub, `login` while it sets it up |

Without `XDG_RUNTIME_DIR` (an MCP client may start `rouseabout mcp` without it), the runtime folder is looked for in systemd's folder of your user, `/run/user/<uid>`, where the service keeps it; without that one either, it is `/tmp/rouseabout-<uid>`. It must be a folder owned by you; rouseabout closes it to other users.
