from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re

from .artifacts import RunPaths, write_json
from .config import ProjectConfig
from .git_tools import GitSnapshot, capture_git_snapshot
from .processes import run_shell


@dataclass
class Check:
    name: str
    status: str
    details: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class VerificationResult:
    phase: str
    ok: bool
    checks: list[Check] = field(default_factory=list)
    git_snapshot: dict | None = None
    test_results: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["checks"] = [check.to_dict() for check in self.checks]
        return data


def verify_run(
    *,
    config: ProjectConfig,
    run_paths: RunPaths,
    phase: str,
    run_tests: bool = False,
) -> VerificationResult:
    checks: list[Check] = []
    snapshot = capture_git_snapshot(config.repo_path)

    checks.append(_check_path(config.repo_path, "repo_path"))
    checks.append(_check_path(config.vault_path, "vault_path"))
    checks.extend(_check_required_docs(config))

    if phase.startswith("claude"):
        checks.append(_check_path(run_paths.agent_output / "claude.stdout.txt", "claude stdout"))
        checks.append(_check_path(run_paths.artifacts / "claude_result.json", "claude result json"))
        checks.append(_check_agent_obsidian_logs(run_paths, "claude"))
    if phase.startswith("codex"):
        checks.append(_check_path(run_paths.agent_output / "codex.stdout.txt", "codex stdout"))
        checks.append(_check_path(run_paths.artifacts / "codex_result.json", "codex result json"))
        checks.append(_check_agent_obsidian_logs(run_paths, "codex"))

    forbidden_hits = scan_forbidden_patterns(config, run_paths)
    if forbidden_hits:
        checks.append(Check("forbidden pattern scan", "FAIL", "; ".join(forbidden_hits)))
    else:
        checks.append(Check("forbidden pattern scan", "PASS", "No configured forbidden strings found in declared commands."))

    test_results: list[dict] = []
    if run_tests and config.test_commands:
        for command in config.test_commands:
            result = run_shell(command, cwd=config.repo_path)
            item = result.to_dict()
            test_results.append(item)
            checks.append(
                Check(
                    f"test command: {command}",
                    "PASS" if result.ok else "FAIL",
                    f"exit_code={result.exit_code}",
                )
            )
    elif config.test_commands:
        checks.append(Check("test commands configured", "SKIP", "Use --run-tests to execute configured tests."))
    else:
        checks.append(Check("test commands configured", "SKIP", "No test commands configured."))

    ok = all(check.status in {"PASS", "SKIP"} for check in checks)
    verification = VerificationResult(
        phase=phase,
        ok=ok,
        checks=checks,
        git_snapshot=snapshot.to_dict(),
        test_results=test_results,
    )
    write_json(run_paths.artifacts / f"verification-{phase}.json", verification.to_dict())
    return verification


def _check_path(path: Path, name: str) -> Check:
    return Check(name, "PASS" if path.exists() else "FAIL", str(path))


def _check_required_docs(config: ProjectConfig) -> list[Check]:
    checks: list[Check] = []
    for rel in config.required_start_files:
        path = config.vault_path / rel
        checks.append(Check(f"required doc: {rel}", "PASS" if path.exists() else "FAIL", str(path)))
    return checks


def _check_agent_obsidian_logs(run_paths: RunPaths, agent: str) -> Check:
    result_path = run_paths.artifacts / f"{agent}_result.json"
    if not result_path.exists():
        return Check("target Obsidian logs declared", "SKIP", f"{result_path} does not exist yet.")
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return Check("target Obsidian logs declared", "FAIL", f"Could not read {result_path}: {exc}")

    if _is_dry_run_result(data):
        return Check("target Obsidian logs declared", "SKIP", "Dry-run result; no target-vault log required.")

    logs = _coerce_command_list(data.get("obsidian_logs"))
    if not logs:
        return Check(
            "target Obsidian logs declared",
            "FAIL",
            "Agent result did not declare target-project obsidian_logs.",
        )

    normalized = [item.replace("\\", "/") for item in logs]
    has_turn_log = any("/logs/" in item and not item.endswith("/logs/index.md") for item in normalized)
    has_index = any(item.endswith("/logs/index.md") or "logs/index.md" in item for item in normalized)
    if has_turn_log and has_index:
        return Check("target Obsidian logs declared", "PASS", "; ".join(logs[:6]))

    missing = []
    if not has_turn_log:
        missing.append("turn log under logs/")
    if not has_index:
        missing.append("logs/index.md")
    return Check(
        "target Obsidian logs declared",
        "FAIL",
        f"Missing declared {', '.join(missing)} in obsidian_logs: {logs}",
    )


def _is_dry_run_result(data: dict) -> bool:
    haystack = " ".join(_coerce_command_list(data.get("side_effects"))).lower()
    return (
        "dry-run mode" in haystack
        or "dry run mode" in haystack
        or "dry-run smoke" in haystack
        or "dry run smoke" in haystack
    )


def scan_forbidden_patterns(config: ProjectConfig, run_paths: RunPaths) -> list[str]:
    haystack = "\n".join(_declared_command_texts(run_paths)).lower()
    approved = _approved_forbidden_patterns(config, run_paths)
    hits = []
    for pattern in config.forbidden_patterns:
        normalized = pattern.lower()
        if normalized in haystack and normalized not in approved:
            hits.append(pattern)
    return hits


def _approved_forbidden_patterns(config: ProjectConfig, run_paths: RunPaths) -> set[str]:
    if not _has_implemented_agent_result(run_paths):
        return set()
    approval_path = run_paths.artifacts / "operator_approval_request.json"
    prompt_path = run_paths.prompts / "claude_operator_approval.md"
    approval_text_parts = []
    for path in [approval_path, prompt_path]:
        if path.exists():
            try:
                approval_text_parts.append(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
    if not approval_text_parts:
        approval_text_parts = []
    task_approval = _explicit_authorization_text(run_paths)
    if task_approval:
        approval_text_parts.append(task_approval)
    if not approval_text_parts:
        return set()
    approval_text = "\n".join(approval_text_parts).lower()
    approved = {pattern.lower() for pattern in config.forbidden_patterns if pattern.lower() in approval_text}
    approved.update(_approved_variable_mutation_patterns(config, run_paths, approval_text))
    return approved


def _explicit_authorization_text(run_paths: RunPaths) -> str:
    task_path = run_paths.root / "task.md"
    if not task_path.exists():
        return ""
    try:
        text = task_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    sections: list[str] = []
    for heading in [
        "Explicitly Authorized For This Slice",
        "Explicitly Authorized",
        "Operator Decision",
        "Operator GO",
    ]:
        section = _markdown_section(text, heading)
        if section:
            sections.append(section)
    inferred = _task_authorization_lines(text)
    if inferred:
        sections.append(inferred)
    return "\n\n".join(sections)


def _markdown_section(text: str, heading: str) -> str:
    pattern = re.compile(rf"^##+\s+{re.escape(heading)}\s*$", flags=re.IGNORECASE | re.MULTILINE)
    match = pattern.search(text)
    if not match:
        return ""
    start = match.end()
    next_heading = re.search(r"^##+\s+", text[start:], flags=re.MULTILINE)
    end = start + next_heading.start() if next_heading else len(text)
    return text[start:end].strip()


def _task_authorization_lines(text: str) -> str:
    lines = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        normalized = line.lower()
        if not line:
            continue
        if any(
            marker in normalized
            for marker in [
                "railway actions are allowed",
                "railway variable mutation",
                "worker-scoped shadow variables",
                "worker-scoped restart",
                "worker-scoped redeploy",
                "env pickup",
                "candidate_shadow",
            ]
        ):
            lines.append(line)
    return "\n".join(lines)


def _approved_variable_mutation_patterns(
    config: ProjectConfig,
    run_paths: RunPaths,
    approval_text: str,
) -> set[str]:
    if not _railway_variable_mutation_authorized(approval_text):
        return set()
    if "railway variable set" not in [pattern.lower() for pattern in config.forbidden_patterns]:
        return set()
    commands = [command.lower() for command in _declared_command_texts(run_paths)]
    hit_commands = [command for command in commands if "railway variable set" in command]
    if not hit_commands:
        return set()

    approved_assignments = {
        item.lower()
        for item in re.findall(r"\b[A-Z][A-Z0-9_]+=[A-Za-z0-9_:/-]+\b", approval_text, flags=re.IGNORECASE)
    }
    if approved_assignments and all(any(item in command for item in approved_assignments) for command in hit_commands):
        return {"railway variable set"}

    approved_names = {
        item.lower()
        for item in re.findall(r"\b[A-Z][A-Z0-9_]{2,}\b", approval_text, flags=re.IGNORECASE)
        if "_" in item
    }
    if approved_names and all(any(item in command for item in approved_names) for command in hit_commands):
        return {"railway variable set"}

    return set()


def _railway_variable_mutation_authorized(approval_text: str) -> bool:
    return any(
        marker in approval_text
        for marker in [
            "railway variable mutation",
            "railway actions are allowed",
            "worker-scoped shadow variables",
            "env pickup",
            "candidate_shadow",
        ]
    )


def _has_implemented_agent_result(run_paths: RunPaths) -> bool:
    for path in run_paths.artifacts.glob("*_result.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if str(data.get("status") or data.get("verdict") or "").upper() in {"IMPLEMENTED", "ACCEPTED", "ACCEPTED_WITH_FIXES"}:
            return True
    return False


def _declared_command_texts(run_paths: RunPaths) -> list[str]:
    commands: list[str] = []
    if not run_paths.artifacts.exists():
        return commands

    for path in run_paths.artifacts.glob("*_result.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        commands.extend(_coerce_command_list(data.get("commands_run")))
    return commands


def _coerce_command_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value if item is not None]
    return []
