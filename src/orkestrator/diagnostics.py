from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import time

from .agents import build_agent_command, extract_agent_result
from .config import AgentCommand, ProjectConfig
from .processes import cli_env, run_process


SMOKE_AGENTS = ("claude", "codex")


def diagnostics_root(config: ProjectConfig) -> Path:
    return config.agent_path / "diagnostics"


def worker_smoke_status(config: ProjectConfig) -> dict:
    root = diagnostics_root(config)
    agents = {}
    for agent in SMOKE_AGENTS:
        command_config = _command_config(config, agent)
        active_path = root / f"{agent}_active.json"
        last_path = root / f"{agent}_last_status.json"
        active = _read_json(active_path)
        last = _read_json(last_path)
        env = cli_env()
        agents[agent] = {
            "agent": agent,
            "configured_command": build_agent_command(command_config, agent=agent, prompt="<smoke-prompt>"),
            "executable": command_config.executable,
            "executable_path": shutil.which(command_config.executable, path=env.get("PATH")),
            "active": _enrich_active(active, active_path) if active else None,
            "last": _enrich_last(last, last_path) if last else None,
        }
    return {
        "root": str(root),
        "agents": agents,
    }


def run_worker_smoke(
    *,
    config: ProjectConfig,
    agent: str,
    timeout_seconds: int = 60,
    dry_run: bool = False,
) -> dict:
    normalized = _normalize_agent(agent)
    root = diagnostics_root(config)
    root.mkdir(parents=True, exist_ok=True)
    (root / "prompts").mkdir(exist_ok=True)
    (root / "agent-output").mkdir(exist_ok=True)
    check_id = _check_id(normalized)
    prompt_path = root / "prompts" / f"{check_id}.md"
    stdout_path = root / "agent-output" / f"{check_id}.stdout.txt"
    stderr_path = root / "agent-output" / f"{check_id}.stderr.txt"
    active_path = root / f"{normalized}_active.json"
    last_path = root / f"{normalized}_last_status.json"
    command_config = _command_config(config, normalized)
    prompt = smoke_prompt(normalized, check_id=check_id)
    prompt_path.write_text(prompt, encoding="utf-8")
    started = _now()
    started_monotonic = time.monotonic()
    redacted_command = build_agent_command(command_config, agent=normalized, prompt="<smoke-prompt>")

    if dry_run:
        stdout = json.dumps(_dry_smoke_result(normalized), indent=2, sort_keys=True) + "\n"
        stderr = ""
        stdout_path.write_text(stdout, encoding="utf-8")
        stderr_path.write_text(stderr, encoding="utf-8")
        result = _status_payload(
            agent=normalized,
            check_id=check_id,
            status="PASSED",
            started_at=started,
            completed_at=_now(),
            elapsed_seconds=_elapsed(started_monotonic),
            timeout_seconds=timeout_seconds,
            command=redacted_command,
            prompt_path=prompt_path,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            exit_code=0,
            stdout=stdout,
            stderr=stderr,
            dry_run=True,
        )
        _write_json(last_path, result)
        return result

    command = build_agent_command(command_config, agent=normalized, prompt=prompt)
    try:
        proc = run_process(
            command,
            cwd=config.repo_path,
            timeout=timeout_seconds,
            active_path=active_path,
            active_payload={
                "agent": normalized,
                "check_id": check_id,
                "kind": "worker_smoke",
                "prompt_path": str(prompt_path),
                "command": redacted_command,
            },
            live_stdout_path=stdout_path,
            live_stderr_path=stderr_path,
        )
        stdout = proc.stdout
        stderr = proc.stderr
        status = "PASSED" if proc.exit_code == 0 and _smoke_output_ok(stdout, normalized) else "FAILED"
        result = _status_payload(
            agent=normalized,
            check_id=check_id,
            status=status,
            started_at=started,
            completed_at=_now(),
            elapsed_seconds=_elapsed(started_monotonic),
            timeout_seconds=timeout_seconds,
            command=redacted_command,
            prompt_path=prompt_path,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            exit_code=proc.exit_code,
            stdout=stdout,
            stderr=stderr,
            dry_run=False,
        )
    except subprocess.TimeoutExpired:
        result = _status_payload(
            agent=normalized,
            check_id=check_id,
            status="TIMEOUT",
            started_at=started,
            completed_at=_now(),
            elapsed_seconds=_elapsed(started_monotonic),
            timeout_seconds=timeout_seconds,
            command=redacted_command,
            prompt_path=prompt_path,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            exit_code=None,
            stdout=_read_text(stdout_path),
            stderr=_read_text(stderr_path),
            dry_run=False,
            error=f"Worker did not finish within {timeout_seconds}s.",
        )
    except Exception as exc:  # pragma: no cover - defensive external runner guard
        result = _status_payload(
            agent=normalized,
            check_id=check_id,
            status="ERROR",
            started_at=started,
            completed_at=_now(),
            elapsed_seconds=_elapsed(started_monotonic),
            timeout_seconds=timeout_seconds,
            command=redacted_command,
            prompt_path=prompt_path,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            exit_code=None,
            stdout=_read_text(stdout_path),
            stderr=_read_text(stderr_path),
            dry_run=False,
            error=str(exc),
        )
    finally:
        if active_path.exists():
            active_path.unlink()

    _write_json(last_path, result)
    return result


def smoke_prompt(agent: str, *, check_id: str) -> str:
    if agent == "codex":
        return f"""You are Codex running an Orkestrator connectivity smoke test.

Do not inspect or edit repository files. Do not run shell commands. Do not write files.
Return only one compact JSON object and no Markdown.

Required JSON:
{{"verdict":"ACCEPTED","summary":"Codex reviewer smoke check {check_id} completed.","findings":[],"required_fixes":[],"risk_notes":["smoke test only; no repo changes"],"obsidian_logs":[],"next_gate":"DONE"}}
"""
    return f"""You are Claude Code running an Orkestrator connectivity smoke test.

Do not inspect or edit repository files. Do not run shell commands. Do not write files.
Return only one compact JSON object and no Markdown.

Required JSON:
{{"status":"IMPLEMENTED","summary":"Claude Code smoke check {check_id} completed.","files_changed":[],"commands_run":[],"obsidian_logs":[],"side_effects":["smoke test only; no repo changes"],"next_gate":"READY_FOR_CODEX_REVIEW"}}
"""


def _normalize_agent(agent: str) -> str:
    lowered = agent.strip().lower()
    if lowered in {"claude", "claude_code", "claude-code"}:
        return "claude"
    if lowered in {"codex", "codex_reviewer", "codex-reviewer"}:
        return "codex"
    raise ValueError(f"Unsupported worker smoke agent: {agent}")


def _command_config(config: ProjectConfig, agent: str) -> AgentCommand:
    return config.claude if agent == "claude" else config.codex


def _check_id(agent: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{agent}-smoke"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _elapsed(started_monotonic: float) -> int:
    return max(0, int(time.monotonic() - started_monotonic))


def _dry_smoke_result(agent: str) -> dict:
    if agent == "codex":
        return {
            "verdict": "ACCEPTED",
            "summary": "Dry-run Codex smoke check completed.",
            "findings": [],
            "required_fixes": [],
            "risk_notes": ["dry-run smoke test only"],
            "obsidian_logs": [],
            "next_gate": "DONE",
        }
    return {
        "status": "IMPLEMENTED",
        "summary": "Dry-run Claude smoke check completed.",
        "files_changed": [],
        "commands_run": [],
        "obsidian_logs": [],
        "side_effects": ["dry-run smoke test only"],
        "next_gate": "READY_FOR_CODEX_REVIEW",
    }


def _status_payload(
    *,
    agent: str,
    check_id: str,
    status: str,
    started_at: str,
    completed_at: str,
    elapsed_seconds: int,
    timeout_seconds: int,
    command: list[str],
    prompt_path: Path,
    stdout_path: Path,
    stderr_path: Path,
    exit_code: int | None,
    stdout: str,
    stderr: str,
    dry_run: bool,
    error: str | None = None,
) -> dict:
    parsed = _try_parse_json(stdout)
    handoff = _try_parse_handoff_json(stdout)
    payload = {
        "agent": agent,
        "check_id": check_id,
        "kind": "worker_smoke",
        "status": status,
        "ok": status == "PASSED",
        "dry_run": dry_run,
        "started_at": started_at,
        "completed_at": completed_at,
        "elapsed_seconds": elapsed_seconds,
        "timeout_seconds": timeout_seconds,
        "command": command,
        "prompt_path": str(prompt_path),
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "exit_code": exit_code,
        "stdout_bytes": len(stdout.encode("utf-8", errors="replace")),
        "stderr_bytes": len(stderr.encode("utf-8", errors="replace")),
        "stdout_preview": _preview(stdout),
        "stderr_preview": _preview(stderr),
        "parsed_json": parsed,
        "handoff_json": handoff,
    }
    if error:
        payload["error"] = error
    return payload


def _smoke_output_ok(stdout: str, agent: str) -> bool:
    parsed = _try_parse_handoff_json(stdout)
    if not parsed:
        return False
    if agent == "codex":
        return str(parsed.get("verdict", "")).upper() == "ACCEPTED"
    return str(parsed.get("status", "")).upper() == "IMPLEMENTED"


def _try_parse_json(text: str) -> dict | None:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _try_parse_handoff_json(text: str) -> dict | None:
    parsed = extract_agent_result(text)
    return parsed if isinstance(parsed, dict) else None


def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _preview(text: str, limit: int = 2000) -> str:
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[:limit].rstrip() + "\n[truncated]"


def _enrich_active(data: dict, path: Path) -> dict:
    item = dict(data)
    now = datetime.now(timezone.utc)
    stat = path.stat()
    item["path"] = str(path)
    item["file_age_seconds"] = max(0, int(now.timestamp() - stat.st_mtime))
    return item


def _enrich_last(data: dict, path: Path) -> dict:
    item = dict(data)
    now = datetime.now(timezone.utc)
    stat = path.stat()
    item["path"] = str(path)
    item["file_age_seconds"] = max(0, int(now.timestamp() - stat.st_mtime))
    completed = item.get("completed_at")
    if completed:
        try:
            parsed = datetime.fromisoformat(str(completed)).astimezone(timezone.utc)
            item["completed_age_seconds"] = max(0, int((now - parsed).total_seconds()))
        except ValueError:
            item["completed_age_seconds"] = None
    return item
