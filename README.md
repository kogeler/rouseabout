# rouseabout

<!-- mcp-name: io.github.kogeler/rouseabout -->

**One Claude Code that is always on, and starts all the others.**

The **hub** is a Claude Code that rouseabout keeps running on your Linux machine, always one tap away in the Claude app, on your phone or on the web. Tell it "start api": seconds later a Claude Code for that project is up, ready to pick in the same app. The hub tracks it, restarts it when you ask, and closes it once you stop using it.

No SSH, no tmux, no third-party orchestrator: only Claude Code's own [Remote Control](https://code.claude.com/docs/en/remote-control) and the official Claude app. And the hub reaches only the folders you trusted, with nothing but six tools: no shell, no files, no web.

[![CI](https://github.com/kogeler/rouseabout/actions/workflows/ci.yml/badge.svg)](https://github.com/kogeler/rouseabout/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![Coverage 100%](https://img.shields.io/badge/coverage-100%25-brightgreen)
![Dependencies: Python standard library only](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/kogeler/rouseabout/blob/main/LICENSE)

![rouseabout demo: the one-command install, trust, list, open, status](https://raw.githubusercontent.com/kogeler/rouseabout/main/doc/assets/demo.svg)

## Why

Remote Control serves one folder per process, and the Claude app can only pick among the ones already running. Keep one alive for every project and you pay in memory; start one when you need it and you are back to SSH and tmux. rouseabout keeps only the hub running and starts the rest on demand.

- 💬 **Claude Code runs Claude Code.** Ask in plain words; the hub starts, lists, restarts and stops the others through Claude Code's own Remote Control. Nothing to install on your phone but the Claude app.
- 📱 **Any trusted project, on demand.** Every folder you trusted under your project roots, by name: `api`, or `work/api`.
- 🔒 **A hub that can do nothing else.** Only the folders you trusted, and no shell, no files, no web: seven tools to list, start, track, restart and stop projects, to find their chats again, and to restart itself.
- 🗂️ **No chat is lost.** "What was closed overnight?", "bring back the one about the login bug": the hub finds closed chats by name, title or first message, and brings them back with their conversation.
- 🪶 **Cheap when idle.** Unused projects close by themselves after 4 idle hours, unless you ask to keep one open; nothing to declare per project.
- 🛡️ **Nothing escapes it.** Crashes restart with backoff, a watchdog restarts a hung supervisor, every process a server starts is tracked.
- 🔄 **Update-aware.** Servers move to a new Claude Code once their sessions are idle.
- 📦 **One small service.** A systemd user unit, the Python standard library only, or a single standalone executable.

## Install in one command

Needs Linux with systemd, and [Claude Code](https://code.claude.com/docs/en/setup) on a plan with Remote Control. In a terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/kogeler/rouseabout/main/install.py | python3 -
```

It installs the latest release's executable, checked against the release's checksums, logs the hub in to Claude right there in your terminal, and starts the service. Run it again to upgrade: it only does what is missing. `--version X.Y.Z` pins a release, `--uninstall` removes it all ([Installation](https://github.com/kogeler/rouseabout/blob/main/doc/installation.md)).

Then trust each project once, and talk to the hub:

```bash
rouseabout trust ~/projects/api  # accept Claude Code's trust prompt, then /exit
```

Open the Claude app, pick **hub**, and say "start api".

From PyPI instead: `uv tool install rouseabout` (or `pipx install rouseabout`), then `rouseabout login` and `rouseabout service install`.

The same tools are there for MCP clients on the machine (Claude Code in a terminal, other agents): `rouseabout mcp` serves them over stdio, through the running service. See [The hub](https://github.com/kogeler/rouseabout/blob/main/doc/hub.md).

## Documentation

| | |
| --- | --- |
| [Installation](https://github.com/kogeler/rouseabout/blob/main/doc/installation.md) | The one-command installer, PyPI, the standalone executable, the service, uninstalling |
| [Getting started](https://github.com/kogeler/rouseabout/blob/main/doc/getting-started.md) | Logging in, trusting projects, choosing roots, the first session from the phone |
| [The hub](https://github.com/kogeler/rouseabout/blob/main/doc/hub.md) | What the hub can do, how it is locked down, `rouseabout mcp` |
| [Configuration](https://github.com/kogeler/rouseabout/blob/main/doc/configuration.md) | Every key of `config.toml` |
| [Commands](https://github.com/kogeler/rouseabout/blob/main/doc/commands.md) | The command line |
| [How it works](https://github.com/kogeler/rouseabout/blob/main/doc/how-it-works.md) | Supervisor, discovery, idle detection, updates, process tracking |
| [Security](https://github.com/kogeler/rouseabout/blob/main/doc/security.md) | The security design |
| [Troubleshooting](https://github.com/kogeler/rouseabout/blob/main/doc/troubleshooting.md) | `doctor`, common problems, limitations |
| [Usage and terms](https://github.com/kogeler/rouseabout/blob/main/doc/usage-and-terms.md) | Anthropic's terms, and when you do not need rouseabout |
| [Development](https://github.com/kogeler/rouseabout/blob/main/doc/development.md) | Tests, builds, releases, CI |

Working on the code with an AI agent? Start at [AGENTS.md](https://github.com/kogeler/rouseabout/blob/main/AGENTS.md).

> **Unofficial.** rouseabout is an independent community project, not affiliated with, endorsed by or supported by Anthropic. It runs the official, unmodified Claude Code CLI with your own account. "Claude" and "Claude Code" are trademarks of Anthropic.

## License

[MIT](https://github.com/kogeler/rouseabout/blob/main/LICENSE)
