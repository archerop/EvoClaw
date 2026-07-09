#!/usr/bin/env python3
"""Tests for Agent-Team prompt-selection safety in run_milestone.resolve_prompt_version.

The official Agent Team adaptor must not silently run with a plain single-engineer
prompt (which can pass the benchmark solo and produce no Agent Team workflow for
the external profiler).

Run standalone:  python3 harness/e2e/test_prompt_selection.py
Or via pytest:   pytest harness/e2e/test_prompt_selection.py
"""
import json as _json
import shutil
import sys
import tempfile
from pathlib import Path

from harness.e2e import run_milestone as _rm
from harness.e2e.run_milestone import (
    resolve_prompt_version,
    MilestoneRunner,
    AGENT_TEAM_OFFICIAL,
    DEFAULT_AGENT_TEAM_PROMPT,
    DEFAULT_PROMPT,
)


def test_at_official_no_prompt_defaults_to_agent_team_prompt():
    # A. official AT agent, no --prompt-version -> milestone_v1_agent_team_official
    assert resolve_prompt_version(AGENT_TEAM_OFFICIAL, None) == DEFAULT_AGENT_TEAM_PROMPT


def test_at_official_explicit_plain_prompt_fails_fast():
    # B. official AT agent + explicit milestone_v1 -> ValueError (fail fast)
    try:
        resolve_prompt_version(AGENT_TEAM_OFFICIAL, "milestone_v1")
    except ValueError as e:
        msg = str(e)
        assert AGENT_TEAM_OFFICIAL in msg
        assert DEFAULT_AGENT_TEAM_PROMPT in msg
        assert "--allow-non-agent-team-prompt" in msg
    else:
        raise AssertionError("expected ValueError for official AT agent + plain prompt")


def test_at_official_explicit_plain_prompt_allowed_with_escape_hatch():
    # B (override): explicit escape hatch permits the unsafe choice
    assert (
        resolve_prompt_version(AGENT_TEAM_OFFICIAL, "milestone_v1", allow_non_agent_team_prompt=True)
        == "milestone_v1"
    )


def test_non_at_agent_default_unchanged():
    # C. non-AT agent, no --prompt-version -> milestone_v1 (unchanged)
    assert resolve_prompt_version("claude-code", None) == DEFAULT_PROMPT
    # non-AT agent may use any explicit prompt, including a plain one
    assert resolve_prompt_version("claude-code", "milestone_v1") == "milestone_v1"
    assert resolve_prompt_version("codex", "v2") == "v2"


def test_at_official_explicit_agent_team_prompt_accepted():
    # D. official AT agent + explicit milestone_v1_agent_team_official -> accepted
    assert (
        resolve_prompt_version(AGENT_TEAM_OFFICIAL, "milestone_v1_agent_team_official")
        == "milestone_v1_agent_team_official"
    )
    # the non-official AT prompt (also an Agent Team prompt) is likewise accepted
    assert (
        resolve_prompt_version(AGENT_TEAM_OFFICIAL, "milestone_v1_agent_team")
        == "milestone_v1_agent_team"
    )


# ---------------------------------------------------------------------------
# Extensibility: custom/unregistered prompt versions via --prompt-kind metadata.
# ---------------------------------------------------------------------------

def test_at_official_custom_prompt_declared_agent_team_accepted():
    # custom prompt + --prompt-kind agent_team -> accepted
    assert (
        resolve_prompt_version(AGENT_TEAM_OFFICIAL, "my_custom_prompt", prompt_kind="agent_team")
        == "my_custom_prompt"
    )


def test_at_official_unknown_prompt_without_kind_rejected():
    # custom prompt, no --prompt-kind -> rejected, message asks for an explicit kind
    try:
        resolve_prompt_version(AGENT_TEAM_OFFICIAL, "my_custom_prompt")
    except ValueError as e:
        msg = str(e)
        assert "--prompt-kind" in msg
        assert "not a registered prompt" in msg
    else:
        raise AssertionError("expected ValueError for unknown prompt without --prompt-kind")


def test_at_official_custom_prompt_declared_single_agent_rejected():
    # custom prompt declared single_agent -> rejected unless escape hatch
    try:
        resolve_prompt_version(AGENT_TEAM_OFFICIAL, "my_solo_prompt", prompt_kind="single_agent")
    except ValueError as e:
        assert "single_agent" in str(e)
    else:
        raise AssertionError("expected ValueError for declared single_agent prompt")
    # escape hatch permits it
    assert (
        resolve_prompt_version(
            AGENT_TEAM_OFFICIAL, "my_solo_prompt",
            allow_non_agent_team_prompt=True, prompt_kind="single_agent",
        )
        == "my_solo_prompt"
    )


def test_prompt_kind_of_registry_and_override():
    # registered kinds resolve from PROMPT_METADATA; unknown -> None; override wins
    assert _rm.prompt_kind_of("milestone_v1") == "single_agent"
    assert _rm.prompt_kind_of("milestone_v1_agent_team_official") == "agent_team"
    assert _rm.prompt_kind_of("totally_unknown") is None
    assert _rm.prompt_kind_of("totally_unknown", "agent_team") == "agent_team"


# ---------------------------------------------------------------------------
# Defense-in-depth: the same invariant must hold at the CONSTRUCTOR level, so a
# programmatic caller (not just the CLI) cannot silently reproduce the solo bug.
# ---------------------------------------------------------------------------

def _make_workspace():
    """Create a throwaway workspace with a minimal metadata.json + SRS.

    Returns (root_to_cleanup, workspace_root, srs_path, output_dir).
    """
    root = Path(tempfile.mkdtemp(prefix="mstone_prompt_test_"))
    ws = root / "repo" / "v1"
    ws.mkdir(parents=True)
    (ws / "metadata.json").write_text(
        _json.dumps({"repo_src_dirs": ["src"], "test_dirs": ["tests"]})
    )
    srs = root / "SRS.md"
    srs.write_text("# SRS\n")
    out = root / "out" / "M001"
    return root, ws, srs, out


def _construct(agent_name, prompt_version=None, allow=False):
    root, ws, srs, out = _make_workspace()
    try:
        return MilestoneRunner(
            workspace_root=ws,
            milestone_id="M001",
            srs_path=srs,
            output_dir=out,
            image_name="dummy-image:latest",
            agent_name=agent_name,
            prompt_version=prompt_version,
            allow_non_agent_team_prompt=allow,
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_constructor_at_official_no_prompt_resolves():
    # C. constructor, official AT, no prompt -> milestone_v1_agent_team_official
    r = _construct(AGENT_TEAM_OFFICIAL, prompt_version=None)
    assert r.prompt_version == DEFAULT_AGENT_TEAM_PROMPT


def test_constructor_at_official_plain_prompt_raises():
    # D. constructor, official AT + explicit milestone_v1 -> ValueError.
    # Resolution runs before workspace metadata is loaded, so this fails fast
    # even without a real workspace on disk.
    try:
        MilestoneRunner(
            workspace_root=Path("/nonexistent-ws"),
            milestone_id="M001",
            srs_path=Path("/nonexistent-ws/SRS.md"),
            output_dir=Path("/tmp/does-not-matter"),
            image_name="dummy-image:latest",
            agent_name=AGENT_TEAM_OFFICIAL,
            prompt_version="milestone_v1",
        )
    except ValueError as e:
        assert AGENT_TEAM_OFFICIAL in str(e)
        assert "--allow-non-agent-team-prompt" in str(e)
    else:
        raise AssertionError("expected ValueError for official AT constructor + plain prompt")


def test_constructor_at_official_plain_prompt_escape_hatch():
    # D (override): allow_non_agent_team_prompt=True permits the unsafe choice
    r = _construct(AGENT_TEAM_OFFICIAL, prompt_version="milestone_v1", allow=True)
    assert r.prompt_version == "milestone_v1"


def test_constructor_non_at_default_resolves_plain():
    # E. constructor, non-AT agent, no prompt -> milestone_v1
    r = _construct("claude-code", prompt_version=None)
    assert r.prompt_version == DEFAULT_PROMPT


# ---------------------------------------------------------------------------
# CLI-level: main() must forward the raw --prompt-version through to the
# constructor and convert its ValueError into an argparse error (exit code 2).
# run() is stubbed so no container is launched.
# ---------------------------------------------------------------------------

class _StubResult:
    resolved = True

    def summary(self):  # noqa: D401
        return "stub-result"


def _run_cli(extra_argv):
    """Invoke run_milestone.main() with a stubbed run(); return (runner, exit_code)."""
    root, ws, srs, out = _make_workspace()
    captured = {}
    real_run = MilestoneRunner.run

    def _stub_run(self):
        captured["runner"] = self
        return _StubResult()

    argv = [
        "run_milestone.py",
        "--workspace-root", str(ws),
        "--milestone-id", "M001",
        "--srs-path", str(srs),
        "--image", "dummy-image:latest",
        "--output-dir", str(out),
    ] + extra_argv
    old_argv = sys.argv
    MilestoneRunner.run = _stub_run
    code = None
    try:
        sys.argv = argv
        _rm.main()
    except SystemExit as e:
        code = e.code
    finally:
        MilestoneRunner.run = real_run
        sys.argv = old_argv
        shutil.rmtree(root, ignore_errors=True)
    return captured.get("runner"), code


def test_cli_at_official_no_prompt_resolves():
    # A. CLI official AT + no prompt -> milestone_v1_agent_team_official
    runner, code = _run_cli(["--agent", AGENT_TEAM_OFFICIAL])
    assert code == 0
    assert runner is not None and runner.prompt_version == DEFAULT_AGENT_TEAM_PROMPT


def test_cli_at_official_plain_prompt_fails():
    # B. CLI official AT + milestone_v1 -> argparse error (exit 2), run() not reached
    runner, code = _run_cli(["--agent", AGENT_TEAM_OFFICIAL, "--prompt-version", "milestone_v1"])
    assert code == 2
    assert runner is None


def test_cli_at_official_plain_prompt_escape_hatch():
    # B (override): escape hatch lets the plain prompt through
    runner, code = _run_cli([
        "--agent", AGENT_TEAM_OFFICIAL,
        "--prompt-version", "milestone_v1",
        "--allow-non-agent-team-prompt",
    ])
    assert code == 0
    assert runner is not None and runner.prompt_version == "milestone_v1"


def test_cli_at_official_custom_prompt_with_prompt_kind_accepted():
    # F. CLI official AT + custom prompt + --prompt-kind agent_team -> accepted
    runner, code = _run_cli([
        "--agent", AGENT_TEAM_OFFICIAL,
        "--prompt-version", "my_custom_prompt",
        "--prompt-kind", "agent_team",
    ])
    assert code == 0
    assert runner is not None and runner.prompt_version == "my_custom_prompt"


def test_cli_at_official_unknown_prompt_without_kind_fails():
    # F (neg): official AT + custom prompt, no --prompt-kind -> argparse error (exit 2)
    runner, code = _run_cli([
        "--agent", AGENT_TEAM_OFFICIAL,
        "--prompt-version", "my_custom_prompt",
    ])
    assert code == 2
    assert runner is None


def test_cli_non_at_default_resolves_plain():
    # E. CLI non-AT default -> milestone_v1
    runner, code = _run_cli(["--agent", "claude-code"])
    assert code == 0
    assert runner is not None and runner.prompt_version == DEFAULT_PROMPT


def _run_all() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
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
