# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
"""What Claude Code keeps of its conversations: a transcript per session, and a record per running process."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from rouseabout.discovery import encode_project_path

# A transcript can have tens of megabytes: only its two ends are read.
HEAD = 1 << 20
TAIL = 1 << 18
TEXT_MAX = 200  # characters kept of a first message or a title
# What Claude Code writes as the user's although nobody typed it: commands, their output, notifications.
_NOT_TYPED = re.compile(r"\s*</?(?:command|local-command|bash|task|background|system|conversation|tool|assistant|"
                        r"user)\b")
_COMMAND = re.compile(r"<command-name>\s*(/[^<]+?)\s*</command-name>")
_ARGUMENTS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)


@dataclass(frozen=True)
class Conversation:
    first: str  # the first message someone wrote, or command the model answered ("": not near its start)
    title: str  # the person's title, else Claude Code's; "" without one
    cwd: str  # the folder it began in; "" when it does not say
    last_active: float  # when the last message was written


def transcript(root: Path, cwd: str | Path, session: str) -> Path:
    """The transcript of a session that runs in `cwd`; `root`: `projects` in Claude Code's configuration."""
    return root / encode_project_path(str(cwd)) / f"{session}.jsonl"


def one_line(text: str, size: int = TEXT_MAX) -> str:
    line = "".join(c for c in " ".join(text.split()) if c.isprintable())
    return line if len(line) <= size else line[:size - 1].rstrip() + "…"


def _entry(line: bytes) -> dict[str, Any]:
    try:
        data = json.loads(line)
    except ValueError:  # cut, or being written
        return {}
    return data if isinstance(data, dict) else {}


def _texts(entry: dict[str, Any]) -> list[str]:
    """The texts of a user's entry, whoever wrote them."""
    message = entry.get("message")
    if (entry.get("type") != "user" or not isinstance(message, dict)
            or any(entry.get(k) for k in ("isMeta", "isSidechain", "isCompactSummary"))):
        return []
    content = message.get("content")
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    return [b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text"
             and isinstance(b.get("text"), str)] if isinstance(blocks, list) else []


def _typed(entry: dict[str, Any]) -> str:
    """What someone wrote, when the entry is a message of theirs, else ""."""
    return one_line(" ".join(t for t in _texts(entry) if not _NOT_TYPED.match(t)))


def _command(entry: dict[str, Any]) -> str:
    """The command an entry runs, with its arguments (/review 12), else ""."""
    found = _COMMAND.search(text := " ".join(_texts(entry)))
    arguments = _ARGUMENTS.search(text)
    return one_line(f"{found[1]} {arguments[1] if arguments else ''}") if found else ""


def _answered(entry: dict[str, Any]) -> bool:
    """Whether the model wrote it: Claude Code answers some commands (/clear, /cost) by itself."""
    message = entry.get("message")
    return entry.get("type") == "assistant" and isinstance(message, dict) and message.get("model") != "<synthetic>"


def _time(entry: dict[str, Any]) -> float | None:
    if entry.get("type") not in ("user", "assistant"):
        return None
    try:
        return datetime.fromisoformat(entry["timestamp"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def _lines(file: Path, start: int, size: int) -> Iterator[bytes]:
    with open(file, "rb") as f:
        f.seek(start)
        while size > 0 and (line := f.readline(size)):
            size -= len(line)
            yield line


def read(file: Path) -> Conversation | None:
    """The conversation in a transcript; None when there is none, or nobody wrote in it."""
    first = command = cwd = custom = title = ""
    last = None
    try:
        info = os.stat(file)
        for line in _lines(file, 0, HEAD):
            entry = _entry(line)
            cwd = cwd or (entry["cwd"] if isinstance(entry.get("cwd"), str) else "")
            command = _command(entry) or command
            first = _typed(entry) or (command if _answered(entry) else "")
            if first:
                break
        if not first and info.st_size <= HEAD:
            return None
        for line in _lines(file, max(info.st_size - TAIL, 0), TAIL):
            entry = _entry(line)
            last = _time(entry) or last
            if entry.get("type") == "custom-title":
                custom = str(entry.get("customTitle") or "")
            elif entry.get("type") == "ai-title":
                title = str(entry.get("aiTitle") or "")
    except OSError:
        return None
    return Conversation(first, one_line(custom or title), cwd, last or info.st_mtime)


def started_at(pid: int, proc_root: Path = Path("/proc")) -> str:
    """A process's start time, as /proc has it; "" when there is no such process."""
    try:
        return (proc_root / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return ""


def in_use(config_dir: Path, proc_root: Path = Path("/proc")) -> set[str]:
    """The sessions that a running Claude Code has open, whoever started it (sessions/<pid>.json)."""
    found = set()
    for file in (config_dir / "sessions").glob("*.json"):
        try:
            data = _entry(file.read_bytes())
        except OSError:
            continue
        born = started_at(int(file.stem), proc_root) if file.stem.isdigit() else ""
        if born and str(data.get("procStart", born)) == born and isinstance(data.get("sessionId"), str):
            found.add(data["sessionId"])
    return found
