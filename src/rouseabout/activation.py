# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""The open set (the projects started on request) and how a project argument is resolved."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from rouseabout.config import PERMISSION_MODES, Paths, private_dir, write_private
from rouseabout.discovery import Candidate, labels

__all__ = ["ResolveError", "labels", "load_kept", "load_modes", "load_open", "match", "old_open_file", "resolve",
           "save_open", "saved_open"]


class ResolveError(ValueError):
    """A project argument names no project, or several."""


def old_open_file(paths: Paths) -> Path:
    """Where open.json was before 0.17.0: next to state.json, gone at a reboot."""
    return paths.state_file.parent / "open.json"


def saved_open(paths: Paths) -> Path:
    """The open.json to read: the old one until the supervisor has written the new one. UnsafeStateDir
    when the state folder is not this user's alone."""
    old = old_open_file(paths)
    return old if private_dir(old.parent) and old.exists() and not paths.open_file.exists() else paths.open_file


def _entries(path: Path) -> dict[Path, Any]:
    if not private_dir(path.parent):
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {Path(k): v for k, v in data.items() if Path(k).is_absolute()}


def _time(value: Any) -> float | None:
    """An entry's time: a number, or {"at": number, "mode": ..., "keep": true} for a project given a
    permission mode or kept open."""
    if isinstance(value, dict):
        value = value.get("at")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def load_open(path: Path) -> dict[Path, float]:
    """Opened projects and the wall time each was opened or last refreshed; {} when missing or broken."""
    times = {k: _time(v) for k, v in _entries(path).items()}
    return {k: t for k, t in times.items() if t is not None}


def load_modes(path: Path) -> dict[Path, str]:
    """The permission mode each opened project was given (the others follow [defaults])."""
    return {k: v["mode"] for k, v in _entries(path).items()
            if _time(v) is not None and isinstance(v, dict) and v.get("mode") in PERMISSION_MODES}


def load_kept(path: Path) -> set[Path]:
    """The opened projects kept open: never closed for being idle, nor to make room."""
    return {k for k, v in _entries(path).items()
            if _time(v) is not None and isinstance(v, dict) and v.get("keep") is True}


def _entry(at: float, mode: str | None, keep: bool) -> float | dict[str, Any]:
    """A project's entry: its time alone, as before 0.12.0, unless it has a mode or is kept open."""
    if mode is None and not keep:
        return at
    data: dict[str, Any] = {"at": at}
    if mode is not None:
        data["mode"] = mode
    if keep:
        data["keep"] = True
    return data


def save_open(path: Path, entries: dict[Path, float], modes: dict[Path, str] | None = None,
              kept: set[Path] | None = None) -> None:
    modes, kept = modes or {}, kept or set()
    private_dir(path.parent, create=True)
    data = {str(k): _entry(v, modes.get(k), k in kept) for k, v in sorted(entries.items())}
    write_private(path, json.dumps(data, indent=2), durable=True)


def _as_path(arg: str, home: Path, cwd: Path, paths: list[Path]) -> Path | None:
    """The folder `arg` names, when it is one: as written, else with symbolic links resolved."""
    path = home / arg[2:] if arg == "~" or arg.startswith("~/") else cwd / arg
    if not path.is_dir():
        return None
    plain = Path(os.path.abspath(path))
    return plain if plain in paths else path.resolve()


def _looks_like_path(arg: str) -> bool:
    return arg.startswith(("/", "~", "./", "../")) or arg in (".", "..")


def match(arg: str, paths: list[Path], home: Path, cwd: Path) -> list[Path]:
    """The paths `arg` names: a folder (/..., ~/..., ./..., ../...) or their last components (api,
    work/api). A name means the same from any folder: one that names several paths names them all."""
    if _looks_like_path(arg):
        folder = _as_path(arg, home, cwd, paths)
        return [folder] if folder in paths else []
    tail = tuple(part for part in arg.split("/") if part)
    if not tail:
        return []
    return [p for p in paths if p.parts[-len(tail):] == tail]


def resolve(arg: str, candidates: list[Candidate], home: Path, cwd: Path | None = None) -> Candidate:
    """The one eligible candidate `arg` names; ResolveError explains why there is none."""
    found = match(arg, [c.path for c in candidates], home, cwd or Path.cwd())
    chosen = [c for c in candidates if c.path in found]
    eligible = [c for c in chosen if c.eligible]
    if len(eligible) > 1:
        raise ResolveError(f"{arg} names several projects: {', '.join(c.label for c in eligible)}")
    if eligible:
        return eligible[0]
    if not chosen:
        raise ResolveError(f"unknown project: {arg} (see `rouseabout list`)")
    raise ResolveError("; ".join(f"{c.path} cannot be started: {c.reason}" for c in chosen))
