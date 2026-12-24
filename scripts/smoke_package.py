#!/usr/bin/env python3
# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""Check the built Python package (the wheel and the sdist that go to PyPI) and smoke-test it.

    smoke_package.py DIST --build-python PYTHON

DIST holds exactly the wheel and the sdist of .version. PYTHON has the build backend
(requirements/build.txt): it rebuilds the wheel from the sdist, which must give the same
file. The wheel is then installed, without an index, into a new virtual environment, where
`rouseabout --version` and `rouseabout mcp` (the stdio MCP server: initialize, tools/list,
list_projects and start_session, without a supervisor) are run in a temporary home folder
holding one trusted project. Never runs `claude`.
"""

from __future__ import annotations

import argparse
import email.parser
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import venv
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOLS = {"list_projects", "start_session", "list_sessions", "list_chats", "stop_session", "restart_session",
         "restart_hub"}
MCP_NAME = "io.github.kogeler/rouseabout"


def check(condition: bool, what: str) -> None:
    if not condition:
        raise SystemExit(f"FAIL: {what}")
    print(f"ok   {what}")


def metadata(dist: Path, version: str) -> tuple[Path, Path]:
    files = sorted(p.name for p in dist.iterdir())
    wheel, sdist = f"rouseabout-{version}-py3-none-any.whl", f"rouseabout-{version}.tar.gz"
    check(files == sorted([wheel, sdist]), f"{dist} holds {wheel} and {sdist} only (it holds {files})")
    with zipfile.ZipFile(dist / wheel) as archive:
        meta = email.parser.Parser().parsestr(archive.read(f"rouseabout-{version}.dist-info/METADATA").decode())
        names = archive.namelist()
    check(meta["Name"] == "rouseabout" and meta["Version"] == version, f"wheel metadata: rouseabout {version}")
    check(meta["Requires-Python"] == ">=3.11" and not meta.get_all("Requires-Dist"),
          "wheel metadata: Python 3.11+, no dependencies")
    check(meta["Description-Content-Type"] == "text/markdown"
          and f"<!-- mcp-name: {MCP_NAME} -->" in meta.get_payload(),
          "wheel metadata: the README, with its mcp-name line, as Markdown")
    check("rouseabout/.version" in names and "rouseabout/config.example.toml" in names,
          "the wheel carries .version and the example configuration")
    with tarfile.open(dist / sdist) as archive:
        members = archive.getnames()
    top = f"rouseabout-{version}/"
    check(all(m.startswith(top) for m in members), f"the sdist unpacks into {top}")
    inside = {m.removeprefix(top).split("/")[0] for m in members}
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    listed = set(project["tool"]["hatch"]["build"]["targets"]["sdist"]["only-include"])
    check(inside == listed | {".gitignore", "PKG-INFO"},  # the two that hatchling adds
          f"the sdist holds what pyproject.toml lists and nothing else ({sorted(inside ^ listed)} besides)")
    return dist / wheel, dist / sdist


def rebuild(sdist: Path, wheel: Path, build_python: str, work: Path) -> None:
    with tarfile.open(sdist) as archive:
        archive.extractall(work / "sdist", filter="data")
    source = next((work / "sdist").iterdir())
    subprocess.run([build_python, "-m", "hatchling", "build", "-t", "wheel", "-d", str(work / "rebuilt")],
                   cwd=source, check=True, stdout=subprocess.DEVNULL)
    rebuilt = work / "rebuilt" / wheel.name
    check(rebuilt.read_bytes() == wheel.read_bytes(), "the sdist builds the same wheel")


def install(wheel: Path, work: Path) -> Path:
    venv.create(work / "venv", with_pip=True)
    subprocess.run([str(work / "venv" / "bin" / "python"), "-m", "pip", "install", "--quiet", "--no-index",
                    "--no-deps", "--disable-pip-version-check", str(wheel)], check=True)
    return work / "venv" / "bin" / "rouseabout"


def mcp_session(rouseabout: Path, version: str, work: Path) -> None:
    home = work / "home"
    (home / "run").mkdir(parents=True, mode=0o700)
    project = home / "projects" / "demo"
    project.mkdir(parents=True)
    (home / ".claude.json").write_text(json.dumps({"projects": {str(project): {"hasTrustDialogAccepted": True}}}))
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": str(home / "run"), "LANG": "C.UTF-8"}
    out = subprocess.run([str(rouseabout), "--version"], env=env, capture_output=True, text=True, check=True)
    check(out.stdout.strip() == f"rouseabout {version}", f"rouseabout --version: {out.stdout.strip()}")
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_projects", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
         "params": {"name": "start_session", "arguments": {"project": "demo"}}},
    ]
    stdin = "".join(json.dumps(m) + "\n" for m in messages)  # the server ends at the end of its input
    done = subprocess.run([str(rouseabout), "mcp"], input=stdin, env=env, capture_output=True, text=True,
                          timeout=60)
    check(done.returncode == 0, f"rouseabout mcp ends with its input (code {done.returncode}, {done.stderr!r})")
    lines = done.stdout.splitlines()
    check(len(lines) == 4, f"four answers on stdout, one per line, nothing else ({len(lines)} lines)")
    answers = {a.get("id"): a for a in map(json.loads, lines)}
    server = answers[1]["result"]["serverInfo"]
    check(server == {"name": "rouseabout", "version": version}, f"initialize: {server}")
    names = {tool["name"] for tool in answers[2]["result"]["tools"]}
    check(names == TOOLS, f"tools/list: {sorted(names)}")
    listed = answers[3]["result"]
    projects = json.loads(listed["content"][0]["text"])["projects"] if not listed["isError"] else None
    check([(p["name"], p["path"], p["state"], p["running"]) for p in projects or []]
          == [("demo", str(project), "available", False)],
          f"list_projects without a supervisor: {listed['content'][0]['text']!r}")
    started = answers[4]["result"]
    check(started["isError"] is True and "not running" in started["content"][0]["text"],
          "start_session without a supervisor: an error that says so")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("dist", type=Path)
    parser.add_argument("--build-python", required=True)
    args = parser.parse_args(argv)
    version = (REPO / ".version").read_text(encoding="utf-8").strip()
    check(re.fullmatch(r"\d+\.\d+\.\d+", version) is not None, f".version {version}")
    wheel, sdist = metadata(args.dist, version)
    with tempfile.TemporaryDirectory(prefix="rouseabout-package-") as tmp:
        work = Path(tmp)
        # Run from inside the unpacked sdist: a relative path would no longer lead to it.
        build_python = str(Path(args.build_python).absolute()) if "/" in args.build_python else args.build_python
        rebuild(sdist, wheel, build_python, work)
        mcp_session(install(wheel, work), version, work)
    print("package smoke test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
