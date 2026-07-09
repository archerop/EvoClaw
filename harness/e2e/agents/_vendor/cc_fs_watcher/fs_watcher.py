"""
Filesystem watcher: inotify (Linux), polling, and hybrid modes.
FsWatcherStats dataclass. Watcher self-test.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import select
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .utils import (
    CLAUDE_BASE, TEAMS_DIR, TASKS_DIR,
    utcnow_iso, append_jsonl, sha256_bytes, classify_state_file,
)

# ---------------------------------------------------------------------------
# inotify event mask constants
# ---------------------------------------------------------------------------

_IN_ACCESS        = 0x00000001
_IN_MODIFY        = 0x00000002
_IN_ATTRIB        = 0x00000004
_IN_CLOSE_WRITE   = 0x00000008
_IN_CLOSE_NOWRITE = 0x00000010
_IN_OPEN          = 0x00000020
_IN_MOVED_FROM    = 0x00000040
_IN_MOVED_TO      = 0x00000080
_IN_CREATE        = 0x00000100
_IN_DELETE        = 0x00000200
_IN_DELETE_SELF   = 0x00000400
_IN_MOVE_SELF     = 0x00000800
_IN_UNMOUNT       = 0x00002000
_IN_Q_OVERFLOW    = 0x00004000
_IN_IGNORED       = 0x00008000
_IN_ISDIR         = 0x40000000

_IN_WATCH_MASK = (
    _IN_CREATE | _IN_MODIFY | _IN_CLOSE_WRITE | _IN_MOVED_TO | _IN_MOVED_FROM
    | _IN_DELETE | _IN_ATTRIB | _IN_DELETE_SELF | _IN_MOVE_SELF
)

_IN_MASK_NAMES: dict = {
    _IN_ACCESS: "IN_ACCESS", _IN_MODIFY: "IN_MODIFY", _IN_ATTRIB: "IN_ATTRIB",
    _IN_CLOSE_WRITE: "IN_CLOSE_WRITE", _IN_CLOSE_NOWRITE: "IN_CLOSE_NOWRITE",
    _IN_OPEN: "IN_OPEN", _IN_MOVED_FROM: "IN_MOVED_FROM", _IN_MOVED_TO: "IN_MOVED_TO",
    _IN_CREATE: "IN_CREATE", _IN_DELETE: "IN_DELETE",
    _IN_DELETE_SELF: "IN_DELETE_SELF", _IN_MOVE_SELF: "IN_MOVE_SELF",
    _IN_UNMOUNT: "IN_UNMOUNT", _IN_Q_OVERFLOW: "IN_Q_OVERFLOW",
    _IN_IGNORED: "IN_IGNORED", _IN_ISDIR: "IN_ISDIR",
}

_INOTIFY_EVENT_FMT = "iIII"
_INOTIFY_EVENT_HDR = struct.calcsize(_INOTIFY_EVENT_FMT)


def _mask_to_names(mask: int) -> list:
    return [nm for bit, nm in sorted(_IN_MASK_NAMES.items()) if mask & bit]


def _inotify_event_type(mask: int) -> str:
    if mask & _IN_Q_OVERFLOW:
        return "overflow"
    if mask & _IN_IGNORED:
        return "ignored"
    if mask & _IN_CREATE:
        return "create"
    if mask & _IN_CLOSE_WRITE:
        return "close_write"
    if mask & _IN_MOVED_TO:
        return "moved_to"
    if mask & _IN_MOVED_FROM:
        return "moved_from"
    if mask & (_IN_DELETE | _IN_DELETE_SELF):
        return "delete"
    if mask & _IN_MODIFY:
        return "modify"
    if mask & _IN_ATTRIB:
        return "attrib"
    if mask & (_IN_MOVE_SELF | _IN_UNMOUNT):
        return "delete"
    return "unknown"


# ---------------------------------------------------------------------------
# inotify availability probe
# ---------------------------------------------------------------------------

_INOTIFY_AVAILABLE: bool = False
_INOTIFY_BACKEND: str = "none"
_INOTIFY_LIBC: Any = None

try:
    _libc_name = ctypes.util.find_library("c") or "libc.so.6"
    _libc = ctypes.CDLL(_libc_name, use_errno=True)
    _probe_fd = _libc.inotify_init1(0o2000000)
    if _probe_fd >= 0:
        os.close(_probe_fd)
        _INOTIFY_AVAILABLE = True
        _INOTIFY_BACKEND = "ctypes"
        _INOTIFY_LIBC = _libc
    del _probe_fd, _libc, _libc_name
except Exception:
    pass


# ---------------------------------------------------------------------------
# FsWatcherStats
# ---------------------------------------------------------------------------

@dataclass
class FsWatcherStats:
    requested_mode: str = "auto"
    actual_mode: str = "poll"
    inotify_available: bool = False
    inotify_backend: str = "none"
    inotify_fallback_reason: str = ""
    inotify_watch_root_count: int = 0
    inotify_watch_dir_count: int = 0
    inotify_event_count: int = 0
    inotify_overflow_count: int = 0
    inotify_capture_count: int = 0
    polling_capture_count: int = 0
    polling_reconciliation_count: int = 0
    polling_reconciliation_interval_sec: float = 0.0
    fs_watcher_events_path: str = ""
    state_snapshot_capture_sources: dict = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def to_summary_dict(self) -> dict:
        return {
            "fs_watcher_requested_mode": self.requested_mode,
            "fs_watcher_actual_mode": self.actual_mode,
            "inotify_available": self.inotify_available,
            "inotify_backend": self.inotify_backend,
            "inotify_watch_root_count": self.inotify_watch_root_count,
            "inotify_watch_dir_count": self.inotify_watch_dir_count,
            "inotify_event_count": self.inotify_event_count,
            "inotify_overflow_count": self.inotify_overflow_count,
            "inotify_capture_count": self.inotify_capture_count,
            "polling_capture_count": self.polling_capture_count,
            "polling_reconciliation_count": self.polling_reconciliation_count,
            "fs_watcher_fallback_reason": self.inotify_fallback_reason,
            "fs_watcher_events_path": self.fs_watcher_events_path,
            "state_snapshot_capture_sources": dict(self.state_snapshot_capture_sources),
        }

    def _inc(self, field_name: str, delta: int = 1) -> None:
        with self._lock:
            setattr(self, field_name, getattr(self, field_name) + delta)

    def _inc_source(self, source: str) -> None:
        with self._lock:
            self.state_snapshot_capture_sources[source] = (
                self.state_snapshot_capture_sources.get(source, 0) + 1
            )


# ---------------------------------------------------------------------------
# Shared stop events
# ---------------------------------------------------------------------------

_SNAP_STOP = threading.Event()
_WATCHER_STOP = threading.Event()


# ---------------------------------------------------------------------------
# Polling snapshot worker
# ---------------------------------------------------------------------------

def _snapshot_worker(
    log_root: Path,
    start_time: float,
    run_id: str,
    work_root: Path,
    poll_interval: float,
    expected_team_name: str = "",
    watcher_stats: "Optional[FsWatcherStats]" = None,
    stop_event: "Optional[threading.Event]" = None,
) -> None:
    if stop_event is None:
        stop_event = _SNAP_STOP
    state_snap_path = log_root / "state_snapshots.jsonl"
    file_events_path = log_root / "file_events.jsonl"
    capture_dir = log_root / "captured_team_state"
    seen: dict[str, float] = {}
    _copy_seq = 0
    last_captured_sha256_by_path: dict[str, str] = {}

    watch_dirs = [TEAMS_DIR, TASKS_DIR]

    while not stop_event.is_set():
        now = time.time()

        for watch_dir in watch_dirs:
            if not watch_dir.exists():
                continue
            try:
                all_paths = list(watch_dir.rglob("*"))
            except OSError:
                continue

            for fpath in all_paths:
                if not fpath.is_file():
                    continue
                try:
                    stat = fpath.stat()
                except OSError:
                    continue

                key_str = str(fpath)
                run_specific = bool(expected_team_name and expected_team_name in key_str)
                if not run_specific and stat.st_mtime < start_time - 1.0:
                    continue
                if stat.st_size > 524288:
                    continue

                key = key_str
                prev_mtime = seen.get(key)
                is_new = prev_mtime is None
                is_changed = not is_new and abs(stat.st_mtime - prev_mtime) > 0.01

                if not (is_new or is_changed):
                    continue

                seen[key] = stat.st_mtime
                event_kind = "created" if is_new else "modified"
                kind = classify_state_file(fpath)
                ts = utcnow_iso()

                raw_bytes: Optional[bytes] = None
                parsed: Optional[Any] = None
                parse_error: Optional[str] = None
                digest: Optional[str] = None
                try:
                    raw_bytes = fpath.read_bytes()
                    digest = sha256_bytes(raw_bytes)
                    parsed = json.loads(raw_bytes)
                except json.JSONDecodeError as e:
                    parse_error = str(e)
                except OSError:
                    pass

                captured_to: Optional[str] = None
                capture_skipped_duplicate = False
                if run_specific and raw_bytes is not None:
                    assert digest is not None
                    if last_captured_sha256_by_path.get(key) == digest:
                        capture_skipped_duplicate = True
                    else:
                        _copy_seq += 1
                        ts_tag = ts.replace("-", "").replace(":", "").replace(".", "")[:15]
                        try:
                            rel_suffix = str(fpath.relative_to(CLAUDE_BASE)).replace("/", "_")
                        except ValueError:
                            rel_suffix = key_str.replace("/", "_").lstrip("_")
                        if len(rel_suffix) > 120:
                            rel_suffix = rel_suffix[-120:]
                        capture_name = f"{_copy_seq:06d}_{ts_tag}_{rel_suffix}"
                        capture_dest = capture_dir / capture_name
                        try:
                            capture_dest.write_bytes(raw_bytes)
                            captured_to = str(capture_dest)
                            last_captured_sha256_by_path[key] = digest
                        except OSError:
                            pass

                snap: dict[str, Any] = {
                    "timestamp": ts,
                    "path": key,
                    "kind": kind,
                    "exists": True,
                    "size_bytes": stat.st_size,
                    "mtime": stat.st_mtime,
                    "sha256": digest,
                    "parsed_json": parsed,
                    "parse_error": parse_error,
                    "capture_source": "polling",
                    "timestamp_precision": "poll_interval",
                }
                if captured_to is not None:
                    snap["captured_to"] = captured_to
                if capture_skipped_duplicate:
                    snap["capture_skipped_duplicate"] = True
                append_jsonl(state_snap_path, snap)

                evt = {
                    "timestamp": ts,
                    "event": event_kind,
                    "path": key,
                    "kind": kind,
                    "size_bytes": stat.st_size,
                    "capture_source": "polling",
                }
                append_jsonl(file_events_path, evt)
                if watcher_stats is not None:
                    watcher_stats._inc("polling_capture_count")
                    watcher_stats._inc_source("polling")

        stop_event.wait(timeout=poll_interval)


def start_snapshot_thread(
    log_root: Path,
    start_time: float,
    run_id: str,
    work_root: Path,
    poll_interval: float,
    expected_team_name: str = "",
    watcher_stats: "Optional[FsWatcherStats]" = None,
    stop_event: "Optional[threading.Event]" = None,
) -> threading.Thread:
    ev = stop_event if stop_event is not None else _SNAP_STOP
    ev.clear()
    t = threading.Thread(
        target=_snapshot_worker,
        args=(log_root, start_time, run_id, work_root, poll_interval,
              expected_team_name, watcher_stats, ev),
        daemon=True,
    )
    t.start()
    return t


def stop_snapshot_thread(thread: threading.Thread) -> None:
    _SNAP_STOP.set()
    thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# inotify helpers
# ---------------------------------------------------------------------------

def _inotify_add_watch_recursive(
    ifd: int,
    root: Path,
    wd_to_path: dict,
    path_to_wd: dict,
) -> int:
    count = 0
    dirs_to_watch = []
    if root.is_dir():
        dirs_to_watch.append(root)
        try:
            for p in root.rglob("*"):
                if p.is_dir():
                    dirs_to_watch.append(p)
        except OSError:
            pass
    for d in dirs_to_watch:
        if d in path_to_wd:
            continue
        try:
            wd = _INOTIFY_LIBC.inotify_add_watch(
                ifd, str(d).encode(), _IN_WATCH_MASK
            )
        except Exception:
            continue
        if wd >= 0:
            wd_to_path[wd] = d
            path_to_wd[d] = wd
            count += 1
    return count


def _make_fs_watcher_event(
    source: str,
    event_type: str,
    path: str,
    is_dir: bool,
    watch_root: str,
    mask: int,
    cookie: int,
    wd: int,
    expected_team_name: str,
    start_time: float,
) -> dict:
    fpath = Path(path)
    kind = classify_state_file(fpath) if not is_dir else "dir"
    run_window_match = False
    if fpath.exists():
        try:
            run_window_match = fpath.stat().st_mtime >= start_time - 1.0
        except OSError:
            pass
    team_match = bool(expected_team_name and expected_team_name in path)
    return {
        "timestamp": utcnow_iso(),
        "source": source,
        "event_type": event_type,
        "path": path,
        "kind": kind,
        "is_dir": is_dir,
        "watch_descriptor": wd,
        "watch_root": watch_root,
        "mask": mask,
        "mask_names": _mask_to_names(mask),
        "cookie": cookie,
        "expected_team_name_match": team_match,
        "run_window_match": run_window_match,
    }


def _inotify_capture_file(
    fpath: Path,
    mask: int,
    cookie: int,
    wd: int,
    watch_root: str,
    start_time: float,
    expected_team_name: str,
    log_root: Path,
    state_snap_path: Path,
    file_events_path: Path,
    capture_dir: Path,
    seen: dict,
    last_captured_sha256_by_path: dict,
    copy_seq_ref: list,
    watcher_stats: "Optional[FsWatcherStats]",
    event_type: str,
) -> None:
    key_str = str(fpath)
    run_specific = bool(expected_team_name and expected_team_name in key_str)
    kind = classify_state_file(fpath)

    if not fpath.exists():
        ts = utcnow_iso()
        snap: dict = {
            "timestamp": ts,
            "path": key_str,
            "kind": kind,
            "exists": False,
            "capture_source": "inotify",
            "watch_event_type": event_type,
            "watch_event_mask_names": _mask_to_names(mask),
            "watch_cookie": cookie,
            "timestamp_precision": "event",
        }
        append_jsonl(state_snap_path, snap)
        evt = {
            "timestamp": ts,
            "event": "deleted",
            "path": key_str,
            "kind": kind,
            "size_bytes": 0,
            "capture_source": "inotify",
            "watch_event_type": event_type,
        }
        append_jsonl(file_events_path, evt)
        seen.pop(key_str, None)
        last_captured_sha256_by_path.pop(key_str, None)
        if watcher_stats is not None:
            watcher_stats._inc("inotify_capture_count")
            watcher_stats._inc_source("inotify")
        return

    try:
        stat = fpath.stat()
    except OSError:
        return

    if not run_specific and stat.st_mtime < start_time - 1.0:
        return
    if stat.st_size > 524288:
        return

    prev_mtime = seen.get(key_str)
    seen[key_str] = stat.st_mtime
    is_new = prev_mtime is None
    event_kind = "created" if is_new else "modified"

    raw_bytes: Optional[bytes] = None
    parsed: Optional[Any] = None
    parse_error: Optional[str] = None
    digest: Optional[str] = None
    try:
        raw_bytes = fpath.read_bytes()
        digest = sha256_bytes(raw_bytes)
        parsed = json.loads(raw_bytes)
    except json.JSONDecodeError as e:
        parse_error = str(e)
    except OSError:
        return

    captured_to: Optional[str] = None
    capture_skipped_duplicate = False
    if run_specific and raw_bytes is not None:
        assert digest is not None
        if last_captured_sha256_by_path.get(key_str) == digest:
            capture_skipped_duplicate = True
        else:
            copy_seq_ref[0] += 1
            ts_tag = utcnow_iso().replace("-", "").replace(":", "").replace(".", "")[:15]
            try:
                rel_suffix = str(fpath.relative_to(CLAUDE_BASE)).replace("/", "_")
            except ValueError:
                rel_suffix = key_str.replace("/", "_").lstrip("_")
            if len(rel_suffix) > 120:
                rel_suffix = rel_suffix[-120:]
            capture_name = f"{copy_seq_ref[0]:06d}_{ts_tag}_{rel_suffix}"
            capture_dest = capture_dir / capture_name
            try:
                capture_dest.write_bytes(raw_bytes)
                captured_to = str(capture_dest)
                last_captured_sha256_by_path[key_str] = digest
            except OSError:
                pass

    ts = utcnow_iso()
    snap = {
        "timestamp": ts,
        "path": key_str,
        "kind": kind,
        "exists": True,
        "size_bytes": stat.st_size,
        "mtime": stat.st_mtime,
        "sha256": digest,
        "parsed_json": parsed,
        "parse_error": parse_error,
        "capture_source": "inotify",
        "watch_event_type": event_type,
        "watch_event_mask_names": _mask_to_names(mask),
        "watch_cookie": cookie,
        "timestamp_precision": "event",
    }
    if captured_to is not None:
        snap["captured_to"] = captured_to
    if capture_skipped_duplicate:
        snap["capture_skipped_duplicate"] = True
    append_jsonl(state_snap_path, snap)

    evt = {
        "timestamp": ts,
        "event": event_kind,
        "path": key_str,
        "kind": kind,
        "size_bytes": stat.st_size,
        "capture_source": "inotify",
        "watch_event_type": event_type,
    }
    append_jsonl(file_events_path, evt)
    if watcher_stats is not None:
        watcher_stats._inc("inotify_capture_count")
        watcher_stats._inc_source("inotify")


def _inotify_rescan(
    ifd: int,
    watch_roots: list,
    wd_to_path: dict,
    path_to_wd: dict,
    start_time: float,
    expected_team_name: str,
    log_root: Path,
    state_snap_path: Path,
    file_events_path: Path,
    fs_events_path: Path,
    capture_dir: Path,
    seen: dict,
    last_captured_sha256_by_path: dict,
    copy_seq_ref: list,
    watcher_stats: "Optional[FsWatcherStats]",
    source: str,
) -> None:
    """Full rescan of watch_roots — used after overflow or at startup."""
    for root in watch_roots:
        if not Path(root).is_dir():
            continue
        if ifd >= 0:
            new_count = _inotify_add_watch_recursive(ifd, Path(root), wd_to_path, path_to_wd)
            if new_count and watcher_stats:
                watcher_stats._inc("inotify_watch_dir_count", new_count)
        try:
            for fpath in Path(root).rglob("*"):
                if not fpath.is_file():
                    continue
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                key_str = str(fpath)
                run_specific = bool(expected_team_name and expected_team_name in key_str)
                if not run_specific and st.st_mtime < start_time - 1.0:
                    continue
                if st.st_size > 524288:
                    continue
                raw_bytes: Optional[bytes] = None
                parsed: Optional[Any] = None
                parse_error: Optional[str] = None
                digest: Optional[str] = None
                try:
                    raw_bytes = fpath.read_bytes()
                    digest = sha256_bytes(raw_bytes)
                    parsed = json.loads(raw_bytes)
                except json.JSONDecodeError as e:
                    parse_error = str(e)
                except OSError:
                    continue
                if digest and last_captured_sha256_by_path.get(key_str) == digest:
                    continue
                if raw_bytes and digest and run_specific:
                    copy_seq_ref[0] += 1
                    ts_tag = utcnow_iso().replace("-", "").replace(":", "").replace(".", "")[:15]
                    try:
                        rel_suffix = str(fpath.relative_to(CLAUDE_BASE)).replace("/", "_")
                    except ValueError:
                        rel_suffix = key_str.replace("/", "_").lstrip("_")
                    if len(rel_suffix) > 120:
                        rel_suffix = rel_suffix[-120:]
                    dest = capture_dir / f"{copy_seq_ref[0]:06d}_{ts_tag}_{rel_suffix}"
                    try:
                        dest.write_bytes(raw_bytes)
                        last_captured_sha256_by_path[key_str] = digest
                    except OSError:
                        pass
                ts_now = utcnow_iso()
                prev_mtime = seen.get(key_str)
                seen[key_str] = st.st_mtime
                ev_kind = "created" if prev_mtime is None else "modified"
                snap = {
                    "timestamp": ts_now,
                    "path": key_str,
                    "kind": classify_state_file(fpath),
                    "exists": True,
                    "size_bytes": st.st_size,
                    "mtime": st.st_mtime,
                    "sha256": digest,
                    "parsed_json": parsed,
                    "parse_error": parse_error,
                    "capture_source": source,
                    "timestamp_precision": (
                        "after_overflow_rescan" if source == "overflow_rescan"
                        else "poll_interval"
                    ),
                }
                append_jsonl(state_snap_path, snap)
                evt = {
                    "timestamp": ts_now,
                    "event": ev_kind,
                    "path": key_str,
                    "kind": classify_state_file(fpath),
                    "size_bytes": st.st_size,
                    "capture_source": source,
                }
                append_jsonl(file_events_path, evt)
                if watcher_stats is not None:
                    if source == "overflow_rescan":
                        watcher_stats._inc_source("overflow_rescan")
                    else:
                        watcher_stats._inc("polling_capture_count")
                        watcher_stats._inc_source(source)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# inotify worker thread
# ---------------------------------------------------------------------------

def _inotify_worker(
    log_root: Path,
    start_time: float,
    run_id: str,
    work_root: Path,
    expected_team_name: str,
    watcher_stats: "FsWatcherStats",
    watch_roots: "Optional[list[Path]]" = None,
) -> None:
    """
    Background thread: event-driven filesystem watcher using Linux inotify.

    Important limitations (preserved blackbox boundaries):
    - inotify CLOSE_WRITE on an inbox file shows content change, NOT the
      semantic readUnreadMessages or writeToMailbox call timing.
    - file event timestamps are OS-level and do NOT correspond to CC runtime
      function call/return boundaries.
    """
    if watch_roots is None:
        watch_roots = [TEAMS_DIR, TASKS_DIR]

    state_snap_path = log_root / "state_snapshots.jsonl"
    file_events_path = log_root / "file_events.jsonl"
    fs_events_path = log_root / "fs_watcher_events.jsonl"
    capture_dir = log_root / "captured_team_state"

    watcher_stats.fs_watcher_events_path = str(fs_events_path)

    seen: dict[str, float] = {}
    last_captured_sha256_by_path: dict[str, str] = {}
    copy_seq_ref = [0]

    wd_to_path: dict[int, Path] = {}
    path_to_wd: dict[Path, int] = {}

    ifd = _INOTIFY_LIBC.inotify_init1(0o2000000)
    if ifd < 0:
        watcher_stats.inotify_fallback_reason = "inotify_init1 failed"
        return

    try:
        total_added = 0
        for root in watch_roots:
            if root.is_dir():
                count = _inotify_add_watch_recursive(ifd, root, wd_to_path, path_to_wd)
                total_added += count
                watcher_stats.inotify_watch_root_count += 1
                _inotify_rescan(
                    ifd, [root], wd_to_path, path_to_wd, start_time,
                    expected_team_name, log_root, state_snap_path, file_events_path,
                    fs_events_path, capture_dir, seen, last_captured_sha256_by_path,
                    copy_seq_ref, watcher_stats, "startup_scan",
                )
            else:
                fe = _make_fs_watcher_event(
                    "startup_scan", "unknown", str(root), True, str(root),
                    0, 0, -1, expected_team_name, start_time,
                )
                fe["note"] = "watch root not found at startup — will retry on creation"
                append_jsonl(fs_events_path, fe)

        with watcher_stats._lock:
            watcher_stats.inotify_watch_dir_count = total_added

        buf_size = 65536
        while not _WATCHER_STOP.is_set():
            try:
                r, _, _ = select.select([ifd], [], [], 1.0)
            except (ValueError, OSError):
                break
            if not r:
                continue

            try:
                buf = os.read(ifd, buf_size)
            except OSError:
                break

            offset = 0
            while offset + _INOTIFY_EVENT_HDR <= len(buf):
                wd_ev, mask, cookie, name_len = struct.unpack_from(
                    _INOTIFY_EVENT_FMT, buf, offset
                )
                offset += _INOTIFY_EVENT_HDR
                name = ""
                if name_len > 0:
                    raw_name = buf[offset:offset + name_len]
                    name = raw_name.rstrip(b"\x00").decode("utf-8", errors="replace")
                offset += name_len

                watcher_stats._inc("inotify_event_count")

                is_dir = bool(mask & _IN_ISDIR)
                event_type = _inotify_event_type(mask)
                watch_root = str(wd_to_path.get(wd_ev, ""))

                if mask & _IN_Q_OVERFLOW:
                    watcher_stats._inc("inotify_overflow_count")
                    overflow_rec = _make_fs_watcher_event(
                        "overflow_rescan", "overflow", watch_root, False,
                        watch_root, mask, cookie, wd_ev, expected_team_name, start_time,
                    )
                    append_jsonl(fs_events_path, overflow_rec)
                    _inotify_rescan(
                        ifd, list(watch_roots), wd_to_path, path_to_wd, start_time,
                        expected_team_name, log_root, state_snap_path, file_events_path,
                        fs_events_path, capture_dir, seen, last_captured_sha256_by_path,
                        copy_seq_ref, watcher_stats, "overflow_rescan",
                    )
                    continue

                if mask & _IN_IGNORED:
                    p = wd_to_path.pop(wd_ev, None)
                    if p:
                        path_to_wd.pop(p, None)
                    continue

                if wd_ev not in wd_to_path:
                    continue

                parent = wd_to_path[wd_ev]
                fpath = parent / name if name else parent

                fe = _make_fs_watcher_event(
                    "inotify", event_type, str(fpath), is_dir,
                    watch_root, mask, cookie, wd_ev, expected_team_name, start_time,
                )
                append_jsonl(fs_events_path, fe)

                if is_dir:
                    if mask & (_IN_CREATE | _IN_MOVED_TO):
                        new_count = _inotify_add_watch_recursive(
                            ifd, fpath, wd_to_path, path_to_wd
                        )
                        if new_count:
                            watcher_stats._inc("inotify_watch_dir_count", new_count)
                            _inotify_rescan(
                                ifd, [fpath], wd_to_path, path_to_wd, start_time,
                                expected_team_name, log_root, state_snap_path,
                                file_events_path, fs_events_path, capture_dir, seen,
                                last_captured_sha256_by_path, copy_seq_ref,
                                watcher_stats, "inotify",
                            )
                    elif mask & (_IN_DELETE | _IN_DELETE_SELF | _IN_MOVED_FROM | _IN_MOVE_SELF):
                        wd_gone = path_to_wd.pop(fpath, None)
                        if wd_gone is not None:
                            wd_to_path.pop(wd_gone, None)
                            try:
                                _INOTIFY_LIBC.inotify_rm_watch(ifd, wd_gone)
                            except Exception:
                                pass
                else:
                    if event_type in ("create", "modify", "close_write", "moved_to",
                                      "moved_from", "delete", "attrib"):
                        _inotify_capture_file(
                            fpath, mask, cookie, wd_ev, watch_root, start_time,
                            expected_team_name, log_root, state_snap_path,
                            file_events_path, capture_dir, seen,
                            last_captured_sha256_by_path, copy_seq_ref,
                            watcher_stats, event_type,
                        )

    finally:
        try:
            os.close(ifd)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Hybrid reconciliation worker
# ---------------------------------------------------------------------------

def _hybrid_reconcile_worker(
    log_root: Path,
    start_time: float,
    run_id: str,
    work_root: Path,
    reconcile_interval: float,
    expected_team_name: str,
    watcher_stats: "FsWatcherStats",
    watch_roots: "Optional[list[Path]]" = None,
) -> None:
    if watch_roots is None:
        watch_roots = [TEAMS_DIR, TASKS_DIR]

    state_snap_path = log_root / "state_snapshots.jsonl"
    file_events_path = log_root / "file_events.jsonl"
    seen: dict[str, float] = {}
    last_captured_sha256: dict[str, str] = {}
    copy_seq_ref = [100000]

    while not _WATCHER_STOP.is_set():
        _WATCHER_STOP.wait(timeout=reconcile_interval)
        if _WATCHER_STOP.is_set():
            break
        watcher_stats._inc("polling_reconciliation_count")
        for root in watch_roots:
            if not root.is_dir():
                continue
            try:
                for fpath in root.rglob("*"):
                    if not fpath.is_file():
                        continue
                    try:
                        st = fpath.stat()
                    except OSError:
                        continue
                    key_str = str(fpath)
                    run_specific = bool(expected_team_name and expected_team_name in key_str)
                    if not run_specific and st.st_mtime < start_time - 1.0:
                        continue
                    if st.st_size > 524288:
                        continue
                    prev_mtime = seen.get(key_str)
                    if prev_mtime is not None and abs(st.st_mtime - prev_mtime) < 0.01:
                        continue
                    seen[key_str] = st.st_mtime
                    try:
                        raw_bytes = fpath.read_bytes()
                        digest = sha256_bytes(raw_bytes)
                    except OSError:
                        continue
                    if last_captured_sha256.get(key_str) == digest:
                        continue
                    last_captured_sha256[key_str] = digest
                    ts_now = utcnow_iso()
                    snap = {
                        "timestamp": ts_now,
                        "path": key_str,
                        "kind": classify_state_file(fpath),
                        "exists": True,
                        "size_bytes": st.st_size,
                        "mtime": st.st_mtime,
                        "sha256": digest,
                        "capture_source": "polling",
                        "timestamp_precision": "poll_interval",
                    }
                    try:
                        snap["parsed_json"] = json.loads(raw_bytes)
                    except (json.JSONDecodeError, OSError):
                        pass
                    if run_specific:
                        copy_seq_ref[0] += 1
                        ts_tag = ts_now.replace("-", "").replace(":", "").replace(".", "")[:15]
                        try:
                            rel_suffix = str(fpath.relative_to(CLAUDE_BASE)).replace("/", "_")
                        except ValueError:
                            rel_suffix = key_str.replace("/", "_").lstrip("_")
                        if len(rel_suffix) > 120:
                            rel_suffix = rel_suffix[-120:]
                        dest = (log_root / "captured_team_state" /
                                f"{copy_seq_ref[0]:06d}_{ts_tag}_{rel_suffix}")
                        try:
                            dest.write_bytes(raw_bytes)
                            snap["captured_to"] = str(dest)
                        except OSError:
                            pass
                    append_jsonl(state_snap_path, snap)
                    watcher_stats._inc("polling_capture_count")
                    watcher_stats._inc_source("polling")
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Public start/stop API
# ---------------------------------------------------------------------------

def start_fs_watcher(
    log_root: Path,
    start_time: float,
    run_id: str,
    work_root: Path,
    poll_interval: float,
    expected_team_name: str = "",
    requested_mode: str = "auto",
    watch_roots: "Optional[list[Path]]" = None,
) -> "tuple[list[threading.Thread], FsWatcherStats]":
    """
    Start the filesystem watcher in the requested mode.
    Returns (threads, watcher_stats).
    """
    stats = FsWatcherStats(
        requested_mode=requested_mode,
        inotify_available=_INOTIFY_AVAILABLE,
        inotify_backend=_INOTIFY_BACKEND,
    )

    actual_mode = requested_mode
    if requested_mode == "auto":
        if _INOTIFY_AVAILABLE:
            actual_mode = "hybrid"
        else:
            actual_mode = "poll"
            stats.inotify_fallback_reason = (
                "inotify not available on this platform — falling back to poll"
            )
    elif requested_mode == "inotify" and not _INOTIFY_AVAILABLE:
        raise RuntimeError(
            "fs-watch-mode=inotify requested but inotify is not available "
            f"(backend={_INOTIFY_BACKEND}). "
            "Run on Linux or use --fs-watch-mode auto."
        )
    elif requested_mode == "hybrid" and not _INOTIFY_AVAILABLE:
        actual_mode = "poll"
        stats.inotify_fallback_reason = (
            "hybrid requested but inotify not available — using poll only"
        )

    stats.actual_mode = actual_mode
    threads: list[threading.Thread] = []

    if actual_mode == "poll":
        _SNAP_STOP.clear()
        t = threading.Thread(
            target=_snapshot_worker,
            args=(log_root, start_time, run_id, work_root, poll_interval,
                  expected_team_name, stats, _SNAP_STOP),
            daemon=True,
            name="fs-poll",
        )
        t.start()
        threads.append(t)

    elif actual_mode in ("inotify", "hybrid"):
        _WATCHER_STOP.clear()
        ti = threading.Thread(
            target=_inotify_worker,
            args=(log_root, start_time, run_id, work_root, expected_team_name,
                  stats, watch_roots),
            daemon=True,
            name="fs-inotify",
        )
        ti.start()
        threads.append(ti)

        if actual_mode == "hybrid":
            reconcile_interval = max(2.0, poll_interval * 5.0)
            stats.polling_reconciliation_interval_sec = reconcile_interval
            tr = threading.Thread(
                target=_hybrid_reconcile_worker,
                args=(log_root, start_time, run_id, work_root, reconcile_interval,
                      expected_team_name, stats, watch_roots),
                daemon=True,
                name="fs-reconcile",
            )
            tr.start()
            threads.append(tr)

    return threads, stats


def stop_fs_watcher(
    threads: "list[threading.Thread]",
    watcher_stats: "FsWatcherStats",
    log_root: Path,
    start_time: float,
    run_id: str,
    work_root: Path,
    expected_team_name: str = "",
    watch_roots: "Optional[list[Path]]" = None,
) -> None:
    actual_mode = watcher_stats.actual_mode

    if actual_mode == "poll":
        _SNAP_STOP.set()
    else:
        _WATCHER_STOP.set()

    for t in threads:
        t.join(timeout=5.0)

    _roots = watch_roots or [TEAMS_DIR, TASKS_DIR]
    state_snap_path = log_root / "state_snapshots.jsonl"
    file_events_path = log_root / "file_events.jsonl"
    capture_dir = log_root / "captured_team_state"
    last_captured: dict[str, str] = {}
    copy_seq_ref = [900000]
    seen_final: dict[str, float] = {}
    dummy_wd: dict = {}
    _inotify_rescan(
        -1, list(_roots), dummy_wd, {}, start_time, expected_team_name,
        log_root, state_snap_path, file_events_path,
        log_root / "fs_watcher_events.jsonl", capture_dir, seen_final, last_captured,
        copy_seq_ref, None, "final_snapshot",
    )
    if actual_mode != "poll":
        fe_path = log_root / "fs_watcher_events.jsonl"
        marker = {
            "timestamp": utcnow_iso(),
            "source": "final_snapshot",
            "event_type": "rescan",
            "path": "",
            "kind": "other",
            "is_dir": False,
            "watch_descriptor": -1,
            "watch_root": "",
            "mask": 0,
            "mask_names": [],
            "cookie": 0,
            "expected_team_name_match": False,
            "run_window_match": False,
        }
        append_jsonl(fe_path, marker)


# ---------------------------------------------------------------------------
# Watcher self-test
# ---------------------------------------------------------------------------

def run_watcher_self_test(temp_root: "Optional[Path]" = None) -> bool:
    """
    Create a temp fake ~/.claude-like tree, run the watcher, and verify captures.
    Returns True on success.
    Does NOT call Claude or spend API credits.
    """
    import tempfile
    import time as _time

    test_root = temp_root or Path(tempfile.mkdtemp(prefix="cc-watcher-self-test-"))
    teams_root = test_root / "teams"
    tasks_root = test_root / "tasks"
    log_root = test_root / "log"
    for d in [teams_root / "team-test" / "inboxes", tasks_root / "team-test",
               log_root / "captured_team_state"]:
        d.mkdir(parents=True, exist_ok=True)

    print(f"[self-test] temp root: {test_root}")

    if not _INOTIFY_AVAILABLE:
        print("[self-test] inotify not available — testing poll mode only")
        mode = "poll"
    else:
        print(f"[self-test] inotify available (backend={_INOTIFY_BACKEND}) — testing hybrid")
        mode = "hybrid"

    start_time = _time.time()
    threads, stats = start_fs_watcher(
        log_root=log_root,
        start_time=start_time,
        run_id="self-test",
        work_root=test_root,
        poll_interval=0.3,
        expected_team_name="team-test",
        requested_mode=mode,
        watch_roots=[teams_root, tasks_root],
    )
    print(f"[self-test] watcher started: mode={stats.actual_mode}")

    _time.sleep(0.2)

    config_path = teams_root / "team-test" / "config.json"
    config_path.write_text(json.dumps({"team": "team-test", "members": ["lead", "worker"]}))
    inbox_path = teams_root / "team-test" / "inboxes" / "lead.json"
    inbox_path.write_text(json.dumps([{"msg": "hello"}]))
    task_path = tasks_root / "team-test" / "task-1.json"
    task_path.write_text(json.dumps({"id": "task-1", "status": "pending"}))
    lock_path = tasks_root / "team-test" / ".lock"
    lock_path.write_text("")

    _time.sleep(0.3)

    config_path.write_text(json.dumps({"team": "team-test", "members": ["lead", "worker", "extra"]}))
    inbox_path.write_text(json.dumps([]))
    task_path.write_text(json.dumps({"id": "task-1", "status": "done"}))

    _time.sleep(0.3)

    lock_path.unlink(missing_ok=True)

    _time.sleep(0.5 if mode == "hybrid" else 0.8)

    stop_fs_watcher(
        threads, stats, log_root, start_time, "self-test", test_root, "team-test",
        [teams_root, tasks_root],
    )

    snaps = []
    snap_path = log_root / "state_snapshots.jsonl"
    if snap_path.exists():
        for line in snap_path.read_text().splitlines():
            line = line.strip()
            if line:
                try:
                    snaps.append(json.loads(line))
                except Exception:
                    pass

    fe_events = []
    fe_path = log_root / "fs_watcher_events.jsonl"
    if fe_path.exists():
        for line in fe_path.read_text().splitlines():
            line = line.strip()
            if line:
                try:
                    fe_events.append(json.loads(line))
                except Exception:
                    pass

    passes = []
    failures = []

    if snaps:
        passes.append(f"state_snapshots.jsonl: {len(snaps)} records")
    else:
        failures.append("state_snapshots.jsonl: NO records")

    config_snaps = [s for s in snaps if "config.json" in s.get("path", "")]
    if config_snaps:
        passes.append(f"config.json captured ({len(config_snaps)} snapshots)")
    else:
        failures.append("config.json NOT captured")

    inbox_snaps = [s for s in snaps if "lead.json" in s.get("path", "")]
    if inbox_snaps:
        passes.append(f"inbox (lead.json) captured ({len(inbox_snaps)} snapshots)")
    else:
        failures.append("inbox (lead.json) NOT captured")

    task_snaps = [s for s in snaps if "task-1.json" in s.get("path", "")]
    if task_snaps:
        passes.append(f"task-1.json captured ({len(task_snaps)} snapshots)")
    else:
        failures.append("task-1.json NOT captured")

    copied = list((log_root / "captured_team_state").glob("*"))
    if copied:
        passes.append(f"captured_team_state: {len(copied)} versioned copies")
    else:
        failures.append("captured_team_state: NO copies")

    sources = {s.get("capture_source") for s in snaps if s.get("capture_source")}
    if sources:
        passes.append(f"capture_source values: {sorted(sources)}")
    else:
        failures.append("capture_source: MISSING from all snapshots")

    if mode in ("inotify", "hybrid"):
        if fe_events:
            inotify_evs = [e for e in fe_events if e.get("source") == "inotify"]
            passes.append(f"fs_watcher_events.jsonl: {len(fe_events)} total, "
                          f"{len(inotify_evs)} inotify")
        else:
            failures.append("fs_watcher_events.jsonl: NO events (inotify mode)")

        if stats.inotify_event_count > 0:
            passes.append(f"inotify_event_count={stats.inotify_event_count}")
        else:
            failures.append("inotify_event_count=0")

    sd = stats.to_summary_dict()
    passes.append(
        f"stats: actual_mode={sd['fs_watcher_actual_mode']} "
        f"inotify_events={sd['inotify_event_count']} "
        f"inotify_captures={sd['inotify_capture_count']} "
        f"poll_captures={sd['polling_capture_count']}"
    )

    print(f"[self-test] PASS ({len(passes)}):")
    for p in passes:
        print(f"  [+] {p}")
    if failures:
        print(f"[self-test] FAIL ({len(failures)}):")
        for f_item in failures:
            print(f"  [-] {f_item}")
        return False
    print("[self-test] ALL CHECKS PASSED")
    return True
