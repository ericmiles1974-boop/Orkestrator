from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import re

from .artifacts import RunPaths, write_json
from .config import AgentCommand, ProjectConfig
from .processes import run_process


@dataclass
class AgentRunResult:
    agent: str
    dry_run: bool
    command: list[str]
    exit_code: int
    stdout_path: str
    stderr_path: str
    result_path: str
    started_at: str
    completed_at: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def to_dict(self) -> dict:
        return asdict(self)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_agent_files(
    *,
    run_paths: RunPaths,
    agent: str,
    stdout: str,
    stderr: str,
    result: dict,
) -> tuple[Path, Path, Path]:
    stdout_path = run_paths.agent_output / f"{agent}.stdout.txt"
    stderr_path = run_paths.agent_output / f"{agent}.stderr.txt"
    result_path = run_paths.artifacts / f"{agent}_result.json"
    stdout_path.write_text(stdout, encoding="utf-8")
    stderr_path.write_text(stderr, encoding="utf-8")
    write_json(result_path, result)
    return stdout_path, stderr_path, result_path


def _dry_result(agent: str) -> dict:
    if agent == "codex":
        return {
            "verdict": "ACCEPTED",
            "summary": "Dry-run Codex review accepted the synthetic run.",
            "findings": [],
            "required_fixes": [],
            "risk_notes": ["dry-run mode; no live review performed"],
            "obsidian_logs": [],
            "side_effects": ["dry-run mode; no live review performed"],
            "next_gate": "DONE",
        }
    return {
        "status": "IMPLEMENTED",
        "summary": "Dry-run Claude step wrote synthetic implementation output.",
        "files_changed": [],
        "commands_run": [],
        "obsidian_logs": [],
        "side_effects": ["dry-run mode; no live implementation performed"],
        "next_gate": "READY_FOR_CODEX",
    }


def run_agent(
    *,
    config: ProjectConfig,
    run_paths: RunPaths,
    agent: str,
    prompt_path: Path,
    dry_run: bool,
) -> AgentRunResult:
    started = _now()
    command_config: AgentCommand = config.claude if agent.startswith("claude") else config.codex
    if agent.startswith("claude"):
        command_config = _apply_claude_permission_override(command_config, run_paths)
    prompt = prompt_path.read_text(encoding="utf-8")
    command = build_agent_command(command_config, agent=agent, prompt=prompt)
    active_path = run_paths.artifacts / f"{agent}_active.json"
    status_path = run_paths.artifacts / f"{agent}_last_status.json"

    if dry_run:
        result = _dry_result("codex" if agent.startswith("codex") else "claude")
        stdout = json.dumps(result, indent=2, sort_keys=True) + "\n"
        stderr = ""
        exit_code = 0
    else:
        proc = run_process(
            command,
            cwd=config.repo_path,
            active_path=active_path,
            active_payload={
                "agent": agent,
                "prompt_path": str(prompt_path),
            },
        )
        stdout = proc.stdout
        stderr = proc.stderr
        exit_code = proc.exit_code
        result = extract_agent_result(stdout) or {
            "status": "UNKNOWN",
            "summary": "Agent output did not contain a parseable JSON object.",
            "raw_stdout_path": f"{agent}.stdout.txt",
        }

    stdout_path, stderr_path, result_path = _write_agent_files(
        run_paths=run_paths,
        agent=agent,
        stdout=stdout,
        stderr=stderr,
        result=result,
    )
    completed = _now()
    if active_path.exists():
        active_path.unlink()
    run_result = AgentRunResult(
        agent=agent,
        dry_run=dry_run,
        command=command,
        exit_code=exit_code,
        stdout_path=str(stdout_path),
        stderr_path=str(stderr_path),
        result_path=str(result_path),
        started_at=started,
        completed_at=completed,
    )
    write_json(run_paths.artifacts / f"{agent}_run.json", run_result.to_dict())
    write_json(
        status_path,
        {
            "agent": agent,
            "status": "COMPLETED" if exit_code == 0 else "FAILED",
            "started_at": started,
            "completed_at": completed,
            "exit_code": exit_code,
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "result_path": str(result_path),
        },
    )
    return run_result


def extract_json_object(text: str) -> dict | None:
    candidates = re.findall(r"\{(?:[^{}]|(?R))*\}", text, flags=0) if False else []
    # Python's re has no recursive groups. Use a small brace scanner instead.
    for chunk in reversed(_brace_chunks(text)):
        try:
            parsed = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def build_agent_command(command_config: AgentCommand, *, agent: str, prompt: str) -> list[str]:
    command = [command_config.executable, *command_config.args]
    if agent.startswith("claude"):
        command.append("--")
    command.append(prompt)
    return command


def extract_agent_result(text: str) -> dict | None:
    parsed = extract_json_object(text)
    if not isinstance(parsed, dict):
        return None
    if _looks_like_handoff_json(parsed):
        return parsed
    nested_text = parsed.get("result") or parsed.get("message") or parsed.get("output")
    if isinstance(nested_text, str):
        nested = extract_json_object(nested_text)
        if isinstance(nested, dict) and _looks_like_handoff_json(nested):
            return nested
    normalized = normalize_claude_wrapper_result(parsed)
    if normalized is not parsed:
        return normalized
    return parsed


def _looks_like_handoff_json(data: dict) -> bool:
    return any(key in data for key in ("status", "verdict", "next_gate", "files_changed", "findings", "required_fixes"))


def normalize_claude_wrapper_result(data: dict) -> dict:
    """Convert Claude CLI wrapper JSON into an Orkestrator handoff when useful.

    Claude Code with ``--output-format json`` returns a transport wrapper. If
    the inner ``result`` does not contain our final machine JSON, Orkestrator
    should not treat the wrapper itself as a successful worker handoff. The most
    important case is a local write permission denial: it is a launch/config
    issue that Orkestrator can retry, not a strategic operator gate.
    """
    if not _is_claude_wrapper(data):
        return data
    if is_execution_permission_blocker(data):
        report = str(data.get("result") or "").strip()
        denials = summarize_permission_denials(data)
        summary = (
            "Claude Code was blocked by command execution permissions before implementation. "
            "This is an Orkestrator/Claude launch permission issue, not an operator strategy gate."
        )
        return {
            "status": "BLOCKED",
            "summary": summary,
            "files_changed": [],
            "commands_run": [],
            "obsidian_logs": _coerce_str_list(data.get("obsidian_logs")),
            "side_effects": ["No intended repo changes were applied by Claude because command execution tools were denied."],
            "risk_notes": [
                "Retry Claude with bypassPermissions or an allowlisted Orkestrator executor before sending the task to Codex.",
            ],
            "next_gate": "LOCAL_PERMISSION_RETRY",
            "block_type": "execution_permission_denied",
            "operator_report": report,
            "permission_denials_count": len(_permission_denials(data)),
            "permission_denials_summary": denials,
            "raw_wrapper_type": data.get("type"),
            "raw_wrapper_subtype": data.get("subtype"),
            "session_id": data.get("session_id"),
        }
    if is_local_write_permission_blocker(data):
        report = str(data.get("result") or "").strip()
        denials = summarize_permission_denials(data)
        summary = (
            "Claude Code was blocked by local write permissions before implementation. "
            "This is an Orkestrator/Claude launch permission issue, not an operator strategy gate."
        )
        return {
            "status": "BLOCKED",
            "summary": summary,
            "files_changed": [],
            "commands_run": [],
            "obsidian_logs": _coerce_str_list(data.get("obsidian_logs")),
            "side_effects": ["No intended repo changes were applied by Claude because local write tools were denied."],
            "risk_notes": [
                "Retry Claude with local repo edit permissions enabled before sending the task to Codex.",
            ],
            "next_gate": "LOCAL_PERMISSION_RETRY",
            "block_type": "local_write_permission_denied",
            "operator_report": report,
            "permission_denials_count": len(_permission_denials(data)),
            "permission_denials_summary": denials,
            "raw_wrapper_type": data.get("type"),
            "raw_wrapper_subtype": data.get("subtype"),
            "session_id": data.get("session_id"),
        }
    return data


def is_execution_permission_blocker(data: dict) -> bool:
    if str(data.get("block_type") or "") in {
        "execution_permission_denied",
        "python_execution_denied",
        "python_execution_permission_denied",
        "command_execution_permission_denied",
    }:
        return True
    text_parts = [
        str(data.get("summary") or ""),
        str(data.get("operator_report") or ""),
        str(data.get("phase") or ""),
        str(data.get("block_type") or ""),
    ]
    for key in ("commands_run", "risk_notes", "side_effects", "required_fixes"):
        value = data.get(key)
        if isinstance(value, list):
            text_parts.extend(str(item) for item in value)
    block_detail = data.get("block_detail")
    if isinstance(block_detail, dict):
        text_parts.extend(str(value) for value in block_detail.values())
    haystack = "\n".join(text_parts).lower()
    if _looks_like_execution_denial_text(haystack):
        return True
    if not _is_claude_wrapper(data):
        return False
    report = str(data.get("result") or "").lower()
    if not _looks_like_permission_denial_text(report):
        return False
    for denial in _permission_denials(data):
        tool = str(denial.get("tool_name") or "").lower()
        tool_input = denial.get("tool_input") if isinstance(denial.get("tool_input"), dict) else {}
        command = str(tool_input.get("command") or "").lower()
        if tool == "bash" and _looks_like_execution_command(command):
            return True
    return False


def is_local_write_permission_blocker(data: dict) -> bool:
    if data.get("block_type") == "local_write_permission_denied":
        return True
    if not _is_claude_wrapper(data):
        return False
    denials = _permission_denials(data)
    if not denials:
        return False
    report = str(data.get("result") or "").lower()
    if "permission" not in report and "blocked" not in report:
        return False
    for denial in denials:
        tool = str(denial.get("tool_name") or "").lower()
        tool_input = denial.get("tool_input") if isinstance(denial.get("tool_input"), dict) else {}
        file_path = str(tool_input.get("file_path") or "")
        command = str(tool_input.get("command") or "").lower()
        if tool in {"write", "edit", "multiedit", "notebookedit"}:
            return True
        if file_path:
            return True
        if any(token in command for token in ("cat >", "tee ", "cp ", "python3 -c", "write_text", "mkdir ")):
            return True
    return False


def _apply_claude_permission_override(command_config: AgentCommand, run_paths: RunPaths) -> AgentCommand:
    override_path = run_paths.artifacts / "claude_permission_override.json"
    if not override_path.exists():
        return command_config
    try:
        override = json.loads(override_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return command_config
    permission_mode = str(override.get("permission_mode") or "").strip()
    if not permission_mode:
        return command_config
    return replace(
        command_config,
        args=_replace_permission_mode(command_config.args, permission_mode),
    )


def _replace_permission_mode(args: list[str], mode: str) -> list[str]:
    updated: list[str] = []
    skip_next = False
    replaced = False
    for index, value in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if value == "--permission-mode":
            updated.extend([value, mode])
            skip_next = index + 1 < len(args)
            replaced = True
            continue
        if value.startswith("--permission-mode="):
            updated.append(f"--permission-mode={mode}")
            replaced = True
            continue
        updated.append(value)
    if not replaced:
        updated.extend(["--permission-mode", mode])
    return updated


def _looks_like_permission_denial_text(text: str) -> bool:
    lowered = text.lower()
    return (
        "this command requires approval" in lowered
        or ("permission" in lowered and ("blocked" in lowered or "denied" in lowered))
        or "posix_spawn" in lowered
    )


def _looks_like_execution_denial_text(text: str) -> bool:
    lowered = text.lower()
    return _looks_like_permission_denial_text(lowered) and (
        "python" in lowered
        or "awk" in lowered
        or "node" in lowered
        or "bash" in lowered
        or "script execution" in lowered
        or "command execution" in lowered
        or "execution permission" in lowered
        or "classifier" in lowered
    )


def _looks_like_execution_command(command: str) -> bool:
    lowered = command.lower()
    return any(
        token in lowered
        for token in (
            "python",
            ".venv/bin/python",
            "/usr/bin/python",
            "awk",
            "perl",
            "ruby",
            "node",
            "npm",
            "pytest",
            "bash ",
            "sh ",
            "git status",
            "git -c",
            "git -c",
        )
    )


def summarize_permission_denials(data: dict, *, limit: int = 16) -> list[dict]:
    items: list[dict] = []
    for denial in _permission_denials(data)[:limit]:
        tool_input = denial.get("tool_input") if isinstance(denial.get("tool_input"), dict) else {}
        item = {
            "tool": str(denial.get("tool_name") or "unknown"),
        }
        file_path = tool_input.get("file_path")
        command = tool_input.get("command")
        description = tool_input.get("description")
        if file_path:
            item["path"] = str(file_path)
        if command:
            item["command"] = _shorten(str(command), 220)
        if description:
            item["description"] = str(description)
        items.append(item)
    return items


def extract_nested_operator_report(text: str) -> str | None:
    parsed = extract_json_object(text)
    if not isinstance(parsed, dict):
        return None
    nested = parsed.get("result")
    if isinstance(nested, str) and nested.strip():
        return nested.strip()
    return None


def _is_claude_wrapper(data: dict) -> bool:
    return data.get("type") == "result" and ("result" in data or "permission_denials" in data)


def _permission_denials(data: dict) -> list[dict]:
    value = data.get("permission_denials")
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _coerce_str_list(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    if value:
        return [str(value)]
    return []


def _shorten(value: str, max_len: int) -> str:
    cleaned = " ".join(value.split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def _brace_chunks(text: str) -> list[str]:
    chunks: list[str] = []
    stack = 0
    start: int | None = None
    in_string = False
    escape = False
    for idx, char in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
            continue
        if char == "{":
            if stack == 0:
                start = idx
            stack += 1
        elif char == "}":
            if stack:
                stack -= 1
                if stack == 0 and start is not None:
                    chunks.append(text[start : idx + 1])
                    start = None
    return chunks


def codex_verdict_from_result(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    verdict = data.get("verdict") or data.get("status") or "DISCUSSION_ONLY"
    return str(verdict).upper()
