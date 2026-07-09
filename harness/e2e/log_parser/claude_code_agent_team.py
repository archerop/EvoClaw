"""Log parser for the Claude Code Agent Team adapter (v5).

v4 additions over v3:
- parse_tool_calls() fully implemented: two-pass parse of agent_stdout.txt
  builds real ToolCallRecord entries (59 per typical run).  Pass 1 collects
  tool-result timestamps from user entries; pass 2 builds records from
  assistant/tool_use entries.  Enables non-zero total_tool_calls and
  tool_call_breakdown in agent_stats.json.
- parse_stdout_stats() now captures total_cost_usd and modelUsage from the
  stream-json result entry.  Enables non-zero summary.total_cost_usd.
- parse_native_usage_units() now pre-sets milestone_id on each NativeUsageUnit
  (inferred from log_dir.parent.parent.name).  Enables non-zero
  milestone_stats[MID].cost_usd even though units have no timestamps.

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

import hashlib
import json
import logging
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from harness.e2e.log_parser.base import AgentLogParser, register_parser
from harness.e2e.log_parser.models import NativeUsageUnit, ToolCallRecord

logger = logging.getLogger(__name__)

# Wire names treated as real subagent launchers.
# In the restored runtime, the model sees "Task" (LEGACY_AGENT_TOOL_NAME).
# "Agent" is the internal name and may appear in future runtimes.
_LAUNCHER_NAMES: Set[str] = {"Task", "Agent"}

# Tools that, when used by the lead stream, suggest direct source-file editing.
_DIRECT_EDIT_TOOL_NAMES: Set[str] = {"Edit", "Write"}

# Terms used to classify agent roles from Task/Agent invocation names and prompts.
# Merge checked first (most specific); then validation; then implementer.
_MERGE_TERMS: tuple = ("merge", "integrat")
_VALIDATION_TERMS: tuple = ("validat", "reviewer", "tester")
_IMPLEMENTER_TERMS: tuple = ("implement", "fixer")

# Source-impacting path detection for lead Edit/Write calls.
# Paths under these directories (relative or /testbed/-absolute) are source-impacting.
_SOURCE_SUBPATH_STARTS: tuple = (
    "crates/", "src/", "lib/", "app/", "packages/",
)
# These exact filenames anywhere in the tree are source-impacting.
_SOURCE_EXACT_NAMES: frozenset = frozenset({
    "Cargo.toml", "Cargo.lock", "package.json",
    "pyproject.toml", "setup.py", "requirements.txt",
})


def _is_source_impacting_path(path: str) -> bool:
    """Return True if path is likely a source-code or build-manifest file.

    /tmp, log/, and logs/ directories are non-source.  Checks both relative
    paths (``crates/foo/bar.rs``) and /testbed/-absolute paths.
    """
    p = path.strip()
    if not p:
        return False
    if p.startswith("/tmp"):
        return False
    # Normalize to a relative-like path for consistent prefix matching.
    norm = p[len("/testbed/"):] if p.startswith("/testbed/") else p.lstrip("/")
    if norm.startswith("log/") or norm.startswith("logs/"):
        return False
    # Exact filename match (e.g. Cargo.toml at any depth).
    if Path(p).name in _SOURCE_EXACT_NAMES:
        return True
    # Source subdirectory prefix.
    for pfx in _SOURCE_SUBPATH_STARTS:
        if norm.startswith(pfx):
            return True
    return False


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
        """Parse agent_stdout.txt to build ToolCallRecord entries.

        Two-pass approach:
        Pass 1 — collect tool-result timestamps from user entries (these carry
        timestamps; assistant/tool_use entries do not).
        Pass 2 — build one ToolCallRecord per tool_use block in assistant
        entries, attaching the timestamp from the matching tool_result.

        The stdout file is at log_dir.parent / "agent_stdout.txt" (log_dir is
        the framework-specific subdirectory returned by extract_raw_logs).
        """
        stdout_file = log_dir.parent / "agent_stdout.txt"
        if not stdout_file.exists():
            logger.debug("parse_tool_calls: stdout_file not found at %s", stdout_file)
            return []

        # Pass 1: tool_use_id → timestamp from user/tool_result entries
        tool_result_timestamps: Dict[str, datetime] = {}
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
                    ts_str = entry.get("timestamp")
                    if not ts_str:
                        continue
                    try:
                        ts = datetime.fromisoformat(ts_str.rstrip("Z"))
                    except (ValueError, AttributeError):
                        continue
                    msg = entry.get("message", {})
                    content = (
                        msg.get("content", []) if isinstance(msg, dict) else []
                    )
                    if not isinstance(content, list):
                        continue
                    for block in content:
                        if (
                            isinstance(block, dict)
                            and block.get("type") == "tool_result"
                        ):
                            tuid = block.get("tool_use_id")
                            if tuid:
                                tool_result_timestamps[tuid] = ts
        except Exception as exc:
            logger.warning("parse_tool_calls pass 1 error: %s", exc)

        # Pass 2: one ToolCallRecord per tool_use block in assistant entries
        tool_calls: List[ToolCallRecord] = []
        call_index = 0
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
                    content = (
                        msg.get("content", []) if isinstance(msg, dict) else []
                    )
                    if not isinstance(content, list):
                        continue
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") != "tool_use":
                            continue
                        call_index += 1
                        block_id = block.get("id") or f"tool-{call_index}"
                        name = block.get("name", "Unknown")
                        inp = block.get("input") or {}
                        input_bytes = (
                            len(json.dumps(inp).encode("utf-8")) if inp else 0
                        )
                        tc = ToolCallRecord(
                            id=block_id,
                            name=name,
                            timestamp=tool_result_timestamps.get(block_id),
                            success=True,
                            input_size=input_bytes,
                            output_size=0,
                            milestone_id=None,
                            is_subagent=False,
                            cost_usd=0.0,
                            token_usage={},
                        )
                        if isinstance(inp, dict) and isinstance(
                            inp.get("command"), str
                        ):
                            tc._bash_command = inp["command"]
                        tool_calls.append(tc)
        except Exception as exc:
            logger.warning("parse_tool_calls pass 2 error: %s", exc)

        logger.debug("parse_tool_calls: extracted %d tool call(s)", len(tool_calls))
        return tool_calls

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
                edit_write_paths=[],
                post_tag_tool_count=0,
                post_tag_tool_names=[],
                launcher_invocations=[],
                merge_result_values=[],
                merge_result_sources=[],
                validation_result_values=[],
                validation_result_sources=[],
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
        edit_write_paths: List[str] = []       # all paths touched by lead Edit/Write
        # Post-tag tool-call tracking
        git_tag_seen = False
        post_tag_tool_count = 0
        post_tag_tool_names: List[str] = []
        # Fields from the final result entry
        result_total_cost_usd: float = 0.0
        result_model_usage: Dict[str, Any] = {}
        # Role classification: named Task invocations
        launcher_invocations: List[Dict[str, str]] = []
        # Result marker observations (in stream order) + parallel provenance lists
        merge_result_values: List[str] = []
        merge_result_sources: List[str] = []
        validation_result_values: List[str] = []
        validation_result_sources: List[str] = []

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

                    entry_type = entry.get("type")

                    # Capture summary cost and modelUsage from the result entry.
                    if entry_type == "result":
                        tc_val = entry.get("total_cost_usd")
                        if isinstance(tc_val, (int, float)):
                            result_total_cost_usd = float(tc_val)
                        mu = entry.get("modelUsage")
                        if isinstance(mu, dict):
                            result_model_usage = mu
                        continue  # result has no message/content to process

                    # Track unique session IDs
                    sid = entry.get("session_id")
                    if sid and isinstance(sid, str):
                        session_ids.add(sid)

                    # Count turns (each assistant message = one turn)
                    if entry_type == "assistant":
                        turn_count += 1

                    # Extract blocks from message content
                    msg = entry.get("message", {})
                    content = msg.get("content", []) if isinstance(msg, dict) else []
                    if not isinstance(content, list):
                        continue
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        block_type = block.get("type")

                        # ── Text blocks: scan for result markers ──────────
                        if block_type == "text":
                            text = block.get("text")
                            if isinstance(text, str):
                                self._scan_text_for_markers(
                                    text, merge_result_values, validation_result_values,
                                    source="lead_text",
                                    merge_sources=merge_result_sources,
                                    val_sources=validation_result_sources,
                                )
                            continue

                        # ── Tool-result blocks: scan subagent return values ─
                        if block_type == "tool_result":
                            tr_content = block.get("content")
                            if isinstance(tr_content, str):
                                self._scan_text_for_markers(
                                    tr_content,
                                    merge_result_values, validation_result_values,
                                    source="task_result",
                                    merge_sources=merge_result_sources,
                                    val_sources=validation_result_sources,
                                )
                            elif isinstance(tr_content, list):
                                for sub in tr_content:
                                    if isinstance(sub, dict) and sub.get("type") == "text":
                                        sub_text = sub.get("text")
                                        if isinstance(sub_text, str):
                                            self._scan_text_for_markers(
                                                sub_text,
                                                merge_result_values, validation_result_values,
                                                source="task_result",
                                                merge_sources=merge_result_sources,
                                                val_sources=validation_result_sources,
                                            )
                            continue

                        if block_type != "tool_use":
                            continue

                        # ── Tool-use blocks ───────────────────────────────
                        name = block.get("name", "")
                        if not name:
                            continue
                        tool_counts[name] = tool_counts.get(name, 0) + 1

                        # Post-tag counting
                        if git_tag_seen:
                            post_tag_tool_count += 1
                            post_tag_tool_names.append(name)

                        # Detect named Task/Agent launcher calls
                        if name in _LAUNCHER_NAMES:
                            inp = block.get("input", {})
                            if isinstance(inp, dict) and inp.get("name"):
                                task_with_name_count += 1
                                launcher_invocations.append({
                                    "name": str(inp.get("name") or ""),
                                    "prompt": str(inp.get("prompt") or ""),
                                })

                        # Detect lead direct edits; capture path for source-impact check.
                        if name in _DIRECT_EDIT_TOOL_NAMES:
                            edit_write_count += 1
                            inp = block.get("input", {})
                            fpath = (
                                (inp.get("file_path") or inp.get("path") or "")
                                if isinstance(inp, dict) else ""
                            )
                            if fpath:
                                edit_write_paths.append(str(fpath))

                        # Detect the git tag completion call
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
        transcript_hashes: Dict[str, str] = {}  # filename → sha256

        if logs_dir:
            subagents_dir = logs_dir / "subagents"
            if subagents_dir.exists():
                jsonl_files = [
                    p for p in subagents_dir.glob("*.jsonl") if p.is_file()
                ]
                subagent_transcript_count = len(jsonl_files)
                for jf in jsonl_files:
                    try:
                        file_hash = hashlib.sha256(jf.read_bytes()).hexdigest()
                        transcript_hashes[jf.name] = file_hash
                    except Exception as exc:
                        logger.debug("Could not hash transcript %s: %s", jf.name, exc)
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
                                # Scan subagent assistant text for markers
                                if e.get("type") == "assistant":
                                    smsg = e.get("message", {})
                                    scontent = (
                                        smsg.get("content", [])
                                        if isinstance(smsg, dict) else []
                                    )
                                    for sb in (
                                        scontent if isinstance(scontent, list) else []
                                    ):
                                        if (
                                            isinstance(sb, dict)
                                            and sb.get("type") == "text"
                                        ):
                                            st = sb.get("text")
                                            if isinstance(st, str):
                                                self._scan_text_for_markers(
                                                    st,
                                                    merge_result_values,
                                                    validation_result_values,
                                                    source="subagent_transcript",
                                                    merge_sources=merge_result_sources,
                                                    val_sources=validation_result_sources,
                                                )
                    except Exception as exc:
                        logger.debug(
                            "Error reading subagent transcript %s: %s", jf, exc
                        )

        _unique_hashes = set(transcript_hashes.values())
        unique_subagent_transcript_hash_count = len(_unique_hashes)
        duplicate_subagent_transcript_count = (
            subagent_transcript_count - unique_subagent_transcript_hash_count
        )

        # ── Compute protocol validation ────────────────────────────────────
        validation = self._compute_protocol_validation(
            tool_counts=tool_counts,
            subagent_transcript_count=subagent_transcript_count,
            sidechain_entry_count=sidechain_entry_count,
            distinct_agent_ids=distinct_agent_ids,
            edit_write_count=edit_write_count,
            edit_write_paths=edit_write_paths,
            post_tag_tool_count=post_tag_tool_count,
            post_tag_tool_names=post_tag_tool_names,
            transcript_hashes=transcript_hashes,
            unique_subagent_transcript_hash_count=unique_subagent_transcript_hash_count,
            duplicate_subagent_transcript_count=duplicate_subagent_transcript_count,
            launcher_invocations=launcher_invocations,
            merge_result_values=merge_result_values,
            merge_result_sources=merge_result_sources,
            validation_result_values=validation_result_values,
            validation_result_sources=validation_result_sources,
        )

        # Write protocol_validation.json
        self._write_protocol_validation(validation, logs_dir)

        # Update result — total_cost_usd and modelUsage come from the result
        # entry in the stream-json (the final summary written by the runtime).
        result["total_cost_usd"] = result_total_cost_usd
        result["modelUsage"] = result_model_usage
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

        milestone_id is inferred from log_dir.parent.parent.name (which is the
        milestone output directory for run_milestone.py runs).  This pre-sets
        the milestone so _compute_milestone_stats() attributes cost correctly
        even though these units have no timestamp for the timestamp-based
        assignment path to use.
        """
        units: List[NativeUsageUnit] = []
        if not stdout_file.exists():
            logger.debug(
                "parse_native_usage_units: stdout_file not found at %s", stdout_file
            )
            return units

        # Infer milestone_id: log_dir = .../output_dir/log/claude_code_agent_team
        # so log_dir.parent.parent = output_dir which is named after the milestone.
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
                                    milestone_id=inferred_milestone_id,
                                    token_usage=token_usage,
                                    cost_usd=cost,
                                    is_subagent=False,
                                )
                            )
                    else:
                        # Fallback: no modelUsage — synthetic unit from top-level cost.
                        total_cost = float(entry.get("total_cost_usd", 0.0) or 0.0)
                        if total_cost > 0:
                            units.append(
                                NativeUsageUnit(
                                    id=entry_id,
                                    source_type="result",
                                    timestamp=None,
                                    model="unknown",
                                    milestone_id=inferred_milestone_id,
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
            "parse_native_usage_units: extracted %d unit(s) from %d result entry(s)"
            " (milestone_id=%r)",
            len(units), result_idx, inferred_milestone_id,
        )
        return units

    # ──────────────────────────────────────────────────────────────────────
    # Protocol validation helpers
    # ──────────────────────────────────────────────────────────────────────

    @staticmethod
    def _classify_launcher_role(name: str, prompt: str) -> Optional[str]:
        """Return 'merge', 'validation', 'implementer', or None.

        Priority: name substrings → Role: line in first 500 chars of prompt →
        general term anywhere in prompt.  Merge checked before validation before
        implementer so the most specific match wins.
        """
        n = name.lower()
        p = prompt.lower()[:3000]

        # 1. Check agent name (most reliable)
        for t in _MERGE_TERMS:
            if t in n:
                return "merge"
        for t in _VALIDATION_TERMS:
            if t in n:
                return "validation"
        for t in _IMPLEMENTER_TERMS:
            if t in n:
                return "implementer"

        # 2. Check explicit "Role: X" line in first 500 chars of prompt
        role_prefix = p[:500]
        if "role:" in role_prefix:
            for t in _MERGE_TERMS:
                if t in role_prefix:
                    return "merge"
            for t in _VALIDATION_TERMS:
                if t in role_prefix:
                    return "validation"
            for t in _IMPLEMENTER_TERMS:
                if t in role_prefix:
                    return "implementer"

        # 3. General term anywhere in full prompt text
        for t in _MERGE_TERMS:
            if t in p:
                return "merge"
        for t in _VALIDATION_TERMS:
            if t in p:
                return "validation"
        for t in _IMPLEMENTER_TERMS:
            if t in p:
                return "implementer"

        return None  # uncategorized

    @staticmethod
    def _scan_text_for_markers(
        text: str,
        merge_vals: List[str],
        val_vals: List[str],
        source: str = "unknown",
        merge_sources: Optional[List[str]] = None,
        val_sources: Optional[List[str]] = None,
    ) -> None:
        """Append PASS/FAIL observations for exact-line MERGE_RESULT / VALIDATION_RESULT markers.

        Only lines whose stripped content is exactly one of the four marker strings
        are matched — markers embedded inside longer sentences are ignored.

        ``source`` is recorded in the parallel ``merge_sources`` / ``val_sources``
        lists (when provided) for provenance tracking.
        """
        for line in text.splitlines():
            stripped = line.strip()
            if stripped == "MERGE_RESULT: PASS":
                merge_vals.append("PASS")
                if merge_sources is not None:
                    merge_sources.append(source)
            elif stripped == "MERGE_RESULT: FAIL":
                merge_vals.append("FAIL")
                if merge_sources is not None:
                    merge_sources.append(source)
            elif stripped == "VALIDATION_RESULT: PASS":
                val_vals.append("PASS")
                if val_sources is not None:
                    val_sources.append(source)
            elif stripped == "VALIDATION_RESULT: FAIL":
                val_vals.append("FAIL")
                if val_sources is not None:
                    val_sources.append(source)

    @staticmethod
    def _compute_protocol_validation(
        tool_counts: Dict[str, int],
        subagent_transcript_count: int,
        sidechain_entry_count: int,
        distinct_agent_ids: Set[str],
        edit_write_count: int,
        edit_write_paths: Optional[List[str]] = None,
        post_tag_tool_count: int = 0,
        post_tag_tool_names: Optional[List[str]] = None,
        transcript_hashes: Optional[Dict[str, str]] = None,
        unique_subagent_transcript_hash_count: int = 0,
        duplicate_subagent_transcript_count: int = 0,
        launcher_invocations: Optional[List[Dict[str, str]]] = None,
        merge_result_values: Optional[List[str]] = None,
        merge_result_sources: Optional[List[str]] = None,
        validation_result_values: Optional[List[str]] = None,
        validation_result_sources: Optional[List[str]] = None,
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

        # ── Path-aware lead edit classification (Task D) ──────────────────
        _edit_paths = list(edit_write_paths or [])
        lead_edit_tool_count = edit_write_count  # total Edit/Write calls (path or no path)
        lead_source_edit_paths_list: List[str] = []
        lead_non_source_edit_paths_list: List[str] = []
        for _ep in _edit_paths:
            if _is_source_impacting_path(_ep):
                lead_source_edit_paths_list.append(_ep)
            else:
                lead_non_source_edit_paths_list.append(_ep)
        # Calls with no captured path are counted but not classified into either list.

        # Post-tag tool-call diagnostic.
        _post_tag_names = list(post_tag_tool_names or [])
        tag_is_last_action = (post_tag_tool_count == 0)

        # completion_protocol_valid: tag was the final action (separate from
        # agent_team_protocol_valid which measures team creation/subagent usage).
        completion_protocol_valid = tag_is_last_action
        if completion_protocol_valid:
            completion_protocol_reason = (
                "Tag was the last action recorded; no tool calls followed."
            )
        else:
            tail = (
                ", ".join(_post_tag_names[:5])
                + ("..." if len(_post_tag_names) > 5 else "")
            )
            completion_protocol_reason = (
                f"{post_tag_tool_count} tool call(s) recorded after the git tag "
                f"command ({tail}). Post-tag work is invisible to the evaluator."
            )

        # Transcript duplicate detection.
        _transcript_hashes = dict(transcript_hashes) if transcript_hashes else {}

        # ── Role classification ───────────────────────────────────────────
        _invocations = list(launcher_invocations or [])
        implementer_agent_count = 0
        merge_agent_count = 0
        validation_agent_count = 0
        uncategorized_agent_count = 0
        for inv in _invocations:
            role = ClaudeCodeAgentTeamLogParser._classify_launcher_role(
                inv.get("name", ""), inv.get("prompt", "")
            )
            if role == "merge":
                merge_agent_count += 1
            elif role == "validation":
                validation_agent_count += 1
            elif role == "implementer":
                implementer_agent_count += 1
            else:
                uncategorized_agent_count += 1

        required_roles_valid = (
            implementer_agent_count >= 1
            and merge_agent_count >= 1
            and validation_agent_count >= 1
        )

        merge_agent_count_exactly_one = merge_agent_count == 1
        validation_agent_count_exactly_one = validation_agent_count == 1
        multiple_merge_agents_observed = merge_agent_count > 1
        multiple_validation_agents_observed = validation_agent_count > 1
        role_protocol_warnings: List[str] = []
        if multiple_merge_agents_observed:
            role_protocol_warnings.append(
                f"Multiple merge agents observed ({merge_agent_count}); likely a retry loop."
            )
        if multiple_validation_agents_observed:
            role_protocol_warnings.append(
                f"Multiple validation agents observed ({validation_agent_count}); likely a retry loop."
            )

        # ── MERGE_RESULT / VALIDATION_RESULT markers ──────────────────────
        _merge_vals = list(merge_result_values or [])
        _merge_srcs = list(merge_result_sources or [])
        _val_vals = list(validation_result_values or [])
        _val_srcs = list(validation_result_sources or [])

        merge_result_observed = len(_merge_vals) > 0
        merge_result_value: Optional[str] = _merge_vals[-1] if _merge_vals else None
        merge_result_source: Optional[str] = _merge_srcs[-1] if _merge_srcs else None
        validation_result_observed = len(_val_vals) > 0
        validation_result_value: Optional[str] = _val_vals[-1] if _val_vals else None
        validation_result_source: Optional[str] = _val_srcs[-1] if _val_srcs else None

        # ── Lead source edit violation (path-aware) ───────────────────────
        lead_source_edit_tool_count = len(lead_source_edit_paths_list)
        lead_source_edit_violation = lead_source_edit_tool_count > 0

        # ── Marker provenance warnings (Task E) ───────────────────────────
        # If all PASS observations came only from lead_text (not from a subagent
        # transcript or task_result), emit a non-blocking diagnostic warning.
        if merge_result_observed and merge_result_value == "PASS" and _merge_srcs:
            merge_pass_sources = [
                s for v, s in zip(_merge_vals, _merge_srcs) if v == "PASS"
            ]
            if merge_pass_sources and all(s == "lead_text" for s in merge_pass_sources):
                role_protocol_warnings.append(
                    "MERGE_RESULT marker observed only in lead text, "
                    "not in merge agent output."
                )
        if validation_result_observed and validation_result_value == "PASS" and _val_srcs:
            val_pass_sources = [
                s for v, s in zip(_val_vals, _val_srcs) if v == "PASS"
            ]
            if val_pass_sources and all(s == "lead_text" for s in val_pass_sources):
                role_protocol_warnings.append(
                    "VALIDATION_RESULT marker observed only in lead text, "
                    "not in validation agent output."
                )

        # ── Role protocol validity ────────────────────────────────────────
        role_protocol_valid = (
            required_roles_valid
            and merge_result_observed
            and merge_result_value == "PASS"
            and validation_result_observed
            and validation_result_value == "PASS"
            and not lead_source_edit_violation
        )

        if not required_roles_valid:
            if implementer_agent_count == 0:
                role_protocol_reason = "No implementer agent detected."
            elif merge_agent_count == 0:
                role_protocol_reason = "No merge/integration agent detected."
            elif validation_agent_count == 0:
                role_protocol_reason = "No validation agent detected."
            else:
                role_protocol_reason = "Required roles not satisfied."
        elif not merge_result_observed:
            role_protocol_reason = "MERGE_RESULT marker not found in any output."
        elif merge_result_value != "PASS":
            role_protocol_reason = f"MERGE_RESULT was {merge_result_value!r}, not PASS."
        elif not validation_result_observed:
            role_protocol_reason = "VALIDATION_RESULT marker not found in any output."
        elif validation_result_value != "PASS":
            role_protocol_reason = (
                f"VALIDATION_RESULT was {validation_result_value!r}, not PASS."
            )
        elif lead_source_edit_violation:
            role_protocol_reason = (
                f"Lead made {edit_write_count} Edit/Write call(s) — "
                "potential source file violation."
            )
        else:
            role_protocol_reason = (
                "Role protocol satisfied: required roles present, "
                "MERGE_RESULT: PASS, VALIDATION_RESULT: PASS, no lead source edits."
            )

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
            "completion_protocol_valid": completion_protocol_valid,
            "completion_protocol_reason": completion_protocol_reason,
            "unique_subagent_transcript_hash_count": unique_subagent_transcript_hash_count,
            "duplicate_subagent_transcript_count": duplicate_subagent_transcript_count,
            "subagent_transcript_hashes": _transcript_hashes,
            # Role protocol fields (Part B)
            "role_protocol_valid": role_protocol_valid,
            "role_protocol_reason": role_protocol_reason,
            "implementer_agent_count": implementer_agent_count,
            "merge_agent_count": merge_agent_count,
            "validation_agent_count": validation_agent_count,
            "uncategorized_agent_count": uncategorized_agent_count,
            "required_roles_valid": required_roles_valid,
            "merge_result_observed": merge_result_observed,
            "merge_result_value": merge_result_value,
            "merge_result_values_observed": _merge_vals,
            "validation_result_observed": validation_result_observed,
            "validation_result_value": validation_result_value,
            "validation_result_values_observed": _val_vals,
            # Lead edit — path-aware fields (Task D)
            "lead_edit_tool_count": lead_edit_tool_count,
            "lead_source_edit_violation": lead_source_edit_violation,
            "lead_source_edit_tool_count": lead_source_edit_tool_count,
            "lead_source_edit_paths": lead_source_edit_paths_list,
            "lead_non_source_edit_paths": lead_non_source_edit_paths_list,
            # Role count diagnostics (Task B)
            "merge_agent_count_exactly_one": merge_agent_count_exactly_one,
            "validation_agent_count_exactly_one": validation_agent_count_exactly_one,
            "multiple_merge_agents_observed": multiple_merge_agents_observed,
            "multiple_validation_agents_observed": multiple_validation_agents_observed,
            # Marker provenance (Task E)
            "merge_result_source": merge_result_source,
            "validation_result_source": validation_result_source,
            "merge_result_sources_observed": _merge_srcs,
            "validation_result_sources_observed": _val_srcs,
            # Warnings (non-blocking diagnostics)
            "role_protocol_warnings": role_protocol_warnings,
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
