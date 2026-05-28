from __future__ import annotations

from datetime import date
from pathlib import Path
import json
import re

from .agents import is_local_write_permission_blocker, normalize_claude_wrapper_result
from .artifacts import RunPaths, write_json
from .config import ProjectConfig
from .state import slugify


def ensure_codex_review_log(
    *,
    config: ProjectConfig,
    run_paths: RunPaths,
    run_id: str,
    result: dict,
    stdout: str,
) -> list[str]:
    if _is_dry_run(result):
        return _coerce_list(result.get("obsidian_logs"))

    existing = _coerce_list(result.get("obsidian_logs"))
    if _has_log_and_index(existing):
        return existing

    log_path, index_path = write_codex_review_log(
        config=config,
        run_paths=run_paths,
        run_id=run_id,
        result=result,
        stdout=stdout,
    )
    logs = _dedupe([str(log_path), str(index_path), *existing])
    result["obsidian_logs"] = logs
    notes = _coerce_list(result.get("risk_notes"))
    note = "Target Obsidian Codex review log/index were written by Orkestrator to avoid Codex sandbox write prompts."
    if note not in notes:
        notes.append(note)
    result["risk_notes"] = notes
    write_json(run_paths.artifacts / "codex_result.json", result)
    return logs


def ensure_claude_turn_log(
    *,
    config: ProjectConfig,
    run_paths: RunPaths,
    run_id: str,
    result: dict,
    stdout: str,
) -> list[str]:
    if _is_dry_run(result):
        return _coerce_list(result.get("obsidian_logs"))

    normalized = normalize_claude_wrapper_result(result)
    if normalized is not result:
        raw_path = run_paths.artifacts / "claude_raw_wrapper.json"
        if not raw_path.exists():
            write_json(raw_path, result)
        result.clear()
        result.update(normalized)
        write_json(run_paths.artifacts / "claude_result.json", result)

    existing = _coerce_list(result.get("obsidian_logs"))
    existing_log_path = _first_turn_log_path(existing)
    if _has_log_and_index(existing) and not _should_rewrite_existing_claude_log(result, existing_log_path):
        return existing

    log_path, index_path = write_claude_turn_log(
        config=config,
        run_paths=run_paths,
        run_id=run_id,
        result=result,
        stdout=stdout,
        log_path=existing_log_path,
    )
    logs = _dedupe([str(log_path), str(index_path), *existing])
    result["obsidian_logs"] = logs
    notes = _coerce_list(result.get("risk_notes"))
    note = "Target Obsidian Claude implementation log/index were written by Orkestrator because Claude could not write them directly."
    if note not in notes:
        notes.append(note)
    result["risk_notes"] = notes
    write_json(run_paths.artifacts / "claude_result.json", result)
    return logs


def write_claude_turn_log(
    *,
    config: ProjectConfig,
    run_paths: RunPaths,
    run_id: str,
    result: dict,
    stdout: str,
    log_path: Path | None = None,
) -> tuple[Path, Path]:
    logs_dir = config.vault_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    current = date.today()
    title = f"Claude turn captured by Orkestrator - {run_id}"
    if log_path is None:
        number = _next_log_number(logs_dir)
        filename = f"{number:03d}-{current.isoformat()}-{slugify(title)}.md"
        log_path = logs_dir / filename
    else:
        number = _log_number_from_path(log_path) or _next_log_number(logs_dir)
    status = str(result.get("status") or "UNKNOWN").upper()
    next_gate = str(result.get("next_gate") or "").upper()
    summary = str(result.get("summary") or "").strip()
    worker_report = str(result.get("operator_report") or "").strip() or _extract_agent_report_text(stdout)
    permission_section = _permission_block_section(result)
    machine_summary = _compact_machine_result(result)
    body = f"""---
type: full_turn_log
project: {config.project}
actor: Claude
status: {status}
created: {current.isoformat()}
source: Orkestrator
run_id: {run_id}
next_gate: {next_gate or "UNKNOWN"}
---

# Claude Turn Captured By Orkestrator - {run_id}

> Back: [[{config.vault_path.name}/logs/index|logs index]]
> Source: Claude stdout captured by Orkestrator. If Claude could not write Obsidian directly, this file preserves the human report in target-project log format.

## TL;DR

{summary or "(no summary in final JSON)"}

## Status

```text
status: {status}
next_gate: {next_gate or "UNKNOWN"}
```

## Worker Report

{worker_report or "(no Claude stdout captured)"}

{permission_section}

## Machine Contract Summary

```json
{json.dumps(machine_summary, indent=2, ensure_ascii=False, sort_keys=True)}
```

## Orkestrator Artifacts

```text
run: {run_id}
run_root: {run_paths.root}
claude_stdout: {run_paths.agent_output / "claude.stdout.txt"}
claude_result: {run_paths.artifacts / "claude_result.json"}
claude_raw_wrapper: {run_paths.artifacts / "claude_raw_wrapper.json"}
```
"""
    log_path.write_text(body.rstrip() + "\n", encoding="utf-8")

    index_path = logs_dir / "index.md"
    if not _index_has_link(index_path, log_path):
        _update_index(
            index_path=index_path,
            vault_name=config.vault_path.name,
            number=number,
            current=current,
            title=title if not summary else f"{title}. {summary[:220]}",
            status=_status_for_claude(status, next_gate),
            log_path=log_path,
        )
    return log_path, index_path


def write_codex_review_log(
    *,
    config: ProjectConfig,
    run_paths: RunPaths,
    run_id: str,
    result: dict,
    stdout: str,
) -> tuple[Path, Path]:
    logs_dir = config.vault_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    current = date.today()
    number = _next_log_number(logs_dir)
    title = f"Codex review captured by Orkestrator - {run_id}"
    filename = f"{number:03d}-{current.isoformat()}-{slugify(title)}.md"
    log_path = logs_dir / filename
    verdict = str(result.get("verdict") or result.get("status") or "DISCUSSION_ONLY").upper()
    status = _status_for_verdict(verdict)
    summary = str(result.get("summary") or "").strip()
    body = f"""---
type: full_turn_log
project: {config.project}
actor: Codex
status: {status}
created: {current.isoformat()}
source: Orkestrator
run_id: {run_id}
---

# Codex Review Captured By Orkestrator - {run_id}

> Back: [[{config.vault_path.name}/logs/index|logs index]]

## Summary

{summary or "(no summary in final JSON)"}

## Verdict

```text
{verdict}
```

## Review Report

{stdout.strip() or "(no Codex stdout captured)"}

## Machine Result

```json
{json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True)}
```

## Orkestrator Artifacts

```text
run: {run_id}
run_root: {run_paths.root}
codex_stdout: {run_paths.agent_output / "codex.stdout.txt"}
codex_result: {run_paths.artifacts / "codex_result.json"}
```
"""
    log_path.write_text(body.rstrip() + "\n", encoding="utf-8")

    index_path = logs_dir / "index.md"
    _update_index(
        index_path=index_path,
        vault_name=config.vault_path.name,
        number=number,
        current=current,
        title=title if not summary else f"{title}. {summary[:220]}",
        status=status,
        log_path=log_path,
    )
    return log_path, index_path


def _update_index(
    *,
    index_path: Path,
    vault_name: str,
    number: int,
    current: date,
    title: str,
    status: str,
    log_path: Path,
) -> None:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    link = f"[[{vault_name}/logs/{log_path.stem}]]"
    row = f"| {number:03d} | {current.isoformat()} | {title} | {status} | {link} |"
    if not index_path.exists():
        index_path.write_text(
            "# Logs index\n\n"
            "| # | Date | Title | Status | Link |\n"
            "|---|---|---|---|---|\n"
            f"{row}\n",
            encoding="utf-8",
        )
        return

    text = index_path.read_text(encoding="utf-8")
    if row in text:
        return
    lines = text.splitlines()
    insert_at = None
    for idx, line in enumerate(lines):
        if line.startswith("|---"):
            insert_at = idx + 1
            break
    if insert_at is None:
        lines.extend(["", "| # | Date | Title | Status | Link |", "|---|---|---|---|---|"])
        insert_at = len(lines)
    lines.insert(insert_at, row)
    index_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def _next_log_number(logs_dir: Path) -> int:
    max_seen = 0
    for path in logs_dir.glob("*.md"):
        match = re.match(r"^(\d{3})-", path.name)
        if match:
            max_seen = max(max_seen, int(match.group(1)))
    return max_seen + 1


def _status_for_verdict(verdict: str) -> str:
    if verdict == "ACCEPTED":
        return "ACCEPTED"
    if verdict in {"ACCEPTED_WITH_FIXES", "FIX_REQUESTED"}:
        return "FIX_REQUESTED"
    if verdict in {"BLOCKED", "REJECTED"}:
        return "BLOCKED"
    return "REVIEWED"


def _status_for_claude(status: str, next_gate: str) -> str:
    if status == "IMPLEMENTED" and next_gate in {"READY_FOR_CODEX", "READY_FOR_CODEX_REVIEW"}:
        return "IMPLEMENTED"
    if status in {"BLOCKED", "FAILED"} or next_gate == "BLOCKED_HUMAN":
        return "BLOCKED"
    if status == "IMPLEMENTED" and next_gate == "DONE":
        return "DONE"
    return status or "CAPTURED"


def _has_log_and_index(paths: list[str]) -> bool:
    normalized = [item.replace("\\", "/") for item in paths]
    return any("/logs/" in item and not item.endswith("/logs/index.md") for item in normalized) and any(
        item.endswith("/logs/index.md") or "logs/index.md" in item for item in normalized
    )


def _first_turn_log_path(paths: list[str]) -> Path | None:
    for item in paths:
        normalized = item.replace("\\", "/")
        if "/logs/" in normalized and not normalized.endswith("/logs/index.md"):
            path = Path(item)
            if path.exists():
                return path
    return None


def _should_rewrite_existing_claude_log(result: dict, log_path: Path | None) -> bool:
    if log_path is None or not log_path.exists():
        return False
    if not is_local_write_permission_blocker(result):
        return False
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "## Machine Result" in text or "status: UNKNOWN" in text or '"permission_denials"' in text


def _log_number_from_path(path: Path) -> int | None:
    match = re.match(r"^(\d{3})-", path.name)
    if not match:
        return None
    return int(match.group(1))


def _index_has_link(index_path: Path, log_path: Path) -> bool:
    if not index_path.exists():
        return False
    try:
        return log_path.stem in index_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _permission_block_section(result: dict) -> str:
    if not is_local_write_permission_blocker(result):
        return ""
    rows = ["## Permission Block Diagnosis", ""]
    rows.append(
        "Claude was stopped by local repo write permissions before it could implement the task. "
        "This is not a strategic operator decision and should be retried by Orkestrator with local edit permissions enabled."
    )
    rows.extend(["", f"Denied operations: {result.get('permission_denials_count') or 0}", ""])
    denials = result.get("permission_denials_summary")
    if isinstance(denials, list) and denials:
        rows.append("| Tool | Target | Detail |")
        rows.append("|---|---|---|")
        for item in denials[:16]:
            if not isinstance(item, dict):
                continue
            target = item.get("path") or item.get("description") or "-"
            detail = item.get("command") or "-"
            rows.append(f"| {item.get('tool') or '-'} | `{target}` | `{detail}` |")
    return "\n".join(rows).rstrip()


def _compact_machine_result(result: dict) -> dict:
    keys = [
        "status",
        "verdict",
        "summary",
        "next_gate",
        "block_type",
        "permission_denials_count",
        "files_changed",
        "commands_run",
        "findings",
        "required_fixes",
        "risk_notes",
        "obsidian_logs",
        "side_effects",
        "raw_wrapper_type",
        "raw_wrapper_subtype",
        "session_id",
    ]
    compact = {key: result[key] for key in keys if key in result}
    denials = result.get("permission_denials_summary")
    if isinstance(denials, list):
        compact["permission_denials_summary"] = denials[:8]
    return compact


def _coerce_list(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    if value:
        return [str(value)]
    return []


def _dedupe(items: list[str]) -> list[str]:
    seen = set()
    result = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _is_dry_run(result: dict) -> bool:
    haystack = " ".join(
        _coerce_list(result.get("risk_notes"))
        + _coerce_list(result.get("side_effects"))
    ).lower()
    return (
        "dry-run mode" in haystack
        or "dry run mode" in haystack
        or "dry-run smoke" in haystack
        or "dry run smoke" in haystack
    )


def _extract_agent_report_text(stdout: str) -> str:
    text = stdout.strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(parsed, dict):
        nested = parsed.get("result")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    return text
