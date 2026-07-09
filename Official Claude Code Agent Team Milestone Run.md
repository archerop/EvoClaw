# Official Claude Code Agent Team Milestone Run

This document gives the commands for running an EvoClaw milestone with the official Claude Code Agent Team adaptor and producing artifacts for the external Agent Team profiler.

## Context

Claude Code runs inside the EvoClaw Docker container. The external profiler normally watches Claude Code state outside Docker, so the EvoClaw adaptor runs the same watcher logic inside the container and copies the captured artifacts back to the EvoClaw run directory.

The adaptor captures:

```text
hook_events.jsonl
project_transcripts/
state_snapshots.jsonl
file_events.jsonl
fs_watcher_events.jsonl
captured_team_state/
teams/
tasks/
protocol_validation.json
adapter_summary.json
wrapper_trace.log
agent_stdout.txt
agent_stderr.txt
```

`teams/` and `tasks/` may be empty. Empty directories do not necessarily indicate failure.

## Run a milestone

Example: BurntSushi/ripgrep, `milestone_seed_292bc54_1`.

```bash
cd /home/archerop/evoclaw-work/EvoClaw

export PY=.venv/bin/python
export MILESTONE=milestone_seed_292bc54_1
export WORKSPACE_ROOT=/home/archerop/evoclaw-work/EvoClaw-data/BurntSushi_ripgrep_14.1.1_15.0.0
export SRS_PATH="$WORKSPACE_ROOT/srs/$MILESTONE/SRS.md"
export IMAGE=burntsushi_ripgrep_14.1.1_15.0.0/$MILESTONE:latest
export RUNROOT=/tmp/evoclaw_official_at_$(date +%Y%m%d_%H%M%S)

mkdir -p "$RUNROOT"

"$PY" harness/e2e/run_milestone.py \
  --workspace-root "$WORKSPACE_ROOT" \
  --milestone-id "$MILESTONE" \
  --srs-path "$SRS_PATH" \
  --output-dir "$RUNROOT" \
  --agent claude-code-agent-team-official \
  --image "$IMAGE" \
  2>&1 | tee "$RUNROOT/run_milestone.console.log"
```

Do not pass `--prompt-version` for the standard Agent Team run. With `--agent claude-code-agent-team-official`, the runner should select:

```text
milestone_v1_agent_team_official
```

Confirm:

```bash
grep -R "Prompt version:" "$RUNROOT" 2>/dev/null | tail -n 5
```

Expected:

```text
Prompt version: milestone_v1_agent_team_official (agent: claude-code-agent-team-official)
```

## Locate the run artifacts

```bash
AT="$(find "$RUNROOT" -type d -path '*/log/claude_code_agent_team_official' | head -n 1)"
RUN="$(dirname "$(dirname "$AT")")"

echo "RUN=$RUN"
echo "AT=$AT"
```

The profiler should consume `RUN`, not `AT`.

## Check required artifacts

```bash
ls -lh "$AT"/hook_events.jsonl
find "$AT/project_transcripts" -name '*.jsonl' | wc -l
find "$AT/project_transcripts" -name 'agent-*.jsonl' | wc -l
find "$AT/project_transcripts" -name 'agent-*.meta.json' | wc -l

ls -lh "$AT"/state_snapshots.jsonl
ls -lh "$AT"/file_events.jsonl
ls -lh "$AT"/fs_watcher_events.jsonl
test -d "$AT/captured_team_state"
test -d "$AT/teams"
test -d "$AT/tasks"
test -f "$AT/protocol_validation.json"
test -f "$AT/adapter_summary.json"
test -f "$RUN/log/agent_stdout.txt"
test -f "$RUN/log/agent_stderr.txt"
test ! -f "$AT/fs_probe_trace.jsonl"
```

A run is ready for profiler processing when:

```text
hook_events.jsonl exists and is non-empty
project_transcripts/ contains at least one lead transcript
project_transcripts/ contains at least one subagent agent-*.jsonl
project_transcripts/ contains at least one subagent agent-*.meta.json
state_snapshots.jsonl exists
file_events.jsonl exists
fs_watcher_events.jsonl exists
captured_team_state/ exists
teams/ exists
tasks/ exists
protocol_validation.json exists
fs_probe_trace.jsonl is absent
```

## Notes

Use an explicit `--image` until image-name derivation is fixed.

The run directory contains prompts, transcripts, hook payloads, and code context. Treat it as sensitive.

If the same output directory or container state is reused, copied transcripts or wrapper traces may contain older session entries. Prefer a fresh output directory for each experiment.
