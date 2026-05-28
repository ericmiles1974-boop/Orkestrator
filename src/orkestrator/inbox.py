from __future__ import annotations

import json
from pathlib import Path
import shutil

from .agents import extract_agent_result, extract_json_object
from .artifacts import RunPaths, read_json, write_json, write_text
from .config import ProjectConfig
from .constants import INBOX_DIR
from .locks import AgentLock
from .manual import attach_claude_result, attach_codex_result
from .prompts import render_mandatory_knowledge_base
from .review_dropzone import codex_review_dropzone_path, sync_codex_review_dropzone
from .state import MachineState, OrkestratorState, utc_now


CLAUDE_FILENAMES = [
    "claude_result.md",
    "claude_result.json",
    "claude_result.txt",
    "claude.md",
    "claude.json",
]
CODEX_FILENAMES = [
    "codex_result.md",
    "codex_result.json",
    "codex_result.txt",
    "codex.md",
    "codex.json",
]


def sync_inbox(
    *,
    config: ProjectConfig,
    run_id: str | None = None,
    run_tests: bool = False,
) -> dict:
    state = load_state(config)
    target_run_id = run_id or state.active_run_id
    processed: list[dict] = []
    errors: list[dict] = []

    if not target_run_id:
        return {
            "ok": True,
            "processed": processed,
            "errors": errors,
            "inbox": inbox_status(config, state),
        }
    if run_id and state.active_run_id and run_id != state.active_run_id:
        return {
            "ok": True,
            "processed": processed,
            "errors": errors,
            "skipped": {
                "run_id": run_id,
                "reason": "sync_inbox only mutates the active run",
                "active_run_id": state.active_run_id,
            },
            "inbox": inbox_status(config, state),
            "state": state.state,
        }

    if state.machine_state in {
        MachineState.IDLE,
        MachineState.CLAUDE_WORKING,
        MachineState.VERIFYING_CLAUDE_OUTPUT,
        MachineState.AWAITING_OPERATOR_APPROVAL,
        MachineState.BLOCKED_HUMAN,
        MachineState.BLOCKED_WORKER,
    }:
        item = first_pending_file(config, target_run_id, CLAUDE_FILENAMES)
        if item is not None:
            try:
                result_text = item.read_text(encoding="utf-8")
                parsed = _parse_result_text(result_text)
                if _is_claude_operator_approval_request(parsed):
                    result = attach_claude_approval_request(
                        config=config,
                        run_id=target_run_id,
                        result_text=result_text,
                        parsed=parsed,
                    )
                else:
                    result = attach_claude_result(
                        config=config,
                        run_id=target_run_id,
                        result_text=result_text,
                        run_tests=run_tests,
                    )
            except Exception as exc:  # pragma: no cover - defensive UI path
                errors.append({"agent": "claude", "path": str(item), "error": str(exc)})
            else:
                archive_pending_file(config, target_run_id, item, "claude")
                processed.append({"agent": "claude", "path": str(item), "result": result})
                state = load_state(config)
        else:
            event = sync_claude_artifact_event(config=config, run_id=target_run_id, state=state)
            if event is not None:
                processed.append(event)
                state = load_state(config)

    if state.machine_state in {
        MachineState.READY_FOR_CODEX,
        MachineState.CODEX_REVIEWING,
        MachineState.VERIFYING_CODEX_OUTPUT,
    }:
        dropzone_result = sync_codex_review_dropzone(config=config, run_id=target_run_id, run_tests=run_tests)
        processed.extend({"agent": "codex_dropzone", **item} for item in dropzone_result.get("processed", []))
        errors.extend({"agent": "codex_dropzone", **item} for item in dropzone_result.get("errors", []))
        if dropzone_result.get("processed"):
            state = load_state(config)

        item = first_pending_file(config, target_run_id, CODEX_FILENAMES)
        if item is not None:
            try:
                result = attach_codex_result(
                    config=config,
                    run_id=target_run_id,
                    result_text=item.read_text(encoding="utf-8"),
                    run_tests=run_tests,
                )
            except Exception as exc:  # pragma: no cover - defensive UI path
                errors.append({"agent": "codex", "path": str(item), "error": str(exc)})
            else:
                archive_pending_file(config, target_run_id, item, "codex")
                processed.append({"agent": "codex", "path": str(item), "result": result})
                state = load_state(config)

    return {
        "ok": not errors,
        "processed": processed,
        "errors": errors,
        "inbox": inbox_status(config, state),
        "state": state.state,
    }


def inbox_status(config: ProjectConfig, state: OrkestratorState | None = None) -> dict:
    current_state = state or load_state(config)
    run_id = current_state.active_run_id
    root = config.agent_path / INBOX_DIR
    active_dir = root / run_id if run_id else None
    pending = list_pending_files(active_dir) if active_dir else []
    return {
        "root": str(root),
        "active_dir": str(active_dir) if active_dir else None,
        "active_run_id": run_id,
        "pending": [str(path) for path in pending],
        "handoff_files": handoff_files(config, run_id) if run_id else {},
        "poll_states": {
            "claude": [
                MachineState.IDLE.value,
                MachineState.CLAUDE_WORKING.value,
                MachineState.VERIFYING_CLAUDE_OUTPUT.value,
                MachineState.AWAITING_OPERATOR_APPROVAL.value,
                MachineState.BLOCKED_HUMAN.value,
                MachineState.BLOCKED_WORKER.value,
            ],
            "codex": [
                MachineState.READY_FOR_CODEX.value,
                MachineState.CODEX_REVIEWING.value,
                MachineState.VERIFYING_CODEX_OUTPUT.value,
            ],
        },
    }


def handoff_files(config: ProjectConfig, run_id: str) -> dict:
    active_dir = config.agent_path / INBOX_DIR / run_id
    return {
        "claude": str(active_dir / "claude_result.md"),
        "codex": str(active_dir / "codex_result.md"),
        "codex_dropzone": str(codex_review_dropzone_path(config, run_id)),
    }


def first_pending_file(config: ProjectConfig, run_id: str, filenames: list[str]) -> Path | None:
    root = config.agent_path / INBOX_DIR / run_id
    for name in filenames:
        path = root / name
        if path.exists() and path.is_file():
            return path
    return None


def consume_claude_handoff_file_unlocked(
    *,
    config: ProjectConfig,
    run_id: str,
    run_paths: RunPaths,
) -> dict | None:
    """Import a Claude inbox handoff while the caller already holds AgentLock.

    Full-auto Claude CLI can return a transport wrapper on stdout while the
    actual requested handoff is written to `.agent/inbox/<run_id>`. The CLI
    step must prefer that handoff before deciding whether the run is blocked.
    """
    item = first_pending_file(config, run_id, CLAUDE_FILENAMES)
    if item is None:
        return None
    result_text = item.read_text(encoding="utf-8")
    parsed = _parse_result_text(result_text)
    _preserve_existing_claude_files_for_inbox(run_paths)
    write_text(run_paths.agent_output / "claude.stdout.txt", result_text.strip() + "\n")
    write_text(run_paths.agent_output / "claude.stderr.txt", "")
    write_json(run_paths.artifacts / "claude_result.json", parsed)
    archived = archive_pending_file(config, run_id, item, "claude")
    write_json(
        run_paths.artifacts / "claude_inbox_import.json",
        {
            "imported_at": utc_now(),
            "run_id": run_id,
            "source": str(item),
            "archived_to": str(archived),
            "parsed_keys": sorted(parsed.keys()),
        },
    )
    return parsed


def list_pending_files(root: Path | None) -> list[Path]:
    if root is None or not root.exists():
        return []
    return sorted(
        path
        for path in root.iterdir()
        if path.is_file() and not path.name.startswith(".") and path.suffix.lower() in {".md", ".json", ".txt"}
    )


def archive_pending_file(config: ProjectConfig, run_id: str, source: Path, agent: str) -> Path:
    processed = config.agent_path / INBOX_DIR / run_id / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    stamp = utc_now().replace(":", "").replace("+", "Z")
    destination = processed / f"{stamp}-{agent}-{source.name}"
    if destination.exists():
        destination = processed / f"{stamp}-{agent}-{source.stem}-copy{source.suffix}"
    shutil.move(str(source), str(destination))
    return destination


def _preserve_existing_claude_files_for_inbox(run_paths: RunPaths) -> None:
    backups = [
        (run_paths.agent_output / "claude.stdout.txt", run_paths.agent_output / "claude.stdout.before-inbox.txt"),
        (run_paths.agent_output / "claude.stderr.txt", run_paths.agent_output / "claude.stderr.before-inbox.txt"),
        (run_paths.artifacts / "claude_result.json", run_paths.artifacts / "claude_result.before-inbox.json"),
    ]
    for source, backup in backups:
        if source.exists() and not backup.exists():
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_text(source.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")


def sync_claude_artifact_event(*, config: ProjectConfig, run_id: str, state: OrkestratorState) -> dict | None:
    if state.machine_state not in {
        MachineState.CLAUDE_WORKING,
        MachineState.AWAITING_OPERATOR_APPROVAL,
        MachineState.BLOCKED_HUMAN,
    }:
        return None
    run_paths = RunPaths.existing(config.agent_path, run_id)
    result_path = run_paths.artifacts / "claude_result.json"
    if not result_path.exists():
        return None
    try:
        result = read_json(result_path)
    except Exception:
        return None
    if not _is_claude_operator_approval_request(result):
        return None
    prompt_path = ensure_operator_approval_prompt(config=config, run_id=run_id, result=result)
    current = load_state(config)
    if current.active_run_id != run_id or current.machine_state not in {
        MachineState.CLAUDE_WORKING,
        MachineState.AWAITING_OPERATOR_APPROVAL,
        MachineState.BLOCKED_HUMAN,
    }:
        return None
    if current.machine_state == MachineState.AWAITING_OPERATOR_APPROVAL:
        return {
            "agent": "claude_artifact",
            "path": str(result_path),
            "event": "operator_approval_prompt_refreshed",
            "approval_prompt": str(prompt_path),
        }
    summary = str(result.get("summary") or result.get("next_gate_reason") or "Claude requested operator approval.")
    current.transition(
        MachineState.AWAITING_OPERATOR_APPROVAL,
        error=_short(summary),
    )
    current.save(config.state_path)
    return {
        "agent": "claude_artifact",
        "path": str(result_path),
        "event": "operator_approval_required",
        "approval_prompt": str(prompt_path),
    }


def attach_claude_approval_request(
    *,
    config: ProjectConfig,
    run_id: str,
    result_text: str,
    parsed: dict,
) -> dict:
    with AgentLock(config.agent_path):
        run_paths = RunPaths.existing(config.agent_path, run_id)
        if not run_paths.root.exists():
            raise RuntimeError(f"Run not found: {run_id}")
        write_text(run_paths.agent_output / "claude.stdout.txt", result_text.strip() + "\n")
        write_text(run_paths.agent_output / "claude.stderr.txt", "")
        write_json(run_paths.artifacts / "claude_result.json", parsed)
        prompt_path = ensure_operator_approval_prompt(config=config, run_id=run_id, result=parsed)
        state = load_state(config)
        state.active_run_id = run_id
        summary = str(parsed.get("summary") or parsed.get("next_gate_reason") or "Claude requested operator approval.")
        if state.machine_state == MachineState.AWAITING_OPERATOR_APPROVAL:
            state.last_error = _short(summary)
            state.last_transition = utc_now()
        else:
            state.transition(
                MachineState.AWAITING_OPERATOR_APPROVAL,
                error=_short(summary),
            )
        state.save(config.state_path)
    return {
        "ok": True,
        "run_id": run_id,
        "state": state.state,
        "event": "operator_approval_required",
        "approval_prompt": str(prompt_path),
        "result": parsed,
    }


def ensure_operator_approval_prompt(*, config: ProjectConfig, run_id: str, result: dict) -> Path:
    run_paths = RunPaths.existing(config.agent_path, run_id)
    result = _enrich_approval_result(run_paths, result)
    prompt_path = run_paths.prompts / "claude_operator_approval.md"
    approval = {
        "created_at": utc_now(),
        "run_id": run_id,
        "status": result.get("status"),
        "phase": result.get("phase"),
        "blocking_command": (result.get("block_detail") or {}).get("blocking_command"),
        "what_unblocks": (result.get("block_detail") or {}).get("what_unblocks") or result.get("next_gate_reason"),
        "prompt_path": str(prompt_path),
    }
    write_json(run_paths.artifacts / "operator_approval_request.json", approval)
    write_text(prompt_path, render_operator_approval_prompt(config=config, run_id=run_id, result=result))
    return prompt_path


def _enrich_approval_result(run_paths: RunPaths, result: dict) -> dict:
    if result.get("block_detail") and result.get("exact_commands_ready_to_fire_on_chat_go"):
        return result
    enriched = dict(result)
    for backup_name in ["claude_result.before-manual.json", "claude_result.before-approval.json"]:
        backup_path = run_paths.artifacts / backup_name
        if not backup_path.exists():
            continue
        try:
            backup = read_json(backup_path)
        except Exception:
            continue
        if not _is_claude_operator_approval_request(backup):
            continue
        for key in [
            "phase",
            "block_detail",
            "preconditions_inherited_from_preview",
            "exact_commands_ready_to_fire_on_chat_go",
            "rollback_ready",
            "risks_flagged_to_operator",
            "what_happens_on_chat_go",
        ]:
            if not enriched.get(key) and backup.get(key):
                enriched[key] = backup[key]
    return enriched


def render_operator_approval_prompt(*, config: ProjectConfig, run_id: str, result: dict) -> str:
    commands = result.get("exact_commands_ready_to_fire_on_chat_go") or []
    if not isinstance(commands, list):
        commands = []
    commands_text = "\n".join(f"- `{command}`" for command in commands[:12]) or "- Use the exact bounded command sequence already prepared in the previous Claude turn."
    block_detail = result.get("block_detail") if isinstance(result.get("block_detail"), dict) else {}
    blocking_command = block_detail.get("blocking_command") or "-"
    unblock = block_detail.get("what_unblocks") or result.get("next_gate_reason") or "Continue the approved scoped task."
    return f"""# Operator Approval For Claude Code

Run id: `{run_id}`
Project: `{config.project}`
Repo: `{config.repo_path}`

This prompt is generated by Orkestrator from Claude's machine-readable approval request.

{render_mandatory_knowledge_base(config, agent="claude")}

## GO

GO execute the bounded current task continuation.

You are authorized to continue only the action already selected by Codex and represented by this run: `M5.2 Shadow Canary`.

## Approved Scope

- Execute the prepared M5.2 shadow canary env-wiring sequence.
- Use exact candidate id: `story_tail_calibrated_route`.
- Keep candidate non-production and non-promotional.
- Do not activate or promote any model or baseline.
- Do not enqueue new analysis jobs.
- Do not run migrations, R2 writes, production recompute/apply, vendor rescans, or train/promote scripts.

## Blocking Command Claude Reported

```text
{blocking_command}
```

## Claude's Unblock Condition

```text
{unblock}
```

## Commands Claude Prepared

{commands_text}

## Required Orkestrator Updates

After each meaningful action, refresh:

- `{config.agent_path / "runs" / run_id / "artifacts" / "claude_result.json"}`
- `{config.agent_path / "runs" / run_id / "artifacts" / "verification-claude.json"}`

At completion, also write the final handoff to:

```text
{config.agent_path / "inbox" / run_id / "claude_result.md"}
```

End with `next_gate: "READY_FOR_CODEX_REVIEW"` unless the command fails and needs Codex review of the blocker.
"""


def _is_claude_operator_approval_request(result: dict) -> bool:
    status = str(result.get("status") or "").upper()
    next_gate = str(result.get("next_gate") or "").upper()
    if status not in {"BLOCKED", "BLOCKED_HUMAN"} or next_gate != "BLOCKED_HUMAN":
        return False
    text = " ".join(
        str(value)
        for value in [
            result.get("phase"),
            result.get("summary"),
            result.get("next_gate_reason"),
            (result.get("block_detail") or {}).get("what_unblocks") if isinstance(result.get("block_detail"), dict) else "",
        ]
    ).lower()
    return "go" in text or "approval" in text or "permission" in text or "operator" in text


def _parse_result_text(result_text: str) -> dict:
    text = result_text.strip()
    if not text:
        raise ValueError("Claude result is empty.")
    nested = extract_agent_result(text)
    if isinstance(nested, dict):
        return nested
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = extract_json_object(text)
    if not isinstance(parsed, dict):
        raise ValueError("Claude result must contain a JSON object.")
    return parsed


def _short(text: str, limit: int = 240) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit].rstrip() + "..."


def load_state(config: ProjectConfig) -> OrkestratorState:
    if config.state_path.exists():
        return OrkestratorState.load(config.state_path)
    return OrkestratorState.initial(config.project, max_loops=config.max_loops)
