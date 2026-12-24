# AGENTS.md

The entry point for AI agents working on this repository. Read it first, then follow the links to what your task needs.

## The project

rouseabout keeps one Claude Code Remote Control server, the **hub**, always running for a person's Claude account, and starts the Remote Control servers of their projects when the hub (or the `open` command) asks. The hub's sessions may only use seven MCP tools served by rouseabout on `127.0.0.1`. One process, `rouseabout run`, runs as a systemd user unit on Linux. Overview: [README.md](README.md); full documentation: [doc/README.md](doc/README.md).

## Layout

| Path | What |
| --- | --- |
| `src/rouseabout/supervisor.py` | The loop: servers' lifecycle, requests, idle and update checks, process tracking, the MCP tools' implementation, the state file |
| `src/rouseabout/chats.py` | The host of a project's chats (`launch = "chat"`): `claude --remote-control` processes in pseudo-terminals, their file |
| `src/rouseabout/history.py`, `transcripts.py` | Finding a project's chats again (`list_chats`, `resume_chats`): the ones the host recorded and the ones in Claude Code's transcripts |
| `src/rouseabout/hub.py` | The hub: its folder, settings, tool probe and hardening, login check, enabling Remote Control, the `HubTools` MCP adapter |
| `src/rouseabout/mcp.py` | The MCP server: streamable HTTP for the hub (JSON responses, token, Host/Origin checks), stdio for `rouseabout mcp` |
| `src/rouseabout/client.py` | The supervisor's clients (the CLI, `rouseabout mcp`): state file, requests, the hub's tools over stdio (`LocalTools`) |
| `src/rouseabout/discovery.py` | Which folders are projects, their states and labels |
| `src/rouseabout/activation.py` | The open set (`open.json`) and name resolution |
| `src/rouseabout/locate.py` | Finding the `claude` executable and noticing its updates |
| `src/rouseabout/procscan.py` | `/proc` helpers: process table, environment marks, memory, manual servers |
| `src/rouseabout/config.py` | Configuration schema, validation, paths |
| `src/rouseabout/cli.py`, `completion.py` | The command line |
| `src/rouseabout/service.py`, `doctor.py` | The systemd unit and the checks |
| `src/rouseabout/config.example.toml` | The commented configuration reference (`config init`) |
| `install.py` | The one-command installer (`curl ... \| python3 -`): a release's executable, `rouseabout login`, the service; one file, standard library |
| `Makefile` | `make test` (here), `make test-system` (the podman harness), builds; `make help` |
| `scripts/` | Release metadata (version checks, release notes, the MCP Registry entry), the standalone build and its smoke test, the smoke test of the PyPI package, the podman harness (`test_system.py`), CI's pinned tools and MCP Registry steps (`ci_tools.py`) |
| `tests/` | pytest; `conftest.py` holds the fake `claude` and marks the `system` tests; `tests/system/`: the harness's images (tests, and the container build of the executable), the installer scenario and its fake `claude` |
| `doc/` | User and developer documentation; `doc/assets/` the README images and their sources |
| `.github/workflows/` | CI (`ci.yml`), releases (`release.yml`), the changelog section in pull requests' bodies (`pr-body.yml`) |

## Rules

- **Runtime**: the Python standard library only, Python 3.11+. No new dependencies.
- **Tests**: every change comes with tests; coverage stays at 100% of lines and branches (`src/rouseabout` and `install.py`). Tests never start a real `claude`: extend the fake in `tests/conftest.py` (and the shell one in `scripts/smoke_standalone.py`, the one of the installer scenario in `tests/system/fake_claude.py`) instead.
- **Where tests run**: on the machine, only the tests of the Python code. Anything that starts the fake `claude` as real processes (servers, sessions, PIDs, signals, process tracking), systemd, the standalone executable or the installer runs in the podman harness (`make test-system`, [Development](doc/development.md#the-podman-harness)): `tests/conftest.py` marks such tests `system` (any test using `fake_claude`, and `test_tracking.py`) and skips them outside it.
- **Checks before you finish**, all must pass:

  ```bash
  make lint          # ruff on src, tests, scripts and install.py
  make test          # the tests of the Python code
  make test-system   # the podman harness: the whole suite with the 100% coverage gate, the executable, the installer
  ```

  `make test-system` builds the executable when `dist/` has none; `DISTROS=debian-13` or `SUITES=pytest` narrow it while you work, but run it whole before you finish.
- **Language**: repository content (code, comments, docs, commit messages) is English.
- **License header**: every file that can hold a comment starts with `# Copyright (c) 2026 kogeler` and `# SPDX-License-Identifier: MIT` (after a shebang; one `<!-- … -->` line in HTML/SVG). Not in Markdown, `LICENSE`, `.version` or generated `requirements/*.txt`.
- **Commits and pull requests** carry no AI attribution lines (no `Co-Authored-By`, no "Generated with").
- **Pull request bodies**: an agent writes nothing in a pull request's body, ever. The body holds only what the `PR body` workflow (`pr-body.yml`) puts there: the `CHANGELOG.md` section of the version the pull request releases, between `<!-- rouseabout-changelog:start -->` and `<!-- rouseabout-changelog:end -->`, written again at every push and whenever the body is edited. Open a pull request with an empty body (not the template's headings), never edit its body afterwards, and never write those markers, not even quoted; to change the body, change `CHANGELOG.md`. What a reviewer should know (how it was checked, what is left open) goes in your reply to the person, not into the pull request.
- **Version and changelog**: the version lives in `.version` only; a raised version needs its `## X.Y.Z` section in `CHANGELOG.md`. See [Releases](doc/development.md#releases).
- **Docs**: when behaviour changes, update the matching page in `doc/` and `config.example.toml`. Keep the README short: it links to `doc/`. The README is also the PyPI page: its links stay absolute, and it keeps its `mcp-name:` line, which the MCP Registry looks for (`tests/test_package.py`).
- **Packages**: the sdist holds only what `[tool.hatch.build.targets.sdist] only-include` lists. PyPI and the MCP Registry are published by the release workflow alone (trusted publishing, GitHub OIDC): no token is stored anywhere.

## Invariants that must hold

Security and reliability rest on these; do not weaken them, and add tests when you touch them.

1. **The hub stays locked down** ([doc/hub.md](doc/hub.md#how-it-is-locked-down)): its own `CLAUDE_CONFIG_DIR`, a read-only folder holding exactly its two files (anything else removed at every start, never through a symbolic link), `dontAsk`, a settings file outside its folder that denies every tool the probe reports except `Read`, `EndConversation` and the MCP tools (`hub.harden`), `CLAUDE_CODE_SHELL_PREFIX=/bin/false` (a chat runs what is typed after `!`, whatever the deny rules) and, as a chat, `--tools=Read`, and the hub does not start if any other tool remains, if one of its MCP tools is missing, or if Claude Code changed on disk during the probes. A Remote Control started by hand in its folder is never adopted as the hub. A new MCP tool goes into `hub.TOOL_NAMES` and `hub.tools` (one definition for the hub and for `rouseabout mcp`) and must never take an arbitrary path: resolve names against discovery.
2. **The MCP server** binds `127.0.0.1` only, requires the per-start token, refuses foreign `Host`/`Origin` (closing the connection), and bounds connections in time and number. The token and URL go to the hub's server and its probes alone (`Supervisor.plain_env` strips `HUB_ENV`, systemd's notification socket included, from everything else the supervisor runs: servers, `claude` checks, `on_failure`; the configuration refuses them in `[defaults].env`). `rouseabout mcp` (the same tools over stdio, for the person's own MCP clients) never gets them either: it is a client of the supervisor like the CLI (`client.py`: state file and requests), with the rights of whoever runs it.
3. **Never write the person's `~/.claude.json`.** Trust is their manual act (`trust`); rouseabout writes trust only into the hub's own configuration.
4. **Every request is checked against discovery** in the supervisor, and a project's server is (re)started only after a fresh discovery; nothing from the CLI or MCP (the hub's server, or `rouseabout mcp`) is trusted alone. A request file is acted on only for an explicit action with well-typed fields.
5. **Process tracking** ([doc/how-it-works.md](doc/how-it-works.md#nothing-escapes-it)): servers start with `start_new_session=True` and two marks in their environment, `ROUSEABOUT_OWNER` (the state folder) and `ROUSEABOUT_SERVER` (an id per start); a stray is a process of the same state folder whose server id belongs to no running server, wherever it is in the process tree (Claude Code runs each command in a process session of its own). Signals go only to a server's own process group or to marked processes; a stray's owner and server id are re-checked before SIGKILL. One supervisor per state folder, and per data folder, which holds the started projects and their chats (locks); the CLI signals only the pid holding that lock (`procscan.lock_holder`). A project's host (`chats.py`) keeps its chats in its own process session and group, as a `claude remote-control` server keeps its sessions.
6. **Threads and signals**: all supervisor state changes happen in the loop thread. The MCP thread runs work through `Supervisor.submit`. Signal handlers only set flags (no locks): the loop is woken through the pipe given to `signal.set_wakeup_fd`.
7. **Claude Code** is run by the absolute path from `locate` (never a bare `claude`), and identified by file, inode, size and time, not by path alone.
8. **Claude Code changes between versions.** Prefer recorded state (configuration files) and structured output (`stream-json` events) over matching its printed wording; when matching text is unavoidable, accept the variants known so far and keep a fallback.
9. **The systemd unit is not sandboxed**: projects keep the person's rights. Restrict the hub with Claude Code's own options, never through the unit.
10. **Never rewrite what a running server read once**: its `--settings` file and the hub's folder change only while the hub is down, under the hub lock (`hub.lock`: held by the supervisor while it prepares or runs the hub, by `login` while it writes); a server whose settings file changed is flagged, not silently broken.

## Do not

- Install or start the real service on the machine, run `install.py` there, or start a real `claude remote-control` or `claude --remote-control`, as part of tests or checks. `scripts/smoke_standalone.py --service` and the installer scenario run in the podman harness's throwaway containers only.
- Run `rouseabout login` or `trust` for the person: they need a terminal and the person's answers.
- Prune shared container stores or remove what you did not create. The harness removes its own images by name or id (`make system-images-clean`), never with `prune`.

## Find more

| Need | Read |
| --- | --- |
| What a user does, step by step | [doc/getting-started.md](doc/getting-started.md) |
| Every configuration key | [doc/configuration.md](doc/configuration.md) |
| Every command and exit code | [doc/commands.md](doc/commands.md) |
| Architecture, state files, idle, updates | [doc/how-it-works.md](doc/how-it-works.md) |
| The hub and its MCP tools | [doc/hub.md](doc/hub.md) |
| The security design | [doc/security.md](doc/security.md) |
| Errors and their fixes | [doc/troubleshooting.md](doc/troubleshooting.md) |
| Packages, standalone build, releases, CI | [doc/development.md](doc/development.md) |
| Open items | [TODO.md](TODO.md) |
