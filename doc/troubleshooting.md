# Troubleshooting

Start with:

```bash
rouseabout doctor          # what is wrong, and the command that fixes it
rouseabout status          # the servers, which Claude Code runs, the last error of each
rouseabout service logs -f # what the supervisor and Claude Code print
```

## Common problems

| Symptom | Fix |
| --- | --- |
| `the hub is not logged in to Claude` | `rouseabout login`. `its refresh token was refused` before it says that Claude Code removed the login itself. To hear of it at once, set [`on_failure`](configuration.md#supervisor) to a command that reaches you, a push to your phone for example: without the hub, the app cannot tell you |
| `waiting for … to be mounted` | The disk of `memory_mount` is not there: projects start once it is. See the unit that mounts it (`systemctl --user status …`). If the disk is mounted, `memory_mount` is not its mount point: `findmnt` lists them |
| `… is no longer mounted, and the memory of running projects is there` | The disk of `memory_mount` went away: mount it again. If it refuses because the folder is not empty, see [Memory on a disk that is mounted later](configuration.md#memory-on-a-disk-that-is-mounted-later) |
| `Remote Control is not enabled for the hub yet` | `rouseabout login` |
| `Remote Control is not enabled in your Claude configuration yet` | `rouseabout login` (step 2: you answer Claude Code's question yourself) |
| `not logged in to Claude: run claude auth login` | Projects' servers use your own login: `rouseabout login` logs you in (or `claude auth login`) |
| The installer stops at `no terminal to log in with` | It ran without a terminal (a script, a pipe from another tool), and something `rouseabout login --check` lists is missing: run it in a terminal, or add `--no-login` and run `rouseabout login` later |
| The installer says `rouseabout is installed with uv` (or `pipx`) | That installation is theirs: `uv tool upgrade rouseabout` (or `pipx upgrade`), or uninstall it first to use the installer |
| `Claude Code (claude) not found in …` | The service does not find `claude` in its `PATH`: run `rouseabout service install` from a shell where `claude` works, or set `claude_bin` to its absolute path |
| `doctor`: the service runs another `claude` than your shell | Same fix, if it should use the same one |
| A project is `skip … untrusted` | `rouseabout trust <path>` in a terminal. Each project needs its own: for rouseabout, trusting the folder that holds them does not cover them |
| The hub lists none of your projects, or only their folder | By default only the folders recorded in `~/.claude.json` are projects. Point `roots` at the folder that holds them, with `depth = 1`, `min_depth = 1` and a `project_marker` ([Configuration](configuration.md#discovery-which-folders-are-projects)), then `rouseabout reload` |
| A project is not listed at all | Check `roots`, `depth`, `min_depth`, `project_marker`, `allow`, `deny` ([Configuration](configuration.md)); `rouseabout list` shows why the others are skipped |
| `max_servers (N) reached and no started project is idle` | Stop one (`rouseabout close`, or ask the hub), keep fewer open (projects kept open are never closed to make room), or raise `max_servers` |
| `its sessions are working` when closing | Wait, or `close --force` (interrupts their work) |
| `another supervisor … already uses …` | Only one supervisor per state folder: stop the other one (`rouseabout service status`) |
| The service stops when you log out | `sudo loginctl enable-linger "$USER"` |
| `hub not started: the hub would keep tools that cannot be denied` | A Claude Code update added a tool rouseabout cannot remove: the hub stays down rather than run with it. Update rouseabout |
| `hub not started: its sessions would not get rouseabout's tools` | The tool check did not see the hub's MCP tools: the hub could do nothing. See `service logs`; if a Claude Code update changed how MCP servers load, update rouseabout |
| `the hub's files are in use` | `rouseabout login` is setting the hub up (the hub waits for it), or a second supervisor with another runtime folder (`XDG_RUNTIME_DIR`) runs this hub: stop that one |
| `cannot read …/claude/.claude.json … fix or remove it` | The hub's own Claude configuration is broken: remove the file and run `rouseabout login` again |
| `doctor`: a Remote Control started by hand runs in the hub folder | It has none of the hub's restrictions, and rouseabout never takes it for the hub: stop it |
| `state`/`status`: `served manually` | You started `claude rc` in that project yourself: rouseabout leaves it alone, and takes over when it exits |
| `a supervisor still runs (pid N)` from `uninstall --purge` | Nothing was removed: stop it (`systemctl --user stop rouseabout`, or the `rouseabout run` you started), then run it again |
| `invalid configuration: … not found` | The file given with `--config` does not exist: check its path (a relative one is read from the current folder) |
| `cannot start the hub's MCP server on 127.0.0.1:PORT` | Another program uses `[hub] port`: free it, or set `port = 0` (any free port) and restart the service |
| `rouseabout mcp` answers `supervisor not running` while the service runs | The MCP client started it as another user, or with an `XDG_RUNTIME_DIR` that is not the service's (unset is fine: `/run/user/<uid>` is then used). Compare `rouseabout status` in a terminal |
| `status`: `settings file changed` | Claude Code starts no new session on that server until it restarts: `rouseabout reload --apply` |
| Sessions in the Claude app show a 400K context on a 1M model | Not a limit rouseabout sets: Claude Code's `auto` auto-compact window, which Anthropic tunes per model (400K on the current 1M models) to lower the cost of long sessions. The model keeps its 1M window; the conversation is compacted near 400K. To use the full window in the projects' sessions, set `[defaults] env = { CLAUDE_CODE_AUTO_COMPACT_WINDOW = "1000000" }`, then restart their servers (`restart_session` from the hub, or `rouseabout reload --apply`). Longer requests use more of your plan's limits |
| A session refuses to read a GitHub repository other than the project's, even a public one ("GitHub access is scoped to…") | It runs in a `claude remote-control` server, whose sessions Claude Code gives its instructions for cloud sessions. Use `launch = "chat"` (the default since 0.17.0), then `rouseabout reload --apply` |
| `chat …: not connected after 60s` in the logs | The chat asks something in its terminal, where nobody answers: the next lines say what, when it is known. Run `claude` once in that folder, answer it, and the next try works; or use `launch = "server"` (also when it is the hub's chat) |
| A chat is no longer in the app | Its project closed for being idle, or it was stopped: ask the hub for the project's chats, and to bring that one back ([Finding a chat again](hub.md#finding-a-chat-again)). To keep a project from closing, ask to keep it open, or change `idle_stop` |
| `chat …: its conversation … is open in another Claude Code` in the logs | A terminal or an editor has that conversation open, and two would write in it: close it there, the chat starts within 5 minutes |
| A started project never closes | It is kept open (`status`, `list_sessions` say so): `rouseabout open --no-keep-open`, or ask the hub. Or something its sessions started still runs (a dev server, `tmux`…): it counts as work. Stop it, or `rouseabout close --force` |

## Limitations

- The machine must stay on: sessions run here, the apps only display them.
- Remote Control serves only the folder it starts in, and the app only shows what runs: a project is reachable once started. That is what the hub is for.
- Restarting a server interrupts the work in progress in its sessions. Remote Control keeps its environment, so existing sessions reattach on their own; an old one may refuse to ("Session failed" in the logs): start a new session from the app.
- After a Claude Code update, a server whose sessions keep working keeps the old version until they pause for `idle_after`, or until you run `restart` (always with `restart_on_update = "off"`).
- In `same-dir` mode, sessions of a project share one checkout; use `spawn = "worktree"` to isolate them.
- With `launch = "chat"`, the app cannot start one more session in a project by itself: ask the hub. If Claude Code asks something new in its terminal at a start (after an update, say), the chat waits until it is answered there.
- An idle server uses about 120-200 MB of RAM (`status` shows each one's memory, its sessions included).
- The hub has its own Claude login; the projects' servers use yours. If a login expires, the servers using it wait until you log in again.
- Sessions run inside the service, so what their own programs log (`sudo`, `docker`…) lands in its journal too: `service logs` shows only rouseabout's lines, `service logs --all` everything.
- Linux only (systemd and `/proc`).
