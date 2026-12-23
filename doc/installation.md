# Installation

## Requirements

- Linux with systemd (user services) and `/proc`; amd64 or arm64 with glibc 2.39 or newer (Ubuntu 24.04, Debian 13 or later) for the standalone executable.
- [Claude Code](https://code.claude.com/docs/en/setup), on a Claude plan that includes Remote Control.
- Python 3.11 or newer to run the installer (`python3` of these distributions), or for the package from PyPI.

## In one command

```bash
curl -fsSL https://raw.githubusercontent.com/kogeler/rouseabout/main/install.py | python3 -
```

Run it in a terminal: it logs the hub in to Claude there. It:

1. checks the machine (Linux, architecture, glibc) and that Claude Code is installed;
2. downloads the standalone executable of the latest [release](https://github.com/kogeler/rouseabout/releases) over HTTPS, checks it against the release's `SHA256SUMS.txt` and that it reports the expected version, then puts it in place as `~/.local/bin/rouseabout` in one step (a running service keeps the file it started from);
3. installs its bash completion;
4. runs `rouseabout login` in your terminal: the hub's own Claude login and Remote Control, your own login (projects' servers use it) and Remote Control in your configuration, each skipped when done already. The service cannot run the hub without it, so the installer stops here when it does not finish;
5. installs the systemd user service and starts it; when the service runs already, it is restarted only if its executable or its unit changed, and not while sessions of a project work, unless you say so;
6. runs `rouseabout doctor`.

Run it again at any time, to upgrade or to repair: it does only what is missing. It writes only under your home folder and never uses `sudo`; read it first if you like ([install.py](https://github.com/kogeler/rouseabout/blob/main/install.py)).

| Option | Effect |
| --- | --- |
| `--version X.Y.Z` | Install this release instead of the latest one (older ones too); a pull request's candidate (`X.Y.Z-prN.gSHA7`) works as well |
| `--yes` | Restart the service even while sessions work (they are interrupted); confirm `--purge` |
| `--no-login` | Do not run `rouseabout login`: the service cannot run the hub until you do |
| `--no-service` | Do not install, start or restart the service |
| `--bin-dir DIR` | Install the executable in `DIR` instead of `~/.local/bin` |
| `--uninstall [--purge]` | Remove the service, the executable and its completion; `--purge` also removes the configuration, the state and the hub's folder and login (it asks first, or needs `--yes`) |

Options go after `python3 -`:

```bash
curl -fsSL https://raw.githubusercontent.com/kogeler/rouseabout/main/install.py | python3 - --version 0.13.0
```

Without a terminal (a script, a session of another tool), the installer cannot log you in: it checks with `rouseabout login --check` that nothing is missing, and stops before the service otherwise. Upgrades work that way once you are logged in.

What it leaves alone:

- an installation made with `uv tool` or `pipx` (`~/.local/bin/rouseabout` links into theirs): upgrade it with them, or uninstall it first;
- a file at `~/.local/bin/rouseabout` that is not rouseabout.

An installation made by the former `install.sh` (a virtual environment in `~/.local/share/rouseabout/venv`, linked into `~/.local/bin`) is replaced by the executable, and its virtual environment removed once the service runs the new one.

## From PyPI

rouseabout has no dependencies: the package holds rouseabout alone. Install it as a tool, in a virtual environment of its own that stays:

```bash
uv tool install rouseabout      # or: pipx install rouseabout
rouseabout login                # in a terminal: the hub's login, yours, Remote Control
rouseabout service install      # from that installation
```

Not with `uvx rouseabout` or `pipx run rouseabout`: they run it from a cache that is cleaned from time to time, and `service install` refuses to write a unit that runs it from there. `uvx rouseabout mcp` is fine for an MCP client: it only talks to the service.

Bash completion:

```bash
mkdir -p ~/.local/share/bash-completion/completions
rouseabout completion bash > ~/.local/share/bash-completion/completions/rouseabout
```

To upgrade, `uv tool upgrade rouseabout` (or `pipx upgrade rouseabout`), then `rouseabout service install` again: it restarts the service on the new version. To uninstall, `rouseabout service uninstall` (`--purge` also removes the configuration, the state and the hub's folder and login), then `uv tool uninstall rouseabout` (or `pipx uninstall rouseabout`).

Each [release](https://github.com/kogeler/rouseabout/releases) also carries the same wheel and sdist, in `SHA256SUMS.txt`; PyPI holds their provenance attestations.

## The standalone executable, by hand

Every [release](https://github.com/kogeler/rouseabout/releases) carries `rouseabout-linux-amd64` and `rouseabout-linux-arm64`: one file each, with Python 3.14 inside. This is what the installer does for you; by hand, check it, then put it where only you (or root) can write:

```bash
sha256sum -c --ignore-missing SHA256SUMS.txt
install -m 0755 rouseabout-linux-amd64 ~/.local/bin/rouseabout
rouseabout login
rouseabout service install
```

## The service

```bash
rouseabout service install
```

writes `~/.config/systemd/user/rouseabout.service`, enables and starts it. The unit runs `rouseabout run` with the `PATH` of the shell you ran this from (`--path` to set another): the servers, their sessions and the lookup of `claude` use it. Run it again from a shell where `claude` works if you install Claude Code somewhere else later (the installer does it each time it runs).

So that the service keeps running when you log out, enable lingering once:

```bash
sudo loginctl enable-linger "$USER"
```

`rouseabout service status` and `rouseabout service logs [-f]` wrap `systemctl` and `journalctl`.

## Uninstalling

```bash
curl -fsSL https://raw.githubusercontent.com/kogeler/rouseabout/main/install.py | python3 - --uninstall
rouseabout service uninstall            # by hand: stop and remove the service
rouseabout service uninstall --purge    # also the configuration, the state and the hub's folder and login
uv tool uninstall rouseabout            # or pipx uninstall rouseabout: the command, when installed from PyPI
```

`--purge` removes nothing while a supervisor still runs (the service, or a `rouseabout run` of yours), and is refused from a session the service runs: run it in a terminal.

## Files

| Path | What |
| --- | --- |
| `~/.local/bin/rouseabout` | The executable (the installer's, or one you put there) |
| `~/.config/rouseabout/config.toml` | Configuration ([reference](configuration.md)) |
| `~/.local/state/rouseabout/` | The hub's folder, its own Claude configuration and login, the setup folder, the started projects (`open.json`) and their chats |
| `$XDG_RUNTIME_DIR/rouseabout/` | Runtime state: `state.json`, the hub's settings, the servers' ones (`memory_dir`), the lock; gone at reboot |
| `~/.local/share/rouseabout/installer.json` | What the installer put in place (version, checksum), so that it knows its own file |

Next: [Getting started](getting-started.md).
