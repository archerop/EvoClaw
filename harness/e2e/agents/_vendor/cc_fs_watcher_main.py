#!/usr/bin/env python3
"""
Standalone in-container entry for the vendored profiler inotify/hybrid watcher.

Runs INSIDE the EvoClaw official Agent Team container, replacing the old
hand-rolled polling snapshot daemon. Uses the vendored `cc_fs_watcher` package
(byte-faithful copy of the external profiler's fs_watcher.py + utils.py), so the
emitted artifacts (state_snapshots.jsonl, file_events.jsonl,
fs_watcher_events.jsonl, captured_team_state/) are exactly what the host-side
profiler parser expects.

Lifecycle contract (mirrors the previous daemon):
    argv: <log_dir> <stop_sentinel> <team_label>
    - start the watcher over the UUID-scoped parent roots
    - poll until <stop_sentinel> appears
    - stop_fs_watcher() runs a final rescan (guaranteed closing snapshot)

stdlib-only; no external dependencies; safe in a minimal Python-3 container.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

# Watch the PARENT dirs; Claude Code writes UUID-scoped teams/<uuid>/ and
# tasks/<uuid>/ underneath. HOME=/home/fakeroot in the EvoClaw container.
_WATCH_ROOTS = [
    Path("/home/fakeroot/.claude/teams"),
    Path("/home/fakeroot/.claude/tasks"),
]

# The vendored watcher only ARCHIVES a file to captured_team_state/ when
# `expected_team_name` is a substring of the file path (`run_specific`). Claude
# Code writes UUID-scoped dirs whose names we cannot predict, so instead of the
# fabricated team name we pass the shared PATH PREFIX of every watched file. That
# makes `run_specific` true for all captured files → full content archiving,
# without modifying the byte-faithful vendored fs_watcher.py. The profiler
# discovers team names from the PATH (reports.py: "teams" in parts), so this
# annotation value is irrelevant to downstream parsing.
_CAPTURE_PREFIX = "/home/fakeroot/.claude"


# Flat watcher artifact files the profiler readiness validator expects to EXIST
# in the AT capture dir (even if empty). fs_watcher.py only creates these lazily,
# on the first append — so a run where the watcher observes no team/task
# filesystem activity (or a poll-mode fallback) would leave them absent, failing
# readiness. Create them eagerly at startup; later watcher writes append normally.
_FLAT_OUTPUT_FILES = (
    "state_snapshots.jsonl",
    "file_events.jsonl",
    "fs_watcher_events.jsonl",
)


def ensure_watcher_outputs(log_dir: Path) -> Path:
    """Create the watcher log dir, captured_team_state/, and empty flat output files.

    Idempotent and non-destructive: existing files are left untouched (never
    truncated), no synthetic records are written, and empty files are acceptable.
    Returns the log_dir for convenience. This is the single producer-side
    guarantee that both the normal and salvage copy-out paths rely on.
    """
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    # The watcher copies into captured_team_state/ without creating it.
    (log_dir / "captured_team_state").mkdir(parents=True, exist_ok=True)
    # Touch (append-mode) the flat artifacts so they exist even with zero events.
    for _name in _FLAT_OUTPUT_FILES:
        (log_dir / _name).touch(exist_ok=True)
    return log_dir


def main() -> int:
    if len(sys.argv) < 4:
        print(
            "usage: cc_fs_watcher_main.py <log_dir> <stop_sentinel> <team_label>",
            file=sys.stderr,
        )
        return 1

    log_dir = Path(sys.argv[1])
    stop_sentinel = Path(sys.argv[2])
    team_label = sys.argv[3]
    # Guarantee the readiness-required flat files + captured_team_state/ exist
    # before the watcher starts (empty is fine; later writes append).
    ensure_watcher_outputs(log_dir)

    # The vendored package lives next to this script.
    pkg_parent = str(Path(__file__).resolve().parent)
    if pkg_parent not in sys.path:
        sys.path.insert(0, pkg_parent)
    from cc_fs_watcher.fs_watcher import start_fs_watcher, stop_fs_watcher

    start_time = time.time()
    threads, stats = start_fs_watcher(
        log_root=log_dir,
        start_time=start_time,
        run_id=team_label,
        work_root=log_dir,
        poll_interval=0.5,
        expected_team_name=_CAPTURE_PREFIX,  # path-prefix → archive everything under roots
        requested_mode="auto",  # → hybrid on Linux (inotify), else poll
        watch_roots=_WATCH_ROOTS,
    )
    print(
        f"[cc_fs_watcher] started mode={stats.actual_mode} "
        f"inotify={stats.inotify_available} roots={[str(r) for r in _WATCH_ROOTS]}",
        file=sys.stderr,
    )

    try:
        while not stop_sentinel.exists():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass

    stop_fs_watcher(
        threads, stats, log_dir, start_time, team_label, log_dir,
        _CAPTURE_PREFIX, _WATCH_ROOTS,
    )
    print(
        f"[cc_fs_watcher] stopped; final rescan complete "
        f"(inotify_captures={stats.inotify_capture_count} "
        f"poll_captures={stats.polling_capture_count})",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
