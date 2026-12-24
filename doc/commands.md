# Commands

`rouseabout [--config FILE] <command>`. `--config` works with every command, before or after it; the file must exist (but for `config init`), and `service install --config FILE` writes its absolute path into the unit. `rouseabout <command> --help` lists the options.

## Projects

| Command | What it does |
| --- | --- |
| `list [--json]` | Every project found: `open` (started), `avail` (can be started) or `skip`, with the reason |
| `open <name\|path> [--keep-open\|--no-keep-open] [--new-chat] [--chat NAME] [--resume CHAT] [--no-wait] [--timeout S]` | Starts a project's server, as the hub's `start_session` does, and waits (30 s by default) until the supervisor has handled the request and the server has been up for a few seconds; prints the environment name to pick in the app (the one the server runs with). `--keep-open`: it never closes for being idle, nor to make room, until `close`; `--no-keep-open`: it closes once idle again; without either, a started project keeps its setting ([The hub](hub.md#started-projects)). `--new-chat`: one more chat in a project that is open already (`launch = "chat"`); `--chat NAME`: a chat with that name, one more if the project is open |
| `chats [name\|path] [--search WORDS] [--state open\|paused\|closed\|in_use] [--skip N] [--json]` | The chats of a project, open or not, the latest 30: state, id, when each was last active, name, what it was about, why it was closed. Without a project, the ones rouseabout ran in every project. `open <project> --resume CHAT` (several times for several) brings one back with its conversation, by its id or name; a project that is not started then starts with these alone. See [The hub](hub.md#finding-a-chat-again) |
| `close <name\|path> [--chat NAME] [--force]` | Stops a started project, or with `--chat` one of its chats; refused while its sessions (or that chat) work, unless `--force`. A server you started by hand there keeps running: the project is only forgotten |
| `restart <name\|path>`, `restart --all` | Restarts servers (`restart hub` for the hub, `--all` for every server, the hub included). Work in progress in their sessions is interrupted. A server started by hand is not restarted |
| `mcp` | Serves the hub's tools over stdio to an MCP client of the machine (`claude mcp add rouseabout -- rouseabout mcp`), through the running supervisor. See [The hub](hub.md#the-same-tools-for-mcp-clients-on-the-machine) |
| `trust <path>` | Runs `claude` in the folder so that you can accept its trust prompt, then quit with `/exit`, with the Claude configuration discovery reads. Needs a terminal; never writes `~/.claude.json` |

A project is named by the shortest end of its path that no other project (nor the hub) shares (`api`, or `work/api` when there are two), or by its path (`./api`, `~/projects/api`, `/…`). A name means the same from any folder; an ambiguous name is an error.

## The supervisor

| Command | What it does |
| --- | --- |
| `status [--json]` | The supervisor, which Claude Code it runs, and each server: status, pid, uptime, memory (its sessions included), restarts, last error, pending changes (options, or a settings file changed since it started), when a started one closes (or that it is kept open) |
| `reload [--apply]` | Reloads the configuration and runs discovery; `--apply` also restarts the servers whose options or settings file changed |
| `run [--dry-run]` | Runs the supervisor in the foreground (what the service does); `--dry-run` prints the commands of the hub and the started projects |

## Setup

| Command | What it does |
| --- | --- |
| `login [--sso] [--check]` | Once per machine, in a terminal: logs the hub in to Claude (a plan with Remote Control) in its own configuration, logs you in if you are not (projects' servers use your login), and has you enable Remote Control in your own configuration if you never did. `--check` only tells what is missing, without a terminal (exit code 1 when something is). A hub that already runs is left alone when there was nothing to do; the hub's files are written only while the hub is down (it waits up to a minute for the supervisor to finish checking the hub). See [Getting started](getting-started.md) |
| `doctor` | Checks Claude Code (and that the service finds the same one as your shell), both logins, Remote Control, lingering, the service, its `PATH`, the hub, projects, settings files and memory |
| `config show\|check\|init [--force]` | Prints the effective configuration as JSON, validates it, or writes the commented example |
| `completion bash\|zsh` | Prints a shell completion script (the installer sets up bash); project names come from the `--config` given on the command line |

## The service

| Command | What it does |
| --- | --- |
| `service install [--path PATH] [--no-start]` | Writes, enables and starts `rouseabout.service` with the current `PATH` (or `--path`) |
| `service uninstall [--purge [--yes]]` | Stops and removes it; `--purge` also removes the configuration, the state and the hub's folder and login, once no supervisor runs any more (nothing is removed while one does, the service or one run by hand). `--purge` is refused from a session the service runs: run it in a terminal |
| `service status` | `systemctl --user status rouseabout` |
| `service logs [-f] [--all]` | Recent lines of the service; `--all` adds what the sessions' own programs log (`sudo`, `docker`…) |

Running `service install`, `service uninstall` or `systemctl --user restart rouseabout` from a session the service runs ends that session too: the command notices it, prints its report first and does not wait.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Done |
| `1` | Failed (the message says why) |
| `2` | Wrong usage, or a terminal is needed |
| `75` | `run`: another supervisor already uses the same state folder |
| `78` | Invalid configuration (systemd does not restart the service on it) |
