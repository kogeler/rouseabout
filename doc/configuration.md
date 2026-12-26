# Configuration

`~/.config/rouseabout/config.toml`, or the file given with `--config` (which must exist, but for `config init`). Every key is optional; unknown keys are refused. `rouseabout config init` writes the commented [example](../src/rouseabout/config.example.toml), `config check` validates the file, `config show` prints the effective configuration as JSON.

Changes apply with `rouseabout reload`; a server picks up changed options at its next start, or at once with `reload --apply` (which restarts it).

Durations are written like `"90s"`, `"30m"`, `"4h"`, `"7d"` (a number counts seconds; `nan` and `inf` are refused); sizes like `"512MiB"`, `"1GiB"`. Paths are absolute or start with `~/`.

## [discovery]: which folders are projects

A project is a folder that Claude Code trusts (in `~/.claude.json`), below one of the roots. The home folder and folders inside hidden ones (`.claude/worktrees`, `.cache`…) never are.

For a folder of repositories, each of which is a project (trust each one once: `rouseabout trust ~/git/api`):

```toml
[discovery]
roots = ["~/git"]
depth = 1               # the folders in ~/git
min_depth = 1           # not ~/git itself
project_marker = ".git" # only the ones holding a .git entry
```

| Key | Default | Meaning |
| --- | --- | --- |
| `roots` | `["~"]` | Folders that may hold projects |
| `depth` | `0` | How many levels below a root a project may be (`0`: any). Above `0`, the folders found under the roots are listed too, even unknown to Claude, so `list` can say why they cannot be started |
| `min_depth` | `0` | Shallowest level that counts (`0`: a root itself can be a project) |
| `project_marker` | `""` | Only folders holding this entry count, e.g. `".git"` |
| `allow` | `[]` | Glob patterns on the folder name, or on the full path when the pattern contains `/` or starts with `~`. When not empty, only matching folders can be started |
| `deny` | `[]` | Same patterns; `deny` always wins over `allow` |
| `interval` | `"60s"` | How often discovery runs; a started project that is no longer eligible is closed then |
| `max_servers` | `0` | Maximum running servers, the hub included (`0`: no limit). Starting one more closes the started project idle longest (at least `idle_after`, never one kept open), or is refused. Above the limit (a lowered limit, or after a restart), idle and waiting projects are closed; working ones once idle |

## [defaults]: options of every project's server

The hub's options are fixed and ignore these, but for `launch`, `capacity` and `create_session`, which change no right.

| Key | Default | Meaning |
| --- | --- | --- |
| `launch` | `"chat"` | How the hub and every project run in the Claude app. `"chat"`: as chats of an interactive Claude Code (`claude --remote-control`), each in the app's session list. `"server"`: as one `claude remote-control` server, an environment where you start sessions from the app yourself, as before 0.17.0. See [Chats or a server](how-it-works.md#chats-or-a-server) |
| `permission_mode` | `""` | `""` keeps this machine's Claude Code settings. Otherwise `default`, `acceptEdits`, `auto`, `dontAsk`, `plan` or `bypassPermissions` (which also needs `allow_bypass = true`). Projects started from the hub or `rouseabout mcp` use `[hub].permission_mode` instead |
| `spawn` | `"same-dir"` | `"same-dir"`: sessions share the project folder. `"worktree"`: each new session gets its own git worktree (the first one stays in the folder) |
| `capacity` | `32` | Maximum concurrent sessions per project |
| `settings` | `""` | Settings file passed with `--settings`, absolute or `~/…`. Keep it where sessions cannot write. Claude Code reads it once: after a change, `status` flags the servers and `reload --apply` restarts them |
| `memory_dir` | `""` | Folder of each project's Claude Code auto memory, absolute or `~/…`. Fields: `{name}`, `{parent}`, `{host}`, e.g. `"~/claude-memory/{name}"`; created when missing. `""` leaves it where Claude Code keeps it. Claude Code gets it as `autoMemoryDirectory` in a settings file that rouseabout writes for each server before it starts, in its runtime folder (`settings/`), with the contents of `settings` if set: `claude remote-control` takes one settings file. With a settings file, Remote Control no longer turns on auto-compact and auto mode for the sessions ahead of this machine's own settings (`claude remote-control --help`). A change applies when a server restarts |
| `memory_mount` | `""` | Where the disk that holds `memory_dir` is mounted, when it may come up later than rouseabout (rclone, sshfs, NFS), absolute or `~/…`. Projects do not start until it is mounted, and nothing is created under the mount point meanwhile; the hub does not wait. The mount point itself, not a folder on the disk; a symbolic link to it will do. `""`: no check. A change needs no restart of the servers. See [Memory on a disk that is mounted later](#memory-on-a-disk-that-is-mounted-later) |
| `chrome` | `""` | Claude in Chrome for new sessions: `""` (machine setting), `"on"` or `"off"` |
| `name_template` | `"{name}"` | Environment name in the app. Fields: `{name}`, `{parent}`, `{host}` |
| `create_session` | `true` | With `launch = "server"`: keep one session open in the folder; `false` passes `--no-create-session-in-dir` (the app starts sessions itself, and an idle server uses less memory) |
| `extra_args` | `[]` | Arguments appended to the `claude` command (`launch = "chat"` leaves out `-v` and `--[no-]create-session-in-dir`). Without `allow_bypass`, only `-v`/`--verbose`, `-d`/`--debug[=filter]`, `--debug-file`, `--remote-control-session-name-prefix`, `--[no-]create-session-in-dir` |
| `env` | `{}` | Extra environment variables for the server and its sessions, which can read them: no secrets. `ROUSEABOUT_*`, `NOTIFY_SOCKET` and `WATCHDOG_*` are refused (rouseabout's marks, the hub's MCP access, systemd's socket). `CLAUDE_CONFIG_DIR` (absolute or `~/…`) gives the projects another Claude configuration: discovery, idle checks, `trust` and `login` then use it too. The service's own `CLAUDE_CONFIG_DIR`, or your shell's, is never used for projects. Example: `{ CLAUDE_CODE_AUTO_COMPACT_WINDOW = "1000000" }` lets the sessions use the full 1M context window before they compact (Claude Code's `auto` window is 400K on the current 1M models). A change applies when a server restarts: `restart_session` from the hub, or `rouseabout reload --apply` |
| `allow_bypass` | `false` | Allows `bypassPermissions` and any `extra_args` flag |

### Memory on a disk that is mounted later

A network disk mounted by a user service may come up after rouseabout, or not at all. Name its mount point, and projects wait for it:

```toml
[defaults]
memory_dir = "~/mnt/cloud/claude-memory/{name}"
memory_mount = "~/mnt/cloud"
```

That is enough. To also have systemd start rouseabout after the first attempt to mount it, add a drop-in, which `service install` leaves alone (it rewrites the unit only):

```ini
# ~/.config/systemd/user/rouseabout.service.d/mount.conf
[Unit]
After=cloud-mount.service
```

Then `systemctl --user daemon-reload`. `After=` alone does not protect the mount point: when that attempt fails, rouseabout starts all the same. Do not use `Requires=`: without the disk, there would be no hub either.

What it does not do:

- `on_failure` does not run for a disk that never comes: the logs, `status`, `list_sessions` and `doctor` say so.
- Projects that run when the disk goes away are not stopped, which would interrupt their sessions: the logs warn. Claude Code may then write memory under the empty mount point. If the disk refuses to mount again because of that, close the projects, look at what is there, and move it away.
- With an automount (`x-systemd.automount`, autofs), the mount point is always there, so projects do not wait: the first one to start mounts the disk, and rouseabout waits for that. Nothing can be written under it, so `memory_mount` is not needed.

## [hub]

| Key | Default | Meaning |
| --- | --- | --- |
| `port` | `0` | Port of the hub's MCP server on `127.0.0.1` (`0`: any free port). A change applies when the service restarts |
| `name` | `"hub"` | The hub's environment name in the app. Fields: `{name}`, `{parent}`, `{host}` |
| `permission_mode` | `"bypassPermissions"` | Permission mode of a project started through the MCP tools (the hub's, or `rouseabout mcp`) when none is asked for: one of the modes of `[defaults]`, without needing `allow_bypass`. `""`: `[defaults].permission_mode`. See [Permission modes](hub.md#permission-modes) |

## [supervisor]

| Key | Default | Meaning |
| --- | --- | --- |
| `idle_stop` | `"4h"` | Close a started project idle this long (`""`: never). A project kept open (`keep_open`, `open --keep-open`) never closes this way |
| `restart_on_update` | `"idle"` | After a Claude Code update, `"idle"` restarts each server on the new version once its sessions are idle; `"off"` waits for `rouseabout restart` |
| `idle_after` | `"30m"` | How long sessions must be idle for that restart, and before a project can be closed to make room ([what idle means](how-it-works.md#idle)) |
| `restart_backoff` | `{ base = "5s", max = "5m", healthy_after = "10m" }` | Delay before restarting a server that exited: `base`, doubled each time up to `max`; reset after `healthy_after` of healthy run |
| `stop_timeout` | `"10s"` | Time a server gets to exit after SIGTERM, before SIGKILL |
| `min_free_memory` | `0` | Do not start a server while `MemAvailable` is below this (`0`: no check) |
| `on_failure` | `""` | Command run (without a shell) after `on_failure_after` failures in a row, and at once when a login is missing or Remote Control is not enabled. Placeholders: `{name}`, `{path}`, `{code}`, `{failures}`, `{reason}` (`login`, `remote`, `claude` or `exit`). Example: `notify-send 'rouseabout' '{name}: {reason}'` |
| `on_failure_after` | `3` | See `on_failure` |
| `claude_bin` | `"claude"` | Claude Code. A name is looked up in the service's `PATH`, then in `~/.local/bin` and `~/.claude/local`; an absolute path (or `~/…`) is used as it is; a relative path is refused. A file that another user owns or can write to is refused |
| `log_format` | `"text"` | `"text"` or `"json"` (one object per line); a reload applies it |
