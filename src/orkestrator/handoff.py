from __future__ import annotations

from dataclasses import asdict

from .artifacts import RunPaths, read_json, write_text
from .config import ProjectConfig
from .decisions import prepare_codex_auto_next_prompt
from .git_tools import GitSnapshot, capture_git_snapshot
from .inbox import ensure_operator_approval_prompt
from .prompts import claude_continuation_prompt, claude_task_prompt, codex_review_prompt
from .probes import run_pre_codex_readonly_probe
from .review_dropzone import codex_review_dropzone_path, codex_review_http_endpoint
from .state import MachineState, OrkestratorState, utc_now


def prepare_next_prompt(*, config: ProjectConfig) -> dict:
    state = load_state(config)
    if not state.active_run_id:
        raise RuntimeError("No active run.")
    run_paths = RunPaths.existing(config.agent_path, state.active_run_id)
    task = (run_paths.root / "task.md").read_text(encoding="utf-8")

    if state.machine_state == MachineState.CODEX_REVIEWING:
        prompt_path = run_paths.prompts / "codex_review.md"
        refreshed = False
        if not _prompt_has_current_contract(prompt_path):
            before = GitSnapshot(**read_json(run_paths.snapshots / "before.json"))
            after = capture_git_snapshot(config.repo_path)
            verification_path = run_paths.artifacts / "verification-claude.json"
            readonly_probe = run_pre_codex_readonly_probe(
                config=config,
                run_paths=run_paths,
                run_id=state.active_run_id,
            )
            prompt = codex_review_prompt(
                config=config,
                run_id=state.active_run_id,
                task=task,
                before=before,
                after=after,
                verification_path=verification_path,
                dropzone_path=codex_review_dropzone_path(config, state.active_run_id),
                readonly_probe=readonly_probe,
            )
            write_text(prompt_path, prompt)
            refreshed = True
        handoff_path = codex_review_http_endpoint(config, state.active_run_id)
        return {
            "ok": True,
            "agent": "codex",
            "already_prepared": not refreshed,
            "refreshed": refreshed,
            "state": asdict(state),
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
        }

    if state.machine_state == MachineState.CLAUDE_WORKING:
        prompt_path = (
            run_paths.prompts / "claude_task.md"
            if state.loop_count == 0
            else run_paths.prompts / f"claude_continuation_{state.loop_count}.md"
        )
        if state.loop_count != 0 and not prompt_path.exists():
            prompt_path = run_paths.prompts / f"claude_fix_{state.loop_count}.md"
        refreshed = False
        if not _prompt_has_current_contract(prompt_path):
            if state.loop_count == 0:
                before = GitSnapshot(**read_json(run_paths.snapshots / "before.json"))
                prompt = claude_task_prompt(
                    config=config,
                    run_id=state.active_run_id,
                    task=task,
                    before=before,
                )
            else:
                review_text = (run_paths.agent_output / "codex.stdout.txt").read_text(encoding="utf-8")
                prompt = claude_continuation_prompt(
                    config=config,
                    run_id=state.active_run_id,
                    task=task,
                    review_text=review_text,
                )
            write_text(prompt_path, prompt)
            refreshed = True
        handoff_path = config.agent_path / "inbox" / state.active_run_id / "claude_result.md"
        handoff_path.parent.mkdir(parents=True, exist_ok=True)
        return {
            "ok": True,
            "agent": "claude",
            "already_prepared": not refreshed,
            "refreshed": refreshed,
            "state": asdict(state),
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
        }

    if state.machine_state == MachineState.AWAITING_OPERATOR_APPROVAL:
        result = read_json(run_paths.artifacts / "claude_result.json")
        prompt_path = ensure_operator_approval_prompt(config=config, run_id=state.active_run_id, result=result)
        state.transition(MachineState.CLAUDE_WORKING)
        state.save(config.state_path)
        handoff_path = config.agent_path / "inbox" / state.active_run_id / "claude_result.md"
        handoff_path.parent.mkdir(parents=True, exist_ok=True)
        return {
            "ok": True,
            "agent": "claude",
            "approval": True,
            "state": asdict(state),
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
        }

    if state.machine_state == MachineState.READY_FOR_CODEX:
        before = GitSnapshot(**read_json(run_paths.snapshots / "before.json"))
        after = capture_git_snapshot(config.repo_path)
        verification_path = run_paths.artifacts / "verification-claude.json"
        readonly_probe = run_pre_codex_readonly_probe(
            config=config,
            run_paths=run_paths,
            run_id=state.active_run_id,
        )
        prompt = codex_review_prompt(
            config=config,
            run_id=state.active_run_id,
            task=task,
            before=before,
            after=after,
            verification_path=verification_path,
            dropzone_path=codex_review_dropzone_path(config, state.active_run_id),
            readonly_probe=readonly_probe,
        )
        prompt_path = run_paths.prompts / "codex_review.md"
        write_text(prompt_path, prompt)
        state.state = MachineState.CODEX_REVIEWING.value
        state.last_error = None
        state.last_transition = utc_now()
        state.save(config.state_path)
        handoff_path = codex_review_http_endpoint(config, state.active_run_id)
        return {
            "ok": True,
            "agent": "codex",
            "state": asdict(state),
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
        }

    if state.machine_state in {MachineState.READY_FOR_CLAUDE_CONTINUATION, MachineState.READY_FOR_CLAUDE_FIX}:
        review_text = (run_paths.agent_output / "codex.stdout.txt").read_text(encoding="utf-8")
        prompt = claude_continuation_prompt(
            config=config,
            run_id=state.active_run_id,
            task=task,
            review_text=review_text,
        )
        prompt_path = run_paths.prompts / f"claude_continuation_{state.loop_count}.md"
        write_text(prompt_path, prompt)
        state.state = MachineState.CLAUDE_WORKING.value
        state.last_error = None
        state.last_transition = utc_now()
        state.save(config.state_path)
        handoff_path = config.agent_path / "inbox" / state.active_run_id / "claude_result.md"
        handoff_path.parent.mkdir(parents=True, exist_ok=True)
        return {
            "ok": True,
            "agent": "claude",
            "state": asdict(state),
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
        }

    if state.machine_state == MachineState.DONE:
        result = prepare_codex_auto_next_prompt(config=config, source_run_id=state.active_run_id, state=state)
        if result.get("auto_advanced"):
            return result

    raise RuntimeError(f"Cannot prepare next prompt from state {state.state}.")


def load_state(config: ProjectConfig) -> OrkestratorState:
    if config.state_path.exists():
        return OrkestratorState.load(config.state_path)
    return OrkestratorState.initial(config.project, max_loops=config.max_loops)


def _prompt_has_current_contract(prompt_path) -> bool:
    if not prompt_path.exists():
        return False
    text = prompt_path.read_text(encoding="utf-8", errors="replace")
    base = (
        "Operator Report Contract" in text
        and "Mandatory Knowledge Base (Read Before Work)" in text
        and "Gate Status Policy" in text
        and "supersedes older task text" in text
        and "obsidian_logs" in text
        and "Destination Guard" in text
        and "Forbidden Unless Explicitly Authorized" in text
        and "OPERATING_RULES.md" in text
        and "orkestrator_full_auto_process_protocol.md" in text
        and "obsidian_documentation_workflow.md" in text
    )
    if "You are Codex" in text:
        return (
            base
            and "Operator Gate Override" in text
            and "Sandbox-Safe Codex Handoff" in text
            and "HTTP Result Capture" in text
            and "operator_options" in text
            and "selected_next_step" in text
            and "Do not return `READY_FOR_CLAUDE_FIX`" in text
            and "codex_reviewer_worker_protocol.md" in text
            and "codex_review_logging_protocol.md" in text
            and "Independent Orkestrator Read-only Probe" in text
        )
    return base and "claude_code_worker_protocol.md" in text
