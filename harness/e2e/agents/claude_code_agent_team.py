"""Claude Code Agent Team framework implementation.

Drives the *restored* Claude Code runtime (bootstrap-entry.ts) with the
CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1 flag enabled.

Key differences from the standard claude-code adapter:
- Uses `bun run <bootstrap-entry.ts>` instead of the public `claude` binary.
- The restored binary may not exit after task completion, so a shell wrapper
  monitors the exact expected git tag and kills the process group when it appears.
- Expected tag must be provided via `expected_tag` kwarg at construction time;
  build_run_command() raises ValueError if it is absent.
- v1 supports run_milestone only; run_e2e continuous mode is not supported.

Host environment variables that control adapter behaviour (evaluated before
the container starts):
    CLAUDE_CODE_AGENT_TEAM_INSTALL_DEPS    "1" (default) installs bun if absent;
                                           "0" verify-only (bun must already exist).
    CLAUDE_CODE_AGENT_TEAM_USE_SYSTEM_RG   "0" (default) uses vendored rg from the
                                           restored source tree; "1" installs system
                                           rg via apt and passes USE_BUILTIN_RIPGREP=false.
    CLAUDE_CODE_AGENT_TEAM_MAX_TURNS       max --max-turns passed to bun (default 100).
    CLAUDE_CODE_AGENT_TEAM_MAX_BUDGET_USD  optional --max-budget-usd passed to bun.
"""

import logging
import os
import shlex
from pathlib import Path
from typing import List, Optional

from harness.e2e.agents.base import AgentFramework, register_framework
from harness.e2e.model_aliases import resolve_model_alias

logger = logging.getLogger(__name__)

# Shell wrapper script installed into the container during init.
# Written as step 1 so that even if later init steps fail, the wrapper is
# present and its preflight checks will emit actionable FATAL messages.
#
# Design:
#   1. Preflight checks (bun, bootstrap-entry.ts, node_modules, vendored rg).
#   2. Launches bun inside a new process group (setsid) so all descendants are
#      killed together when the expected git tag appears.
#   3. Polls every POLL_SECS=1s for refs/tags/<EXPECTED_TAG> exactly.
#   4. On tag detection: stages subagent transcripts and writes a PRELIMINARY
#      adapter_summary.json BEFORE termination — so evidence is preserved even
#      if the kill or wait hangs and the host later times out.
#   5. Looks up PGID via `ps -o pgid=` for precise process group termination.
#   6. Writes FINAL adapter_summary.json with termination outcome.
#   7. Appends timestamped trace lines to /tmp/run_cat_wrapper_trace.log
#      throughout — aids post-mortem when the host runner times out before
#      docker exec returns.
_WRAPPER_SCRIPT = r"""#!/bin/sh
# run-cat-wrapper <expected_tag> <model> <prompt_path>
# Monitors git for EXACTLY refs/tags/<expected_tag>; never matches other tags.
set -u

# Ensure /usr/local/bin is in PATH (bun installed there by EvoClaw init).
export PATH="/usr/local/bin:$PATH"

# Derive platform triplet for vendored rg path check.
# v1: unknown arch defaults to x64-linux.
_ARCH=$(uname -m)
case "$_ARCH" in
    x86_64|amd64)   _TRIPLET="x64-linux" ;;
    aarch64|arm64)  _TRIPLET="arm64-linux" ;;
    *)              _TRIPLET="x64-linux" ;;
esac

# ── Preflight checks: fail early with actionable messages ─────────────────
_pf_ok=1
if ! command -v bun > /dev/null 2>&1; then
    printf "FATAL [run-cat-wrapper]: bun not in PATH.\n" >&2
    printf "  Fix: set CLAUDE_CODE_AGENT_TEAM_INSTALL_DEPS=1 (host env), or:\n" >&2
    printf "       curl -fsSL https://bun.sh/install | BUN_INSTALL=/usr/local bash\n" >&2
    _pf_ok=0
fi
if [ ! -f "/home/fakeroot/claude_code_free/claude-code-rev/src/bootstrap-entry.ts" ]; then
    printf "FATAL [run-cat-wrapper]: bootstrap-entry.ts missing.\n" >&2
    printf "  Fix: ensure ~/claude_code_free/claude-code-rev is present on the host.\n" >&2
    _pf_ok=0
fi
if [ ! -d "/home/fakeroot/claude_code_free/claude-code-rev/node_modules" ] || \
   [ -z "$(ls -A /home/fakeroot/claude_code_free/claude-code-rev/node_modules 2>/dev/null)" ]; then
    printf "FATAL [run-cat-wrapper]: node_modules missing or empty.\n" >&2
    printf "  Fix: run 'bun install' at ~/claude_code_free/claude-code-rev/ on the host.\n" >&2
    _pf_ok=0
fi
if [ "${CLAUDE_CODE_AGENT_TEAM_USE_SYSTEM_RG:-0}" != "1" ]; then
    _VRG="/home/fakeroot/claude_code_free/claude-code-rev/src/utils/vendor/ripgrep/${_TRIPLET}/rg"
    if [ ! -x "$_VRG" ]; then
        printf "FATAL [run-cat-wrapper]: vendored rg not executable at %s\n" "$_VRG" >&2
        printf "  Fix: run 'bun install' or 'bun run restore-vendor-rg' in ~/claude_code_free/claude-code-rev/\n" >&2
        _pf_ok=0
    fi
fi
[ "$_pf_ok" -eq 0 ] && exit 1

EXPECTED_TAG="$1"
MODEL="$2"
PROMPT_PATH="$3"
DEBUG_FILE="/tmp/claude_agent_team_debug.jsonl"
TRACE_FILE="/tmp/run_cat_wrapper_trace.log"
GRACE_SECS=8
POLL_SECS=1
BOOTSTRAP="/home/fakeroot/claude_code_free/claude-code-rev/src/bootstrap-entry.ts"

# Read optional cost/turn limits forwarded via container env vars.
MAX_TURNS="${CLAUDE_CODE_AGENT_TEAM_MAX_TURNS:-100}"
MAX_BUDGET_USD="${CLAUDE_CODE_AGENT_TEAM_MAX_BUDGET_USD:-}"

# ── Trace helper: append timestamped line (non-fatal on write failure) ─────
_trace() {
    printf "%s %s\n" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$TRACE_FILE" 2>/dev/null || true
}

_trace "WRAPPER_START expected_tag=$EXPECTED_TAG model=$MODEL prompt=$PROMPT_PATH poll_secs=$POLL_SECS grace_secs=$GRACE_SECS"

# ── Build bun argument list ────────────────────────────────────────────────
BUN_ARGS="-p
 --model $MODEL
 --output-format stream-json
 --verbose
 --dangerously-skip-permissions
 --debug-file $DEBUG_FILE
 --max-turns $MAX_TURNS"

if [ -n "$MAX_BUDGET_USD" ]; then
    BUN_ARGS="$BUN_ARGS --max-budget-usd $MAX_BUDGET_USD"
fi

_trace "BUN_ARGS_BUILT max_turns=$MAX_TURNS budget=${MAX_BUDGET_USD:-none}"

# ── Check if expected tag already exists BEFORE launching bun ─────────────
# Handles the case where a prior run succeeded but the host timed out before
# the wrapper exited cleanly.  We skip bun entirely, stage any transcripts
# that were staged in /tmp by the prior run, write a final adapter_summary,
# and exit 0 so the harness can proceed to Phase 4/5/6.
_SUBAGENT_STAGING="/tmp/claude_code_agent_team_subagents"
if git -C /testbed rev-parse -q --verify "refs/tags/$EXPECTED_TAG" > /dev/null 2>&1; then
    TAG_HASH=$(git -C /testbed rev-parse "refs/tags/$EXPECTED_TAG" 2>/dev/null || true)
    _trace "PREEXISTING_TAG_DETECTED expected_tag=$EXPECTED_TAG tag_hash=$TAG_HASH"
    # Stage any transcripts from a previous run still in /tmp.
    _SUBAGENT_COUNT=0
    mkdir -p "$_SUBAGENT_STAGING"
    if find /home/fakeroot/.claude/projects -name "agent-*.jsonl" \
            -path "*/subagents/*" 2>/dev/null | grep -q .; then
        find /home/fakeroot/.claude/projects -name "agent-*.jsonl" \
            -path "*/subagents/*" 2>/dev/null \
            -exec cp {} "$_SUBAGENT_STAGING/" \; 2>/dev/null || true
        _SUBAGENT_COUNT=$(ls "$_SUBAGENT_STAGING"/*.jsonl 2>/dev/null | wc -l | tr -d ' ')
    fi
    _trace "TRANSCRIPT_STAGING_DONE count=$_SUBAGENT_COUNT"
    EXPECTED_TAG="$EXPECTED_TAG" TAG_HASH="$TAG_HASH" SUBAGENT_COUNT="$_SUBAGENT_COUNT" \
    python3 << 'PYEOF'
import json, os
summary = {
    "expected_tag":              os.environ["EXPECTED_TAG"],
    "tag_seen":                  True,
    "tag_hash":                  os.environ.get("TAG_HASH", ""),
    "model":                     "",
    "process_alive_at_tag":      False,
    "termination_reason":        "expected_tag_preexisting",
    "terminated_after_tag":      False,
    "preexisting_tag":           True,
    "used_setsid":               False,
    "exit_code":                 0,
    "duration_seconds":          0,
    "subagent_transcript_count": int(os.environ.get("SUBAGENT_COUNT", "0")),
    "pgid":                      "",
    "summary_write_phase":       "final",
}
with open("/tmp/adapter_summary.json", "w") as f:
    json.dump(summary, f, indent=2)
PYEOF
    _trace "ADAPTER_SUMMARY_WRITTEN phase=final preexisting_tag=true subagent_count=$_SUBAGENT_COUNT"
    _trace "WRAPPER_EXIT exit_code=0"
    exit 0
fi

# ── Launch bun in a separate process group ─────────────────────────────────
USED_SETSID=0
if command -v setsid > /dev/null 2>&1; then
    # shellcheck disable=SC2086
    setsid bun run "$BOOTSTRAP" $BUN_ARGS < "$PROMPT_PATH" &
    BUN_PID=$!
    USED_SETSID=1
else
    # Fallback: no setsid — kill only the direct child (sub-processes may survive).
    # used_setsid=false will be recorded in adapter_summary.json.
    # shellcheck disable=SC2086
    bun run "$BOOTSTRAP" $BUN_ARGS < "$PROMPT_PATH" &
    BUN_PID=$!
fi

_trace "BUN_STARTED bun_pid=$BUN_PID used_setsid=$USED_SETSID"

# ── Poll for EXACTLY the expected tag (never any other agent-impl-* tag) ──
TAG_FOUND=0
TAG_HASH=""
POLL_COUNT=0
START_EPOCH=$(date +%s)

while kill -0 "$BUN_PID" 2>/dev/null; do
    POLL_COUNT=$((POLL_COUNT + 1))
    if git -C /testbed rev-parse -q --verify "refs/tags/$EXPECTED_TAG" \
            > /dev/null 2>&1; then
        TAG_HASH=$(git -C /testbed rev-parse "refs/tags/$EXPECTED_TAG" 2>/dev/null || true)
        TAG_FOUND=1
        _trace "TAG_DETECTED expected_tag=$EXPECTED_TAG tag_hash=$TAG_HASH poll_count=$POLL_COUNT"
        break
    fi
    # Log periodic poll status every 60 polls (~60s at POLL_SECS=1)
    if [ $((POLL_COUNT % 60)) -eq 0 ]; then
        _NOW=$(date +%s)
        _ELAPSED=$((_NOW - START_EPOCH))
        _trace "POLL_STATUS count=$POLL_COUNT elapsed_secs=$_ELAPSED child_alive=1 tag_found=0"
    fi
    sleep "$POLL_SECS"
done

END_EPOCH=$(date +%s)
DURATION=$((END_EPOCH - START_EPOCH))

if [ "$TAG_FOUND" -eq 0 ]; then
    _trace "BUN_EXITED_BEFORE_TAG bun_pid=$BUN_PID duration_secs=$DURATION poll_count=$POLL_COUNT"
fi

PGID=""
TERMINATED_AFTER_TAG=0
EXIT_CODE=0
_SUBAGENT_COUNT=0

if [ "$TAG_FOUND" -eq 1 ]; then
    # Check whether bun is still alive at the moment of tag detection.
    _BUN_ALIVE=0
    kill -0 "$BUN_PID" 2>/dev/null && _BUN_ALIVE=1
    _trace "TAG_DETECTED_BUN_STATE bun_pid=$BUN_PID alive=$_BUN_ALIVE"

    # ── Stage subagent transcripts BEFORE termination ──────────────────────
    # Preserves evidence even if the subsequent kill or wait hangs and the
    # host runner times out before docker exec returns.
    mkdir -p "$_SUBAGENT_STAGING"
    _trace "TRANSCRIPT_STAGING_START staging_dir=$_SUBAGENT_STAGING"
    if find /home/fakeroot/.claude/projects -name "agent-*.jsonl" \
            -path "*/subagents/*" 2>/dev/null | grep -q .; then
        find /home/fakeroot/.claude/projects -name "agent-*.jsonl" \
            -path "*/subagents/*" 2>/dev/null \
            -exec cp {} "$_SUBAGENT_STAGING/" \; 2>/dev/null || true
        _SUBAGENT_COUNT=$(ls "$_SUBAGENT_STAGING"/*.jsonl 2>/dev/null | wc -l | tr -d ' ')
    fi
    _trace "TRANSCRIPT_STAGING_DONE count=$_SUBAGENT_COUNT"

    # ── Write PRELIMINARY adapter_summary BEFORE termination ───────────────
    # If the kill or wait hangs and the host times out, this file is already
    # present with tag_seen=true so manual salvage shows the run succeeded.
    _BUN_ALIVE_VAL="$_BUN_ALIVE" \
    EXPECTED_TAG="$EXPECTED_TAG" TAG_FOUND="$TAG_FOUND" TAG_HASH="$TAG_HASH" \
    MODEL="$MODEL" DURATION="$DURATION" USED_SETSID="$USED_SETSID" \
    SUBAGENT_COUNT="$_SUBAGENT_COUNT" \
    python3 << 'PYEOF'
import json, os
summary = {
    "expected_tag":              os.environ["EXPECTED_TAG"],
    "tag_seen":                  True,
    "tag_hash":                  os.environ.get("TAG_HASH", ""),
    "model":                     os.environ["MODEL"],
    "process_alive_at_tag":      os.environ["_BUN_ALIVE_VAL"] == "1",
    "termination_reason":        "expected_tag_seen",
    "terminated_after_tag":      False,
    "used_setsid":               os.environ["USED_SETSID"] == "1",
    "exit_code":                 0,
    "duration_seconds":          int(os.environ["DURATION"]),
    "subagent_transcript_count": int(os.environ.get("SUBAGENT_COUNT", "0")),
    "pgid":                      "",
    "summary_write_phase":       "preliminary",
}
with open("/tmp/adapter_summary.json", "w") as f:
    json.dump(summary, f, indent=2)
PYEOF
    _trace "ADAPTER_SUMMARY_WRITTEN phase=preliminary subagent_count=$_SUBAGENT_COUNT tag_hash=$TAG_HASH"

    # ── Look up PGID for precise process-group termination ─────────────────
    # Using the actual PGID avoids assuming PGID == BUN_PID (which breaks when
    # bun itself calls setsid() for sub-process isolation).
    PGID=$(ps -o pgid= "$BUN_PID" 2>/dev/null | tr -d ' ')
    _trace "PGID_LOOKUP bun_pid=$BUN_PID pgid=${PGID:-FAILED}"

    # ── Terminate process group ────────────────────────────────────────────
    if [ -n "$PGID" ] && [ "$PGID" != "0" ]; then
        _trace "SIGTERM_SENT target=pgid:$PGID"
        kill -TERM -- "-$PGID" 2>/dev/null || true
        sleep 3
        if kill -0 "$BUN_PID" 2>/dev/null; then
            _trace "SIGKILL_SENT target=pgid:$PGID"
            kill -KILL -- "-$PGID" 2>/dev/null || true
        fi
    elif [ "$USED_SETSID" -eq 1 ]; then
        # PGID lookup failed; fall back to negative BUN_PID (setsid sets PGID=PID)
        _trace "SIGTERM_SENT target=pid_group:$BUN_PID (pgid_lookup_failed)"
        kill -TERM -- "-$BUN_PID" 2>/dev/null || true
        sleep 3
        if kill -0 "$BUN_PID" 2>/dev/null; then
            _trace "SIGKILL_SENT target=pid_group:$BUN_PID"
            kill -KILL -- "-$BUN_PID" 2>/dev/null || true
        fi
    else
        _trace "SIGTERM_SENT target=pid:$BUN_PID (no_setsid_no_pgid)"
        kill -TERM "$BUN_PID" 2>/dev/null || true
        sleep 3
        if kill -0 "$BUN_PID" 2>/dev/null; then
            _trace "SIGKILL_SENT target=pid:$BUN_PID"
            kill -KILL "$BUN_PID" 2>/dev/null || true
        fi
    fi
    # Bounded wait: poll for up to 4 seconds then exit regardless.
    # The expected tag was already seen, so we must not block indefinitely
    # waiting for the process to clean up — orphan sub-processes can hold
    # the wait open for minutes.
    _BOUNDED_WAIT_MAX=4
    _BOUNDED_WAIT_ELAPSED=0
    _trace "BOUNDED_WAIT_START max_secs=$_BOUNDED_WAIT_MAX"
    while kill -0 "$BUN_PID" 2>/dev/null && [ "$_BOUNDED_WAIT_ELAPSED" -lt "$_BOUNDED_WAIT_MAX" ]; do
        sleep 1
        _BOUNDED_WAIT_ELAPSED=$((_BOUNDED_WAIT_ELAPSED + 1))
    done
    _STILL_ALIVE=0
    kill -0 "$BUN_PID" 2>/dev/null && _STILL_ALIVE=1
    _trace "BOUNDED_WAIT_DONE elapsed_secs=$_BOUNDED_WAIT_ELAPSED still_alive=$_STILL_ALIVE"
    if [ "$_STILL_ALIVE" -eq 1 ]; then
        _trace "EXIT_AFTER_TAG_WITHOUT_WAIT bun_pid=$BUN_PID still_alive_after_bounded_wait"
    fi
    EXIT_CODE=0
    TERMINATED_AFTER_TAG=1
    _trace "PROCESS_TERMINATED terminated_after_tag=1 exit_code=0"

else
    # Bun exited naturally before the tag appeared — still stage transcripts.
    mkdir -p "$_SUBAGENT_STAGING"
    if find /home/fakeroot/.claude/projects -name "agent-*.jsonl" \
            -path "*/subagents/*" 2>/dev/null | grep -q .; then
        find /home/fakeroot/.claude/projects -name "agent-*.jsonl" \
            -path "*/subagents/*" 2>/dev/null \
            -exec cp {} "$_SUBAGENT_STAGING/" \; 2>/dev/null || true
        _SUBAGENT_COUNT=$(ls "$_SUBAGENT_STAGING"/*.jsonl 2>/dev/null | wc -l | tr -d ' ')
    fi
    wait "$BUN_PID"
    EXIT_CODE=$?
    TERMINATED_AFTER_TAG=0
    _trace "BUN_NATURAL_EXIT exit_code=$EXIT_CODE subagent_count=$_SUBAGENT_COUNT duration_secs=$DURATION"
fi

# ── Write FINAL adapter_summary.json ──────────────────────────────────────
EXPECTED_TAG="$EXPECTED_TAG" \
TAG_FOUND="$TAG_FOUND" \
TAG_HASH="$TAG_HASH" \
MODEL="$MODEL" \
EXIT_CODE="$EXIT_CODE" \
DURATION="$DURATION" \
USED_SETSID="$USED_SETSID" \
TERMINATED_AFTER_TAG="$TERMINATED_AFTER_TAG" \
SUBAGENT_COUNT="$_SUBAGENT_COUNT" \
PGID="${PGID:-}" \
python3 << 'PYEOF'
import json, os
summary = {
    "expected_tag":              os.environ["EXPECTED_TAG"],
    "tag_seen":                  os.environ["TAG_FOUND"] == "1",
    "tag_hash":                  os.environ.get("TAG_HASH", ""),
    "model":                     os.environ["MODEL"],
    "process_alive_at_tag":      os.environ["TAG_FOUND"] == "1",
    "termination_reason":        (
        "expected_tag_seen" if os.environ["TAG_FOUND"] == "1" else "bun_natural_exit"
    ),
    "terminated_after_tag":      os.environ["TERMINATED_AFTER_TAG"] == "1",
    "used_setsid":               os.environ["USED_SETSID"] == "1",
    "exit_code":                 int(os.environ["EXIT_CODE"]),
    "duration_seconds":          int(os.environ["DURATION"]),
    "subagent_transcript_count": int(os.environ.get("SUBAGENT_COUNT", "0")),
    "pgid":                      os.environ.get("PGID", ""),
    "summary_write_phase":       "final",
}
with open("/tmp/adapter_summary.json", "w") as f:
    json.dump(summary, f, indent=2)
PYEOF

_trace "ADAPTER_SUMMARY_WRITTEN phase=final terminated_after_tag=$TERMINATED_AFTER_TAG exit_code=$EXIT_CODE duration_secs=$DURATION"
_trace "WRAPPER_EXIT exit_code=$EXIT_CODE"

exit "$EXIT_CODE"
"""


@register_framework("claude-code-agent-team")
class ClaudeCodeAgentTeamFramework(AgentFramework):
    """Agent framework for the restored Claude Code Agent Team runtime.

    Requires expected_tag to be passed as a kwarg so the process-wrapper
    shell script can monitor the exact git tag and terminate bun when it appears.

    Environment variables read on the HOST (forwarded to container):
        UNIFIED_API_KEY        → ANTHROPIC_API_KEY
        UNIFIED_BASE_URL       → ANTHROPIC_BASE_URL
        CLAUDE_CODE_AGENT_TEAM_MAX_TURNS      max --max-turns (default 100)
        CLAUDE_CODE_AGENT_TEAM_MAX_BUDGET_USD optional --max-budget-usd
        CLAUDE_CODE_AGENT_TEAM_USE_SYSTEM_RG  "1" → system rg; default "0" → vendored rg
        CLAUDE_CODE_AGENT_TEAM_INSTALL_DEPS   "1" (default) → install bun if absent
    """

    FRAMEWORK_NAME = "claude-code-agent-team"

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        **kwargs,
    ):
        """Initialize the Claude Code Agent Team framework.

        Args:
            api_key: API key. Falls back to UNIFIED_API_KEY env var.
            base_url: Base URL. Falls back to UNIFIED_BASE_URL env var.
            reasoning_effort: Accepted for interface compatibility; not used
                by the restored CLI (which uses --max-turns instead).
            **kwargs: Must include expected_tag="agent-impl-<milestone_id>".
                      build_run_command() raises ValueError if it is absent.
        """
        self._api_key = api_key or os.environ.get("UNIFIED_API_KEY")
        self._base_url = base_url or os.environ.get("UNIFIED_BASE_URL")
        # expected_tag is mandatory at build_run_command() time, not at init,
        # so that import-only checks (e.g. syntax tests) can instantiate the
        # class without a milestone context.
        self._expected_tag: Optional[str] = kwargs.get("expected_tag")

    # ──────────────────────────────────────────────────────────────────────
    # Required abstract methods
    # ──────────────────────────────────────────────────────────────────────

    def get_container_mounts(self) -> List[str]:
        """Return Docker volume mount arguments.

        Mounts:
        - Restored Claude Code source tree (read-only).
          node_modules must already exist on the host (bun install must have
          been run at ~/claude_code_free/claude-code-rev/ before the trial).
        - ~/.claude/.credentials.json if present (fallback auth).
        """
        mounts = []
        home = Path.home()

        restored_src = home / "claude_code_free/claude-code-rev"
        if not restored_src.exists():
            logger.warning(
                "Restored Claude Code source not found at %s — "
                "bootstrap-entry.ts will be missing inside the container.",
                restored_src,
            )
        mounts.extend([
            "-v",
            f"{restored_src}:/home/fakeroot/claude_code_free/claude-code-rev:ro",
        ])

        claude_creds = home / ".claude/.credentials.json"
        if claude_creds.exists():
            mounts.extend([
                "-v",
                f"{claude_creds}:/tmp/host-claude-credentials/.credentials.json:ro",
            ])
        elif not self._api_key:
            logger.warning(
                "No UNIFIED_API_KEY and no ~/.claude/.credentials.json — "
                "authentication inside the container will fail."
            )

        return mounts

    def get_container_init_script(self, agent_name: str) -> str:
        """Return Python init script for container setup.

        Steps (run as root inside container):
        1. Write /usr/local/bin/run-cat-wrapper (FIRST — wrapper contains preflight
           checks that diagnose any missing dependencies at run time).
        2. Install or verify bun (controlled by CLAUDE_CODE_AGENT_TEAM_INSTALL_DEPS;
           default=1 installs if absent, 0=verify-only).
        3. Verify bootstrap-entry.ts exists at the mount path.
        4. Verify node_modules exists (no bun install — mount is read-only).
        5. Verify vendored rg OR install system rg
           (controlled by CLAUDE_CODE_AGENT_TEAM_USE_SYSTEM_RG; default=0 uses vendored).
           Never chmod inside the container — the mount is read-only; chmod is the
           host's responsibility (bun postinstall script handles it).
        6. Copy Claude credentials for fakeroot user (if credential file was mounted).
        """
        install_deps = os.environ.get("CLAUDE_CODE_AGENT_TEAM_INSTALL_DEPS", "1") == "1"
        use_system_rg = os.environ.get("CLAUDE_CODE_AGENT_TEAM_USE_SYSTEM_RG", "0") == "1"
        return f'''
import subprocess, shutil, os as _os, stat as _stat, platform as _platform
from pathlib import Path as _Path

def _run(cmd, shell=False, timeout=300):
    r = subprocess.run(cmd, shell=shell, capture_output=True, text=True, timeout=timeout)
    return r.returncode == 0, r.stdout.strip(), r.stderr.strip()

# === Claude Code Agent Team: Write run-cat-wrapper (Step 1 — always first) ===
# Written before any dependency checks so the wrapper's own preflight block
# can emit actionable FATAL messages even if the init script later raises.
try:
    wrapper_path = _Path("/usr/local/bin/run-cat-wrapper")
    wrapper_content = {repr(_WRAPPER_SCRIPT)}
    wrapper_path.write_text(wrapper_content, encoding="utf-8")
    _os.chmod(wrapper_path, 0o755)
    print(f"Created run-cat-wrapper at {{wrapper_path}}")
except Exception as e:
    print(f"FATAL: Could not write run-cat-wrapper: {{e}}")
    raise

# === Claude Code Agent Team: Install or verify bun (Step 2) ===
# CLAUDE_CODE_AGENT_TEAM_INSTALL_DEPS={install_deps} (evaluated on host before container start)
try:
    bun_cmd = shutil.which("bun") or (
        "/usr/local/bin/bun" if _Path("/usr/local/bin/bun").exists() else None
    )
    if bun_cmd:
        _, ver, _ = _run([bun_cmd, "--version"])
        print(f"bun already installed: {{ver}}")
    elif {install_deps}:
        print("Installing bun (BUN_INSTALL=/usr/local)...")
        ok, _, err = _run(
            "curl -fsSL https://bun.sh/install | BUN_INSTALL=/usr/local bash",
            shell=True, timeout=120,
        )
        if not ok:
            raise Exception(f"bun install script failed: {{err}}")
        # Verify the expected install location; fall back to known alternative paths.
        if not _Path("/usr/local/bin/bun").exists():
            fallbacks = ["/root/.bun/bin/bun", "/home/fakeroot/.bun/bin/bun"]
            found = next((p for p in fallbacks if _Path(p).exists()), None)
            if found:
                shutil.copy2(found, "/usr/local/bin/bun")
                _os.chmod("/usr/local/bin/bun", 0o755)
                print(f"Copied bun from fallback {{found}} to /usr/local/bin/bun")
            else:
                checked = ["/usr/local/bin/bun"] + fallbacks
                raise Exception(f"bun not found after install. Searched: {{checked}}")
        _, ver, _ = _run(["/usr/local/bin/bun", "--version"])
        print(f"bun installed: {{ver}}")
    else:
        print("WARNING: bun not found and INSTALL_DEPS=0 — wrapper preflight will fail at run time.")
except Exception as e:
    print(f"FATAL: bun setup failed: {{e}}")
    raise

# === Claude Code Agent Team: Verify restored source tree (Steps 3+4) ===
try:
    bootstrap = _Path("/home/fakeroot/claude_code_free/claude-code-rev/src/bootstrap-entry.ts")
    if not bootstrap.exists():
        raise Exception(
            "bootstrap-entry.ts not found at expected mount path.\\n"
            "Ensure ~/claude_code_free/claude-code-rev is present on the host."
        )
    print(f"bootstrap-entry.ts found: {{bootstrap}}")

    node_modules = _Path("/home/fakeroot/claude_code_free/claude-code-rev/node_modules")
    if not node_modules.exists() or not any(node_modules.iterdir()):
        raise Exception(
            "node_modules not found inside the restored Claude Code source tree.\\n"
            "Run \\'bun install\\' at ~/claude_code_free/claude-code-rev/ on the HOST "
            "before starting a trial."
        )
    print("node_modules present")
except Exception as e:
    print(f"FATAL: {{e}}")
    raise

# === Claude Code Agent Team: Ripgrep setup (Step 5) ===
# CLAUDE_CODE_AGENT_TEAM_USE_SYSTEM_RG={use_system_rg} (evaluated on host before container start)
# Default is vendored rg (USE_BUILTIN_RIPGREP left unset → ripgrep.ts uses vendored binary).
# System rg mode installs rg via apt and sets USE_BUILTIN_RIPGREP=false via container env.
# NEVER chmod inside this container — the source tree is mounted read-only.
try:
    if {use_system_rg}:
        # System rg mode: install system rg if absent.
        if shutil.which("rg"):
            print("rg (system) already installed")
        else:
            print("Installing system ripgrep (USE_SYSTEM_RG=1)...")
            _run(["apt-get", "update", "-qq"], timeout=120)
            ok, _, err = _run(["apt-get", "install", "-y", "-qq", "ripgrep"], timeout=120)
            if not ok or not shutil.which("rg"):
                raise Exception(f"ripgrep apt install failed: {{err}}")
            print("rg (system) installed")
    else:
        # Vendored rg mode (default): verify the binary exists and is executable.
        # The host's 'bun install' postinstall (restore-vendored-ripgrep.mjs) copies
        # the binary from node_modules and calls chmodSync(0o755). It must be run
        # before the trial. DO NOT chmod here — the mount is read-only.
        _arch = _platform.machine()
        _triplet_map = {{"x86_64": "x64-linux", "aarch64": "arm64-linux", "arm64": "arm64-linux"}}
        _triplet = _triplet_map.get(_arch, "x64-linux")  # v1: default x64-linux for unknown arch
        rg_path = (
            _Path("/home/fakeroot/claude_code_free/claude-code-rev/src/utils/vendor/ripgrep")
            / _triplet / "rg"
        )
        if not rg_path.exists():
            raise Exception(
                f"Vendored rg not found at {{rg_path}}.\\n"
                "  Run \\'bun install\\' at ~/claude_code_free/claude-code-rev/ "
                "(postinstall copies+chmod+x the binary).\\n"
                "  Or: bun run restore-vendor-rg\\n"
                "  DO NOT chmod inside the EvoClaw container — the mount is read-only."
            )
        if not (rg_path.stat().st_mode & _stat.S_IXUSR):
            raise Exception(
                f"Vendored rg not executable at {{rg_path}}.\\n"
                "  Run \\'bun install\\' or \\'bun run restore-vendor-rg\\' in the host repo."
            )
        print(f"Vendored rg OK ({{_triplet}}): {{rg_path}}")
except Exception as e:
    print(f"FATAL: ripgrep setup failed: {{e}}")
    raise

# === Claude Code Agent Team: Copy Claude credentials (Step 6) ===
try:
    import pwd as _pwd
    fake_user = _pwd.getpwnam("fakeroot")
    uid, gid = fake_user.pw_uid, fake_user.pw_gid

    claude_dir = _Path("/home/fakeroot/.claude")
    claude_dir.mkdir(parents=True, exist_ok=True)

    cred_src = _Path("/tmp/host-claude-credentials/.credentials.json")
    cred_dst = claude_dir / ".credentials.json"
    if cred_src.exists():
        shutil.copy2(cred_src, cred_dst)
        _os.chmod(cred_dst, 0o600)
        _os.chown(cred_dst, uid, gid)
        print(f"Copied credentials to {{cred_dst}}")

    _os.chown(claude_dir, uid, gid)
except Exception as e:
    print(f"Warning: credential copy failed: {{e}}")
'''

    def build_run_command(
        self,
        model: str,
        session_id: str,
        prompt_path: str,
    ) -> str:
        """Build the shell command to run the restored Claude Code Agent Team.

        The prompt is already at prompt_path inside the container (docker cp'd
        by AgentRunner.run() before this is called). The wrapper script reads it
        via stdin redirect.

        Raises:
            ValueError: If expected_tag was not provided at construction time.
        """
        if not self._expected_tag:
            raise ValueError(
                "ClaudeCodeAgentTeamFramework requires expected_tag to be set. "
                "Pass expected_tag='agent-impl-<milestone_id>' when constructing "
                "AgentRunner (run_milestone passes it automatically)."
            )
        return " ".join([
            "/usr/local/bin/run-cat-wrapper",
            shlex.quote(self._expected_tag),
            shlex.quote(resolve_model_alias(model)),
            shlex.quote(prompt_path),
        ])

    def build_resume_command(
        self,
        model: str,
        session_id: str,
        message_path: str,
    ) -> str:
        """Build the command to send a follow-up message (degraded resume).

        v1 STATUS: DEGRADED — true session resume is not supported.

        The restored CLI's --resume flag behaviour has not been verified for
        Agent Team mode. This implementation re-invokes the wrapper with the
        reminder message file as the prompt, starting a fresh bun process that
        reads the message as a new prompt. This means the agent loses prior
        conversation context.

        In practice, run_milestone calls resume only when the tag is missing
        after the first run (sending a commit reminder). Re-invoking the
        wrapper is safe in that limited scenario.

        If the restored CLI ever supports --resume <session_id> in Agent Team
        mode, update this to pass --resume and the session_id.
        """
        if not self._expected_tag:
            raise ValueError(
                "ClaudeCodeAgentTeamFramework requires expected_tag for resume."
            )
        return " ".join([
            "/usr/local/bin/run-cat-wrapper",
            shlex.quote(self._expected_tag),
            shlex.quote(resolve_model_alias(model)),
            shlex.quote(message_path),
        ])

    # ──────────────────────────────────────────────────────────────────────
    # Optional overrides
    # ──────────────────────────────────────────────────────────────────────

    def get_container_env_vars(self) -> List[str]:
        """Return Docker -e arguments for the container.

        Maps UNIFIED_* to ANTHROPIC_* (same as the claude-code adapter).
        Adds the Agent Team required flags and forwards optional
        cost/turn limits from the host environment.

        Ripgrep policy (default: vendored rg, USE_BUILTIN_RIPGREP unset):
        - Vendored rg is used when USE_BUILTIN_RIPGREP is unset or truthy.
          This is the default — no env var is forwarded for the default case.
        - System rg is used when CLAUDE_CODE_AGENT_TEAM_USE_SYSTEM_RG=1 on host.
          In that case BOTH vars are forwarded into the container:
            CLAUDE_CODE_AGENT_TEAM_USE_SYSTEM_RG=1  (read by wrapper preflight)
            USE_BUILTIN_RIPGREP=false               (read by ripgrep.ts)
        """
        env_vars = []

        if self._api_key:
            env_vars.extend(["-e", f"ANTHROPIC_API_KEY={self._api_key}"])
        if self._base_url:
            env_vars.extend(["-e", f"ANTHROPIC_BASE_URL={self._base_url}"])

        env_vars.extend([
            "-e", "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1",
            "-e", "CLAUDE_CODE_ENABLE_TASKS=1",
            # Bun must write its cache to writable /tmp, not the read-only mount.
            "-e", "BUN_CACHE_DIR=/tmp/bun-cache",
        ])

        # Ripgrep: default is vendored rg (USE_BUILTIN_RIPGREP left unset).
        # Opt-in to system rg by setting CLAUDE_CODE_AGENT_TEAM_USE_SYSTEM_RG=1 on host.
        if os.environ.get("CLAUDE_CODE_AGENT_TEAM_USE_SYSTEM_RG", "0") == "1":
            env_vars.extend([
                # Wrapper preflight reads this to skip the vendored rg check.
                "-e", "CLAUDE_CODE_AGENT_TEAM_USE_SYSTEM_RG=1",
                # ripgrep.ts reads this (isEnvDefinedFalsy) to skip vendored rg.
                "-e", "USE_BUILTIN_RIPGREP=false",
            ])

        # Forward optional cost/turn limits so the wrapper script can read them.
        max_turns = os.environ.get("CLAUDE_CODE_AGENT_TEAM_MAX_TURNS", "100")
        env_vars.extend(["-e", f"CLAUDE_CODE_AGENT_TEAM_MAX_TURNS={max_turns}"])

        max_budget = os.environ.get("CLAUDE_CODE_AGENT_TEAM_MAX_BUDGET_USD")
        if max_budget:
            env_vars.extend(["-e", f"CLAUDE_CODE_AGENT_TEAM_MAX_BUDGET_USD={max_budget}"])

        return env_vars
