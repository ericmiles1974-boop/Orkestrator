from __future__ import annotations

from dataclasses import asdict
import json

from .agents import extract_agent_result, extract_json_object
from .artifacts import RunPaths, write_json
from .config import ProjectConfig
from .git_tools import capture_git_snapshot
from .locks import AgentLock
from .state import MachineState, OrkestratorState, utc_now
from .target_docs import ensure_claude_turn_log, ensure_codex_review_log
from .verifier import verify_run


def attach_claude_result(
    *,
    config: ProjectConfig,
    run_id: str,
    result_text: str,
    run_tests: bool = False,
) -> dict:
    """Attach a manually pasted Claude result to an existing run.

    Shadow/Assisted Mode often means the operator sends Orkestrator's prompt to
    Claude Code manually. This function turns Claude's pasted final JSON back
    into canonical Orkestrator artifacts so the run can continue to Codex.
    """
    parsed = _parse_result(result_text)
    with AgentLock(config.agent_path):
        run_paths = RunPaths.existing(config.agent_path, run_id)
        if not run_paths.root.exists():
            raise RuntimeError(f"Run not found: {run_id}")

        _preserve_existing_canonical_files(run_paths, "claude")
        canonical_stdout = result_text.strip() + "\n"
        (run_paths.agent_output / "claude.stdout.txt").write_text(canonical_stdout, encoding="utf-8")
        (run_paths.agent_output / "claude.stderr.txt").write_text("", encoding="utf-8")
        write_json(run_paths.artifacts / "claude_result.json", parsed)
        ensure_claude_turn_log(
            config=config,
            run_paths=run_paths,
            run_id=run_id,
            result=parsed,
            stdout=canonical_stdout,
        )
        write_json(
            run_paths.artifacts / "claude_manual_attach.json",
            {
                "attached_at": utc_now(),
                "run_id": run_id,
                "parsed_keys": sorted(parsed.keys()),
                "source": "manual-ui-or-cli",
            },
        )
        write_json(run_paths.snapshots / "after-claude-manual.json", capture_git_snapshot(config.repo_path).to_dict())

        verification = verify_run(config=config, run_paths=run_paths, phase="claude", run_tests=run_tests)
        state = _load_state(config)
        state.active_run_id = run_id
        if verification.ok and _is_ready_for_codex(parsed):
            state.state = MachineState.READY_FOR_CODEX.value
            state.last_error = None
        elif verification.ok and _is_done_closeout(parsed):
            state.state = MachineState.DONE.value
            state.last_error = None
        else:
            state.state = MachineState.BLOCKED_HUMAN.value
            state.last_error = "Manual Claude result is not ready for Codex review."
        state.last_transition = utc_now()
        state.save(config.state_path)

    return {
        "ok": verification.ok and state.machine_state in {MachineState.READY_FOR_CODEX, MachineState.DONE},
        "run_id": run_id,
        "state": asdict(state),
        "result": parsed,
        "verification": verification.to_dict(),
    }


def attach_codex_result(
    *,
    config: ProjectConfig,
    run_id: str,
    result_text: str,
    run_tests: bool = False,
) -> dict:
    parsed = _parse_result(result_text)
    with AgentLock(config.agent_path):
        run_paths = RunPaths.existing(config.agent_path, run_id)
        if not run_paths.root.exists():
            raise RuntimeError(f"Run not found: {run_id}")

        _preserve_existing_canonical_files(run_paths, "codex")
        canonical_stdout = result_text.strip() + "\n"
        (run_paths.agent_output / "codex.stdout.txt").write_text(canonical_stdout, encoding="utf-8")
        (run_paths.agent_output / "codex.stderr.txt").write_text("", encoding="utf-8")
        ensure_codex_review_log(
            config=config,
            run_paths=run_paths,
            run_id=run_id,
            result=parsed,
            stdout=canonical_stdout,
        )
        write_json(run_paths.artifacts / "codex_result.json", parsed)
        write_json(
            run_paths.artifacts / "codex_manual_attach.json",
            {
                "attached_at": utc_now(),
                "run_id": run_id,
                "parsed_keys": sorted(parsed.keys()),
                "source": "manual-ui-or-cli",
            },
        )
        write_json(run_paths.snapshots / "after-codex-manual.json", capture_git_snapshot(config.repo_path).to_dict())

        verification = verify_run(config=config, run_paths=run_paths, phase="codex", run_tests=run_tests)
        state = _load_state(config)
        state.active_run_id = run_id
        verdict = _codex_verdict(parsed)
        auto_next = None
        if not verification.ok:
            state.state = MachineState.BLOCKED_HUMAN.value
            state.last_error = "Manual Codex result verification failed."
        elif verdict == "ACCEPTED":
            from .decisions import prepare_codex_auto_next_prompt

            auto_next = prepare_codex_auto_next_prompt(
                config=config,
                source_run_id=run_id,
                state=state,
            )
            if auto_next.get("auto_advanced"):
                state = _load_state(config)
            elif auto_next.get("ok") is False:
                state.state = MachineState.FAILED.value
                state.last_error = str(auto_next.get("message") or "Codex auto-next failed.")
            else:
                state.state = MachineState.DONE.value
                state.last_error = None
        elif verdict in {"ACCEPTED_WITH_FIXES", "FIX_REQUESTED", "BLOCKED"}:
            from .decisions import prepare_codex_auto_next_prompt

            next_gate = str(parsed.get("next_gate") or "").upper()
            auto_next = prepare_codex_auto_next_prompt(
                config=config,
                source_run_id=run_id,
                state=state,
            )
            if auto_next.get("auto_advanced"):
                state = _load_state(config)
            elif auto_next.get("ok") is False:
                state.state = MachineState.FAILED.value
                state.last_error = str(auto_next.get("message") or "Codex continuation routing failed.")
            elif auto_next.get("route_guard"):
                route_guard = auto_next["route_guard"]
                if str(route_guard.get("action") or "") == "skip_to_next_roadmap_slice":
                    state.state = MachineState.DONE.value
                    state.last_error = None
                else:
                    state.state = MachineState.BLOCKED_WORKER.value
                    state.last_error = str(auto_next.get("message") or "Roadmap auto-route guard.")
            elif verdict != "BLOCKED" and next_gate == "DONE":
                state.state = MachineState.DONE.value
                state.last_error = None
            elif verdict == "BLOCKED":
                state.state = _codex_block_state(parsed).value
                state.last_error = f"Manual Codex verdict: {verdict}"
            elif state.loop_count + 1 >= state.max_loops:
                state.state = MachineState.BLOCKED_HUMAN.value
                state.loop_count += 1
                state.last_error = "Loop limit reached after manual Codex review continuation."
            else:
                state.state = MachineState.READY_FOR_CLAUDE_CONTINUATION.value
                state.loop_count += 1
                state.last_error = None
        else:
            state.state = MachineState.BLOCKED_HUMAN.value
            state.last_error = f"Manual Codex verdict: {verdict}"
        state.last_transition = utc_now()
        state.save(config.state_path)

    return {
        "ok": verification.ok and state.machine_state not in {MachineState.BLOCKED_HUMAN, MachineState.FAILED},
        "run_id": run_id,
        "state": asdict(state),
        "result": parsed,
        "verification": verification.to_dict(),
        "verdict": verdict,
        "auto_next_step": auto_next if verdict in {"ACCEPTED", "ACCEPTED_WITH_FIXES", "FIX_REQUESTED", "BLOCKED"} and verification.ok else None,
    }


def _parse_result(result_text: str) -> dict:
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


def _is_ready_for_codex(result: dict) -> bool:
    status = str(result.get("status", "")).upper()
    next_gate = str(result.get("next_gate", "")).upper()
    return status in {"IMPLEMENTED", "BLOCKED"} and next_gate in {
        "",
        "READY_FOR_CODEX",
        "READY_FOR_CODEX_REVIEW",
        "BLOCKED_HUMAN",
    }


def _is_done_closeout(result: dict) -> bool:
    status = str(result.get("status", "")).upper()
    next_gate = str(result.get("next_gate", "")).upper()
    return status == "IMPLEMENTED" and next_gate == "DONE"


def _codex_verdict(result: dict) -> str:
    return str(result.get("verdict") or result.get("status") or "DISCUSSION_ONLY").upper()


def _codex_block_state(result: dict) -> MachineState:
    next_gate = str(result.get("next_gate") or "").upper()
    if next_gate in {"BLOCKED_HUMAN", "AWAITING_OPERATOR_APPROVAL"}:
        return MachineState.BLOCKED_HUMAN
    options = result.get("operator_options") or result.get("operator_decisions") or []
    if isinstance(options, list) and options:
        return MachineState.BLOCKED_HUMAN
    selected = result.get("selected_next_step") or result.get("next_step")
    if isinstance(selected, dict) and selected.get("requires_operator"):
        return MachineState.BLOCKED_HUMAN
    return MachineState.BLOCKED_WORKER


def _load_state(config: ProjectConfig) -> OrkestratorState:
    if config.state_path.exists():
        return OrkestratorState.load(config.state_path)
    return OrkestratorState.initial(config.project, max_loops=config.max_loops)


def _preserve_existing_canonical_files(run_paths: RunPaths, agent: str) -> None:
    backups = [
        (run_paths.agent_output / f"{agent}.stdout.txt", run_paths.agent_output / f"{agent}.stdout.before-manual.txt"),
        (run_paths.agent_output / f"{agent}.stderr.txt", run_paths.agent_output / f"{agent}.stderr.before-manual.txt"),
        (run_paths.artifacts / f"{agent}_result.json", run_paths.artifacts / f"{agent}_result.before-manual.json"),
    ]
    for source, backup in backups:
        if source.exists() and not backup.exists():
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_text(source.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
