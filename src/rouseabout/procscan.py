# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""Linux /proc helpers: the process table, environment marks, manual Remote Control servers, memory, locks."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import NamedTuple

RC_SUBCOMMANDS = ("rc", "remote-control")
RC_FLAGS = ("--remote-control", "--rc")


def is_rc_command(argv: list[str]) -> bool:
    """True for `claude rc`, `claude remote-control` and `claude --remote-control`."""
    if not argv:
        return False
    exe = argv[0]
    if os.path.basename(exe) != "claude" and "/claude/versions/" not in exe:
        return False
    rest = argv[1:]
    if rest and rest[0] in RC_SUBCOMMANDS:
        return True
    return any(a in RC_FLAGS or a.startswith("--remote-control=") for a in rest)


def _read_proc(base: Path) -> tuple[list[str], str, int] | None:
    try:
        argv = (base / "cmdline").read_bytes().split(b"\0")
        cwd = os.readlink(base / "cwd")
        stat = (base / "stat").read_text()
    except OSError:
        return None
    ppid = int(stat.rsplit(")", 1)[1].split()[1])
    return [a.decode(errors="replace") for a in argv if a], cwd, ppid


def find_external_servers(paths: set[Path], own_pid: int, proc_root: Path = Path("/proc"),
                          owner: tuple[str, str] | None = None) -> dict[Path, int]:
    """Remote Control servers running in `paths` that this supervisor did not start.

    A server carrying the `owner` mark was started by rouseabout: it is never taken for one
    run by hand (a leftover of a supervisor that died is stopped by Supervisor.stop_strays).
    """
    procs: dict[int, tuple[list[str], str, int]] = {}
    for entry in proc_root.iterdir():
        if entry.name.isdigit():
            info = _read_proc(entry)
            if info is not None:
                procs[int(entry.name)] = info

    def ours(pid: int) -> bool:
        seen = set()
        while pid > 1 and pid not in seen:
            if pid == own_pid:
                return True
            seen.add(pid)
            pid = procs[pid][2] if pid in procs else 0
        return False

    found: dict[Path, int] = {}
    wanted = {str(p): p for p in paths}
    for pid, (argv, cwd, _ppid) in sorted(procs.items()):
        if cwd not in wanted or not is_rc_command(argv) or ours(pid):
            continue
        if owner is None or not has_env(pid, *owner, proc_root=proc_root):  # the environment last: the costliest
            found.setdefault(wanted[cwd], pid)
    return found


class ProcInfo(NamedTuple):
    ppid: int
    pgrp: int
    sid: int
    state: str


def process_table(proc_root: Path = Path("/proc")) -> dict[int, ProcInfo]:
    """Every process: parent, process group, session and state (from /proc/<pid>/stat)."""
    table = {}
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            table[int(entry.name)] = ProcInfo(int(fields[1]), int(fields[2]), int(fields[3]), fields[0])
        except (OSError, ValueError, IndexError):
            continue
    return table


def env_of(pid: int, names: tuple[str, ...], proc_root: Path = Path("/proc")) -> dict[str, str]:
    """The values of `names` in the environment the process was started with ({} when it cannot be read).

    /proc/<pid>/environ keeps that environment for the process's whole life, whoever its
    parent becomes; only the process's owner (or root) can read it.
    """
    try:
        entries = (proc_root / str(pid) / "environ").read_bytes().split(b"\0")
    except OSError:
        return {}
    found = {}
    for entry in entries:
        name, sep, value = entry.partition(b"=")
        if sep and name.decode(errors="replace") in names:
            found.setdefault(name.decode(errors="replace"), value.decode(errors="replace"))
    return found


def has_env(pid: int, name: str, value: str, proc_root: Path = Path("/proc")) -> bool:
    """True when the process was started with name=value in its environment."""
    return env_of(pid, (name,), proc_root).get(name) == value


def alive(pid: int, proc_root: Path = Path("/proc")) -> bool:
    """True while the process exists and is not a zombie."""
    try:
        state = (proc_root / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


def lock_holder(lock_file: Path, proc_root: Path = Path("/proc")) -> int | None:
    """The pid holding a flock() on `lock_file` (as /proc/locks reports it), or None.

    Read without taking the lock, so that it never gets in the way of whoever wants it.
    """
    try:
        info = os.stat(lock_file)
        lines = (proc_root / "locks").read_text().splitlines()
    except OSError:
        return None
    # "1: FLOCK  ADVISORY  WRITE 1234 00:1e:56789 0 EOF" (device numbers in hex); "-> " marks a waiter.
    where = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    for line in lines:
        fields = line.split()
        if len(fields) > 5 and fields[1] == "FLOCK" and fields[5] == where:
            try:
                return int(fields[4])
            except ValueError:
                return None
    return None


def children_of(pid: int, proc_root: Path = Path("/proc")) -> list[int]:
    """Direct children of `pid`: a Remote Control server's children are its sessions."""
    found = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        if int(stat.rsplit(")", 1)[1].split()[1]) == pid:
            found.append(int(entry.name))
    return sorted(found)


def cwd_of(pid: int, proc_root: Path = Path("/proc")) -> str | None:
    """Working folder of a process, or None when it cannot be read."""
    try:
        return os.readlink(proc_root / str(pid) / "cwd")
    except OSError:
        return None


def _ppid(stat: str) -> int:
    return int(stat.rsplit(")", 1)[1].split()[1])


def _kib(text: str, key: str) -> int | None:
    for line in text.splitlines():
        if line.startswith(key):
            return int(line.split()[1])
    return None


def _process_memory(base: Path) -> int | None:
    """Proportional set size in KiB (shared pages split between their users), else the resident size."""
    for name, key in (("smaps_rollup", "Pss:"), ("status", "VmRSS:")):
        try:
            size = _kib((base / name).read_text(), key)
        except (OSError, ValueError, IndexError):
            continue
        if size is not None:
            return size
    return None


def memory_of(pid: int, proc_root: Path = Path("/proc"), also=()) -> int | None:
    """Memory in bytes of a process and all its descendants (a server and its sessions), and of the
    processes in `also` and theirs (what a server started that left its tree), or None."""
    parents: dict[int, int] = {}
    for entry in proc_root.iterdir():
        if entry.name.isdigit():
            try:
                parents[int(entry.name)] = _ppid((entry / "stat").read_text())
            except (OSError, ValueError, IndexError):
                continue
    family, todo = set(), [pid, *also]
    while todo:
        current = todo.pop()
        if current in family:
            continue
        family.add(current)
        todo.extend(child for child, parent in parents.items() if parent == current)
    sizes = [size for size in (_process_memory(proc_root / str(p)) for p in sorted(family)) if size is not None]
    return sum(sizes) * 1024 if sizes else None


MAX_LINKS = 40  # symbolic links followed to a mount point, as many as the kernel follows


def mounted(path: Path, proc_root: Path = Path("/proc")) -> bool:
    """Whether something is mounted at `path`, as the kernel's table says: the path itself is not touched
    (a network disk that hangs would hang the caller). A symbolic link to a mount point counts as one."""
    try:
        table = (proc_root / "self" / "mountinfo").read_text(errors="surrogateescape")
    except OSError:
        return False
    points = {re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), point)
              for line in table.split("\n") for point in line.split(" ")[4:5]}
    for _ in range(MAX_LINKS):
        target = os.path.normpath(os.path.join(os.path.realpath(path.parent), path.name))
        if target in points:
            return True
        try:  # nothing is mounted there, so looking at it cannot hang
            path = Path(os.path.dirname(target), os.readlink(target))
        except OSError:  # not a link, or nothing there
            return False
    return False


def mem_available(proc_root: Path = Path("/proc")) -> int | None:
    """MemAvailable in bytes, or None when it cannot be read."""
    try:
        for line in (proc_root / "meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None
