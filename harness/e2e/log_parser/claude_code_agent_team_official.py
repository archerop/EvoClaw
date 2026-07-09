"""Log parser for the official Claude Code Agent Team adapter.

Evidence sources (no rev-CC internals):
  - agent_stdout.txt       — stream-json: tool_use blocks, result entries
  - hook_events.jsonl      — async hook events (TaskCreated/Completed/TeammateIdle etc.)
  - state_snapshots.jsonl  — snapshot daemon records
  - captured_team_state/   — versioned team/task file archives
  - teams/{name}/          — final team config and inboxes
  - tasks/{name}/          — final task JSON files
  - adapter_summary.json   — process lifecycle (tag_seen, exit_code, termination)
"""

import json
import logging
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from harness.e2e.log_parser.base import AgentLogParser, register_parser
from harness.e2e.log_parser.models import NativeUsageUnit, ToolCallRecord

logger = logging.getLogger(__name__)

# Tool names that signal official AT protocol usage
_TEAM_TOOL_NAMES = frozenset({
    "Task", "TaskCreate", "TaskGet", "TaskList",
    "TaskOutput", "TaskStop", "TaskUpdate",
    "Agent", "TeamCreate", "TeamDelete", "SendMessage",
})

# Task launcher tool names (evidence of subagent/teammate execution)
_LAUNCHER_NAMES = frozenset({"Task", "Agent"})

# Source file extensions — used for lead-edit violation detection
_SOURCE_EXTS = frozenset({
    ".rs", ".go", ".py", ".ts", ".tsx", ".js", ".jsx",
    ".java", ".kt", ".c", ".cpp", ".h", ".hpp", ".cs",
    ".rb", ".php", ".swift", ".scala", ".toml", ".mod",
})

# Paths that are NOT source (lead may edit these)
_NON_SOURCE_PREFIXES = (
    "/testbed/.claude/",
    "/tmp/",
    ".git/",
)


def _docker_cp(container_name: str, src: str, dst: Path) -> bool:
    """Copy a file from container to host; return True on success."""
    try:
        r = subprocess.run(
            ["docker", "cp", f"{container_name}:{src}", str(dst)],
            capture_output=True,
            check=False,
            timeout=30,
        )
        return r.returncode == 0
    except Exception as exc:
        logger.debug("docker cp %s failed: %s", src, exc)
        return False


def _docker_cp_dir(container_name: str, src_dir: str, dst_dir: Path) -> bool:
    """Copy a directory from container to host using the /. suffix trick."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    try:
        r = subprocess.run(
            ["docker", "cp", f"{container_name}:{src_dir}/.", str(dst_dir)],
            capture_output=True,
            check=False,
            timeout=60,
        )
        return r.returncode == 0
    except Exception as exc:
        logger.debug("docker cp dir %s failed: %s", src_dir, exc)
        return False


def _load_jsonl(path: Path) -> List[dict]:
    """Load all valid JSON objects from a JSONL file."""
    records: List[dict] = []
    if not path.exists():
        return records
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    except Exception as exc:
        logger.debug("_load_jsonl %s: %s", path, exc)
    return records


def _load_json(path: Path) -> Optional[dict]:
    """Load a single JSON file; return None on failure."""
    if not path.exists():
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return json.load(fh)
    except Exception as exc:
        logger.debug("_load_json %s: %s", path, exc)
        return None


@register_parser("claude-code-agent-team-official")
class ClaudeCodeAgentTeamOfficialLogParser(AgentLogParser):
    """Parser for official Claude Code Agent Team runs.

    Collects evidence from stream-json stdout, hook events, snapshot daemon
    records, and the ~/.claude/teams / ~/.claude/tasks directories.
    """

    FRAMEWORK_NAME = "claude-code-agent-team-official"

    def extract_trace(self, container_name: str, output_dir: Path) -> bool:
        """No-op: official AT adapter uses hook_events.jsonl for tracing."""
        logger.debug("extract_trace: no-op for claude-code-agent-team-official")
        return False

    def extract_raw_logs(
        self,
        container_name: str,
        output_dir: Path,
        session_id: Optional[str] = None,
    ) -> Path:
        """Copy all official AT evidence files from container.

        Files copied (non-fatal if absent):
          /tmp/adapter_summary.json               → logs_dir/adapter_summary.json
          /tmp/run_official_cat_wrapper_trace.log → logs_dir/wrapper_trace.log
          /tmp/hook_events.jsonl                  → logs_dir/hook_events.jsonl
          /tmp/claude_at_official_snap_logs/state_snapshots.jsonl
                                                  → logs_dir/state_snapshots.jsonl
          /tmp/claude_at_official_snap_logs/captured_team_state/
                                                  → logs_dir/captured_team_state/
          /home/fakeroot/.claude/teams/<name>/    → logs_dir/teams/<name>/
          /home/fakeroot/.claude/tasks/<name>/    → logs_dir/tasks/<name>/
        """
        logs_dir = output_dir / "claude_code_agent_team_official"
        logs_dir.mkdir(parents=True, exist_ok=True)

        # --- Flat files ---
        for src, dst_name in [
            ("/tmp/adapter_summary.json", "adapter_summary.json"),
            ("/tmp/run_official_cat_wrapper_trace.log", "wrapper_trace.log"),
            ("/tmp/hook_events.jsonl", "hook_events.jsonl"),
            ("/tmp/claude_at_official_snap_logs/state_snapshots.jsonl", "state_snapshots.jsonl"),
            # Vendored profiler watcher event streams (inotify + poll).
            ("/tmp/claude_at_official_snap_logs/file_events.jsonl", "file_events.jsonl"),
            ("/tmp/claude_at_official_snap_logs/fs_watcher_events.jsonl", "fs_watcher_events.jsonl"),
        ]:
            ok = _docker_cp(container_name, src, logs_dir / dst_name)
            if ok:
                logger.debug("Copied %s from container", dst_name)
            else:
                logger.debug("Could not copy %s (may not exist)", dst_name)

        # --- captured_team_state/ directory ---
        _docker_cp_dir(
            container_name,
            "/tmp/claude_at_official_snap_logs/captured_team_state",
            logs_dir / "captured_team_state",
        )

        # --- teams/ and tasks/ PARENT dirs (ROOT-PATH FIX) ---
        # Claude Code writes UUID-scoped runtime dirs (.claude/teams/<uuid>/,
        # .claude/tasks/<uuid>/), NOT under the fabricated expected_team_name.
        # Copy the parent dirs so the real <uuid>/ subdirs land as teams/<uuid>/...
        # and tasks/<uuid>/... Missing-safe: absent source → docker cp returns
        # non-zero and we log + continue.
        _docker_cp_dir(
            container_name, "/home/fakeroot/.claude/teams", logs_dir / "teams"
        )
        _docker_cp_dir(
            container_name, "/home/fakeroot/.claude/tasks", logs_dir / "tasks"
        )

        # --- ~/.claude/projects transcripts (lead + subagents/) — D.1 lifeline ---
        # The inner profiler's transcript-side reconstruction (first-line uuid,
        # teammate generations, workflow timeline, tool_use_id join) needs these.
        # Copied wholesale, preserving the {safe_cwd}/{sessionId}[/subagents] layout;
        # normalization is deferred to the bridge. Missing-safe: if the path is
        # absent the cp returns False and we log + continue (never crash).
        projects_dst = logs_dir / "project_transcripts"
        if _docker_cp_dir(
            container_name, "/home/fakeroot/.claude/projects", projects_dst
        ):
            n_jsonl = len(list(projects_dst.rglob("*.jsonl")))
            logger.info(
                "extract_raw_logs: copied project transcripts (%d *.jsonl) to %s",
                n_jsonl, projects_dst,
            )
        else:
            logger.warning(
                "extract_raw_logs: project transcripts not copied "
                "(/home/fakeroot/.claude/projects absent or docker cp failed)"
            )

        return logs_dir

    def parse_tool_calls(self, log_dir: Path) -> List[ToolCallRecord]:
        """Parse team-lead tool calls from stream-json stdout.

        Two-pass: Pass 1 collects tool_result timestamps; Pass 2 builds records.
        """
        stdout_file = log_dir.parent / "agent_stdout.txt"
        if not stdout_file.exists():
            logger.debug("parse_tool_calls: stdout_file not found at %s", stdout_file)
            return []

        # Pass 1: tool_use_id → timestamp from user/tool_result entries
        result_ts: Dict[str, datetime] = {}
        try:
            with open(stdout_file, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("type") != "user":
                        continue
                    ts_str = entry.get("timestamp", "")
                    if not ts_str:
                        continue
                    try:
                        ts = datetime.fromisoformat(ts_str.rstrip("Z"))
                    except (ValueError, AttributeError):
                        continue
                    msg = entry.get("message", {})
                    content = msg.get("content", []) if isinstance(msg, dict) else []
                    if not isinstance(content, list):
                        continue
                    for block in content:
                        if (
                            isinstance(block, dict)
                            and block.get("type") == "tool_result"
                        ):
                            tuid = block.get("tool_use_id")
                            if tuid:
                                result_ts[tuid] = ts
        except Exception as exc:
            logger.warning("parse_tool_calls pass 1 error: %s", exc)

        # Pass 2: one ToolCallRecord per tool_use block in assistant entries
        tool_calls: List[ToolCallRecord] = []
        call_idx = 0
        try:
            with open(stdout_file, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("type") != "assistant":
                        continue
                    msg = entry.get("message", {})
                    content = msg.get("content", []) if isinstance(msg, dict) else []
                    if not isinstance(content, list):
                        continue
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") != "tool_use":
                            continue
                        call_idx += 1
                        tool_id = block.get("id", f"call_{call_idx}")
                        tool_name = block.get("name", "Unknown")
                        tool_input = block.get("input", {})
                        ts = result_ts.get(tool_id, datetime.utcnow())
                        input_bytes = len(json.dumps(tool_input).encode("utf-8"))

                        bash_cmd: Optional[str] = None
                        if tool_name == "Bash" and isinstance(tool_input, dict):
                            bash_cmd = tool_input.get("command", "")

                        tool_calls.append(
                            ToolCallRecord(
                                id=tool_id,
                                name=tool_name,
                                timestamp=ts,
                                success=True,
                                input_size=input_bytes,
                                output_size=0,
                                is_subagent=False,
                                _bash_command=bash_cmd,
                            )
                        )
        except Exception as exc:
            logger.warning("parse_tool_calls pass 2 error: %s", exc)

        return tool_calls

    def parse_stdout_stats(
        self,
        stdout_file: Path,
        logs_dir: Optional[Path] = None,
    ) -> Dict:
        """Parse stream-json stdout plus evidence files for full protocol validation.

        Returns a dict with all keys required by compute_trial_stats, plus
        an 'agent_team_protocol' sub-dict with all layered evidence fields.
        """
        result: Dict = {
            "total_cost_usd": 0.0,
            "total_turns": 0,
            "modelUsage": {},
            "session_count": 1,
            "unique_session_count": 1,
            "tool_counts": {},
            "agent_team_protocol": {},
        }

        # --- Parse stream-json stdout ---
        tool_counts: Dict[str, int] = {}
        session_ids = set()
        total_turns = 0
        total_cost = 0.0
        model_usage: Dict[str, Dict] = {}
        # For lead-edit detection: tool_use blocks from lead
        lead_tool_inputs: List[dict] = []  # list of {name, input}
        # For MERGE/VALIDATION marker scanning: tool_result content
        task_result_texts: List[str] = []

        if stdout_file and stdout_file.exists():
            try:
                with open(stdout_file, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            entry = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        etype = entry.get("type", "")

                        if etype == "system":
                            sid = entry.get("session_id", "")
                            if sid:
                                session_ids.add(sid)

                        elif etype == "assistant":
                            total_turns += 1
                            msg = entry.get("message", {})
                            content = (
                                msg.get("content", []) if isinstance(msg, dict) else []
                            )
                            if isinstance(content, list):
                                for block in content:
                                    if not isinstance(block, dict):
                                        continue
                                    if block.get("type") == "tool_use":
                                        tname = block.get("name", "")
                                        tool_counts[tname] = tool_counts.get(tname, 0) + 1
                                        lead_tool_inputs.append({
                                            "name": tname,
                                            "input": block.get("input", {}),
                                        })

                        elif etype == "user":
                            # Collect Task tool results for marker scanning
                            msg = entry.get("message", {})
                            content = (
                                msg.get("content", []) if isinstance(msg, dict) else []
                            )
                            if isinstance(content, list):
                                for block in content:
                                    if (
                                        isinstance(block, dict)
                                        and block.get("type") == "tool_result"
                                    ):
                                        # Flatten result content to text
                                        res_content = block.get("content", "")
                                        if isinstance(res_content, str):
                                            task_result_texts.append(res_content)
                                        elif isinstance(res_content, list):
                                            for rc in res_content:
                                                if isinstance(rc, dict) and rc.get("type") == "text":
                                                    task_result_texts.append(rc.get("text", ""))

                        elif etype == "result":
                            cost = entry.get("cost_usd") or entry.get("total_cost", 0)
                            if cost:
                                total_cost += float(cost)
                            mu = entry.get("modelUsage") or entry.get("model_usage", {})
                            if isinstance(mu, dict):
                                for model_name, usage in mu.items():
                                    if model_name not in model_usage:
                                        model_usage[model_name] = {}
                                    if isinstance(usage, dict):
                                        for k, v in usage.items():
                                            model_usage[model_name][k] = (
                                                model_usage[model_name].get(k, 0) + v
                                            )
                            # Also check top-level cost fields
                            if not cost:
                                total_cost += float(entry.get("costUSD", 0))

            except Exception as exc:
                logger.warning("parse_stdout_stats stream-json error: %s", exc)

        result["total_turns"] = total_turns
        result["total_cost_usd"] = total_cost
        result["modelUsage"] = model_usage
        result["session_count"] = max(1, len(session_ids))
        result["unique_session_count"] = max(1, len(session_ids))
        result["tool_counts"] = tool_counts

        # --- Compute protocol validation ---
        protocol = self._compute_protocol_validation(
            tool_counts=tool_counts,
            lead_tool_inputs=lead_tool_inputs,
            task_result_texts=task_result_texts,
            logs_dir=logs_dir,
        )
        result["agent_team_protocol"] = protocol

        if logs_dir:
            try:
                pv_path = logs_dir / "protocol_validation.json"
                with open(pv_path, "w") as pf:
                    json.dump(protocol, pf, indent=2)
            except Exception as exc:
                logger.debug("Could not write protocol_validation.json: %s", exc)

        return result

    def parse_native_usage_units(
        self,
        log_dir: Path,
        stdout_file: Path,
    ) -> List[NativeUsageUnit]:
        """Extract per-model usage units from stream-json result entries."""
        units: List[NativeUsageUnit] = []
        if not stdout_file.exists():
            return units

        # Infer milestone_id from log_dir path hierarchy
        inferred_milestone_id: Optional[str] = None
        try:
            inferred_milestone_id = log_dir.parent.parent.name or None
        except Exception:
            pass

        result_idx = 0
        try:
            with open(stdout_file, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("type") != "result":
                        continue

                    result_idx += 1
                    entry_id = str(result_idx)
                    mu = entry.get("modelUsage") or entry.get("model_usage", {})
                    if not isinstance(mu, dict):
                        continue

                    for model_name, usage in mu.items():
                        if not isinstance(usage, dict):
                            continue
                        token_usage = {
                            k: int(v)
                            for k, v in usage.items()
                            if isinstance(v, (int, float))
                        }
                        cost = float(usage.get("cost", 0) or usage.get("costUSD", 0))
                        units.append(
                            NativeUsageUnit(
                                id=f"result_{entry_id}_{model_name}",
                                source_type="result",
                                timestamp=None,
                                model=model_name,
                                milestone_id=inferred_milestone_id,
                                token_usage=token_usage,
                                cost_usd=cost,
                                is_subagent=False,
                            )
                        )
        except Exception as exc:
            logger.warning("parse_native_usage_units error: %s", exc)

        return units

    # ── Protocol validation ─────────────────────────────────────────────────

    def _compute_protocol_validation(
        self,
        tool_counts: Dict[str, int],
        lead_tool_inputs: List[dict],
        task_result_texts: List[str],
        logs_dir: Optional[Path],
    ) -> Dict:
        """Compute all layered official AT evidence fields.

        Evidence sources (in priority order):
          1. adapter_summary.json — process lifecycle
          2. hook_events.jsonl    — hook event counts
          3. state_snapshots.jsonl + captured_team_state/ — snapshot counts
          4. teams/{name}/config.json — team config
          5. teams/{name}/inboxes/   — inbox files
          6. tasks/{name}/           — task files
          7. tool_counts             — team/launcher tool calls from stream-json
        """
        p: Dict = {}

        # ── Load auxiliary evidence ─────────────────────────────────────────
        summary: Dict = {}
        hook_events: List[dict] = []
        snap_records: List[dict] = []
        file_events: List[dict] = []
        fs_watcher_events: List[dict] = []
        team_config: Optional[Dict] = None
        expected_team_name = ""
        task_file_count = 0
        inbox_file_count = 0
        lock_file_count = 0
        captured_state_count = 0
        captured_unique_source_count = 0
        captured_dup_count = 0
        team_names_observed: List[str] = []
        team_config_member_names_final: List[str] = []
        team_config_member_names_seen: List[str] = []
        # ROOT-PATH FIX: actual UUID-scoped dirs discovered under the copied parents.
        discovered_team_dirs: List[str] = []
        discovered_task_dirs: List[str] = []

        if logs_dir and logs_dir.exists():
            summary = _load_json(logs_dir / "adapter_summary.json") or {}
            expected_team_name = summary.get("expected_team_name", "")

            hook_events = _load_jsonl(logs_dir / "hook_events.jsonl")
            snap_records = _load_jsonl(logs_dir / "state_snapshots.jsonl")
            # Vendored profiler watcher event streams (inotify + poll).
            file_events = _load_jsonl(logs_dir / "file_events.jsonl")
            fs_watcher_events = _load_jsonl(logs_dir / "fs_watcher_events.jsonl")

            # captured_team_state/ file count
            cts_dir = logs_dir / "captured_team_state"
            if cts_dir.exists():
                cts_files = list(cts_dir.iterdir())
                captured_state_count = len(cts_files)
                # Unique source paths from snapshot records
                seen_sources = set()
                dup_skipped = 0
                for rec in snap_records:
                    # Vendored profiler watcher uses "path" (old daemon used "source_path").
                    sp = rec.get("path", rec.get("source_path", ""))
                    if sp:
                        seen_sources.add(sp)
                captured_unique_source_count = len(seen_sources)
                # duplicates = total captures - unique sources
                captured_dup_count = max(0, len(snap_records) - captured_state_count)

            # Team/task file counts (ROOT-PATH FIX): scan the copied PARENT dirs
            # for the real UUID-scoped subdirs instead of the fabricated
            # expected_team_name. Counts are recursive and UUID-agnostic.
            teams_root = logs_dir / "teams"
            tasks_root = logs_dir / "tasks"

            if teams_root.exists():
                for team_dir in sorted(teams_root.iterdir()):
                    if not team_dir.is_dir():
                        continue
                    discovered_team_dirs.append(team_dir.name)
                    team_names_observed.append(team_dir.name)
                    config_path = team_dir / "config.json"
                    if config_path.exists():
                        _cfg = _load_json(config_path)
                        if isinstance(_cfg, dict):
                            team_config = _cfg
                            members = _cfg.get("members", [])
                            if isinstance(members, list):
                                for m in members:
                                    if isinstance(m, dict) and m.get("name"):
                                        team_config_member_names_final.append(m["name"])
                    # Inbox files (recursive under each team dir's inboxes/)
                    inboxes_dir = team_dir / "inboxes"
                    if inboxes_dir.exists():
                        inbox_file_count += sum(
                            1 for f in inboxes_dir.rglob("*") if f.is_file()
                        )

            if tasks_root.exists():
                for task_dir in sorted(tasks_root.iterdir()):
                    if not task_dir.is_dir():
                        continue
                    discovered_task_dirs.append(task_dir.name)
                    for f in task_dir.rglob("*"):
                        if not f.is_file():
                            continue
                        if f.suffix == ".json":
                            task_file_count += 1
                        elif f.name == ".lock":
                            lock_file_count += 1

            # Collect team names seen across snapshots
            seen_tnames: set = set()
            for rec in snap_records:
                tname = rec.get("team_name", "")
                if tname:
                    seen_tnames.add(tname)
            team_config_member_names_seen = sorted(seen_tnames)

        # ── Hook event counts ───────────────────────────────────────────────
        hook_event_count = len(hook_events)
        task_created_count = 0
        task_completed_count = 0
        teammate_idle_count = 0
        subagent_start_count = 0
        subagent_stop_count = 0
        pre_tool_use_count = 0
        post_tool_use_count = 0

        for ev in hook_events:
            et = ev.get("event_type", "")
            if et == "TaskCreated":
                task_created_count += 1
            elif et == "TaskCompleted":
                task_completed_count += 1
            elif et == "TeammateIdle":
                teammate_idle_count += 1
            elif et == "SubagentStart":
                subagent_start_count += 1
            elif et == "SubagentStop":
                subagent_stop_count += 1
            elif et == "PreToolUse":
                pre_tool_use_count += 1
            elif et == "PostToolUse":
                post_tool_use_count += 1

        # ── Tool counts from stream-json ────────────────────────────────────
        team_create_count = tool_counts.get("TeamCreate", 0)
        send_message_count = tool_counts.get("SendMessage", 0)
        team_delete_count = tool_counts.get("TeamDelete", 0)
        task_create_count = tool_counts.get("TaskCreate", 0)
        task_update_count = tool_counts.get("TaskUpdate", 0)
        task_output_count = tool_counts.get("TaskOutput", 0)
        task_list_count = tool_counts.get("TaskList", 0)
        task_get_count = tool_counts.get("TaskGet", 0)
        task_stop_count = tool_counts.get("TaskStop", 0)

        # Launcher counts (Task + Agent tool calls from lead)
        task_launcher_count = sum(
            tool_counts.get(n, 0) for n in _LAUNCHER_NAMES
        )
        task_launcher_with_name_count = sum(
            1 for t in lead_tool_inputs
            if t["name"] in _LAUNCHER_NAMES
            and isinstance(t.get("input"), dict)
            and t["input"].get("name", "")
        )

        # ── Role classification ─────────────────────────────────────────────
        implementer_count = 0
        merge_count = 0
        validation_count = 0
        uncategorized_count = 0
        for t in lead_tool_inputs:
            if t["name"] not in _LAUNCHER_NAMES:
                continue
            inp = t.get("input", {})
            if not isinstance(inp, dict):
                continue
            role = self._classify_launcher_role(
                inp.get("name", ""), str(inp.get("prompt", ""))
            )
            if role == "implementer":
                implementer_count += 1
            elif role == "merge":
                merge_count += 1
            elif role == "validation":
                validation_count += 1
            else:
                uncategorized_count += 1

        required_roles_valid = implementer_count >= 1 and merge_count >= 1 and validation_count >= 1

        # ── MERGE_RESULT / VALIDATION_RESULT markers ────────────────────────
        merge_vals: List[str] = []
        merge_srcs: List[str] = []
        val_vals: List[str] = []
        val_srcs: List[str] = []
        for idx, text in enumerate(task_result_texts):
            markers = self._scan_text_for_markers(text)
            src_key = f"task_result_{idx}"
            if markers.get("merge_result"):
                merge_vals.append(markers["merge_result"])
                merge_srcs.append(src_key)
            if markers.get("validation_result"):
                val_vals.append(markers["validation_result"])
                val_srcs.append(src_key)

        merge_result_value = merge_vals[-1] if merge_vals else None
        val_result_value = val_vals[-1] if val_vals else None

        # ── Lead source-edit violation ──────────────────────────────────────
        lead_edit_count = 0
        lead_src_edit_count = 0
        lead_src_edit_paths: List[str] = []
        lead_non_src_paths: List[str] = []
        for t in lead_tool_inputs:
            if t["name"] not in ("Edit", "Write", "MultiEdit"):
                continue
            lead_edit_count += 1
            inp = t.get("input", {})
            path_arg = (
                inp.get("file_path") or inp.get("path") or inp.get("notebook_path", "")
            )
            if not path_arg:
                continue
            if self._is_source_impacting_path(str(path_arg)):
                lead_src_edit_count += 1
                lead_src_edit_paths.append(str(path_arg))
            else:
                lead_non_src_paths.append(str(path_arg))

        lead_source_edit_violation = lead_src_edit_count > 0

        # ── Post-tag tool calls ─────────────────────────────────────────────
        # Count tool calls after the last git tag in the lead's stream.
        # Detected via Bash commands containing "git tag agent-impl-".
        tag_cmd_indices: List[int] = []
        for idx, t in enumerate(lead_tool_inputs):
            if t["name"] == "Bash":
                cmd = str(t.get("input", {}).get("command", ""))
                if "git tag agent-impl-" in cmd and "--delete" not in cmd:
                    tag_cmd_indices.append(idx)
        if tag_cmd_indices:
            last_tag_idx = tag_cmd_indices[-1]
            post_tag_calls = lead_tool_inputs[last_tag_idx + 1:]
            post_tag_count = len(post_tag_calls)
            post_tag_names = [t["name"] for t in post_tag_calls]
            tag_is_last = post_tag_count == 0
        else:
            post_tag_count = 0
            post_tag_names = []
            tag_is_last = False

        # ── Observability dimensions ────────────────────────────────────────
        team_config_observed = team_config is not None
        observed_team_name_matches: Optional[bool] = None
        if expected_team_name and team_names_observed:
            observed_team_name_matches = expected_team_name in team_names_observed

        agent_team_evidence = (
            team_config_observed
            or task_file_count > 0
            or inbox_file_count > 0
            or task_created_count > 0
            or task_completed_count > 0
            or teammate_idle_count > 0
            or send_message_count > 0
            or team_create_count > 0
        )
        worker_evidence = (
            task_launcher_count > 0
            or subagent_start_count > 0
            or task_created_count > 0
            or task_completed_count > 0
        )
        observability_passed = agent_team_evidence and worker_evidence

        tag_seen = summary.get("tag_seen", False)
        exit_code = summary.get("exit_code")
        process_lifecycle_passed = (
            exit_code in (0, -1, -15)
            if exit_code is not None else False
        )
        artifact_completion_passed = (
            val_result_value == "PASS"
            and tag_seen
        )
        completion_condition_met = observability_passed and artifact_completion_passed
        termination_after_completion = summary.get("terminated_after_tag", False)

        # ── observed_behavior_class ─────────────────────────────────────────
        if agent_team_evidence and worker_evidence and artifact_completion_passed and process_lifecycle_passed:
            obs_class = "official_agent_team"
        elif agent_team_evidence and worker_evidence:
            obs_class = "agent_team_partial"
        elif task_launcher_count > 0 or subagent_start_count > 0:
            obs_class = "subagent_delegation"
        elif len(lead_tool_inputs) > 0:
            obs_class = "single_session_only"
        else:
            obs_class = "ambiguous"

        # ── Protocol valid summary booleans ────────────────────────────────
        agent_team_protocol_valid = observability_passed
        named_teammate_protocol_valid = (
            agent_team_protocol_valid
            and task_launcher_with_name_count >= 1
            and send_message_count >= 1
        )

        # ── Role protocol ───────────────────────────────────────────────────
        role_warnings: List[str] = []
        if merge_count > 1:
            role_warnings.append(f"multiple merge agents spawned: {merge_count}")
        if validation_count > 1:
            role_warnings.append(f"multiple validation agents spawned: {validation_count}")

        role_protocol_valid = (
            required_roles_valid
            and merge_result_value == "PASS"
            and val_result_value == "PASS"
            and not lead_source_edit_violation
        )
        role_reason_parts = []
        if not required_roles_valid:
            role_reason_parts.append(
                f"roles: impl={implementer_count} merge={merge_count} val={validation_count}"
            )
        if merge_result_value != "PASS":
            role_reason_parts.append(f"MERGE_RESULT={merge_result_value!r}")
        if val_result_value != "PASS":
            role_reason_parts.append(f"VALIDATION_RESULT={val_result_value!r}")
        if lead_source_edit_violation:
            role_reason_parts.append("lead_source_edit_violation")
        role_protocol_reason = "; ".join(role_reason_parts) if role_reason_parts else "ok"

        # ── Completion protocol ─────────────────────────────────────────────
        completion_protocol_valid = tag_is_last and tag_seen
        completion_reason = "ok" if completion_protocol_valid else (
            "tag_not_created" if not tag_seen else "post_tag_tool_calls_detected"
        )

        # ── Assemble result ─────────────────────────────────────────────────
        p = {
            # Official AT evidence fields
            "expected_team_name": expected_team_name,
            "observed_team_name_matches_expected": observed_team_name_matches,
            "observed_behavior_class": obs_class,
            "team_config_observed": team_config_observed,
            "task_file_count": task_file_count,
            "inbox_file_count": inbox_file_count,
            "lock_file_count": lock_file_count,
            "captured_team_state_file_count": captured_state_count,
            "captured_team_state_unique_source_file_count": captured_unique_source_count,
            "captured_team_state_duplicate_skipped_count": captured_dup_count,
            # Vendored profiler watcher raw-artifact counts.
            "state_snapshot_count": len(snap_records),
            "file_event_count": len(file_events),
            "fs_watcher_event_count": len(fs_watcher_events),
            "team_names_observed": team_names_observed,
            "team_config_member_names_final": team_config_member_names_final,
            "team_config_member_names_seen_across_snapshots": team_config_member_names_seen,
            # ROOT-PATH FIX: real UUID-scoped dirs discovered under copied parents
            "discovered_team_dirs": discovered_team_dirs,
            "discovered_task_dirs": discovered_task_dirs,
            # Tool counts
            "team_create_count": team_create_count,
            "send_message_count": send_message_count,
            "team_delete_count": team_delete_count,
            "task_launcher_count": task_launcher_count,
            "task_launcher_with_name_count": task_launcher_with_name_count,
            "task_create_count": task_create_count,
            "task_update_count": task_update_count,
            "task_output_count": task_output_count,
            "task_list_count": task_list_count,
            "task_get_count": task_get_count,
            "task_stop_count": task_stop_count,
            # Hook counts
            "hook_event_count": hook_event_count,
            "task_created_hook_count": task_created_count,
            "task_completed_hook_count": task_completed_count,
            "teammate_idle_hook_count": teammate_idle_count,
            "subagent_start_count": subagent_start_count,
            "subagent_stop_count": subagent_stop_count,
            "hook_pre_tool_use_count": pre_tool_use_count,
            "hook_post_tool_use_count": post_tool_use_count,
            # Observability dimensions
            "agent_team_evidence_observed": agent_team_evidence,
            "worker_evidence_observed": worker_evidence,
            "agent_team_observability_passed": observability_passed,
            "artifact_completion_passed": artifact_completion_passed,
            "process_lifecycle_passed": process_lifecycle_passed,
            "completion_condition_met": completion_condition_met,
            "termination_after_completion": termination_after_completion,
            # Protocol summary booleans
            "agent_team_protocol_valid": agent_team_protocol_valid,
            "agent_team_protocol_reason": (
                "ok" if agent_team_protocol_valid else "insufficient_evidence"
            ),
            "named_teammate_protocol_valid": named_teammate_protocol_valid,
            # Role protocol
            "implementer_agent_count": implementer_count,
            "merge_agent_count": merge_count,
            "validation_agent_count": validation_count,
            "uncategorized_agent_count": uncategorized_count,
            "required_roles_valid": required_roles_valid,
            "merge_agent_count_exactly_one": merge_count == 1,
            "validation_agent_count_exactly_one": validation_count == 1,
            "multiple_merge_agents_observed": merge_count > 1,
            "multiple_validation_agents_observed": validation_count > 1,
            "role_protocol_valid": role_protocol_valid,
            "role_protocol_reason": role_protocol_reason,
            "role_protocol_warnings": role_warnings,
            # MERGE / VALIDATION markers
            "merge_result_observed": bool(merge_vals),
            "merge_result_value": merge_result_value,
            "merge_result_values_observed": merge_vals,
            "merge_result_source": merge_srcs[-1] if merge_srcs else None,
            "merge_result_sources_observed": merge_srcs,
            "validation_result_observed": bool(val_vals),
            "validation_result_value": val_result_value,
            "validation_result_values_observed": val_vals,
            "validation_result_source": val_srcs[-1] if val_srcs else None,
            "validation_result_sources_observed": val_srcs,
            # Lead-edit violation
            "lead_direct_edit_suspected": lead_edit_count > 0,
            "lead_edit_tool_count": lead_edit_count,
            "lead_source_edit_violation": lead_source_edit_violation,
            "lead_source_edit_tool_count": lead_src_edit_count,
            "lead_source_edit_paths": lead_src_edit_paths,
            "lead_non_source_edit_paths": lead_non_src_paths,
            # Completion / post-tag
            "tag_is_last_action": tag_is_last,
            "post_tag_tool_call_count": post_tag_count,
            "post_tag_tool_names": post_tag_names,
            "completion_protocol_valid": completion_protocol_valid,
            "completion_protocol_reason": completion_reason,
            # Process lifecycle from adapter_summary
            "tag_seen": tag_seen,
            "exit_code": exit_code,
            "duration_seconds": summary.get("duration_seconds"),
            "start_time_iso": summary.get("start_time_iso"),
            "end_time_iso": summary.get("end_time_iso"),
            "used_setsid": summary.get("used_setsid", False),
        }

        return p

    # ── Helpers ─────────────────────────────────────────────────────────────

    def _classify_launcher_role(self, name: str, prompt: str) -> str:
        """Classify a Task/Agent call's role from its name field."""
        n = name.lower()
        if any(k in n for k in ("implementer", "implement", "fixer", "fix")):
            return "implementer"
        if any(k in n for k in ("merge", "integrator")):
            return "merge"
        if any(k in n for k in ("validator", "validation", "validate")):
            return "validation"
        # Fall back to prompt scanning for uncategorized names
        p = prompt.lower()
        if any(k in p for k in ("merge result", "merge_result")):
            return "merge"
        if any(k in p for k in ("validation result", "validation_result")):
            return "validation"
        return "uncategorized"

    def _scan_text_for_markers(self, text: str) -> Dict:
        """Scan text for MERGE_RESULT and VALIDATION_RESULT markers (exact line match)."""
        result: Dict = {}
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("MERGE_RESULT:"):
                val = stripped.split(":", 1)[1].strip()
                result["merge_result"] = val
            elif stripped.startswith("VALIDATION_RESULT:"):
                val = stripped.split(":", 1)[1].strip()
                result["validation_result"] = val
        return result

    def _is_source_impacting_path(self, path: str) -> bool:
        """Return True if path is a source file the team lead should not edit."""
        if not path:
            return False
        # Non-source prefixes
        for prefix in _NON_SOURCE_PREFIXES:
            if path.startswith(prefix):
                return False
        # Check extension
        _, ext = os.path.splitext(path)
        if ext.lower() in _SOURCE_EXTS:
            return True
        # Also flag paths in src directories without extension check
        if "/src/" in path or path.startswith("src/"):
            return True
        return False
