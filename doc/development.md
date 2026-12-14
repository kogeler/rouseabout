# Development

## Rules

- The runtime uses the Python standard library only (Python 3.11+).
- Every change comes with tests; coverage stays at 100% of lines and branches (of `src/rouseabout` and `install.py`, measured by the podman harness over the whole suite).
- Tests never start a real `claude`: use the fake executable from `tests/conftest.py`.
- On your machine only the tests of the Python code run. A test that starts the fake `claude` as real processes (servers, sessions, PIDs, signals, process tracking) is marked `system` by `tests/conftest.py` (any test using the `fake_claude` fixture, and `tests/test_tracking.py`) and runs in the podman harness only.
- `install.py` is one file, run as `curl ... | python3 -`: the Python standard library only, Python 3.11+, everything from `main()` on its last line (a truncated download does nothing).
- Repository content is in English. Every file that can hold a comment starts with the license header:

  ```
  # Copyright (c) 2026 kogeler
  # SPDX-License-Identifier: MIT
  ```

- Do not commit secrets, personal paths or logs containing Remote Control links.

## Set up and check

```bash
make venv          # .venv: requirements/dev.txt (exact versions, by hash), rouseabout in editable mode
make lint          # ruff
make test          # the tests of the Python code (seconds; the process tests are skipped here)
make test-system   # the podman harness: everything else, on Ubuntu 26.04 and Debian 13
make help          # every target
```

Without make: `.venv/bin/ruff check src tests scripts install.py` and `PYTHONSAFEPATH=1 .venv/bin/pytest`.

## The podman harness

`make test-system` (`scripts/test_system.py`) runs what starts real processes in throwaway containers, never on your machine: systemd as PID 1, a user whose systemd user manager runs (lingering), no network, a fresh container per suite and distribution (`DISTROS="ubuntu-26.04 debian-13"`, `SUITES="pytest standalone installer"`):

| Suite | What |
| --- | --- |
| `pytest` | The whole test suite with the `system` tests (`ROUSEABOUT_SYSTEM_TESTS=1`), and the 100% coverage gate |
| `standalone` | `scripts/smoke_standalone.py --systemd --service` on the executable: the real user service of the container's user |
| `installer` | `tests/system/installer_scenario.py`: the README's command (`curl ... \| python3 -`) end to end, in a pseudo-terminal that answers Claude Code's questions (a fake `claude`, `tests/system/fake_claude.py`) and without one: install, nothing to do, downgrade to a pinned older release, upgrade, `--no-service`, a release whose checksum does not match, one that does not exist, a hub logged out, a uv installation, an `install.sh` one, uninstall, purge |

The images (`localhost/rouseabout-system-test:<distro>`, from `tests/system/Containerfile`) are built on base images pinned by digest, with the tools of `requirements/dev.txt`; building them needs the network, running the suites does not. The older release of the installer suite is downloaded once into `.cache/` and checked against its pinned SHA-256. The repository, the executable and the releases go into the containers by `tar` (as the test user: a mount would keep your files' owner and modes). `make standalone` builds the executable the harness needs when `dist/` has none; `make system-images-clean` removes these images, and only these (the image store may be shared). Rootless podman works (the user manager needs `pam_permit` for its account check, set in the image); CI runs root podman. `--keep` (of `scripts/test_system.py`) keeps the containers to look inside.

`tests/test_tracking.py` runs real processes (never a real `claude`) to check that nothing a server starts escapes the supervisor: the fake `claude` (`FAKE_SESSION=command`) starts a session that runs a command in a process session of its own, leaves a process in the background and keeps a helper, as Claude Code does. Made-up `/proc` entries that carry rouseabout's marks use pids above any real one (`conftest.FAKE_PID`), so that code stopping marked processes can never hit a real process.

## Python dependencies

Every Python package used to build, develop or test comes from `requirements/*.txt`: exact versions with their hashes, installed with `--require-hashes --only-binary :all:` (wheels only, so no setup code runs at install time).

- `build.txt`: the build backend, which CI builds the packages with. Keep `[build-system] requires` in `pyproject.toml` on the same hatchling version.
- `dev.txt`: `build.txt` plus the test and lint tools. `ci.txt`: `dev.txt` plus uv and pip-audit.
- `standalone.txt`: PyInstaller, which builds the standalone executables (Python 3.14 only).

To change a package, edit the `.in` file, then regenerate the files together. Pick a cutoff date at least a week in the past: compromised releases are usually found and removed within days. Dependabot proposes updates weekly, with the same seven-day delay.

```bash
for name in build dev ci; do
  uv pip compile --universal --python-version 3.11 --generate-hashes --exclude-newer YYYY-MM-DD \
    requirements/$name.in -o requirements/$name.txt
done
uv pip compile --universal --python-version 3.14 --generate-hashes --exclude-newer YYYY-MM-DD \
  requirements/standalone.in -o requirements/standalone.txt
git diff requirements/   # review every new package and version before committing
```

## The PyPI package

The wheel and the sdist that go to PyPI, built with the pinned build backend alone:

```bash
make package         # .venv-build (requirements/build.txt only), then dist/python/rouseabout-X.Y.Z{-py3-none-any.whl,.tar.gz}
make smoke-package   # the checks below
```

(A folder of their own: the smoke test wants the two files alone, and `dist/` also takes the standalone executable.)

The sdist holds what `[tool.hatch.build.targets.sdist]` lists (sources, tests, scripts, documentation), never the rest of the checkout. The smoke test checks the metadata and the contents, rebuilds the wheel from the sdist (the same file), installs it without an index into a new virtual environment and runs `rouseabout --version` and `rouseabout mcp` there. The README is the PyPI page: `tests/test_package.py` checks that its links are absolute and lead to files that exist, and that it keeps the `mcp-name:` line that lets the MCP Registry accept the package. `python3 -I scripts/release_meta.py server-json --output server.json` writes the MCP Registry entry of `.version`.

## The standalone executable

```bash
make standalone        # dist/rouseabout-linux-<arch>, built in a container
make test-standalone   # its smoke test, in the podman harness
```

`make standalone` builds in a container (`tests/system/Containerfile.build`: Python 3.14 on Debian 12, glibc 2.36, PyInstaller from `requirements/standalone.txt` by hash), as CI builds on Ubuntu 24.04: an executable built against a newer glibc than a system has does not start there (Debian 13 has 2.41), and the harness would test one no release looks like.

The smoke test runs the executable with a fake `claude`, in a temporary home folder: in the foreground (the hub, `open`, `close` refused while a session runs a command and forced, a server killed alone with its session and that session's command, the supervisor killed outright, a second supervisor), through the hub's MCP tools and the same tools over stdio (`rouseabout mcp`), and (`--systemd`) as a transient notify unit with a watchdog, including its main process killed. Its `--service` mode installs the real `rouseabout.service`: it runs only in the harness's containers (`ROUSEABOUT_THROWAWAY_MACHINE=1`).

## Releases

The version lives in `.version`; `CHANGELOG.md` needs a `## X.Y.Z` section for it.

1. In the pull request, raise `.version` and add its changelog section. CI then builds the executables for both architectures and publishes them as the prerelease `vX.Y.Z-prN.gSHA7`, replaced by every push. Candidates never go to PyPI.
2. Merge. The release workflow runs the whole CI again on `main`, then publishes, in this order:
   1. the GitHub release `vX.Y.Z`: tag, changelog section, executables, wheel, sdist and `SHA256SUMS.txt`, checked as a draft before it goes public; it removes the candidates;
   2. that release's wheel and sdist on [PyPI](https://pypi.org/project/rouseabout/), with trusted publishing: PyPI trusts the repository `kogeler/rouseabout`, the workflow `release.yml` and its environment `pypi`, and no token is stored anywhere. PyPI never takes a file name twice, which is why it comes after the GitHub release;
   3. the entry `io.github.kogeler/rouseabout` in the [MCP Registry](https://registry.modelcontextprotocol.io/), which points to the PyPI package (`uvx rouseabout mcp`). GitHub OIDC proves the `io.github.kogeler` namespace; the registry checks the `mcp-name:` line of the package's description.

A pull request that leaves `.version` alone passes once that version is released.

The `PR body` workflow (`pr-body.yml`) adds at the end of its body, between two hidden markers, the changelog section of the version it releases (or a line saying it releases nothing), and writes it again at every push and whenever the body is edited (a body replaced as a whole gets it back): `python3 -I scripts/release_meta.py pr-body` builds it. An agent's pull request holds nothing else: agents open it with an empty body and never edit it ([AGENTS.md](../AGENTS.md)); a person may write above that part. Change that part in `CHANGELOG.md`, not in the body, and keep the markers out of the rest of the body, even quoted. It runs for this repository's branches only (a fork's pull request gets no write token), and never overwrites an edit made while it ran: the run of that edit takes over.

Every push to `main` looks at what is published of `.version` (the GitHub release, PyPI, the registry) and does what is missing, each step once. So when a step fails:

- Fix the cause, then re-run the failed job, or push the fix: the next run takes up where this one stopped. Nothing is published twice.
- Before the GitHub release goes public, nothing is public (a draft left behind is replaced).
- PyPI gets the files of the GitHub release, checked against its `SHA256SUMS.txt`, also when the release was made by an earlier run.
- MCP Registry: right after PyPI, the registry may not see the new version yet; the job tries for about five minutes. A fix to the entry itself (`scripts/release_meta.py`) is published for the same version by the push that carries it. By hand: `python3 -I scripts/release_meta.py server-json --output server.json`, then, with the pinned tool (`python3 -I scripts/ci_tools.py fetch mcp-publisher` prints its path), `mcp-publisher login github` and `mcp-publisher publish server.json`.

Afterwards check the release (`gh release download vX.Y.Z` and `sha256sum -c SHA256SUMS.txt`), the PyPI files and their attestations, `uv tool install rouseabout==X.Y.Z` in a clean environment, and the registry: `https://registry.modelcontextprotocol.io/v0/servers/io.github.kogeler%2Frouseabout/versions/X.Y.Z`.

## CI

Branch protection needs one required check: `CI result`. It fails unless every CI job succeeded, so renamed or added jobs need no settings change. Actions are pinned to commit SHAs, downloaded tools (gitleaks, actionlint, mcp-publisher) to a version and a SHA-256 in one table (`scripts/ci_tools.py`, which also runs the MCP Registry steps), Python packages to hashes; checkouts keep no credentials, and only the jobs that publish releases get a write token (PyPI and the MCP Registry: an OIDC token, nothing stored), besides `PR body`, whose token may edit pull requests and nothing else. The workflows hold what is GitHub's own (artifacts, releases, tokens); the steps themselves are `make` targets and scripts that run the same way here (`make lint test`, `make actionlint`, `make standalone-native`, `make smoke-package`). The `Tests` jobs run the tests of the Python code on Python 3.11 to 3.14; the `System` jobs run the podman harness on Ubuntu 26.04 and Debian 13, amd64 and arm64, with the executables of the `Standalone` jobs (a pull request's candidate is published only once they pass). The `Python package` job builds the wheel and the sdist that the release publishes, smoke-tests them and validates the MCP Registry entry.

## Visual assets

`doc/assets/demo.svg` (the animated terminal at the top of the README, CSS only, still for reduced motion) and `doc/assets/social-preview.png` (the repository link preview, 1280×640, set in GitHub → Settings → General → Social preview) are generated:

```bash
python3 doc/assets/src/make_demo.py doc/assets/demo.svg
# social-preview.png: render doc/assets/src/social-preview.html at 1280×640 in a headless browser, e.g.
chromium --headless --hide-scrollbars --window-size=1280,640 \
  --screenshot=doc/assets/social-preview.png doc/assets/src/social-preview.html
```

Neither uses Anthropic's colors or logo, and both say "unofficial" or show only rouseabout's own output.
