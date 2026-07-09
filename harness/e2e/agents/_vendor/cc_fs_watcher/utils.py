"""
Shared utilities: constants, I/O helpers, state-file classification.
"""
from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Top-level ~/.claude paths
# ---------------------------------------------------------------------------

CLAUDE_BASE = Path.home() / ".claude"
TEAMS_DIR = CLAUDE_BASE / "teams"
TASKS_DIR = CLAUDE_BASE / "tasks"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def utcnow_iso() -> str:
    return datetime.datetime.utcnow().isoformat() + "Z"


def append_jsonl(path: Path, record: Any) -> None:
    """Append one JSON record as a line to a JSONL file. Thread-safe via flock."""
    line = json.dumps(record, default=str) + "\n"
    try:
        with open(path, "a", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX)
            except (AttributeError, OSError):
                pass
            fh.write(line)
    except OSError:
        pass


def read_jsonl(path: Path) -> list[dict]:
    """Read a JSONL file. Skips lines that fail JSON parsing."""
    records: list[dict] = []
    if not path.exists():
        return records
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    except OSError:
        pass
    return records


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def classify_state_file(path: Path) -> str:
    """Map a ~/.claude state file path to a kind label."""
    parts = set(path.parts)
    if "teams" in parts:
        if path.name == "config.json":
            return "team_config"
        if "inboxes" in parts:
            return "lock" if path.name.endswith(".lock") else "inbox"
        return "other"
    if "tasks" in parts:
        return "task"
    return "other"


def recursive_find_values(obj: Any, keys: set[str]) -> list[Any]:
    """Recursively collect values for given keys in a JSON-like object."""
    out: list[Any] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys:
                out.append(v)
            out.extend(recursive_find_values(v, keys))
    elif isinstance(obj, list):
        for item in obj:
            out.extend(recursive_find_values(item, keys))
    return out


def recursive_strings(obj: Any) -> list[str]:
    """Recursively collect all string values in a JSON-like object."""
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(recursive_strings(v))
    elif isinstance(obj, list):
        for item in obj:
            out.extend(recursive_strings(item))
    return out
