# The hub

The hub is one Claude Code that rouseabout always runs. In the Claude app it is the chat named `hub` (`[hub] name`), or, with `launch = "server"`, the environment of that name, in which you start sessions ([Chats or a server](how-it-works.md#chats-or-a-server)). It does one thing: start, track and stop the other projects' servers.

## Its tools

Seven tools of an MCP server that the supervisor runs on `127.0.0.1`:

| Tool | What it does |
| --- | --- |
| `list_projects` | The projects that can be started, the running ones (also one served by a Remote Control started by hand), and the ones that are not trusted yet, which say to run `rouseabout trust <path>`. Folders that are gone or that the configuration leaves out are not named (`rouseabout list` shows them) |
| `start_session` | Starts a project's server, named as in `list_projects` (`api`, `work/api`) or by path, waits until it is up and returns the environment name to pick in the app (the name the server runs with), the permission mode its sessions run in and whether it is kept open; a server whose settings file changed since it started is reported, not "ready". `permission_mode` (optional) sets that mode: see [Permission modes](#permission-modes). `keep_open` (optional) keeps it open: see [Started projects](#started-projects). `new_chat` (optional) starts one more chat in a started project, `chat_name` (optional) a chat with that name ([Several sessions in one project](#several-sessions-in-one-project)). `resume_chats` (optional) brings back a chat that is not open: see [Finding a chat again](#finding-a-chat-again) |
| `list_sessions` | The running servers: environment name, state, memory, idle time, when a started one closes (or that it is kept open), the permission mode of a project's sessions, its chats by name (whether each is connected, and works), and the Claude Code version each one runs (an older one until it restarts after an update) |
| `list_chats` | The chats of a project, open or not, the latest first (30 at most, and how many more there are): name, title, first message, when each was last active, when and why it was closed. Without `project`, the ones rouseabout ran in every project; `search` keeps the ones with all its words. See [Finding a chat again](#finding-a-chat-again) |
| `stop_session` | Stops a started project, every session in it, or with `chat` only that one of its chats; refused while its sessions work, unless `force`. A server started by hand is left running: the project is only forgotten |
| `restart_session` | Restarts the server of a started project, or of every started project without `project`, after reading the configuration again: a change to it (`[defaults].env`, say) applies without `rouseabout reload --apply` in a terminal. Open sessions reconnect by themselves. A project whose sessions work is left alone unless `force` (interrupting them), and so is a server started by hand; it says which, and why. Never the hub (`restart_hub` does it) |
| `restart_hub` | Restarts the hub's own server (its sessions disconnect for a moment and reconnect), after reading the configuration again, so that what changed applies to it: `[hub] name`, `[defaults] capacity`, or the hub's own Claude configuration. It answers first and restarts a few seconds later. The projects' servers keep running: one whose options changed waits for `restart_session`, as after `rouseabout reload`. Refused, with nothing restarted, if the configuration is invalid. With `service`: all of rouseabout instead (after an update of rouseabout, or for `[hub] port`). The supervisor stops every server and exits, and systemd (`Restart=always`) starts it again, with its version and configuration of then and the started projects; the hub is back in about half a minute. Refused unless rouseabout runs as its systemd service, when what systemd would start fails `rouseabout config check`, and while a started project's sessions work, unless `force` (interrupting them) |

The hub can only name a project that discovery lists: never an arbitrary folder. The supervisor checks every request against discovery itself, and refuses to stop the hub; only `restart_hub` restarts it.

### Permission modes

A project's server passes its permission mode to every session it starts (`--permission-mode`). Started with `start_session`, a project gets the one the person asks the hub for, else `[hub].permission_mode`: **`bypassPermissions` by default**, full access, so that a session driven from the phone does not ask before every command. The hub's instructions tell it to leave the mode out unless the person asks for one.

| `permission_mode` | Its sessions |
| --- | --- |
| `bypassPermissions` | Run every tool without asking (the default) |
| `acceptEdits` | Edit files without asking; commands and other tools ask first |
| `auto` | A classifier lets safe actions run and asks about risky ones |
| `default` | Ask the first time each tool is used |
| `plan` | Read-only: explore and propose a plan; edits and commands wait for approval |
| `dontAsk` | Run only what the project's settings allow; refuse the rest without asking |

- Without a mode, a project already started keeps its own. Asking for another one restarts its server in it once its sessions are idle; while they work it is refused (stop it with `force`, then start it again). A server started by hand keeps whatever it runs with: asking it for a mode is refused.
- `[hub].permission_mode = ""` gives these projects `[defaults].permission_mode`. `rouseabout open` always uses `[defaults]` for a project it starts, and keeps the mode of one already started.
- The mode survives a service restart and a reboot with the project (`open.json`). Your Claude Code's own settings can still forbid a mode (for example `permissions.disableBypassPermissionsMode`).

The hub always runs: no tool stops it or rouseabout, `restart_hub` restarts them only when the person asks for it, and its instructions tell it so. It stops or restarts the server of a project only when asked (a started project closes by itself once idle), and says whose server it means.

## How it is locked down

With Claude Code's own options. The systemd unit itself is not sandboxed: the projects the hub starts keep your normal rights.

- **Its folder** is `~/.local/state/rouseabout/hub`, owned by rouseabout and read-only. It holds two files, rewritten at every start: `CLAUDE.md` (its instructions) and `.mcp.json` (the MCP server, with its URL and token taken from the environment). Anything else found there is removed before the hub starts (and logged): Claude Code would load settings, skills or instructions from it. The folder must be a real folder of yours, not a symbolic link.
- **Its own Claude configuration**, `CLAUDE_CONFIG_DIR=~/.local/state/rouseabout/claude`: its own login (`rouseabout login`), and none of your settings, allow rules, hooks, plugins, skills or MCP servers. rouseabout records the trust of the hub folder there; it never writes your `~/.claude.json`.
- **Only its tools.** Its sessions run with `--permission-mode dontAsk` and a settings file written by the supervisor outside the hub folder. Before each start, the supervisor asks this Claude Code which tools a session gets (a print-mode session in the hub's folder, with its configuration and MCP server, killed as soon as it reports them: about 0.2 s), then denies every one but `Read`, `EndConversation` (which no rule removes) and its MCP tools, and checks the result again: if another tool would remain, or one of its MCP tools is missing, the hub does not start. If Claude Code changed on disk while it was checked (an update in place), the check runs again. A deny rule wins over any allow rule, in every mode. `Read` stays because Claude Code loads `CLAUDE.md` only while it is allowed; `dontAsk` refuses any read outside the hub folder.
- **As a chat too.** An interactive Claude Code has tools that the print-mode check does not see, and runs what you type after `!` in a shell, which no deny rule stops. So the hub's chat gets `--tools=Read` (of Claude Code's own tools, only `Read` and `EndConversation` are left), and `CLAUDE_CODE_SHELL_PREFIX=/bin/false`, which Claude Code puts before every command it runs: none runs. Its configuration says that the first-run screens are done, since nobody could answer them.
- **Nothing else loads.** Hooks and bypass mode are disabled, claude.ai connectors are off, and MCP tools are loaded up front (no tool search).
- **The MCP server** listens on `127.0.0.1` only. Every request needs a token generated at every start, kept in memory and given to the hub's server (and its tool checks) alone; requests with another `Host` or `Origin` are refused, and so is their connection. A connection silent for 30 s is closed, and at most 64 are open at once.
- **Its files have one writer at a time**: the supervisor while it prepares or runs the hub, `rouseabout login` while it sets the hub up (`hub.lock`). A running hub's folder and settings are never rewritten under it; a second supervisor with another runtime folder does not start this hub.

See [Security](security.md) for what this protects against, and what it does not.

## The same tools for MCP clients on the machine

`rouseabout mcp` serves the same tools over stdio, for the MCP clients you run on the machine where rouseabout runs: Claude Code in a terminal, another agent.

```bash
claude mcp add rouseabout -- rouseabout mcp
```

or, in a client's configuration:

```json
{"mcpServers": {"rouseabout": {"command": "rouseabout", "args": ["mcp"]}}}
```

The [MCP Registry](https://registry.modelcontextprotocol.io) lists it as `io.github.kogeler/rouseabout`, run as `uvx rouseabout mcp`. A configuration file other than the default one is given as `rouseabout mcp --config FILE`.

The client must start it as the user who runs the service. Many clients pass their servers only a few environment variables: without `XDG_RUNTIME_DIR`, rouseabout looks for the supervisor's state in systemd's folder of your user (`/run/user/<uid>`), where the service keeps it.

- It does not go through the hub's MCP server and never gets its token. It works as `open` and `close` do: it reads the supervisor's state file and leaves requests, which the supervisor checks against discovery. It needs the service running for the same user; without it, `list_projects` still lists the projects and the other tools say that the supervisor is not running.
- It has your rights, like any command you run, and none of the hub's restrictions apply to the client that uses it: what that client may do besides is its own business.
- Projects are named as for the hub; a relative path (`./work/api`) is taken from your home folder, not from the client's.
- `list_sessions` gives the idle time as the supervisor last read it (every 30 seconds).
- It answers one call at a time: while `start_session` waits for a server (up to 30 seconds) or `stop_session` for it to stop, the next call waits.
- It reads the configuration file at every call, as a command run each time would: a client can keep it running for days. With a file that cannot be loaded it still starts, and its tools say what is wrong.
- `uvx rouseabout mcp` downloads and runs the latest release from PyPI, with your rights, each time the client starts it; the service runs the version you installed. They only share the state file and the requests, whose format stays compatible. Point the client at the installed `rouseabout`, or pin the version (`uvx rouseabout@X.Y.Z mcp`), when you want to choose what runs.

## Its lifecycle

- The supervisor starts the MCP server, then the hub, and restarts it with backoff if it exits. If the MCP server cannot listen (`[hub] port` taken), the hub waits and both are tried again; a changed `port` applies when the service restarts.
- Before each start it rewrites the hub folder and settings and checks the hub's login (`claude auth status` with its configuration). Without a login, or with Remote Control not yet enabled in its configuration, the hub waits, and `status`, `doctor` and the logs say `rouseabout login`. While `login` holds the hub's files, the hub waits for it (an ordinary retry).
- A `.claude.json` in the hub's configuration that cannot be read as JSON is left as it is (it holds the answer to "Enable Remote Control?"), and the hub does not start until it is fixed or removed.
- A Remote Control you start by hand in the hub's folder is never taken for the hub: it has none of its restrictions. `doctor` warns about it.
- `restart_hub` from a chat, or `rouseabout restart hub` in a terminal, restarts it (`hub` always names the hub; a project called `hub` gets a longer name, such as `projects/hub`). It never closes for being idle and is never closed to make room under `max_servers`; it counts towards it.

## Started projects

- A started project closes after `idle_stop` (default 4 hours) without activity, unless it is kept open: nothing its sessions started still running (a command, or what one left in the background), no change in its transcripts since it started or was last asked for. Asking again with `start_session` resets the timer, and starts at once a server that waits to be restarted.
- Started projects survive a service restart and a reboot (they are listed in `~/.local/state/rouseabout/open.json`): they start again by themselves, with the same chats.
- **Kept open**: ask the hub to keep a project open ("keep api open": `start_session` with `keep_open`), or `rouseabout open --keep-open`. It then never closes for being idle, nor to make room under `max_servers`: it runs until it is stopped (`stop_session`, `rouseabout close`) or stops being eligible. `keep_open: false` (`--no-keep-open`) lets it close once idle again; without either, a started project keeps its setting. It survives a service restart and a reboot with the project, and still moves to a new Claude Code once idle (`restart_on_update`). `list_sessions` and `status` say which projects are kept open.
- With `max_servers`, starting one more closes the started project idle longest (at least `idle_after`) but never one kept open, or is refused.

## Finding a chat again

With `launch = "chat"`, a chat that does not run is not gone. Ask the hub: "what was closed overnight?", "what chats does api have?", "bring back the one about the login bug". It looks with `list_chats` and brings back the ones you pick with `start_session` and `resume_chats`, with their conversations. In a terminal: `rouseabout chats api`, `rouseabout open api --resume CHAT`. It names each chat's state:

| State | What it is | How it comes back |
| --- | --- | --- |
| `open` | It runs, or starts again by itself (after a failure, a restart, a reboot) | It is in the app's session list |
| `paused` | Its project closed: idle, to make room, no longer eligible | All of them when the project is started ("start api"), or only the ones you pick (`resume_chats`) |
| `closed` | It was stopped, or its project was; it was left with `/exit`, or for another conversation with `/clear`; or rouseabout never ran it (a terminal, an editor, a `claude remote-control` server) | `resume_chats`, one or several at once, next to the ones that are open |
| `in_use` | Another Claude Code has it open: two would write in one conversation | Close it there first. A paused chat in this state waits when its project starts, and starts once it is closed there |

- A project that is not started starts with the chats you pick alone; the others it had are then `closed`, and can be picked later.
- A chat comes back under its name (its title, when rouseabout never ran it), with a number if another one has it, or under the `chat_name` you give (for one chat at a time). To rename one that is open: stop it, then bring it back under the new name.
- `resume_chats` takes `id`s, the start of one, or a name or title when only one chat has it. Only a chat of that project that `list_chats` finds comes back.
- rouseabout keeps the last 200 closed chats of each project. The conversations are Claude Code's: it deletes the ones not used for `cleanupPeriodDays` (30 days by default, in your `~/.claude/settings.json`), and what it deleted cannot come back. A chat nobody wrote in is not kept once it is closed (`empty` until then). One that worked in a git worktree needs that folder. A conversation belongs to the folder it began in: one that began in a subfolder of the project is not listed, and those of a project that was moved or renamed stay with the old folder (`claude --resume` there finds them once the folder is back).
- `list_chats` gives 30 chats, the latest first, and says how many more there are: `skip` shows the next ones, `search` and `state` narrow it down.

## Several sessions in one project

A project can hold several sessions at once (up to `capacity`, 32 by default), side by side in its folder. How you get one more depends on [`launch`](how-it-works.md#chats-or-a-server):

- `"chat"` (the default): each session is a chat in the app's session list (`api`, `api 2`…). The project starts with one; ask the hub for another ("one more chat in api": `start_session` with `new_chat`), or run `rouseabout open api --new-chat`. To tell them apart, give a name: "start one more in api called login bug" (`chat_name`, `open api --chat "login bug"`) is a chat `login bug` in the app. Two chats of a project never have the same name. `list_sessions` names them and says which ones work; "stop the login bug chat in api" (`stop_session` with `chat`, `rouseabout close api --chat "login bug"`) ends that one, with what its commands left running, and the others go on. The last one closes the project, also when you leave it with `/exit`. A name is fixed when the chat starts.
- `"server"`: the project is one environment in the app. Start as many sessions as you need there, without asking the hub again.

- To keep one session's edits apart from the others, ask it to work in a worktree ("work in a worktree", or "work in a worktree named fix-login"). Claude Code moves it into a git worktree of its own, `.claude/worktrees/<name>`, on a new branch `worktree-<name>`, by default based on `origin`'s default branch (Claude Code's `worktree.baseRef` setting: `head` bases it on your current commit). The worktree stays on disk until you ask that session to remove it ("leave the worktree and remove it"); merge its branch first.
- `[defaults] spawn = "worktree"` does it for every new session instead (the one the project starts with stays in the project's folder).
- The hub tracks a project as a whole: its idle time and memory cover all of a project's sessions, and stopping or restarting the server affects every one of them (`force` interrupts whichever works). Its instructions say so. rouseabout tracks the sessions of a server together, a session in a worktree included: its commands carry the server's marks, and its transcripts are read in the worktree.
- A project that stops being eligible (no longer trusted, removed, filtered out) is closed at the next discovery.
