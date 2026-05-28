from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import shutil
import sys

from .agents import codex_verdict_from_result, is_execution_permission_blocker, is_local_write_permission_blocker, run_agent
from .allowlisted_executors import render_argv, run_allowlisted_executor
from .artifacts import RunPaths, read_json, write_json, write_text
from .config import ProjectConfig, render_default_config
from .constants import CONFIG_NAME, RUNS_DIR, STATE_NAME
from .decisions import prepare_codex_auto_next_prompt
from .diagnostics import run_worker_smoke, worker_smoke_status
from .git_tools import GitSnapshot, capture_git_snapshot
from .handoff import prepare_next_prompt
from .inbox import consume_claude_handoff_file_unlocked, sync_inbox
from .locks import AgentLock
from .manual import attach_claude_result, attach_codex_result
from .obsidian import render_run_log_body, write_obsidian_log
from .prompts import claude_continuation_prompt, claude_task_prompt, codex_review_prompt
from .probes import run_pre_codex_readonly_probe
from .review_dropzone import codex_review_dropzone_path, ensure_codex_review_dropzone
from .roadmap import (
    detect_slice_id,
    load_roadmap_plan,
    next_roadmap_slice_for_state,
    should_pause_after_current_run,
    write_next_slice_task,
)
from .state import MachineState, OrkestratorState, new_run_id
from .target_docs import ensure_claude_turn_log, ensure_codex_review_log
from .ui import DEFAULT_HOST, DEFAULT_PORT, run_ui_server
from .verifier import VerificationResult, verify_run
from .vscode import write_vscode_tasks


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:  # pragma: no cover - CLI safety net
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ork", description="Claude Code + Codex local orchestrator.")
    parser.add_argument("--repo", default=".", help="Target repository path. Defaults to current directory.")
    sub = parser.add_subparsers(required=True)

    init = sub.add_parser("init", help="Create .agent config and state.")
    add_repo_override(init)
    init.add_argument("--project", required=True)
    init.add_argument("--vault", required=True)
    init.add_argument("--force", action="store_true")
    init.set_defaults(func=cmd_init)

    status = sub.add_parser("status", help="Print Orkestrator status.")
    add_repo_override(status)
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    start = sub.add_parser("start", help="Start a run and execute Claude builder step.")
    add_repo_override(start)
    start.add_argument("task", help="Task text or @path/to/task.md")
    start.add_argument("--dry-run", action="store_true")
    start.add_argument("--live", action="store_true")
    start.add_argument("--run-tests", action="store_true")
    start.set_defaults(func=cmd_start)

    step = sub.add_parser("step", help="Continue the active run.")
    add_repo_override(step)
    step.add_argument("--dry-run", action="store_true")
    step.add_argument("--live", action="store_true")
    step.add_argument("--run-tests", action="store_true")
    step.set_defaults(func=cmd_step)

    run = sub.add_parser("run", help="Run start plus bounded review/fix steps.")
    add_repo_override(run)
    run.add_argument("task", help="Task text or @path/to/task.md")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--live", action="store_true")
    run.add_argument("--run-tests", action="store_true")
    run.set_defaults(func=cmd_run)

    auto = sub.add_parser("auto", help="Continue the active run through Claude/Codex until DONE or a human gate.")
    add_repo_override(auto)
    auto.add_argument("--dry-run", action="store_true")
    auto.add_argument("--live", action="store_true")
    auto.add_argument("--run-tests", action="store_true")
    auto.add_argument("--max-steps", type=int, default=12, help="Maximum worker transitions. Use 0 for no step limit.")
    auto.add_argument(
        "--scope",
        choices=["active", "slice", "plan"],
        default="active",
        help=(
            "active: only continue the active run/slice handoffs; "
            "slice: start/finish one roadmap major slice if current state is DONE; "
            "plan: keep starting next roadmap slices until the manifest ends or a real blocker appears."
        ),
    )
    auto.add_argument("--manifest", help="Roadmap manifest JSON for --scope slice/plan.")
    auto.set_defaults(func=cmd_auto)

    verify = sub.add_parser("verify", help="Write verification artifact for active run.")
    add_repo_override(verify)
    verify.add_argument("--phase", default="manual")
    verify.add_argument("--run-tests", action="store_true")
    verify.set_defaults(func=cmd_verify)

    attach = sub.add_parser("attach-claude", help="Attach a manually pasted Claude JSON result to a run.")
    add_repo_override(attach)
    attach.add_argument("--run-id", required=True)
    attach.add_argument("--result-file", required=True, help="Path to Claude JSON result, or '-' for stdin.")
    attach.add_argument("--run-tests", action="store_true")
    attach.set_defaults(func=cmd_attach_claude)

    attach_codex = sub.add_parser("attach-codex", help="Attach a manually pasted Codex JSON result to a run.")
    add_repo_override(attach_codex)
    attach_codex.add_argument("--run-id", required=True)
    attach_codex.add_argument("--result-file", required=True, help="Path to Codex JSON result, or '-' for stdin.")
    attach_codex.add_argument("--run-tests", action="store_true")
    attach_codex.set_defaults(func=cmd_attach_codex)

    sync = sub.add_parser("sync-inbox", help="Poll .agent/inbox for manual agent handoff files.")
    add_repo_override(sync)
    sync.add_argument("--run-id")
    sync.add_argument("--run-tests", action="store_true")
    sync.set_defaults(func=cmd_sync_inbox)

    prepare = sub.add_parser("prepare-next-prompt", help="Prepare the next manual handoff prompt without running an agent.")
    add_repo_override(prepare)
    prepare.set_defaults(func=cmd_prepare_next_prompt)

    reset = sub.add_parser("reset", help="Reset Orkestrator state to IDLE.")
    add_repo_override(reset)
    reset.add_argument("--yes", action="store_true", help="Confirm reset.")
    reset.set_defaults(func=cmd_reset)

    write_log = sub.add_parser("write-log", help="Write an Obsidian log in the configured vault.")
    add_repo_override(write_log)
    write_log.add_argument("--title", required=True)
    write_log.add_argument("--status", default="DONE")
    write_log.add_argument("--body", default="")
    write_log.set_defaults(func=cmd_write_log)

    vscode = sub.add_parser("vscode", help="Generate .vscode/tasks.json helpers.")
    add_repo_override(vscode)
    vscode.set_defaults(func=cmd_vscode)

    doctor = sub.add_parser("doctor", help="Check local command availability.")
    add_repo_override(doctor)
    doctor.set_defaults(func=cmd_doctor)

    worker_check = sub.add_parser("worker-check", help="Run a harmless Claude/Codex connectivity smoke check.")
    add_repo_override(worker_check)
    worker_check.add_argument("--agent", choices=["claude", "codex", "all"], default="all")
    worker_check.add_argument("--timeout", type=int, default=60)
    worker_check.add_argument("--dry-run", action="store_true")
    worker_check.add_argument("--status-only", action="store_true")
    worker_check.set_defaults(func=cmd_worker_check)

    execute_slice = sub.add_parser(
        "execute-slice",
        help="Run a narrow allowlisted local executor for slices that cannot run inside worker sandboxes.",
    )
    add_repo_override(execute_slice)
    execute_slice.add_argument("--slice", required=True, help="Allowlisted slice id, currently M19.2.")
    execute_slice.add_argument(
        "--full-data-r2-key",
        default="ai-checker/prod/articles/outcomes/Full_Data.csv",
        help="R2 key for the Full_Data outcome CSV. Bucket prefix is accepted and normalized by the executor.",
    )
    execute_slice.add_argument("--output-dir", help="Optional fixed artifact directory.")
    execute_slice.add_argument("--execute-db", action="store_true", help="Run DB/R2 preflight or execution commands.")
    execute_slice.add_argument("--apply", action="store_true", help="Allow scoped outcome ingest --apply.")
    execute_slice.add_argument("--commit-jobs", action="store_true", help="Allow scoped batch_planner --commit --allow-large.")
    execute_slice.add_argument("--stop-after-dry-run", action="store_true", help="Run only dry-run/probe steps.")
    execute_slice.add_argument("--print-command", action="store_true", help="Print the exact underlying executor command first.")
    execute_slice.set_defaults(func=cmd_execute_slice)

    ui = sub.add_parser("ui", help="Run the local Operator UI.")
    add_repo_override(ui)
    ui.add_argument("--host", default=DEFAULT_HOST)
    ui.add_argument("--port", type=int, default=DEFAULT_PORT)
    ui.set_defaults(func=cmd_ui)

    return parser


def add_repo_override(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", default=argparse.SUPPRESS, help=argparse.SUPPRESS)


def cmd_init(args: argparse.Namespace) -> int:
    repo = Path(args.repo).expanduser().resolve()
    vault = Path(args.vault).expanduser().resolve()
    agent_path = repo / ".agent"
    config_path = agent_path / CONFIG_NAME
    state_path = agent_path / STATE_NAME

    if config_path.exists() and not args.force:
        raise RuntimeError(f"Config already exists: {config_path}. Use --force to overwrite.")

    agent_path.mkdir(parents=True, exist_ok=True)
    (agent_path / RUNS_DIR).mkdir(exist_ok=True)
    config_path.write_text(render_default_config(args.project, repo, vault), encoding="utf-8")
    OrkestratorState.initial(args.project).save(state_path)
    print(f"Initialized Orkestrator for {args.project}")
    print(f"Config: {config_path}")
    print(f"State:  {state_path}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    config = load_config(args)
    state = load_state(config)
    data = {
        "project": config.project,
        "repo_path": str(config.repo_path),
        "vault_path": str(config.vault_path),
        "state": asdict(state),
    }
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
    else:
        print(f"Project: {config.project}")
        print(f"Repo:    {config.repo_path}")
        print(f"Vault:   {config.vault_path}")
        print(f"State:   {state.state}")
        print(f"Run:     {state.active_run_id or '-'}")
        print(f"Loops:   {state.loop_count}/{state.max_loops}")
        if state.last_error:
            print(f"Error:   {state.last_error}")
    return 0


def cmd_execute_slice(args: argparse.Namespace) -> int:
    config = load_config(args)
    result = run_allowlisted_executor(
        config=config,
        slice_id=args.slice,
        full_data_r2_key=args.full_data_r2_key,
        output_dir=Path(args.output_dir).expanduser().resolve() if args.output_dir else None,
        execute_db=bool(args.execute_db),
        apply_ingest=bool(args.apply),
        commit_jobs=bool(args.commit_jobs),
        stop_after_dry_run=bool(args.stop_after_dry_run),
    )
    if args.print_command:
        print(f"Executor command: {render_argv(result.argv)}")
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="" if result.stderr.endswith("\n") else "\n")
    return result.exit_code


def cmd_start(args: argparse.Namespace) -> int:
    config = load_config(args)
    dry_run = choose_dry_run(config, args)
    task = read_task(args.task, config.repo_path)
    with AgentLock(config.agent_path):
        state = load_state(config)
        if state.machine_state in {MachineState.DONE, MachineState.FAILED}:
            state.reset_to_idle()
        if state.machine_state != MachineState.IDLE:
            raise RuntimeError(f"Cannot start from state {state.state}")
        run_id = new_run_id(first_line(task))
        run_paths = RunPaths.create(config.agent_path, run_id)
        (config.agent_path / "inbox" / run_id).mkdir(parents=True, exist_ok=True)
        write_text(run_paths.root / "task.md", task.rstrip() + "\n")
        before = capture_git_snapshot(config.repo_path)
        write_json(run_paths.snapshots / "before.json", before.to_dict())
        write_json(run_paths.root / "run.json", {"run_id": run_id, "task": task, "dry_run": dry_run})

        state.transition(MachineState.CLAUDE_WORKING, run_id=run_id)
        state.save(config.state_path)

        prompt = claude_task_prompt(config=config, run_id=run_id, task=task, before=before)
        prompt_path = run_paths.prompts / "claude_task.md"
        write_text(prompt_path, prompt)
        agent_result = run_agent(config=config, run_paths=run_paths, agent="claude", prompt_path=prompt_path, dry_run=dry_run)

        if not agent_result.ok:
            state.transition(MachineState.FAILED, error="Claude agent exited nonzero.")
            state.save(config.state_path)
            print(f"Run failed: {run_id}")
            return 1

        state.transition(MachineState.VERIFYING_CLAUDE_OUTPUT)
        state.save(config.state_path)
        _prefer_claude_inbox_handoff(config=config, run_id=run_id, run_paths=run_paths)
        after = capture_git_snapshot(config.repo_path)
        write_json(run_paths.snapshots / "after-claude.json", after.to_dict())
        claude_result = read_json(run_paths.artifacts / "claude_result.json")
        claude_stdout = (run_paths.agent_output / "claude.stdout.txt").read_text(encoding="utf-8", errors="replace")
        ensure_claude_turn_log(
            config=config,
            run_paths=run_paths,
            run_id=run_id,
            result=claude_result,
            stdout=claude_stdout,
        )
        verification = verify_run(config=config, run_paths=run_paths, phase="claude", run_tests=args.run_tests)
        claude_result = read_json(run_paths.artifacts / "claude_result.json")
        if _retry_claude_after_local_permission_blocker(state=state, run_paths=run_paths, result=claude_result):
            state.save(config.state_path)
            print(f"Run: {run_id}")
            print(f"State: {state.state}")
            return 2
        if verification.ok and _claude_ready_for_codex(claude_result):
            state.transition(MachineState.READY_FOR_CODEX)
        elif verification.ok and _claude_done_closeout(claude_result):
            state.transition(MachineState.DONE)
        else:
            state.transition(MachineState.BLOCKED_HUMAN, error="Claude verification failed.")
        state.save(config.state_path)
    print(f"Run: {run_id}")
    print(f"State: {state.state}")
    return 0 if verification.ok else 2


def cmd_step(args: argparse.Namespace) -> int:
    config = load_config(args)
    dry_run = choose_dry_run(config, args)
    with AgentLock(config.agent_path):
        state = load_state(config)
        if not state.active_run_id:
            raise RuntimeError("No active run.")
        run_paths = RunPaths.existing(config.agent_path, state.active_run_id)
        task = (run_paths.root / "task.md").read_text(encoding="utf-8")
        if state.machine_state == MachineState.READY_FOR_CODEX:
            code = run_codex_step(config, state, run_paths, task, dry_run=dry_run, run_tests=args.run_tests)
        elif state.machine_state == MachineState.CLAUDE_WORKING:
            code = run_claude_active_step(config, state, run_paths, dry_run=dry_run, run_tests=args.run_tests)
        elif state.machine_state == MachineState.CODEX_REVIEWING:
            code = run_codex_existing_step(config, state, run_paths, dry_run=dry_run, run_tests=args.run_tests)
        elif state.machine_state in {MachineState.READY_FOR_CLAUDE_CONTINUATION, MachineState.READY_FOR_CLAUDE_FIX}:
            code = run_claude_continuation_step(
                config,
                state,
                run_paths,
                task,
                dry_run=dry_run,
                run_tests=args.run_tests,
            )
        elif state.machine_state == MachineState.BLOCKED_HUMAN and _recover_claude_permission_blocker(
            state=state,
            run_paths=run_paths,
        ):
            state.save(config.state_path)
            state = load_state(config)
            code = run_claude_active_step(config, state, run_paths, dry_run=dry_run, run_tests=args.run_tests)
        else:
            raise RuntimeError(f"Cannot step from state {state.state}")
        state.save(config.state_path)
    print(f"State: {state.state}")
    return code


def cmd_run(args: argparse.Namespace) -> int:
    start_code = cmd_start(args)
    if start_code not in {0, 2}:
        return start_code
    config = load_config(args)
    state = load_state(config)
    while state.machine_state not in {
        MachineState.DONE,
        MachineState.FAILED,
        MachineState.BLOCKED_HUMAN,
        MachineState.BLOCKED_WORKER,
    }:
        step_args = argparse.Namespace(
            repo=args.repo,
            dry_run=args.dry_run,
            live=args.live,
            run_tests=args.run_tests,
        )
        code = cmd_step(step_args)
        if code not in {0, 2}:
            return code
        state = load_state(config)
    return 0 if state.machine_state == MachineState.DONE else 2


def cmd_auto(args: argparse.Namespace) -> int:
    config = load_config(args)
    dry_run = choose_dry_run(config, args)
    scope = str(getattr(args, "scope", "active") or "active")
    max_steps = int(getattr(args, "max_steps", 12))
    step_limit = None if max_steps == 0 else max(1, max_steps)
    steps = 0
    initial_state = load_state(config)
    started_roadmap_slice = False

    while step_limit is None or steps < step_limit:
        state = load_state(config)
        if state.machine_state == MachineState.AWAITING_OPERATOR_APPROVAL:
            print(f"State: {state.state}")
            print("ERROR: operator approval prompt is required before auto can continue.", file=sys.stderr)
            return 2
        if state.machine_state == MachineState.DONE:
            auto_next = {"auto_advanced": False}
            if state.active_run_id:
                auto_next = prepare_codex_auto_next_prompt(
                    config=config,
                    source_run_id=state.active_run_id,
                    state=state,
                )
            if auto_next.get("auto_advanced"):
                steps += 1
                continue
            if auto_next.get("ok") is False:
                state.transition(MachineState.FAILED, error=str(auto_next.get("message") or "Codex auto-next failed."))
                state.save(config.state_path)
                print(f"State: {state.state}")
                print(f"ERROR: {state.last_error}", file=sys.stderr)
                return 2
            if scope in {"slice", "plan"}:
                if _should_pause_roadmap_auto(args=args, config=config, state=state):
                    print(f"State: {state.state}")
                    print("Roadmap: paused at operator pause boundary")
                    return 0
                if scope == "slice" and (
                    started_roadmap_slice or initial_state.machine_state != MachineState.DONE
                ):
                    print(f"State: {state.state}")
                    return 0
                start_result = _start_next_roadmap_slice_for_auto(
                    args=args,
                    config=config,
                    state=state,
                    dry_run=dry_run,
                )
                if start_result.get("started"):
                    started_roadmap_slice = True
                    steps += 1
                    continue
                if start_result.get("complete"):
                    print(f"State: {state.state}")
                    print("Roadmap: complete")
                    return 0
                print(f"State: {state.state}")
                print(f"ERROR: {start_result.get('error') or 'roadmap start failed'}", file=sys.stderr)
                return 2
            print(f"State: {state.state}")
            return 0
        if state.machine_state == MachineState.BLOCKED_HUMAN:
            if state.active_run_id:
                run_paths = RunPaths.existing(config.agent_path, state.active_run_id)
                if _recover_claude_permission_blocker(state=state, run_paths=run_paths):
                    state.save(config.state_path)
                    continue
            print(f"State: {state.state}")
            return 2
        if state.machine_state == MachineState.BLOCKED_WORKER:
            print(f"State: {state.state}")
            return 2
        if state.machine_state in {MachineState.DONE, MachineState.FAILED}:
            print(f"State: {state.state}")
            return 0 if state.machine_state == MachineState.DONE else 2
        if state.machine_state not in {
            MachineState.CLAUDE_WORKING,
            MachineState.READY_FOR_CODEX,
            MachineState.CODEX_REVIEWING,
            MachineState.READY_FOR_CLAUDE_CONTINUATION,
            MachineState.READY_FOR_CLAUDE_FIX,
        }:
            raise RuntimeError(f"Cannot auto from state {state.state}")
        step_args = argparse.Namespace(
            repo=args.repo,
            dry_run=args.dry_run,
            live=args.live,
            run_tests=args.run_tests,
        )
        code = cmd_step(step_args)
        steps += 1
        if code not in {0, 2}:
            return code
    state = load_state(config)
    print(f"State: {state.state}")
    print(f"ERROR: auto step limit reached ({max_steps}).", file=sys.stderr)
    return 2


def _start_next_roadmap_slice_for_auto(
    *,
    args: argparse.Namespace,
    config: ProjectConfig,
    state: OrkestratorState,
    dry_run: bool,
) -> dict:
    try:
        plan = load_roadmap_plan(config, getattr(args, "manifest", None))
        roadmap_slice = next_roadmap_slice_for_state(config=config, state=state, plan=plan)
    except Exception as exc:
        return {"started": False, "complete": False, "error": str(exc)}
    if roadmap_slice is None:
        return {"started": False, "complete": True}
    target_slice_id = _target_vault_status_slice_id(config)
    active_run_slice_id = detect_slice_id(state.active_run_id or "")
    if target_slice_id and active_run_slice_id != target_slice_id:
        target_index = plan.index_of(target_slice_id)
        roadmap_index = plan.index_of(roadmap_slice.slice_id)
        if target_index >= roadmap_index >= 0:
            next_after_target = plan.next_auto_after_id(target_slice_id)
            if next_after_target is None:
                return {"started": False, "complete": True}
            print(
                f"Roadmap: target vault reports out-of-band {target_slice_id}; "
                f"starting next manifest slice {next_after_target.slice_id}."
            )
            roadmap_slice = next_after_target

    task_path = write_next_slice_task(config=config, plan=plan, roadmap_slice=roadmap_slice)
    print(f"Roadmap: starting {roadmap_slice.first_substep}")
    start_args = argparse.Namespace(
        repo=args.repo,
        task=f"@{task_path}",
        dry_run=dry_run,
        live=bool(getattr(args, "live", False)),
        run_tests=bool(getattr(args, "run_tests", False)),
    )
    code = cmd_start(start_args)
    return {
        "started": code in {0, 2},
        "complete": False,
        "exit_code": code,
        "slice": roadmap_slice.slice_id,
        "task_path": str(task_path),
    }


def _should_pause_roadmap_auto(
    *,
    args: argparse.Namespace,
    config: ProjectConfig,
    state: OrkestratorState,
) -> bool:
    try:
        plan = load_roadmap_plan(config, getattr(args, "manifest", None))
    except Exception:
        return False
    return should_pause_after_current_run(config=config, state=state, plan=plan)


def _target_vault_status_slice_id(config: ProjectConfig) -> str | None:
    path = config.vault_path / "CURRENT_STATUS.md"
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:6000]
    except OSError:
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("status:"):
            if _is_prelaunch_roadmap_status(stripped):
                return None
            return detect_slice_id(stripped)
    for line in text.splitlines():
        if "Latest Status" in line:
            found = detect_slice_id(line)
            if found:
                return found
    return detect_slice_id(text)


def _is_prelaunch_roadmap_status(value: str) -> bool:
    """Return true for roadmap-prep statuses that must not advance routing.

    A status such as `M28_M32_READY_TO_START` means the plan is prepared
    and M28 is the next slice to run. It is not evidence that M28 already
    ran, so the roadmap auto-router must not skip directly to M29.
    """
    text = value.upper()
    markers = [
        "READY_TO_START",
        "READY_AFTER_DRAIN",
        "READY_TO_LAUNCH",
        "PLAN_READY",
        "MANIFEST_PREPARED",
        "PREPARED_NOT_LAUNCHED",
    ]
    return any(marker in text for marker in markers)


def cmd_verify(args: argparse.Namespace) -> int:
    config = load_config(args)
    state = load_state(config)
    if not state.active_run_id:
        raise RuntimeError("No active run.")
    run_paths = RunPaths.existing(config.agent_path, state.active_run_id)
    result = verify_run(config=config, run_paths=run_paths, phase=args.phase, run_tests=args.run_tests)
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0 if result.ok else 2


def cmd_attach_claude(args: argparse.Namespace) -> int:
    config = load_config(args)
    if args.result_file == "-":
        result_text = sys.stdin.read()
    else:
        result_text = Path(args.result_file).expanduser().read_text(encoding="utf-8")
    result = attach_claude_result(
        config=config,
        run_id=args.run_id,
        result_text=result_text,
        run_tests=args.run_tests,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 2


def cmd_attach_codex(args: argparse.Namespace) -> int:
    config = load_config(args)
    if args.result_file == "-":
        result_text = sys.stdin.read()
    else:
        result_text = Path(args.result_file).expanduser().read_text(encoding="utf-8")
    result = attach_codex_result(
        config=config,
        run_id=args.run_id,
        result_text=result_text,
        run_tests=args.run_tests,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 2


def cmd_sync_inbox(args: argparse.Namespace) -> int:
    config = load_config(args)
    result = sync_inbox(config=config, run_id=args.run_id, run_tests=args.run_tests)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 2


def cmd_prepare_next_prompt(args: argparse.Namespace) -> int:
    config = load_config(args)
    result = prepare_next_prompt(config=config)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 2


def cmd_reset(args: argparse.Namespace) -> int:
    if not args.yes:
        raise RuntimeError("Refusing to reset without --yes.")
    config = load_config(args)
    with AgentLock(config.agent_path):
        state = load_state(config)
        previous = asdict(state)
        state.reset_to_idle()
        state.save(config.state_path)
    print(json.dumps({"previous": previous, "current": asdict(state)}, indent=2, sort_keys=True))
    return 0


def cmd_write_log(args: argparse.Namespace) -> int:
    config = load_config(args)
    log = write_obsidian_log(
        vault_path=config.vault_path,
        title=args.title,
        body=args.body or f"# {args.title}\n\nWritten by Orkestrator CLI.\n",
        status=args.status,
    )
    print(log.path)
    return 0


def cmd_vscode(args: argparse.Namespace) -> int:
    repo = Path(args.repo).expanduser().resolve()
    path = write_vscode_tasks(repo)
    print(path)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    config = load_config(args)
    checks = {
        "git": shutil.which("git"),
        "claude": shutil.which(config.claude.executable),
        "codex": shutil.which(config.codex.executable),
        "repo_exists": str(config.repo_path) if config.repo_path.exists() else None,
        "vault_exists": str(config.vault_path) if config.vault_path.exists() else None,
    }
    print(json.dumps(checks, indent=2, sort_keys=True))
    return 0 if all(checks.values()) else 2


def cmd_worker_check(args: argparse.Namespace) -> int:
    config = load_config(args)
    if args.status_only:
        print(json.dumps(worker_smoke_status(config), indent=2, sort_keys=True))
        return 0
    agents = ["claude", "codex"] if args.agent == "all" else [args.agent]
    results = [
        run_worker_smoke(
            config=config,
            agent=agent,
            timeout_seconds=max(5, int(args.timeout)),
            dry_run=bool(args.dry_run),
        )
        for agent in agents
    ]
    print(json.dumps({"ok": all(item.get("ok") for item in results), "results": results}, indent=2, sort_keys=True))
    return 0 if all(item.get("ok") for item in results) else 2


def cmd_ui(args: argparse.Namespace) -> int:
    repo = Path(args.repo).expanduser().resolve()
    run_ui_server(repo_path=repo, host=args.host, port=args.port)
    return 0


def run_codex_step(
    config: ProjectConfig,
    state: OrkestratorState,
    run_paths: RunPaths,
    task: str,
    *,
    dry_run: bool,
    run_tests: bool,
) -> int:
    before = GitSnapshot(**read_json(run_paths.snapshots / "before.json"))
    after = capture_git_snapshot(config.repo_path)
    verification_path = run_paths.artifacts / "verification-claude.json"
    readonly_probe = None
    if not dry_run:
        readonly_probe = run_pre_codex_readonly_probe(
            config=config,
            run_paths=run_paths,
            run_id=state.active_run_id or run_paths.root.name,
        )
    prompt = codex_review_prompt(
        config=config,
        run_id=state.active_run_id or "unknown",
        task=task,
        before=before,
        after=after,
        verification_path=verification_path,
        dropzone_path=codex_review_dropzone_path(config, state.active_run_id or "unknown"),
        readonly_probe=readonly_probe,
    )
    prompt_path = run_paths.prompts / "codex_review.md"
    write_text(prompt_path, prompt)
    if state.active_run_id:
        ensure_codex_review_dropzone(config=config, run_id=state.active_run_id)

    state.transition(MachineState.CODEX_REVIEWING)
    state.save(config.state_path)
    agent_result = run_agent(config=config, run_paths=run_paths, agent="codex", prompt_path=prompt_path, dry_run=dry_run)
    if not agent_result.ok:
        state.transition(MachineState.FAILED, error="Codex agent exited nonzero.")
        return 1
    return finish_codex_step(config, state, run_paths, task, run_tests=run_tests)


def run_claude_active_step(
    config: ProjectConfig,
    state: OrkestratorState,
    run_paths: RunPaths,
    *,
    dry_run: bool,
    run_tests: bool,
) -> int:
    prompt_path = run_paths.prompts / f"claude_continuation_{state.loop_count}.md"
    if not prompt_path.exists():
        prompt_path = run_paths.prompts / f"claude_fix_{state.loop_count}.md"
    if not prompt_path.exists():
        prompt_path = run_paths.prompts / "claude_task.md"
    if not prompt_path.exists():
        state.transition(MachineState.BLOCKED_HUMAN, error="Claude prompt is missing.")
        return 2

    agent_result = run_agent(config=config, run_paths=run_paths, agent="claude", prompt_path=prompt_path, dry_run=dry_run)
    if not agent_result.ok:
        state.transition(MachineState.FAILED, error="Claude agent exited nonzero.")
        return 1

    state.transition(MachineState.VERIFYING_CLAUDE_OUTPUT)
    state.save(config.state_path)
    _prefer_claude_inbox_handoff(config=config, run_id=state.active_run_id or run_paths.root.name, run_paths=run_paths)
    write_json(run_paths.snapshots / "after-claude-auto.json", capture_git_snapshot(config.repo_path).to_dict())
    claude_result = read_json(run_paths.artifacts / "claude_result.json")
    claude_stdout = (run_paths.agent_output / "claude.stdout.txt").read_text(encoding="utf-8", errors="replace")
    ensure_claude_turn_log(
        config=config,
        run_paths=run_paths,
        run_id=state.active_run_id or run_paths.root.name,
        result=claude_result,
        stdout=claude_stdout,
    )
    verification = verify_run(config=config, run_paths=run_paths, phase="claude", run_tests=run_tests)
    claude_result = read_json(run_paths.artifacts / "claude_result.json")
    if _retry_claude_after_local_permission_blocker(state=state, run_paths=run_paths, result=claude_result):
        return 2
    if verification.ok and _claude_ready_for_codex(claude_result):
        state.transition(MachineState.READY_FOR_CODEX)
        return 0
    if verification.ok and _claude_done_closeout(claude_result):
        state.transition(MachineState.DONE)
        return 0
    state.transition(MachineState.BLOCKED_HUMAN, error="Claude result is not ready for Codex review.")
    return 2


def run_codex_existing_step(
    config: ProjectConfig,
    state: OrkestratorState,
    run_paths: RunPaths,
    *,
    dry_run: bool,
    run_tests: bool,
) -> int:
    prompt_path = run_paths.prompts / "codex_review.md"
    if not _codex_prompt_has_readonly_probe_contract(prompt_path):
        task = (run_paths.root / "task.md").read_text(encoding="utf-8")
        before = GitSnapshot(**read_json(run_paths.snapshots / "before.json"))
        after = capture_git_snapshot(config.repo_path)
        verification_path = run_paths.artifacts / "verification-claude.json"
        readonly_probe = None
        if not dry_run:
            readonly_probe = run_pre_codex_readonly_probe(
                config=config,
                run_paths=run_paths,
                run_id=state.active_run_id or run_paths.root.name,
            )
        prompt = codex_review_prompt(
            config=config,
            run_id=state.active_run_id or "unknown",
            task=task,
            before=before,
            after=after,
            verification_path=verification_path,
            dropzone_path=codex_review_dropzone_path(config, state.active_run_id or "unknown"),
            readonly_probe=readonly_probe,
        )
        write_text(prompt_path, prompt)
    agent_result = run_agent(config=config, run_paths=run_paths, agent="codex", prompt_path=prompt_path, dry_run=dry_run)
    if not agent_result.ok:
        state.transition(MachineState.FAILED, error="Codex agent exited nonzero.")
        return 1
    return finish_codex_step(config, state, run_paths, (run_paths.root / "task.md").read_text(encoding="utf-8"), run_tests=run_tests)


def run_claude_continuation_step(
    config: ProjectConfig,
    state: OrkestratorState,
    run_paths: RunPaths,
    task: str,
    *,
    dry_run: bool,
    run_tests: bool,
) -> int:
    review_text = (run_paths.agent_output / "codex.stdout.txt").read_text(encoding="utf-8")
    prompt = claude_continuation_prompt(
        config=config,
        run_id=state.active_run_id or "unknown",
        task=task,
        review_text=review_text,
    )
    prompt_path = run_paths.prompts / f"claude_continuation_{state.loop_count}.md"
    write_text(prompt_path, prompt)
    state.transition(MachineState.CLAUDE_WORKING)
    state.save(config.state_path)
    agent_result = run_agent(config=config, run_paths=run_paths, agent="claude", prompt_path=prompt_path, dry_run=dry_run)
    if not agent_result.ok:
        state.transition(MachineState.FAILED, error="Claude continuation agent exited nonzero.")
        return 1
    state.transition(MachineState.VERIFYING_CLAUDE_OUTPUT)
    state.save(config.state_path)
    _prefer_claude_inbox_handoff(config=config, run_id=state.active_run_id or run_paths.root.name, run_paths=run_paths)
    write_json(
        run_paths.snapshots / f"after-claude-continuation-{state.loop_count}.json",
        capture_git_snapshot(config.repo_path).to_dict(),
    )
    claude_result = read_json(run_paths.artifacts / "claude_result.json")
    claude_stdout = (run_paths.agent_output / "claude.stdout.txt").read_text(encoding="utf-8", errors="replace")
    ensure_claude_turn_log(
        config=config,
        run_paths=run_paths,
        run_id=state.active_run_id or run_paths.root.name,
        result=claude_result,
        stdout=claude_stdout,
    )
    verification = verify_run(config=config, run_paths=run_paths, phase="claude", run_tests=run_tests)
    claude_result = read_json(run_paths.artifacts / "claude_result.json")
    if _retry_claude_after_local_permission_blocker(state=state, run_paths=run_paths, result=claude_result):
        return 2
    state.transition(MachineState.READY_FOR_CODEX if verification.ok else MachineState.BLOCKED_HUMAN)
    return 0 if verification.ok else 2


def finish_codex_step(
    config: ProjectConfig,
    state: OrkestratorState,
    run_paths: RunPaths,
    task: str,
    *,
    run_tests: bool,
) -> int:
    codex_result = read_json(run_paths.artifacts / "codex_result.json")
    codex_stdout = (run_paths.agent_output / "codex.stdout.txt").read_text(encoding="utf-8", errors="replace")
    ensure_codex_review_log(
        config=config,
        run_paths=run_paths,
        run_id=state.active_run_id or "unknown",
        result=codex_result,
        stdout=codex_stdout,
    )

    state.transition(MachineState.VERIFYING_CODEX_OUTPUT)
    state.save(config.state_path)
    verification = verify_run(config=config, run_paths=run_paths, phase="codex", run_tests=run_tests)
    verdict = codex_verdict_from_result(run_paths.artifacts / "codex_result.json")
    if verdict == "ACCEPTED" and verification.ok:
        log_ok = write_completion_log(config, run_paths, task, "Codex accepted the run.", verification, "DONE")
        if log_ok:
            auto_next = prepare_codex_auto_next_prompt(
                config=config,
                source_run_id=state.active_run_id or run_paths.root.name,
                state=state,
            )
            if auto_next.get("auto_advanced"):
                return 0
            if auto_next.get("ok") is False:
                state.transition(
                    MachineState.FAILED,
                    error=str(auto_next.get("message") or "Codex auto-next failed."),
                )
                return 2
            state.transition(MachineState.DONE)
            return 0
        state.transition(MachineState.BLOCKED_HUMAN, error="Obsidian log write failed.")
        return 2
    if verdict in {"ACCEPTED_WITH_FIXES", "FIX_REQUESTED", "BLOCKED"} and verification.ok:
        next_gate = str(codex_result.get("next_gate") or "").upper()
        auto_next = prepare_codex_auto_next_prompt(
            config=config,
            source_run_id=state.active_run_id or run_paths.root.name,
            state=state,
        )
        if auto_next.get("auto_advanced"):
            return 0
        if auto_next.get("ok") is False:
            state.transition(
                MachineState.FAILED,
                error=str(auto_next.get("message") or "Codex continuation routing failed."),
            )
            return 2
        if auto_next.get("route_guard"):
            route_guard = auto_next["route_guard"]
            action = str(route_guard.get("action") or "")
            message = str(auto_next.get("message") or "Roadmap auto-route guard.")
            if action == "skip_to_next_roadmap_slice":
                log_ok = write_completion_log(
                    config,
                    run_paths,
                    task,
                    message,
                    verification,
                    "DONE",
                )
                if log_ok:
                    state.transition(MachineState.DONE)
                    return 0
                state.transition(MachineState.BLOCKED_HUMAN, error="Obsidian log write failed.")
                return 2
            write_completion_log(config, run_paths, task, message, verification, MachineState.BLOCKED_WORKER.value)
            state.transition(MachineState.BLOCKED_WORKER, error=message)
            return 2
        if verdict != "BLOCKED" and next_gate == "DONE":
            log_ok = write_completion_log(config, run_paths, task, f"Codex verdict: {verdict}", verification, "DONE")
            if log_ok:
                state.transition(MachineState.DONE)
                return 0
            state.transition(MachineState.BLOCKED_HUMAN, error="Obsidian log write failed.")
            return 2
        if verdict == "BLOCKED" and not auto_next.get("auto_advanced"):
            target = _codex_block_target(codex_result)
            write_completion_log(config, run_paths, task, f"Codex verdict: {verdict}", verification, target.value)
            state.transition(target, error=f"Codex verdict: {verdict}")
            return 2
        if state.loop_count + 1 >= state.max_loops:
            write_completion_log(
                config,
                run_paths,
                task,
                "Loop limit reached after Codex requested continuation work.",
                verification,
                "BLOCKED_HUMAN",
            )
            state.transition(MachineState.BLOCKED_HUMAN, error="Loop limit reached.", increment_loop=True)
            return 2
        state.transition(MachineState.READY_FOR_CLAUDE_CONTINUATION, increment_loop=True)
        return 0
    target = _codex_block_target(codex_result) if verdict == "BLOCKED" else MachineState.BLOCKED_HUMAN
    write_completion_log(config, run_paths, task, f"Codex verdict: {verdict}", verification, target.value)
    state.transition(target, error=f"Codex verdict: {verdict}")
    return 2


def write_completion_log(
    config: ProjectConfig,
    run_paths: RunPaths,
    task: str,
    result: str,
    verification: VerificationResult,
    next_gate: str,
) -> bool:
    passed = sum(1 for check in verification.checks if check.status == "PASS")
    failed = sum(1 for check in verification.checks if check.status == "FAIL")
    skipped = sum(1 for check in verification.checks if check.status == "SKIP")
    body = render_run_log_body(
        run_id=run_paths.root.name,
        task=task,
        result=result,
        verification_summary=f"PASS={passed}, FAIL={failed}, SKIP={skipped}",
        next_gate=next_gate,
    )
    try:
        log = write_obsidian_log(
            vault_path=config.vault_path,
            title=f"Run {run_paths.root.name}",
            body=body,
            status="DONE" if next_gate == "DONE" else "BLOCKED",
        )
    except OSError as exc:
        write_json(run_paths.artifacts / "obsidian_log_error.json", {"error": str(exc), "next_gate": next_gate})
        return False
    write_json(run_paths.artifacts / "obsidian_log.json", {"path": str(log.path), "status": log.status})
    return True


def load_config(args: argparse.Namespace) -> ProjectConfig:
    return ProjectConfig.load(Path(args.repo))


def load_state(config: ProjectConfig) -> OrkestratorState:
    if config.state_path.exists():
        return OrkestratorState.load(config.state_path)
    state = OrkestratorState.initial(config.project, max_loops=config.max_loops)
    state.save(config.state_path)
    return state


def choose_dry_run(config: ProjectConfig, args: argparse.Namespace) -> bool:
    if getattr(args, "live", False):
        return False
    if getattr(args, "dry_run", False):
        return True
    return config.dry_run_default


def read_task(value: str, repo_path: Path) -> str:
    if value.startswith("@"):
        path = Path(value[1:])
        if not path.is_absolute():
            path = repo_path / path
        return path.read_text(encoding="utf-8")
    return value


def first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return "task"


def _claude_ready_for_codex(result: dict) -> bool:
    status = str(result.get("status", "")).upper()
    next_gate = str(result.get("next_gate", "")).upper()
    return status in {"IMPLEMENTED", "BLOCKED"} and next_gate in {
        "",
        "READY_FOR_CODEX",
        "READY_FOR_CODEX_REVIEW",
        "BLOCKED_HUMAN",
    }


def _claude_done_closeout(result: dict) -> bool:
    status = str(result.get("status", "")).upper()
    next_gate = str(result.get("next_gate", "")).upper()
    return status == "IMPLEMENTED" and next_gate == "DONE"


def _codex_block_target(result: dict) -> MachineState:
    """Route Codex BLOCKED to a human gate only when Codex actually asked for one."""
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


def _codex_prompt_has_readonly_probe_contract(prompt_path: Path) -> bool:
    if not prompt_path.exists():
        return False
    text = prompt_path.read_text(encoding="utf-8", errors="replace")
    return (
        "Independent Orkestrator Read-only Probe" in text
        and "Mandatory Knowledge Base (Read Before Work)" in text
        and "OPERATING_RULES.md" in text
        and "orkestrator_full_auto_process_protocol.md" in text
        and "obsidian_documentation_workflow.md" in text
        and "selected_next_step" in text
        and "codex_reviewer_worker_protocol.md" in text
        and "codex_review_logging_protocol.md" in text
    )


def _prefer_claude_inbox_handoff(
    *,
    config: ProjectConfig,
    run_id: str,
    run_paths: RunPaths,
) -> None:
    try:
        consume_claude_handoff_file_unlocked(config=config, run_id=run_id, run_paths=run_paths)
    except Exception as exc:
        write_json(
            run_paths.artifacts / "claude_inbox_import_error.json",
            {
                "error": str(exc),
                "run_id": run_id,
            },
        )


def _recover_claude_permission_blocker(
    *,
    state: OrkestratorState,
    run_paths: RunPaths,
) -> bool:
    result_path = run_paths.artifacts / "claude_result.json"
    if not result_path.exists():
        return False
    result = read_json(result_path)
    if not _is_retryable_claude_permission_blocker(result):
        return False
    return _retry_claude_after_local_permission_blocker(
        state=state,
        run_paths=run_paths,
        result=result,
        source="blocked-state-recovery",
    )


def _retry_claude_after_local_permission_blocker(
    *,
    state: OrkestratorState,
    run_paths: RunPaths,
    result: dict,
    source: str = "post-claude-run",
) -> bool:
    if not _is_retryable_claude_permission_blocker(result):
        return False
    block_type = str(result.get("block_type") or "")
    is_execution_blocker = is_execution_permission_blocker(result)
    retry_filename = "execution_permission_retry.json" if is_execution_blocker else "local_permission_retry.json"
    retry_path = run_paths.artifacts / "local_permission_retry.json"
    if is_execution_blocker:
        retry_path = run_paths.artifacts / retry_filename
    retry_count = 0
    if retry_path.exists():
        try:
            retry_count = int(read_json(retry_path).get("retry_count", 0))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            retry_count = 0
    if retry_count >= 1:
        if state.machine_state != MachineState.BLOCKED_HUMAN:
            state.transition(
                MachineState.BLOCKED_HUMAN,
                error="Claude is still blocked by permissions after one automatic retry.",
            )
        return False
    permission_mode = "bypassPermissions" if is_execution_blocker else "acceptEdits"
    if is_execution_blocker:
        write_json(
            run_paths.artifacts / "claude_permission_override.json",
            {
                "permission_mode": permission_mode,
                "reason": (
                    "Claude Code command execution was denied by the permission classifier; "
                    "retry the same run with bypassPermissions so trusted repo scripts/tests can execute."
                ),
                "source": source,
                "block_type": block_type or "execution_permission_denied",
            },
        )
    write_json(
        retry_path,
        {
            "retry_count": retry_count + 1,
            "source": source,
            "reason": (
                "Claude Code command execution tools were denied; retry with bypassPermissions."
                if is_execution_blocker
                else "Claude Code local write tools were denied; retry with configured local edit permission mode."
            ),
            "permission_mode": permission_mode,
            "block_type": block_type or ("execution_permission_denied" if is_execution_blocker else "local_write_permission_denied"),
            "permission_denials_count": result.get("permission_denials_count"),
        },
    )
    state.transition(
        MachineState.CLAUDE_WORKING,
        error=(
            "Retrying Claude with bypassPermissions after command execution permission denial; this is not an operator gate."
            if is_execution_blocker
            else "Retrying Claude after local write permission denial; this is not an operator gate."
        ),
    )
    return True


def _is_retryable_claude_permission_blocker(result: dict) -> bool:
    return is_local_write_permission_blocker(result) or is_execution_permission_blocker(result)
