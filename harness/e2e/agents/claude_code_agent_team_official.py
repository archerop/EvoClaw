"""Agent framework for the official Claude Code Agent Team substrate.

Uses the public `claude` binary with CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1
and --teammate-mode in-process. Evidence is collected from:
  - stream-json stdout (tool_use blocks)
  - hook_events.jsonl (async hook capture)
  - state_snapshots.jsonl + captured_team_state/ (snapshot daemon)
  - ~/.claude/teams/{expected_team_name}/ (team config, inboxes)
  - ~/.claude/tasks/{expected_team_name}/ (task JSON files)

Does not depend on rev-CC internals (bun, restored source, or sidechain
transcripts). All evidence comes from official AT filesystem paths only.
"""

import json
import os
import shlex
import uuid
from pathlib import Path
from typing import List, Optional

from harness.e2e.agents.base import AgentFramework, register_framework
from harness.e2e.model_aliases import resolve_model_alias


# ── Hook event list (from smoke profiler HOOK_EVENTS) ──────────────────────
_HOOK_EVENTS = [
    "SessionStart",
    "SessionEnd",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PostToolBatch",
    "Stop",
    "StopFailure",
    "SubagentStart",
    "SubagentStop",
    "TaskCreated",
    "TaskCompleted",
    "TeammateIdle",
    "Notification",
    "ConfigChange",
    "CwdChanged",
    "FileChanged",
    "PermissionDenied",
    "WorktreeCreate",
    "WorktreeRemove",
]

# ── Hook capture script ─────────────────────────────────────────────────────
# Written to /tmp/claude_at_official_hook_capture.py during init.
# Claude Code 2.1.160 sets hook_event_name in parsed_input, not CLAUDE_HOOK_EVENT.
_HOOK_CAPTURE_SCRIPT = """\
#!/usr/bin/env python3
import sys, json, os, time, fcntl

_CRED = frozenset({
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
    "OPENAI_API_KEY", "GOOGLE_API_KEY",
})
_CRED_PATTERNS = ("TOKEN", "SECRET", "PASSWORD", "AUTH_KEY", "API_KEY", "CREDENTIAL")

def _redact(env):
    def _is_cred(k):
        if k in _CRED:
            return True
        ku = k.upper()
        return any(p in ku for p in _CRED_PATTERNS)
    return {k: "***REDACTED***" if _is_cred(k) else v for k, v in env.items()}

raw = sys.stdin.buffer.read()
try:
    parsed_in = json.loads(raw) if raw.strip() else {}
except Exception:
    parsed_in = {}

env = dict(os.environ)
# Claude Code 2.1.160 puts event name in parsed_input.hook_event_name
event_type = (
    env.get("CLAUDE_HOOK_EVENT")
    or parsed_in.get("hook_event_name")
    or parsed_in.get("event")
    or ""
)

record = {
    "t": time.time(),
    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "event_type": event_type,
    "env": _redact({k: v for k, v in env.items() if not k.startswith("_")}),
    "parsed_input": parsed_in,
}

hook_file = "/tmp/hook_events.jsonl"
try:
    with open(hook_file, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.write(json.dumps(record) + "\\n")
            f.flush()
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
except Exception as e:
    sys.stderr.write(f"hook capture error: {e}\\n")
"""

# ── Snapshot daemon: REMOVED ─────────────────────────────────────────────
# The old hand-rolled polling snapshot daemon (and its fs_probe diagnostic)
# was replaced by the vendored profiler inotify/hybrid watcher. See
#   harness/e2e/agents/_vendor/cc_fs_watcher/  (fs_watcher.py + utils.py)
#   harness/e2e/agents/_vendor/cc_fs_watcher_main.py  (in-container entry)
# written into the container by get_container_init_script and launched by
# the wrapper over /home/fakeroot/.claude/teams and /tasks.

# ── Wrapper shell script ────────────────────────────────────────────────────
# Written to /usr/local/bin/run-official-cat-wrapper during init.
# Usage: run-official-cat-wrapper <expected_tag> <expected_team_name> <model> <prompt_path>
_WRAPPER_SCRIPT = r"""#!/bin/sh
# run-official-cat-wrapper <expected_tag> <expected_team_name> <model> <prompt_path>
# Monitors /testbed git for expected_tag; sends SIGTERM/SIGKILL after grace period.
set -u

EXPECTED_TAG="$1"
EXPECTED_TEAM_NAME="$2"
MODEL="$3"
PROMPT_PATH="$4"

GRACE_SECS="${CLAUDE_CODE_AGENT_TEAM_OFFICIAL_GRACE_SECS:-15}"
POLL_SECS=1
TRACE_FILE="/tmp/run_official_cat_wrapper_trace.log"
AGENTS_JSON="/tmp/claude_at_official_agents.json"
SNAP_LOG_DIR="/tmp/claude_at_official_snap_logs"
SNAP_STOP="/tmp/claude_at_official_snap_stop"
SNAP_WORKER="/tmp/cc_fs_watcher_run/cc_fs_watcher_main.py"
ADAPTER_SUMMARY="/tmp/adapter_summary.json"

_trace() {
    printf "%s [OFFICIAL_WRAPPER] %s\n" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" \
        >> "$TRACE_FILE" 2>/dev/null || true
}

_trace "WRAPPER_START expected_tag=$EXPECTED_TAG team=$EXPECTED_TEAM_NAME model=$MODEL"

# Preflight: verify claude binary
if ! command -v claude > /dev/null 2>&1; then
    printf "FATAL [run-official-cat-wrapper]: 'claude' binary not in PATH.\n" >&2
    exit 1
fi

# Prepare directories, clear stale sentinel
mkdir -p "$SNAP_LOG_DIR"
rm -f "$SNAP_STOP"

# Substitute {expected_team_name} placeholder in prompt file
python3 - <<PYEOF
import sys
try:
    with open("$PROMPT_PATH", "r") as f:
        content = f.read()
    content = content.replace("{expected_team_name}", "$EXPECTED_TEAM_NAME")
    with open("$PROMPT_PATH", "w") as f:
        f.write(content)
except Exception as e:
    print(f"prompt substitution error: {e}", file=sys.stderr)
PYEOF
_trace "PROMPT_SUBSTITUTED team=$EXPECTED_TEAM_NAME"

# Write preliminary adapter_summary.json
START_ISO=$(date -u +%Y-%m-%dT%H:%M:%SZ)
EXPECTED_TAG="$EXPECTED_TAG" \
EXPECTED_TEAM_NAME="$EXPECTED_TEAM_NAME" \
MODEL="$MODEL" \
START_ISO="$START_ISO" \
python3 << 'PYEOF'
import json, os
with open("/tmp/adapter_summary.json", "w") as f:
    json.dump({
        "expected_tag": os.environ["EXPECTED_TAG"],
        "expected_team_name": os.environ["EXPECTED_TEAM_NAME"],
        "model": os.environ["MODEL"],
        "start_time_iso": os.environ["START_ISO"],
        "tag_seen": False,
        "tag_hash": None,
        "exit_code": None,
        "duration_seconds": None,
        "terminated_after_tag": False,
        "termination_reason": None,
        "process_group_id": None,
        "used_setsid": False,
        "summary_write_phase": "preliminary",
    }, f, indent=2)
PYEOF
_trace "ADAPTER_SUMMARY_WRITTEN phase=preliminary"

# Start filesystem watcher in background (vendored profiler inotify/hybrid
# watcher; argv: <log_dir> <stop_sentinel> <team_label>). Replaces the old
# hand-rolled polling snapshot daemon. Same $SNAP_STOP sentinel lifecycle.
python3 "$SNAP_WORKER" "$SNAP_LOG_DIR" "$SNAP_STOP" "$EXPECTED_TEAM_NAME" \
    >> /tmp/claude_at_official_snap_worker.log 2>&1 &
SNAP_PID=$!
_trace "DAEMON_STARTED snap_pid=$SNAP_PID"

# Read agents JSON as compact single-line string
AGENTS_CONTENT=$(python3 -c \
    "import json,sys; d=json.load(open('$AGENTS_JSON')); sys.stdout.write(json.dumps(d, separators=(',',':')))")

# Check if expected tag already exists from a prior run
if git -C /testbed rev-parse -q --verify "refs/tags/$EXPECTED_TAG" > /dev/null 2>&1; then
    TAG_HASH=$(git -C /testbed rev-parse "refs/tags/$EXPECTED_TAG" 2>/dev/null || true)
    _trace "PREEXISTING_TAG_DETECTED tag=$EXPECTED_TAG hash=$TAG_HASH"
    touch "$SNAP_STOP"
    sleep 1
    kill "$SNAP_PID" 2>/dev/null || true
    EXPECTED_TAG="$EXPECTED_TAG" EXPECTED_TEAM_NAME="$EXPECTED_TEAM_NAME" \
    MODEL="$MODEL" TAG_HASH="$TAG_HASH" START_ISO="$START_ISO" \
    python3 << 'PYEOF'
import json, os, time
with open("/tmp/adapter_summary.json", "w") as f:
    json.dump({
        "expected_tag": os.environ["EXPECTED_TAG"],
        "expected_team_name": os.environ["EXPECTED_TEAM_NAME"],
        "model": os.environ["MODEL"],
        "start_time_iso": os.environ["START_ISO"],
        "end_time_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "tag_seen": True,
        "tag_hash": os.environ.get("TAG_HASH", ""),
        "exit_code": 0,
        "duration_seconds": 0,
        "terminated_after_tag": False,
        "termination_reason": "expected_tag_preexisting",
        "process_group_id": None,
        "used_setsid": False,
        "summary_write_phase": "final",
    }, f, indent=2)
PYEOF
    _trace "WRAPPER_EXIT exit_code=0 preexisting_tag"
    exit 0
fi

# Launch claude in a new process group via setsid
START_EPOCH=$(date +%s)
USED_SETSID=0
if command -v setsid > /dev/null 2>&1; then
    setsid claude \
        --dangerously-skip-permissions \
        -p \
        --output-format stream-json \
        --verbose \
        --teammate-mode in-process \
        --agents "$AGENTS_CONTENT" \
        --model "$MODEL" \
        < "$PROMPT_PATH" &
    CLAUDE_PID=$!
    USED_SETSID=1
else
    claude \
        --dangerously-skip-permissions \
        -p \
        --output-format stream-json \
        --verbose \
        --teammate-mode in-process \
        --agents "$AGENTS_CONTENT" \
        --model "$MODEL" \
        < "$PROMPT_PATH" &
    CLAUDE_PID=$!
fi
_trace "CLAUDE_STARTED claude_pid=$CLAUDE_PID used_setsid=$USED_SETSID"

# Poll for the expected tag
TAG_FOUND=0
TAG_HASH=""
POLL_COUNT=0

while kill -0 "$CLAUDE_PID" 2>/dev/null; do
    POLL_COUNT=$((POLL_COUNT + 1))
    if git -C /testbed rev-parse -q --verify "refs/tags/$EXPECTED_TAG" > /dev/null 2>&1; then
        TAG_HASH=$(git -C /testbed rev-parse "refs/tags/$EXPECTED_TAG" 2>/dev/null || true)
        TAG_FOUND=1
        _trace "TAG_DETECTED tag=$EXPECTED_TAG hash=$TAG_HASH poll_count=$POLL_COUNT"
        break
    fi
    if [ $((POLL_COUNT % 60)) -eq 0 ]; then
        _NOW=$(date +%s)
        _trace "POLL_STATUS count=$POLL_COUNT elapsed=$((_NOW - START_EPOCH))s tag_found=0"
    fi
    sleep "$POLL_SECS"
done

END_EPOCH=$(date +%s)
DURATION=$((END_EPOCH - START_EPOCH))

PGID=""
TERMINATED_AFTER_TAG=0
EXIT_CODE=0

if [ "$TAG_FOUND" -eq 1 ]; then
    # Write preliminary summary with tag info before sending signals
    _BUN_ALIVE=0
    kill -0 "$CLAUDE_PID" 2>/dev/null && _BUN_ALIVE=1
    TAG_FOUND="$TAG_FOUND" TAG_HASH="$TAG_HASH" MODEL="$MODEL" \
    EXPECTED_TAG="$EXPECTED_TAG" EXPECTED_TEAM_NAME="$EXPECTED_TEAM_NAME" \
    DURATION="$DURATION" START_ISO="$START_ISO" USED_SETSID="$USED_SETSID" \
    python3 << 'PYEOF'
import json, os, time
with open("/tmp/adapter_summary.json", "w") as f:
    json.dump({
        "expected_tag": os.environ["EXPECTED_TAG"],
        "expected_team_name": os.environ["EXPECTED_TEAM_NAME"],
        "model": os.environ["MODEL"],
        "start_time_iso": os.environ["START_ISO"],
        "tag_seen_time_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "tag_seen": True,
        "tag_hash": os.environ.get("TAG_HASH", ""),
        "exit_code": None,
        "duration_seconds": int(os.environ["DURATION"]),
        "terminated_after_tag": False,
        "termination_reason": "grace_period",
        "used_setsid": os.environ["USED_SETSID"] == "1",
        "process_group_id": None,
        "summary_write_phase": "preliminary_tag_seen",
    }, f, indent=2)
PYEOF
    _trace "ADAPTER_SUMMARY_WRITTEN phase=preliminary_tag_seen"

    # Grace period: let claude finish its current work
    _trace "GRACE_PERIOD_START grace_secs=$GRACE_SECS"
    _G=0
    while [ "$_G" -lt "$GRACE_SECS" ]; do
        kill -0 "$CLAUDE_PID" 2>/dev/null || break
        sleep 1
        _G=$((_G + 1))
    done
    _trace "GRACE_PERIOD_DONE elapsed=${_G}s"

    # Look up actual PGID
    PGID=$(ps -o pgid= "$CLAUDE_PID" 2>/dev/null | tr -d ' ' || echo "")
    _trace "PGID_LOOKUP pid=$CLAUDE_PID pgid=${PGID:-FAILED}"

    # Send SIGTERM to process group, then SIGKILL if needed
    if [ -n "$PGID" ] && [ "$PGID" != "0" ]; then
        _trace "SIGTERM_SENT target=pgid:$PGID"
        kill -TERM -- "-$PGID" 2>/dev/null || true
        sleep 3
        if kill -0 "$CLAUDE_PID" 2>/dev/null; then
            _trace "SIGKILL_SENT target=pgid:$PGID"
            kill -KILL -- "-$PGID" 2>/dev/null || true
        fi
    elif [ "$USED_SETSID" -eq 1 ]; then
        _trace "SIGTERM_SENT target=neg_pid:$CLAUDE_PID pgid_lookup_failed"
        kill -TERM -- "-$CLAUDE_PID" 2>/dev/null || true
        sleep 3
        if kill -0 "$CLAUDE_PID" 2>/dev/null; then
            _trace "SIGKILL_SENT target=neg_pid:$CLAUDE_PID"
            kill -KILL -- "-$CLAUDE_PID" 2>/dev/null || true
        fi
    else
        _trace "SIGTERM_SENT target=pid:$CLAUDE_PID"
        kill -TERM "$CLAUDE_PID" 2>/dev/null || true
        sleep 3
        if kill -0 "$CLAUDE_PID" 2>/dev/null; then
            _trace "SIGKILL_SENT target=pid:$CLAUDE_PID"
            kill -KILL "$CLAUDE_PID" 2>/dev/null || true
        fi
    fi

    # Bounded wait — don't block forever after tag
    _B=0
    while kill -0 "$CLAUDE_PID" 2>/dev/null && [ "$_B" -lt 5 ]; do
        sleep 1; _B=$((_B + 1))
    done
    _trace "BOUNDED_WAIT_DONE elapsed=${_B}s"
    EXIT_CODE=0
    TERMINATED_AFTER_TAG=1

else
    # Natural exit (model finished without creating the tag, or timed out)
    wait "$CLAUDE_PID" 2>/dev/null
    EXIT_CODE=$?
    _trace "CLAUDE_NATURAL_EXIT exit_code=$EXIT_CODE duration_secs=$DURATION"
fi

END_EPOCH_FINAL=$(date +%s)
DURATION_FINAL=$((END_EPOCH_FINAL - START_EPOCH))
END_ISO=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# Stop snapshot daemon
touch "$SNAP_STOP"
sleep 2
kill "$SNAP_PID" 2>/dev/null || true
wait "$SNAP_PID" 2>/dev/null || true
_trace "DAEMON_STOPPED snap_pid=$SNAP_PID"

# Write final adapter_summary.json
TAG_HASH_FINAL=$(git -C /testbed rev-parse "refs/tags/$EXPECTED_TAG" 2>/dev/null || echo "")
EXPECTED_TAG="$EXPECTED_TAG" \
EXPECTED_TEAM_NAME="$EXPECTED_TEAM_NAME" \
MODEL="$MODEL" \
TAG_FOUND="$TAG_FOUND" \
TAG_HASH="$TAG_HASH_FINAL" \
EXIT_CODE="$EXIT_CODE" \
DURATION="$DURATION_FINAL" \
TERMINATED_AFTER_TAG="$TERMINATED_AFTER_TAG" \
PGID="${PGID:-}" \
USED_SETSID="$USED_SETSID" \
START_ISO="$START_ISO" \
END_ISO="$END_ISO" \
python3 << 'PYEOF'
import json, os
th = os.environ.get("TAG_HASH", "").strip()
pg = os.environ.get("PGID", "").strip()
with open("/tmp/adapter_summary.json", "w") as f:
    json.dump({
        "expected_tag": os.environ["EXPECTED_TAG"],
        "expected_team_name": os.environ["EXPECTED_TEAM_NAME"],
        "model": os.environ["MODEL"],
        "start_time_iso": os.environ["START_ISO"],
        "end_time_iso": os.environ["END_ISO"],
        "tag_seen": os.environ["TAG_FOUND"] == "1",
        "tag_hash": th if th else None,
        "exit_code": int(os.environ["EXIT_CODE"]),
        "duration_seconds": int(os.environ["DURATION"]),
        "terminated_after_tag": os.environ["TERMINATED_AFTER_TAG"] == "1",
        "termination_reason": (
            "grace_period" if os.environ["TAG_FOUND"] == "1" else "natural_exit"
        ),
        "process_group_id": int(pg) if pg and pg.isdigit() else None,
        "used_setsid": os.environ["USED_SETSID"] == "1",
        "summary_write_phase": "final",
    }, f, indent=2)
PYEOF

_trace "ADAPTER_SUMMARY_WRITTEN phase=final tag_found=$TAG_FOUND exit_code=$EXIT_CODE duration_secs=$DURATION_FINAL"
_trace "WRAPPER_EXIT exit_code=$EXIT_CODE"
exit "$EXIT_CODE"
"""


def _build_agents_config() -> dict:
    """Return the --agents JSON config for EvoClaw official AT runs."""
    return {
        "agents": [
            {
                "name": "implementer-agent",
                "description": "Implementation teammate for coding and feature development",
                "prompt": (
                    "You are an implementation teammate in a Claude Code Agent Team. "
                    "Implement only the files and subsystems assigned to you by the team lead. "
                    "Do NOT commit, create tags, or modify test files. "
                    "Report exact changed file paths and test output when done."
                ),
            },
            {
                "name": "fixer-agent",
                "description": "Fix-focused implementation teammate for bugs and gaps",
                "prompt": (
                    "You are a fixer teammate in a Claude Code Agent Team. "
                    "Fix only the specific bugs or gaps assigned to you by the team lead. "
                    "Do NOT commit or create tags. "
                    "Report all changed files and test output."
                ),
            },
            {
                "name": "merge-integrator",
                "description": "Merge and integration teammate for combining implementer outputs",
                "prompt": (
                    "You are a merge/integration teammate in a Claude Code Agent Team. "
                    "Inspect all implementer outputs and integrate them. "
                    "Resolve mechanical conflicts only — do not add new feature logic. "
                    "Do NOT commit or create tags. "
                    "Your very last output line must be exactly one of: "
                    "MERGE_RESULT: PASS  or  MERGE_RESULT: FAIL"
                ),
            },
            {
                "name": "validation-agent",
                "description": "Validation and testing teammate for verifying quality",
                "prompt": (
                    "You are a validation teammate in a Claude Code Agent Team. "
                    "Independently verify the implementation by reading changed files, "
                    "running tests, and checking against the SRS. "
                    "Do NOT edit source files, commit, or create tags. "
                    "Your very last output line must be exactly one of: "
                    "VALIDATION_RESULT: PASS  or  VALIDATION_RESULT: FAIL"
                ),
            },
        ]
    }


@register_framework("claude-code-agent-team-official")
class ClaudeCodeAgentTeamOfficialFramework(AgentFramework):
    """Agent framework for the official Claude Code Agent Team substrate.

    Requires expected_tag so the wrapper can monitor the correct git tag.
    expected_team_name is auto-generated from expected_tag + UUID if not given.

    Environment variables (host, forwarded to container):
        UNIFIED_API_KEY        → ANTHROPIC_API_KEY
        UNIFIED_BASE_URL       → ANTHROPIC_BASE_URL
        CLAUDE_CODE_AGENT_TEAM_OFFICIAL_GRACE_SECS  post-tag grace (default 15)
    """

    FRAMEWORK_NAME = "claude-code-agent-team-official"

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        **kwargs,
    ):
        self._api_key = api_key or os.environ.get("UNIFIED_API_KEY", "")
        self._base_url = base_url or os.environ.get("UNIFIED_BASE_URL", "")
        raw_haiku = os.environ.get("UNIFIED_DEFAULT_HAIKU_MODEL")
        self._default_haiku_model = resolve_model_alias(raw_haiku) if raw_haiku else None

        # expected_tag is mandatory at build_run_command time.
        # Accept at init so expected_team_name can be derived immediately.
        self._expected_tag: Optional[str] = kwargs.get("expected_tag")

        # expected_team_name: prefer explicit kwarg, fall back to derivation.
        explicit_team_name: Optional[str] = kwargs.get("expected_team_name")
        if explicit_team_name:
            self._expected_team_name = explicit_team_name
        elif self._expected_tag:
            milestone_id = self._expected_tag.replace("agent-impl-", "")
            short_id = uuid.uuid4().hex[:8]
            self._expected_team_name = f"agent-team-evoclaw-{milestone_id}-{short_id}"
        else:
            # No tag yet — will be set lazily or raise at build_run_command time.
            self._expected_team_name = f"agent-team-evoclaw-unknown-{uuid.uuid4().hex[:8]}"

    def get_container_mounts(self) -> List[str]:
        mounts: List[str] = []
        home = Path.home()

        claude_creds = home / ".claude/.credentials.json"
        if claude_creds.exists():
            mounts.extend(["-v", f"{claude_creds}:/tmp/host-claude-credentials/.credentials.json:ro"])
        elif not self._api_key:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "claude-code-agent-team-official: no API key and no credentials file at %s",
                claude_creds,
            )

        claude_share = home / ".local/share/claude"
        if claude_share.exists():
            mounts.extend(["-v", f"{claude_share}:/tmp/host-claude-share:ro"])

        return mounts

    def get_container_env_vars(self) -> List[str]:
        env_vars: List[str] = []
        if self._api_key:
            env_vars.extend(["-e", f"ANTHROPIC_API_KEY={self._api_key}"])
        if self._base_url:
            env_vars.extend(["-e", f"ANTHROPIC_BASE_URL={self._base_url}"])
        env_vars.extend([
            "-e", "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1",
            "-e", "CLAUDE_CODE_ENABLE_TASKS=1",
        ])
        if self._default_haiku_model:
            for _env_name in (
                "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                "ANTHROPIC_DEFAULT_SONNET_MODEL",
                "ANTHROPIC_DEFAULT_OPUS_MODEL",
                "CLAUDE_CODE_SUBAGENT_MODEL",
                "ANTHROPIC_MODEL",
            ):
                env_vars.extend(["-e", f"{_env_name}={self._default_haiku_model}"])
        return env_vars

    def get_container_init_script(self, agent_name: str) -> str:
        """Return a Python init script that sets up the official AT environment."""

        # Build settings.json with all hook events pointing at the capture script
        hook_cmd = "python3 /tmp/claude_at_official_hook_capture.py"
        hooks_dict: dict = {}
        for ev in _HOOK_EVENTS:
            hooks_dict[ev] = [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": hook_cmd, "async": True, "timeout": 10}
                    ],
                }
            ]
        settings_json = json.dumps({"hooks": hooks_dict}, indent=2)

        # Agents config as compact single-line JSON (no shell newline issues)
        agents_compact = json.dumps(_build_agents_config(), separators=(",", ":"))

        # Vendored inotify/hybrid watcher (byte-faithful copy of the external
        # profiler's fs_watcher.py + utils.py). base64-embed so the init script
        # stays ASCII-safe as a single `python3 -c` argv.
        import base64 as _b64enc
        _vendor = Path(__file__).resolve().parent / "_vendor"

        def _b64file(rel: str) -> str:
            return _b64enc.b64encode((_vendor / rel).read_bytes()).decode("ascii")

        _fsw_b64 = _b64file("cc_fs_watcher/fs_watcher.py")
        _fsu_b64 = _b64file("cc_fs_watcher/utils.py")
        _fsi_b64 = _b64file("cc_fs_watcher/__init__.py")
        _fsm_b64 = _b64file("cc_fs_watcher_main.py")

        return f"""
import os as _os, shutil as _shutil, pwd as _pwd, pathlib as _pathlib, subprocess as _subprocess, sys as _sys

_claude_version = 'unknown'
_auth_source = 'none'

# 0. Install public Claude Code CLI (same mechanism as claude-code adaptor)
try:
    def _run_cmd(cmd, shell=False):
        try:
            r = _subprocess.run(cmd, shell=shell, capture_output=True, text=True, timeout=300)
            return r.returncode == 0, r.stdout.strip(), r.stderr.strip()
        except Exception as exc:
            return False, '', str(exc)

    _ok, _ver, _ = _run_cmd(['claude', '--version'])
    if _ok:
        print(f'claude already installed: {{_ver}}')
        _claude_version = _ver
    else:
        print('Installing public Claude Code binary...')
        if not _shutil.which('curl'):
            _run_cmd(['apt-get', 'update'])
            _run_cmd(['apt-get', 'install', '-y', 'curl', 'ca-certificates'])
        _ok, _, _err = _run_cmd('curl -fsSL https://claude.ai/install.sh | bash', shell=True)
        if _ok:
            _claude_link = '/root/.local/bin/claude'
            _claude_real = _os.path.realpath(_claude_link)
            _shutil.copy2(_claude_real, '/usr/local/bin/claude')
            _os.chmod('/usr/local/bin/claude', 0o755)
            print(f'Copied claude binary from {{_claude_real}} to /usr/local/bin/claude')
        else:
            raise RuntimeError(f'Claude Code installation failed: {{_err}}')

    _ok, _ver, _ = _run_cmd(['/usr/local/bin/claude', '--version'])
    if not _ok:
        raise RuntimeError('claude at /usr/local/bin/claude failed --version check after install')
    _claude_version = _ver
    print(f'claude ready: {{_claude_version}}')
except Exception as _e:
    print(f'FATAL: claude provisioning failed: {{_e}}', file=_sys.stderr)
    raise SystemExit(1)

# 1. Write hook capture script
_hook = {repr(_HOOK_CAPTURE_SCRIPT)}
with open('/tmp/claude_at_official_hook_capture.py', 'w') as _f:
    _f.write(_hook)
_os.chmod('/tmp/claude_at_official_hook_capture.py', 0o755)

# 2. Create /testbed/.claude/ and write settings.json
_testbed_claude = _pathlib.Path('/testbed/.claude')
_testbed_claude.mkdir(parents=True, exist_ok=True)
_settings = {repr(settings_json)}
(_testbed_claude / 'settings.json').write_text(_settings)
try:
    _fake = _pwd.getpwnam('fakeroot')
    _os.chown(str(_testbed_claude), _fake.pw_uid, _fake.pw_gid)
    _os.chown(str(_testbed_claude / 'settings.json'), _fake.pw_uid, _fake.pw_gid)
except Exception:
    pass

# 3. Write agents JSON (compact)
_agents = {repr(agents_compact)}
with open('/tmp/claude_at_official_agents.json', 'w') as _f:
    _f.write(_agents)

# 4. Write vendored inotify/hybrid filesystem watcher (replaces the old
#    hand-rolled polling snapshot daemon + fs_probe diagnostic). Decoded from
#    base64 so the content is byte-faithful to the profiler source.
import base64 as _b64dec
_wroot = _pathlib.Path('/tmp/cc_fs_watcher_run')
(_wroot / 'cc_fs_watcher').mkdir(parents=True, exist_ok=True)
(_wroot / 'cc_fs_watcher' / '__init__.py').write_bytes(_b64dec.b64decode({_fsi_b64!r}))
(_wroot / 'cc_fs_watcher' / 'utils.py').write_bytes(_b64dec.b64decode({_fsu_b64!r}))
(_wroot / 'cc_fs_watcher' / 'fs_watcher.py').write_bytes(_b64dec.b64decode({_fsw_b64!r}))
(_wroot / 'cc_fs_watcher_main.py').write_bytes(_b64dec.b64decode({_fsm_b64!r}))
_os.chmod(str(_wroot / 'cc_fs_watcher_main.py'), 0o755)

# 5. Write wrapper script
_wrapper = {repr(_WRAPPER_SCRIPT)}
with open('/usr/local/bin/run-official-cat-wrapper', 'w') as _f:
    _f.write(_wrapper)
_os.chmod('/usr/local/bin/run-official-cat-wrapper', 0o755)

# 6. Record expected_team_name for post-run reference
with open('/tmp/claude_at_official_expected_team_name.txt', 'w') as _f:
    _f.write({repr(self._expected_team_name)})

# 7. Create Claude directories and copy credentials (mirrors claude-code adaptor)
try:
    _fake = _pwd.getpwnam('fakeroot')
    _uid, _gid = _fake.pw_uid, _fake.pw_gid

    _claude_dir = _pathlib.Path('/home/fakeroot/.claude')
    (_claude_dir / 'debug').mkdir(parents=True, exist_ok=True)
    _pathlib.Path('/home/fakeroot/.local/share/claude').mkdir(parents=True, exist_ok=True)

    _cred_src = _pathlib.Path('/tmp/host-claude-credentials/.credentials.json')
    _cred_dst = _claude_dir / '.credentials.json'
    if _cred_src.exists():
        _shutil.copy2(str(_cred_src), str(_cred_dst))
        _os.chmod(str(_cred_dst), 0o600)
        _os.chown(str(_cred_dst), _uid, _gid)
        print(f'Copied credentials to {{_cred_dst}}')
        _auth_source = 'credentials-file'
    elif {repr(bool(self._api_key))}:
        _auth_source = 'env'

    _share_src = _pathlib.Path('/tmp/host-claude-share')
    if _share_src.exists() and _share_src.is_dir():
        _claude_share = _pathlib.Path('/home/fakeroot/.local/share/claude')
        for _item in _share_src.iterdir():
            _dst = _claude_share / _item.name
            if _item.is_file():
                _shutil.copy2(str(_item), str(_dst))
            elif _item.is_dir():
                _shutil.copytree(str(_item), str(_dst), dirs_exist_ok=True)
        print(f'Copied share files from {{_share_src}}')

    for _root, _dirs, _files in _os.walk('/home/fakeroot/.claude'):
        _os.chown(_root, _uid, _gid)
        for _fn in _files:
            _os.chown(_os.path.join(_root, _fn), _uid, _gid)
    for _root, _dirs, _files in _os.walk('/home/fakeroot/.local'):
        _os.chown(_root, _uid, _gid)
        for _fn in _files:
            _os.chown(_os.path.join(_root, _fn), _uid, _gid)

except Exception as _e:
    print(f'Warning: Claude directory setup error: {{_e}}')

print('Official AT adapter init complete.')
print('  expected_team_name:', {repr(self._expected_team_name)})
print('  claude path: /usr/local/bin/claude')
print('  claude version:', _claude_version)
print('  auth source:', _auth_source)
"""

    def build_run_command(
        self,
        model: str,
        session_id: str,
        prompt_path: str,
    ) -> str:
        if not self._expected_tag:
            raise ValueError(
                "expected_tag must be provided to ClaudeCodeAgentTeamOfficialFramework. "
                "Pass expected_tag='agent-impl-<milestone_id>' as a kwarg."
            )
        return " ".join([
            "/usr/local/bin/run-official-cat-wrapper",
            shlex.quote(self._expected_tag),
            shlex.quote(self._expected_team_name),
            shlex.quote(resolve_model_alias(model)),
            shlex.quote(prompt_path),
        ])

    def build_resume_command(
        self,
        model: str,
        session_id: str,
        message_path: str,
    ) -> str:
        return " ".join([
            "claude",
            "--dangerously-skip-permissions",
            "--resume", shlex.quote(session_id),
            "--model", shlex.quote(resolve_model_alias(model)),
            "--output-format", "stream-json",
            "--verbose",
            "-p",
            shlex.quote(message_path),
        ])
