#!/usr/bin/env python3
"""Tests for cc_fs_watcher_main.ensure_watcher_outputs().

Guarantees the readiness-required flat watcher artifacts + captured_team_state/
are created eagerly in an empty output dir, with NO real ~/.claude/teams or
~/.claude/tasks roots and WITHOUT launching Claude/Docker/EvoClaw.

Run standalone:  python3 harness/e2e/agents/_vendor/test_cc_fs_watcher_main.py
Or via pytest:   pytest harness/e2e/agents/_vendor/test_cc_fs_watcher_main.py
"""
import importlib.util
import shutil
import tempfile
from pathlib import Path

# Load the script-oriented module by file path (the _vendor dir is not a package).
_MOD_PATH = Path(__file__).resolve().parent / "cc_fs_watcher_main.py"
_spec = importlib.util.spec_from_file_location("cc_fs_watcher_main", _MOD_PATH)
_ccm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ccm)

_FLAT = ("state_snapshots.jsonl", "file_events.jsonl", "fs_watcher_events.jsonl")


def test_creates_flat_files_and_captured_dir_in_empty_dir():
    root = Path(tempfile.mkdtemp(prefix="cc_watch_out_test_"))
    try:
        log_dir = root / "snap_logs"  # does not exist yet
        _ccm.ensure_watcher_outputs(log_dir)
        assert log_dir.is_dir()
        assert (log_dir / "captured_team_state").is_dir()
        for name in _FLAT:
            p = log_dir / name
            assert p.is_file(), f"{name} not created"
            assert p.stat().st_size == 0, f"{name} should be empty"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_no_claude_roots_required():
    # No ~/.claude/teams or ~/.claude/tasks anywhere — must still succeed.
    root = Path(tempfile.mkdtemp(prefix="cc_watch_out_test_"))
    try:
        log_dir = root / "a" / "b" / "snap_logs"  # nested, parents absent
        returned = _ccm.ensure_watcher_outputs(log_dir)
        assert returned == log_dir
        assert all((log_dir / n).is_file() for n in _FLAT)
        assert (log_dir / "captured_team_state").is_dir()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_idempotent_and_non_destructive():
    root = Path(tempfile.mkdtemp(prefix="cc_watch_out_test_"))
    try:
        log_dir = root / "snap_logs"
        _ccm.ensure_watcher_outputs(log_dir)
        # Simulate prior watcher writes.
        payload = '{"event":"pre-existing"}\n'
        (log_dir / "file_events.jsonl").write_text(payload, encoding="utf-8")
        # Second call must not truncate or overwrite existing content.
        _ccm.ensure_watcher_outputs(log_dir)
        assert (log_dir / "file_events.jsonl").read_text(encoding="utf-8") == payload
        # Other flat files still present + empty.
        assert (log_dir / "state_snapshots.jsonl").stat().st_size == 0
        assert (log_dir / "fs_watcher_events.jsonl").stat().st_size == 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _run_all() -> int:
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS {t.__name__}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  FAIL {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    import sys
    sys.exit(_run_all())
