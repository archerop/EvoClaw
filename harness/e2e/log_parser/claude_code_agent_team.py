"""Log parser for the Claude Code Agent Team adapter (v3).

v3 additions over v2:
- parse_native_usage_units() parses agent_stdout.txt for type="result" entries
  and extracts per-model token usage and cost from the modelUsage field.  This
  eliminates the "native_usage_units is empty" RuntimeError from Phase 5.5.
- _compute_protocol_validation() now receives post_tag_tool_count and
  post_tag_tool_names, and emits tag_is_last_action / post_tag_tool_call_count /
  post_tag_tool_names fields.  Diagnostic only — not a hard protocol failure.

v2 additions over v1:
- parse_stdout_stats() now actually parses agent_stdout.txt stream-json for
  tool call counts, session IDs, and turn counts.
- _compute_protocol_validation() classifies runs as real multi-agent or
  bookkeeping-only based on source-verified semantics:
    * Task (wire alias for internal AgentTool) is the only real subagent launcher.
    * TeamCreate / TaskCreate / TaskUpdate are metadata-only operations.
    * Subagent transcripts live at subagents/agent-<id>.jsonl with isSidechain=true.
- extract_raw_logs() also docker-cp's /tmp/claude_code_agent_team_subagents/
  (populated by the wrapper script) into logs_dir/subagents/.
- parse_stdout_stats() writes protocol_validation.json to logs_dir.
- parse_stdout_stats() embeds validation under result["agent_team_protocol"]
  (non-breaking addition — compute_trial_stats() ignores unknown keys).
"""

import json
import logging
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Set

from harness.e2e.log_parser.base import AgentLogParser, register_parser
from harness.e2e.log_parser.models import NativeUsageUnit, ToolCallRecord

logger = logging.getLogger(__name__)

# Wire names treated as real subagent launchers.
# In the restored runtime, the model sees "Task" (LEGACY_AGENT_TOOL_NAME).
# "Agent" is the internal name and may appear in future runtimes.
_LAUNCHER_NAMES: Set[str] = {"Task", "Agent"}

# Tools that, when used by the lead stream, suggest direct source-file editing.
_DIRECT_EDIT_TOOL_NAMES: Set[str] = {"Edit", "Write"}


@register_parser("claude-code-agent-team")
class ClaudeCodeAgentTeamLogParser(AgentLogParser):
    """Log parser for claude-code-agent-team.

    Inherits directly from AgentLogParser (NOT ClaudeCodeLogParser) to avoid
    hard-coded assumptions about ~/.claude/projects/ log paths or the
    claude-extract CLI tool, neither of which applies to the restored binary.
    """

    FRAMEWORK_NAME = "claude-code-agent-team"

    # ──────────────────────────────────────────────────────────────────────
    # Abstract method implementations (all 4 required)
    # ──────────────────────────────────────────────────────────────────────

    def extract_trace(self, container_name: str, output_dir: Path) -> bool:
        """No-op: the restored binary has no equivalent of claude-extract."""
        logger.debug("extract_trace: no-op for claude-code-agent-team")
        return False

    def extract_raw_logs(
        self,
        container_name: str,
        output_dir: Path,
        session_id: Optional[str] = None,
    ) -> Path:
        """Copy debug JSONL, adapter_summary, and subagent transcripts from container.

        Files copied (non-fatal if absent):
        - /tmp/claude_agent_team_debug.jsonl    → logs_dir/debug.jsonl
        - /tmp/adapter_summary.json             → logs_dir/adapter_summary.json
        - /tmp/run_cat_wrapper_trace.log        → logs_dir/run_cat_wrapper_trace.log
        - /tmp/claude_code_agent_team_subagents/*.jsonl
                                               → logs_dir/subagents/*.jsonl

        Returns the logs subdirectory path regardless of copy success.
        """
        logs_dir = output_dir / "claude_code_agent_team"
        logs_dir.mkdir(parents=True, exist_ok=True)

        # Copy flat log files
        for src_path, dst_name in [
            ("/tmp/claude_agent_team_debug.jsonl", "debug.jsonl"),
            ("/tmp/adapter_summary.json", "adapter_summary.json"),
            ("/tmp/run_cat_wrapper_trace.log", "run_cat_wrapper_trace.log"),
        ]:
            try:
                result = subprocess.run(
                    ["docker", "cp",
                     f"{container_name}:{src_path}",
                     str(logs_dir / dst_name)],
                    capture_output=True,
                    check=False,
                )
                if result.returncode == 0:
                    logger.debug("Copied %s from container", dst_name)
                else:
                    logger.debug(
                        "Could not copy %s (may not exist): %s",
                        dst_name, result.stderr,
                    )
            except Exception as exc:
                logger.debug("docker cp %s failed: %s", dst_name, exc)

        # Copy subagent transcripts (Option A: wrapper pre-staged them to /tmp)
        subagents_dst = logs_dir / "subagents"
        subagents_dst.mkdir(parents=True, exist_ok=True)
        try:
            # docker cp with /. suffix copies directory contents
            result = subprocess.run(
                ["docker", "cp",
                 f"{container_name}:/tmp/claude_code_agent_team_subagents/.",
                 str(subagents_dst)],
                capture_output=True,
                check=False,
            )
            if result.returncode == 0:
                copied = list(subagents_dst.glob("*.jsonl"))
                logger.debug(
                    "Copied %d subagent transcript(s) from container", len(copied)
                )
            else:
                logger.debug(
                    "No subagent transcripts staged by wrapper (or copy failed): %s",
                    result.stderr.decode("utf-8", errors="replace").strip(),
                )
        except Exception as exc:
            logger.debug("Failed to copy subagent transcripts: %s", exc)

        return logs_dir

    def parse_tool_calls(self, log_dir: Path) -> List[ToolCallRecord]:
        """Return empty list — ToolCallRecord population deferred to v3."""
        return []

    def parse_stdout_stats(
        self,
        stdout_file: Path,
        logs_dir: Optional[Path] = None,
    ) -> Dict:
        """Parse agent_stdout.txt stream-json for statistics and protocol validation.

        Reads the Claude Code stream-json output line by line, counting tool
        uses by wire name, tracking session IDs and turns, and scanning any
        subagent transcripts that were staged in logs_dir/subagents/.

        Writes logs_dir/protocol_validation.json if logs_dir is provided.

        Returns a dict with all required keys so compute_trial_stats() succeeds,
        plus an "agent_team_protocol" key with the full validation result.
        """
        result: Dict = {
            "total_cost_usd": 0.0,
            "total_turns": 0,
            "modelUsage": {},
            "session_count": 0,
            "unique_session_count": 0,
        }

        if not stdout_file.exists():
            logger.debug("agent_stdout.txt not found at %s", stdout_file)
            validation = self._compute_protocol_validation(
                tool_counts={},
                subagent_transcript_count=0,
                sidechain_entry_count=0,
                distinct_agent_ids=set(),
                edit_write_count=0,
                post_tag_tool_count=0,
                post_tag_tool_names=[],
            )
            result["agent_team_protocol"] = validation
            self._write_protocol_validation(validation, logs_dir)
            return result

        # ── Parse stream-json ─────────────────────────────────────────────
        tool_counts: Dict[str, int] = {}
        task_with_name_count = 0
        session_ids: Set[str] = set()
        turn_count = 0
        edit_write_count = 0
        # Post-tag tool-call tracking (Part E)
        git_tag_seen = False
        post_tag_tool_count = 0
        post_tag_tool_names: List[str] = []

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

                    # Track unique session IDs
                    sid = entry.get("session_id")
                    if sid and isinstance(sid, str):
                        session_ids.add(sid)

                    # Count turns (each assistant message = one turn)
                    if entry.get("type") == "assistant":
                        turn_count += 1

                    # Extract tool_use blocks from message content
                    msg = entry.get("message", {})
                    content = msg.get("content", []) if isinstance(msg, dict) else []
                    if not isinstance(content, list):
                        continue
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") != "tool_use":
                            continue
                        name = block.get("name", "")
                        if not name:
                            continue
                        tool_counts[name] = tool_counts.get(name, 0) + 1

                        # Post-tag counting: if git tag was already seen, all
                        # subsequent tool calls are post-tag.
                        if git_tag_seen:
                            post_tag_tool_count += 1
                            post_tag_tool_names.append(name)

                        # Detect Task/Agent launcher calls that include a name
                        # field (teammate spawn, not generic subagent)
                        if name in _LAUNCHER_NAMES:
                            inp = block.get("input", {})
                            if isinstance(inp, dict) and inp.get("name"):
                                task_with_name_count += 1

                        # Detect lead direct edits
                        if name in _DIRECT_EDIT_TOOL_NAMES:
                            edit_write_count += 1

                        # Detect the git tag completion call (first occurrence).
                        # Subsequent tool calls are post-tag.
                        if not git_tag_seen and name == "Bash":
                            cmd = block.get("input", {}).get("command", "")
                            if isinstance(cmd, str) and "git tag agent-impl-" in cmd:
                                git_tag_seen = True

        except Exception as exc:
            logger.warning("Error parsing agent_stdout.txt: %s", exc)

        # Store task_with_name_count under a private key for validation
        tool_counts["_Task_with_name"] = task_with_name_count

        # ── Parse subagent transcripts ────────────────────────────────────
        subagent_transcript_count = 0
        sidechain_entry_count = 0
        distinct_agent_ids: Set[str] = set()

        if logs_dir:
            subagents_dir = logs_dir / "subagents"
            if subagents_dir.exists():
                jsonl_files = [
                    p for p in subagents_dir.glob("*.jsonl") if p.is_file()
                ]
                subagent_transcript_count = len(jsonl_files)
                for jf in jsonl_files:
                    try:
                        with open(jf, encoding="utf-8", errors="replace") as fh:
                            for line in fh:
                                line = line.strip()
                                if not line:
                                    continue
                                try:
                                    e = json.loads(line)
                                except json.JSONDecodeError:
                                    continue
                                if e.get("isSidechain"):
                                    sidechain_entry_count += 1
                                aid = e.get("agentId")
                                if aid and isinstance(aid, str):
                                    distinct_agent_ids.add(aid)
                    except Exception as exc:
                        logger.debug(
                            "Error reading subagent transcript %s: %s", jf, exc
                        )

        # ── Compute protocol validation ────────────────────────────────────
        validation = self._compute_protocol_validation(
            tool_counts=tool_counts,
            subagent_transcript_count=subagent_transcript_count,
            sidechain_entry_count=sidechain_entry_count,
            distinct_agent_ids=distinct_agent_ids,
            edit_write_count=edit_write_count,
            post_tag_tool_count=post_tag_tool_count,
            post_tag_tool_names=post_tag_tool_names,
        )

        # Write protocol_validation.json
        self._write_protocol_validation(validation, logs_dir)

        # Update result
        result["total_turns"] = turn_count
        result["session_count"] = len(session_ids)
        result["unique_session_count"] = len(session_ids)
        result["tool_counts"] = tool_counts
        result["agent_team_protocol"] = validation

        return result

    def parse_native_usage_units(
        self,
        log_dir: Path,
        stdout_file: Path,
    ) -> List[NativeUsageUnit]:
        """Parse per-model usage units from agent_stdout.txt result entries.

        Reads stream-json looking for type="result" records.  Each result
        record contains a modelUsage dict keyed by model name with per-model
        token counts and cost.  One NativeUsageUnit is emitted per
        (result_entry, model) pair so compute_trial_stats() can attribute cost
        and turn counts to the milestone.
        """
        units: List[NativeUsageUnit] = []
        if not stdout_file.exists():
            logger.debug(
                "parse_native_usage_units: stdout_file not found at %s", stdout_file
            )
            return units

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
                    entry_id = str(
                        entry.get("uuid") or f"result-{result_idx}"
                    )
                    model_usage = entry.get("modelUsage", {})

                    if isinstance(model_usage, dict) and model_usage:
                        for model_name, usage in model_usage.items():
                            if not isinstance(usage, dict):
                                continue
                            token_usage = {
                                "input_tokens": int(usage.get("inputTokens", 0) or 0),
                                "output_tokens": int(usage.get("outputTokens", 0) or 0),
                                "cache_read_input_tokens": int(
                                    usage.get("cacheReadInputTokens", 0) or 0
                                ),
                                "cache_creation_input_tokens": int(
                                    usage.get("cacheCreationInputTokens", 0) or 0
                                ),
                            }
                            cost = float(usage.get("costUSD", 0.0) or 0.0)
                            units.append(
                                NativeUsageUnit(
                                    id=f"{entry_id}:{model_name}",
                                    source_type="result",
                                    timestamp=None,
                                    model=model_name,
                                    token_usage=token_usage,
                                    cost_usd=cost,
                                    is_subagent=False,
                                )
                            )
                    else:
                        # Fallback: result entry has no modelUsage — use top-level
                        # total_cost_usd with a synthetic unit so the warning is silent.
                        total_cost = float(entry.get("total_cost_usd", 0.0) or 0.0)
                        if total_cost > 0:
                            units.append(
                                NativeUsageUnit(
                                    id=entry_id,
                                    source_type="result",
                                    timestamp=None,
                                    model="unknown",
                                    token_usage={},
                                    cost_usd=total_cost,
                                    is_subagent=False,
                                )
                            )
        except Exception as exc:
            logger.warning(
                "Error parsing agent_stdout.txt for native usage units: %s", exc
            )

        logger.debug(
            "parse_native_usage_units: extracted %d unit(s) from %d result entry(s)",
            len(units), result_idx,
        )
        return units

    # ──────────────────────────────────────────────────────────────────────
    # Protocol validation helpers
    # ──────────────────────────────────────────────────────────────────────

    @staticmethod
    def _compute_protocol_validation(
        tool_counts: Dict[str, int],
        subagent_transcript_count: int,
        sidechain_entry_count: int,
        distinct_agent_ids: Set[str],
        edit_write_count: int,
        post_tag_tool_count: int = 0,
        post_tag_tool_names: Optional[List[str]] = None,
    ) -> Dict:
        """Classify whether this run performed real multi-agent execution.

        Source-verified semantics (from AgentTool/constants.ts):
        - AGENT_TOOL_NAME = 'Agent'; LEGACY_AGENT_TOOL_NAME = 'Task'
        - The model sees 'Task' at the wire layer in this restored runtime.
        - TeamCreate / TaskCreate / TaskUpdate are metadata-only.
        - A real subagent writes to subagents/agent-<id>.jsonl with isSidechain=true.
        - A named teammate spawn includes a non-empty 'name' field in Task input.
        """
        team_create_count = tool_counts.get("TeamCreate", 0)
        task_launcher_count = (
            tool_counts.get("Task", 0) + tool_counts.get("Agent", 0)
        )
        task_launcher_with_name_count = tool_counts.get("_Task_with_name", 0)
        send_message_count = tool_counts.get("SendMessage", 0)
        task_create_count = tool_counts.get("TaskCreate", 0)
        task_update_count = tool_counts.get("TaskUpdate", 0)
        team_delete_count = tool_counts.get("TeamDelete", 0)

        # Minimum real subagent protocol:
        #   TeamCreate was called + Task launcher was called +
        #   a subagent transcript exists + it has isSidechain entries
        agent_team_protocol_valid = (
            team_create_count >= 1
            and task_launcher_count >= 1
            and subagent_transcript_count >= 1
            and sidechain_entry_count >= 1
        )

        # Strong named teammate protocol:
        #   also requires Task with name field + at least one SendMessage
        named_teammate_protocol_valid = (
            agent_team_protocol_valid
            and task_launcher_with_name_count >= 1
            and send_message_count >= 1
        )

        # Derive human-readable reason
        if team_create_count == 0:
            reason = (
                "No TeamCreate call found. No team was created."
            )
        elif task_launcher_count == 0:
            reason = (
                "Team/task metadata was created, but no Task launcher call was "
                "observed. This is bookkeeping-only, not true multi-agent execution."
            )
        elif subagent_transcript_count == 0:
            reason = (
                "Task launcher was called, but no subagent transcript or sidechain "
                "entries were found. The Task call may not have produced a running "
                "subagent (e.g. immediate error, or transcript not copied)."
            )
        elif sidechain_entry_count == 0:
            reason = (
                f"{subagent_transcript_count} subagent transcript file(s) found but "
                "no isSidechain=true entries detected. Transcripts may be empty or "
                "from a different session."
            )
        elif agent_team_protocol_valid and not named_teammate_protocol_valid:
            reason = (
                "Real subagent execution detected (isSidechain entries present). "
                "Named teammate protocol incomplete: "
                f"task_launcher_with_name={task_launcher_with_name_count}, "
                f"send_message={send_message_count}."
            )
        elif named_teammate_protocol_valid:
            reason = (
                "Full named teammate protocol satisfied: Task launcher with name "
                f"field ({task_launcher_with_name_count}x), SendMessage "
                f"({send_message_count}x), isSidechain entries present."
            )
        else:
            reason = "Protocol conditions not met."

        lead_direct_edit_suspected = edit_write_count > 0

        # Post-tag tool-call diagnostic (Part E).
        _post_tag_names = list(post_tag_tool_names or [])
        tag_is_last_action = (post_tag_tool_count == 0)

        return {
            "team_create_count": team_create_count,
            "task_launcher_count": task_launcher_count,
            "task_launcher_with_name_count": task_launcher_with_name_count,
            "send_message_count": send_message_count,
            "task_create_count": task_create_count,
            "task_update_count": task_update_count,
            "team_delete_count": team_delete_count,
            "subagent_transcript_count": subagent_transcript_count,
            "sidechain_entry_count": sidechain_entry_count,
            "distinct_subagent_agent_ids": sorted(distinct_agent_ids),
            "agent_team_protocol_valid": agent_team_protocol_valid,
            "named_teammate_protocol_valid": named_teammate_protocol_valid,
            "lead_direct_edit_suspected": lead_direct_edit_suspected,
            "lead_direct_edit_tool_count": edit_write_count,
            "tag_is_last_action": tag_is_last_action,
            "post_tag_tool_call_count": post_tag_tool_count,
            "post_tag_tool_names": _post_tag_names,
            "agent_team_protocol_reason": reason,
        }

    @staticmethod
    def _write_protocol_validation(
        validation: Dict,
        logs_dir: Optional[Path],
    ) -> None:
        """Write protocol_validation.json to logs_dir (non-fatal)."""
        if logs_dir is None:
            return
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            pv_path = logs_dir / "protocol_validation.json"
            with open(pv_path, "w", encoding="utf-8") as fh:
                json.dump(validation, fh, indent=2)
            logger.debug("Wrote protocol_validation.json to %s", pv_path)
        except Exception as exc:
            logger.warning("Failed to write protocol_validation.json: %s", exc)
