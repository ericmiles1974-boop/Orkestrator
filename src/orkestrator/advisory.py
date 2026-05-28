from __future__ import annotations

from pathlib import Path
import shutil

from .agents import extract_json_object
from .artifacts import RunPaths, read_json, write_json, write_text
from .config import ProjectConfig
from .git_tools import capture_git_snapshot
from .processes import run_process
from .state import slugify, utc_now


ADVISORY_DIR = "advisory"
REVIEW_CONTEXT_DIR = "operator-context"
REVIEW_CONTEXT_FILE = "codex_review_context.md"


def create_codex_advisory(
    *,
    config: ProjectConfig,
    run_id: str,
    mode: str,
    question: str,
    extra_context: str = "",
) -> dict:
    if not question.strip():
        raise RuntimeError("Codex advisory question is empty.")

    run_paths = RunPaths.existing(config.agent_path, run_id)
    if not run_paths.root.exists():
        raise RuntimeError(f"Run not found: {run_id}")

    advisory_id = f"{utc_now().replace(':', '').replace('+', 'Z')}-{slugify(question, 36)}"
    advisory_root = run_paths.root / ADVISORY_DIR / advisory_id
    advisory_root.mkdir(parents=True, exist_ok=True)

    handoff_path = config.agent_path / "inbox" / run_id / f"codex_advisory_{advisory_id}.md"
    handoff_path.parent.mkdir(parents=True, exist_ok=True)
    prompt = render_codex_advisory_prompt(
        config=config,
        run_paths=run_paths,
        run_id=run_id,
        advisory_id=advisory_id,
        mode=mode,
        question=question,
        extra_context=extra_context,
        handoff_path=handoff_path,
    )
    prompt_path = advisory_root / "prompt.md"
    write_text(prompt_path, prompt)

    record = {
        "advisory_id": advisory_id,
        "created_at": utc_now(),
        "mode": mode,
        "question": question,
        "extra_context": extra_context,
        "status": "WAITING_FOR_CODEX",
        "agent": "Codex",
        "prompt_path": str(prompt_path),
        "handoff_path": str(handoff_path),
    }
    write_json(advisory_root / "advisory.json", record)
    return {"ok": True, **record, "prompt": prompt}


def attach_codex_advisory_result(
    *,
    config: ProjectConfig,
    run_id: str,
    advisory_id: str,
    result_text: str,
    source: str = "manual-ui",
) -> dict:
    if not result_text.strip():
        raise RuntimeError("Codex advisory result is empty.")
    run_paths = RunPaths.existing(config.agent_path, run_id)
    advisory_root = run_paths.root / ADVISORY_DIR / advisory_id
    record_path = advisory_root / "advisory.json"
    if not record_path.exists():
        raise RuntimeError(f"Advisory not found: {advisory_id}")

    parsed = extract_json_object(result_text) or {}
    write_text(advisory_root / "codex_advisory.stdout.txt", result_text.strip() + "\n")
    if parsed:
        write_json(advisory_root / "codex_advisory_result.json", parsed)

    record = read_json(record_path)
    record.update(
        {
            "status": "ANSWERED",
            "answered_at": utc_now(),
            "result_path": str(advisory_root / "codex_advisory.stdout.txt"),
            "parsed_result_path": str(advisory_root / "codex_advisory_result.json") if parsed else None,
            "source": source,
        }
    )
    write_json(record_path, record)
    return {"ok": True, "advisory": record, "parsed": parsed}


def run_codex_advisory(*, config: ProjectConfig, run_id: str, advisory_id: str) -> dict:
    run_paths = RunPaths.existing(config.agent_path, run_id)
    advisory_root = run_paths.root / ADVISORY_DIR / advisory_id
    record_path = advisory_root / "advisory.json"
    if not record_path.exists():
        raise RuntimeError(f"Advisory not found: {advisory_id}")

    record = read_json(record_path)
    prompt_path = Path(record.get("prompt_path", ""))
    if not prompt_path.exists():
        raise RuntimeError(f"Advisory prompt not found: {prompt_path}")

    prompt = prompt_path.read_text(encoding="utf-8")
    command = [config.codex.executable, *config.codex.args, prompt]
    started_at = utc_now()
    record.update(
        {
            "status": "RUNNING_CODEX",
            "started_at": started_at,
            "source": "codex-cli",
            "command": [config.codex.executable, *config.codex.args, "<prompt>"],
        }
    )
    write_json(record_path, record)

    proc = run_process(command, cwd=config.repo_path)
    stdout_path = advisory_root / "codex_advisory.stdout.txt"
    stderr_path = advisory_root / "codex_advisory.stderr.txt"
    write_text(stdout_path, proc.stdout)
    write_text(stderr_path, proc.stderr)

    parsed = extract_json_object(proc.stdout) or {}
    parsed_path = advisory_root / "codex_advisory_result.json"
    if parsed:
        write_json(parsed_path, parsed)

    completed_at = utc_now()
    record.update(
        {
            "status": "ANSWERED" if proc.exit_code == 0 else "FAILED",
            "answered_at": completed_at,
            "completed_at": completed_at,
            "exit_code": proc.exit_code,
            "result_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "parsed_result_path": str(parsed_path) if parsed else None,
        }
    )
    write_json(record_path, record)
    return {"ok": proc.exit_code == 0, "advisory": record, "parsed": parsed}


def sync_advisory_inbox(*, config: ProjectConfig, run_id: str) -> dict:
    inbox = config.agent_path / "inbox" / run_id
    processed: list[dict] = []
    errors: list[dict] = []
    if not inbox.exists():
        return {"ok": True, "processed": processed, "errors": errors}

    for path in sorted(inbox.glob("codex_advisory_*.md")):
        advisory_id = path.stem.removeprefix("codex_advisory_")
        try:
            result = attach_codex_advisory_result(
                config=config,
                run_id=run_id,
                advisory_id=advisory_id,
                result_text=path.read_text(encoding="utf-8", errors="replace"),
                source="inbox",
            )
        except Exception as exc:  # pragma: no cover - defensive poller path
            errors.append({"path": str(path), "error": str(exc)})
        else:
            archive = archive_advisory_file(config, run_id, path)
            processed.append({"path": str(path), "archive": str(archive), "result": result})
    return {"ok": not errors, "processed": processed, "errors": errors}


def advisory_status(*, config: ProjectConfig, run_id: str) -> dict:
    run_paths = RunPaths.existing(config.agent_path, run_id)
    root = run_paths.root / ADVISORY_DIR
    items = []
    if root.exists():
        for record_path in sorted(root.glob("*/advisory.json"), reverse=True):
            record = read_json(record_path)
            prompt_path = Path(record.get("prompt_path", ""))
            result_path = Path(record.get("result_path", ""))
            record["prompt_preview"] = read_optional_text(prompt_path, 18000)
            record["result_preview"] = read_optional_text(result_path, 30000)
            items.append(record)

    context_path = run_paths.root / REVIEW_CONTEXT_DIR / REVIEW_CONTEXT_FILE
    return {
        "items": items,
        "latest": items[0] if items else None,
        "review_context_path": str(context_path),
        "review_context": read_optional_text(context_path, 30000),
    }


def save_codex_review_context(*, config: ProjectConfig, run_id: str, content: str) -> dict:
    run_paths = RunPaths.existing(config.agent_path, run_id)
    if not run_paths.root.exists():
        raise RuntimeError(f"Run not found: {run_id}")
    path = run_paths.root / REVIEW_CONTEXT_DIR / REVIEW_CONTEXT_FILE
    write_text(path, content.strip() + ("\n" if content.strip() else ""))
    return {"ok": True, "path": str(path), "content": content.strip()}


def read_codex_review_context(run_paths: RunPaths) -> str:
    return read_optional_text(run_paths.root / REVIEW_CONTEXT_DIR / REVIEW_CONTEXT_FILE, 50000)


def render_codex_advisory_prompt(
    *,
    config: ProjectConfig,
    run_paths: RunPaths,
    run_id: str,
    advisory_id: str,
    mode: str,
    question: str,
    extra_context: str,
    handoff_path: Path,
) -> str:
    task = read_optional_text(run_paths.root / "task.md", 20000)
    claude_report = read_optional_text(run_paths.agent_output / "claude.stdout.txt", 30000)
    codex_report = read_optional_text(run_paths.agent_output / "codex.stdout.txt", 30000)
    snapshot = capture_git_snapshot(config.repo_path)

    return f"""You are Codex acting as an advisory reviewer under Orkestrator.

This is NOT the official gate review unless the operator explicitly says so later.
Default to read-only analysis. Do not modify repo files, target Obsidian files, DB, R2, Railway, or vendor systems.

Run id: `{run_id}`
Advisory id: `{advisory_id}`
Project: `{config.project}`
Repo: `{config.repo_path}`
Obsidian vault: `{config.vault_path}`
Mode: `{mode}`

## Operator Question

{question.strip()}

## Extra Operator Context

{extra_context.strip() or "(none)"}

## Current Git Snapshot

```text
branch: {snapshot.branch}
head: {snapshot.head}
dirty: {snapshot.dirty}
status:
{snapshot.status_short or "(clean)"}
```

## Current Run Task

{task or "(no task found)"}

## Latest Claude Output, If Any

{claude_report or "(no Claude output attached yet)"}

## Latest Codex Output, If Any

{codex_report or "(no Codex output attached yet)"}

## Handoff

Write your advisory answer to:

```text
{handoff_path}
```

## Required Answer Format

Write a human-readable Markdown answer first, primarily in Russian. Keep file paths, commands, code symbols, model/candidate names, and verdict constants in English when needed.

Then end with a concise JSON object:

```json
{{
  "type": "CODEX_ADVISORY",
  "summary": "...",
  "recommendations": [],
  "risks": [],
  "suggested_next_steps": [],
  "prompt_additions": [],
  "should_change_current_direction": false
}}
```
"""


def archive_advisory_file(config: ProjectConfig, run_id: str, source: Path) -> Path:
    processed = config.agent_path / "inbox" / run_id / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    stamp = utc_now().replace(":", "").replace("+", "Z")
    destination = processed / f"{stamp}-codex-advisory-{source.name}"
    if destination.exists():
        destination = processed / f"{stamp}-codex-advisory-{source.stem}-copy{source.suffix}"
    shutil.move(str(source), str(destination))
    return destination


def read_optional_text(path: Path, limit: int) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if len(text) > limit:
        return text[:limit].rstrip() + "\n\n[truncated]"
    return text
