from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

from .agents import extract_nested_operator_report, is_local_write_permission_blocker
from .artifacts import read_json, write_json
from .config import ProjectConfig
from .constants import RUNS_DIR
from .decisions import codex_auto_next_option, decision_gate_for_run, prepare_decision_prompt
from .diagnostics import run_worker_smoke, worker_smoke_status
from .git_tools import capture_git_snapshot
from .handoff import prepare_next_prompt
from .inbox import ensure_operator_approval_prompt, inbox_status, sync_inbox
from .manual import attach_claude_result, attach_codex_result
from .processes import cli_env
from .review_dropzone import codex_review_http_endpoint
from .roadmap import (
    current_roadmap_slice,
    detect_slice_id,
    load_roadmap_plan,
    next_roadmap_slice_for_state,
)
from .state import OrkestratorState


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
POLL_INTERVAL_SECONDS = 7
HEARTBEAT_QUIET_SECONDS = 20
HEARTBEAT_STALE_SECONDS = 60


def run_ui_server(*, repo_path: Path, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    default_repo = repo_path.expanduser().resolve()

    class Handler(OrkestratorUIHandler):
        configured_default_repo = default_repo

    server = ThreadingHTTPServer((host, port), Handler)
    stop_polling = threading.Event()
    poller = threading.Thread(
        target=poll_inbox_loop,
        args=(default_repo, stop_polling),
        name="orkestrator-inbox-poller",
        daemon=True,
    )
    poller.start()
    print(f"Orkestrator UI: http://{host}:{port}/?repo={default_repo}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Orkestrator UI.")
    finally:
        stop_polling.set()
        server.server_close()


def poll_inbox_loop(repo_path: Path, stop_polling: threading.Event) -> None:
    while not stop_polling.wait(POLL_INTERVAL_SECONDS):
        try:
            config = ProjectConfig.load(repo_path)
            result = sync_inbox(config=config)
        except Exception as exc:  # pragma: no cover - defensive local server loop
            print(f"[inbox] poll failed: {exc}")
            continue
        if result.get("processed"):
            agents = ", ".join(item.get("agent", "?") for item in result["processed"])
            print(f"[inbox] processed: {agents}")


class OrkestratorUIHandler(BaseHTTPRequestHandler):
    configured_default_repo: Path = Path(".")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self.respond_html(INDEX_HTML)
            return
        if parsed.path == "/api/status":
            self.respond_json(api_status(self.repo_from_query(parsed.query)))
            return
        if parsed.path == "/api/runs":
            self.respond_json(api_runs(self.repo_from_query(parsed.query)))
            return
        if parsed.path == "/api/run":
            qs = parse_qs(parsed.query)
            self.respond_json(api_run(self.repo_from_query(parsed.query), first(qs.get("run_id"))))
            return
        if parsed.path == "/api/file":
            qs = parse_qs(parsed.query)
            self.respond_json(api_file(self.repo_from_query(parsed.query), first(qs.get("path"))))
            return
        self.respond_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        if parsed.path == "/api/handoff/codex":
            qs = parse_qs(parsed.query)
            repo = self.repo_from_query(parsed.query)
            self.respond_json(api_codex_handoff(repo, first(qs.get("run_id")), raw))
            return
        if parsed.path != "/api/action":
            self.respond_json({"error": "not found"}, status=404)
            return
        try:
            payload = json.loads(raw or "{}")
        except json.JSONDecodeError:
            self.respond_json({"error": "invalid json"}, status=400)
            return
        repo = Path(payload.get("repo") or str(self.configured_default_repo)).expanduser().resolve()
        self.respond_json(api_action(repo, payload))

    def repo_from_query(self, query: str) -> Path:
        qs = parse_qs(query)
        return Path(first(qs.get("repo")) or str(self.configured_default_repo)).expanduser().resolve()

    def respond_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def respond_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:
        print(f"[ui] {self.address_string()} - {fmt % args}")


def api_status(repo_path: Path) -> dict:
    config = ProjectConfig.load(repo_path)
    state = load_state(config)
    git = capture_git_snapshot(config.repo_path)
    active_run = state.active_run_id
    active_root = config.agent_path / RUNS_DIR / active_run if active_run else None
    return {
        "project": config.project,
        "repo_path": str(config.repo_path),
        "vault_path": str(config.vault_path),
        "agent_path": str(config.agent_path),
        "state": asdict(state),
        "git": git.to_dict(),
        "active_run": active_run,
        "activity": agent_activity(active_root) if active_root is not None else {},
        "worker_smoke": worker_smoke_status(config),
        "auto_runner": auto_runner_status(config),
        "roadmap": roadmap_status(config, state),
        "inbox": inbox_status(config, state),
        "operator_markdown": build_operator_markdown(config, state),
    }


def api_runs(repo_path: Path) -> dict:
    config = ProjectConfig.load(repo_path)
    state = load_state(config)
    runs_dir = config.agent_path / RUNS_DIR
    items = []
    if runs_dir.exists():
        roots = sorted([p for p in runs_dir.iterdir() if p.is_dir()], reverse=True)
        if state.active_run_id:
            roots = [p for p in roots if p.name == state.active_run_id] + [
                p for p in roots if p.name != state.active_run_id
            ]
        for root in roots:
            run_json = root / "run.json"
            task_path = root / "task.md"
            run_data = read_json(run_json) if run_json.exists() else {}
            files = list_run_files(root)
            task_title_full = first_nonempty_line(task_path) if task_path.exists() else root.name
            items.append(
                {
                    "run_id": root.name,
                    "active": root.name == state.active_run_id,
                    "task_title": compact_run_title(task_title_full),
                    "task_title_full": task_title_full,
                    "dry_run": run_data.get("dry_run"),
                    "file_count": len(files),
                    "files": files,
                }
            )
    return {"runs": items}


def api_run(repo_path: Path, run_id: str | None) -> dict:
    config = ProjectConfig.load(repo_path)
    state = load_state(config)
    if not run_id:
        run_id = state.active_run_id
    if not run_id:
        return {"run": None}
    root = safe_child(config.agent_path / RUNS_DIR, run_id)
    if not root.exists() or not root.is_dir():
        return {"error": f"run not found: {run_id}"}
    files = list_run_files(root)
    previews = {}
    for rel in files:
        if rel.endswith((".md", ".txt", ".json")) and len(previews) < 8:
            path = root / rel
            previews[rel] = read_preview(path)
    prompt_root = root
    prompt_run_id = run_id
    if state.active_run_id and state.active_run_id != run_id:
        active_root = config.agent_path / RUNS_DIR / state.active_run_id
        if active_root.exists() and active_root.is_dir():
            prompt_root = active_root
            prompt_run_id = state.active_run_id
    return {
        "run_id": run_id,
        "active_run_id": state.active_run_id,
        "viewing_active_run": state.active_run_id == run_id,
        "root": str(root),
        "files": files,
        "previews": previews,
        "human_summary": build_human_summary(root, config, state, run_id),
        "activity": agent_activity(root),
        "current_prompt": current_prompt_info(prompt_root, config, state, prompt_run_id),
        "decision_gate": decision_gate_for_run(config, state, run_id),
    }


def api_file(repo_path: Path, rel_path: str | None) -> dict:
    if not rel_path:
        return {"error": "missing path"}
    config = ProjectConfig.load(repo_path)
    allowed_roots = [config.agent_path, config.vault_path]
    path = Path(rel_path)
    if not path.is_absolute():
        path = config.agent_path / rel_path
    path = path.expanduser().resolve()
    if not any(is_relative_to(path, root.resolve()) for root in allowed_roots):
        return {"error": "path outside allowed Orkestrator roots", "path": str(path)}
    if not path.exists() or not path.is_file():
        return {"error": "file not found", "path": str(path)}
    return {"path": str(path), "content": path.read_text(encoding="utf-8", errors="replace")}


def api_codex_handoff(repo_path: Path, run_id: str | None, result_text: str) -> dict:
    config = ProjectConfig.load(repo_path)
    state = load_state(config)
    target_run_id = str(run_id or state.active_run_id or "").strip()
    if not target_run_id:
        return {"ok": False, "error": "codex handoff requires run_id or active run"}
    if not result_text.strip():
        return {"ok": False, "error": "codex handoff body is empty"}
    try:
        result = attach_codex_result(config=config, run_id=target_run_id, result_text=result_text)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": result["ok"],
        "result": result,
        "status": api_status(repo_path),
    }


def api_action(repo_path: Path, payload: dict) -> dict:
    action = payload.get("action")
    live = bool(payload.get("live"))
    confirm = payload.get("confirm")
    if live and confirm != "LIVE":
        return {"ok": False, "error": "Live actions require confirm='LIVE'."}

    base = [sys.executable, "-m", "orkestrator", "--repo", str(repo_path)]
    try:
        if action == "reset":
            proc = run_cli(base + ["reset", "--yes"])
        elif action == "verify":
            command = base + ["verify", "--phase", str(payload.get("phase", "ui"))]
            if payload.get("run_tests"):
                command.append("--run-tests")
            proc = run_cli(command)
        elif action == "attach_claude":
            config = ProjectConfig.load(repo_path)
            state = load_state(config)
            run_id = str(payload.get("run_id") or state.active_run_id or "").strip()
            result_text = str(payload.get("result_json") or "")
            if not run_id:
                return {"ok": False, "error": "attach_claude requires run_id or active run"}
            if not result_text.strip():
                return {"ok": False, "error": "attach_claude requires Claude JSON result"}
            result = attach_claude_result(
                config=config,
                run_id=run_id,
                result_text=result_text,
                run_tests=bool(payload.get("run_tests")),
            )
            return {
                "ok": result["ok"],
                "result": result,
                "status": api_status(repo_path),
            }
        elif action == "attach_codex":
            config = ProjectConfig.load(repo_path)
            state = load_state(config)
            run_id = str(payload.get("run_id") or state.active_run_id or "").strip()
            result_text = str(payload.get("result_json") or "")
            if not run_id:
                return {"ok": False, "error": "attach_codex requires run_id or active run"}
            if not result_text.strip():
                return {"ok": False, "error": "attach_codex requires Codex JSON result"}
            result = attach_codex_result(
                config=config,
                run_id=run_id,
                result_text=result_text,
                run_tests=bool(payload.get("run_tests")),
            )
            return {
                "ok": result["ok"],
                "result": result,
                "status": api_status(repo_path),
            }
        elif action == "sync_inbox":
            config = ProjectConfig.load(repo_path)
            result = sync_inbox(
                config=config,
                run_id=str(payload.get("run_id") or "").strip() or None,
                run_tests=bool(payload.get("run_tests")),
            )
            return {
                "ok": result["ok"],
                "result": result,
                "status": api_status(repo_path),
            }
        elif action == "prepare_next_prompt":
            config = ProjectConfig.load(repo_path)
            result = prepare_next_prompt(config=config)
            return {
                "ok": result["ok"],
                "result": result,
                "status": api_status(repo_path),
            }
        elif action == "worker_smoke":
            config = ProjectConfig.load(repo_path)
            result = start_worker_smoke_background(
                config=config,
                agent=str(payload.get("agent") or "all"),
                timeout_seconds=int(payload.get("timeout_seconds") or 60),
                dry_run=bool(payload.get("dry_run")),
            )
            return {
                "ok": result["ok"],
                "result": result,
                "status": api_status(repo_path),
            }
        elif action == "operator_decision":
            config = ProjectConfig.load(repo_path)
            state = load_state(config)
            source_run_id = str(payload.get("run_id") or state.active_run_id or "").strip()
            decision_id = str(payload.get("decision_id") or "").strip()
            if not source_run_id:
                return {"ok": False, "error": "operator_decision requires run_id or active run"}
            if not decision_id:
                return {"ok": False, "error": "operator_decision requires decision_id"}
            result = prepare_decision_prompt(config=config, source_run_id=source_run_id, decision_id=decision_id)
            return {
                "ok": result["ok"],
                "result": result,
                "status": api_status(repo_path),
            }
        elif action == "start":
            task = payload.get("task")
            if not task:
                return {"ok": False, "error": "start requires task text or @path"}
            command = base + ["start", task, "--live" if live else "--dry-run"]
            if payload.get("run_tests"):
                command.append("--run-tests")
            proc = run_cli(command)
        elif action == "step":
            command = base + ["step", "--live" if live else "--dry-run"]
            if payload.get("run_tests"):
                command.append("--run-tests")
            proc = run_cli(command)
        elif action == "auto":
            command = build_auto_command(base, payload, live=live)
            proc = run_cli(command)
        elif action == "auto_background":
            if not live:
                return {"ok": False, "error": "Background auto runner is only supported for live actions."}
            command = build_auto_command(base, payload, live=True)
            config = ProjectConfig.load(repo_path)
            result = start_cli_background(config=config, command=command, scope=str(payload.get("scope") or "active"))
            return {
                "ok": result["ok"],
                "result": result,
                "status": api_status(repo_path),
            }
        else:
            return {"ok": False, "error": f"unknown action: {action}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "status": api_status(repo_path),
    }


def build_auto_command(base: list[str], payload: dict, *, live: bool) -> list[str]:
    command = base + ["auto", "--live" if live else "--dry-run"]
    if payload.get("run_tests"):
        command.append("--run-tests")
    max_steps = payload.get("max_steps")
    if max_steps is not None:
        command.extend(["--max-steps", str(max_steps)])
    scope = str(payload.get("scope") or "").strip()
    if scope:
        command.extend(["--scope", scope])
    manifest = str(payload.get("manifest") or "").strip()
    if manifest:
        command.extend(["--manifest", manifest])
    return command


def start_cli_background(*, config: ProjectConfig, command: list[str], scope: str) -> dict:
    auto_dir = config.agent_path / "auto"
    auto_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_scope = re.sub(r"[^A-Za-z0-9_-]+", "-", scope or "active").strip("-") or "active"
    log_path = auto_dir / f"{stamp}-{safe_scope}.log"
    env = cli_env()
    project_root = Path(__file__).resolve().parents[2]
    src_path = str(project_root / "src")
    env["PYTHONPATH"] = src_path + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    with log_path.open("a", encoding="utf-8") as log_handle:
        proc = subprocess.Popen(
            command,
            cwd=project_root,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
        )
    payload = {
        "pid": proc.pid,
        "scope": scope,
        "command": command,
        "log_path": str(log_path),
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    write_json(auto_dir / "last_auto.json", payload)
    return {"ok": True, **payload}


def start_worker_smoke_background(
    *,
    config: ProjectConfig,
    agent: str,
    timeout_seconds: int,
    dry_run: bool,
) -> dict:
    requested = [agent] if agent in {"claude", "codex"} else ["claude", "codex"]
    status = worker_smoke_status(config)
    started = []
    skipped = []
    for item in requested:
        if status["agents"].get(item, {}).get("active"):
            skipped.append({"agent": item, "reason": "already running"})
            continue
        thread = threading.Thread(
            target=run_worker_smoke,
            kwargs={
                "config": config,
                "agent": item,
                "timeout_seconds": max(5, timeout_seconds),
                "dry_run": dry_run,
            },
            name=f"orkestrator-worker-smoke-{item}",
            daemon=True,
        )
        thread.start()
        started.append({"agent": item, "timeout_seconds": max(5, timeout_seconds), "dry_run": dry_run})
    return {
        "ok": bool(started) or bool(skipped),
        "started": started,
        "skipped": skipped,
        "diagnostics": worker_smoke_status(config),
    }


def run_cli(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, check=False)


def load_state(config: ProjectConfig) -> OrkestratorState:
    if config.state_path.exists():
        return OrkestratorState.load(config.state_path)
    state = OrkestratorState.initial(config.project, max_loops=config.max_loops)
    state.save(config.state_path)
    return state


def auto_runner_status(config: ProjectConfig) -> dict:
    path = config.agent_path / "auto" / "last_auto.json"
    if not path.exists():
        return {"available": False}
    try:
        data = read_json(path)
    except (OSError, json.JSONDecodeError):
        return {"available": False, "error": f"Could not read {path}"}
    pid_state = process_state(data.get("pid"))
    log_path = Path(str(data.get("log_path") or ""))
    return {
        **data,
        "available": True,
        "pid_state": pid_state,
        "active": pid_state in {"alive", "permission_denied"},
        "log_tail": tail_text(log_path, limit=6000) if log_path.exists() else "",
    }


def roadmap_status(config: ProjectConfig, state: OrkestratorState) -> dict:
    try:
        plan = load_roadmap_plan(config)
    except Exception as exc:
        return {"available": False, "error": str(exc)}

    current = current_roadmap_slice(config=config, state=state, plan=plan)
    next_slice = next_roadmap_slice_for_state(config=config, state=state, plan=plan)
    target_status = target_current_status(config)
    target_slice_id = ""
    if not _is_prelaunch_target_status(str(target_status.get("status") or "")):
        target_slice_id = (
            detect_slice_id(str(target_status.get("status") or ""))
            or detect_slice_id(str(target_status.get("latest_title") or ""))
            or detect_slice_id(str(target_status.get("latest_reference") or ""))
            or ""
        )
    note = ""
    target_index = plan.index_of(target_slice_id)
    next_index = plan.index_of(next_slice.slice_id if next_slice else None)
    current_run_slice_id = detect_slice_id(state.active_run_id or "")
    current_index = plan.index_of(current.slice_id if current else None)
    target_is_ahead_of_current = current_index >= 0 and target_index > current_index
    if (
        target_index >= 0
        and next_slice
        and target_index >= next_index
        and current_run_slice_id != target_slice_id
        and not target_is_ahead_of_current
    ):
        next_after_target = plan.after_id(target_slice_id)
        next_slice = next_after_target
        if next_after_target is not None:
            note = (
                f"Target vault reports out-of-band {target_slice_id}; "
                f"Orkestrator will start {next_after_target.slice_id} next."
            )
        else:
            note = f"Target vault reports {target_slice_id}; roadmap has no later slice."

    active_slice_id = None
    if state.state not in {"IDLE", "DONE", "FAILED"} and current is not None:
        active_slice_id = current.slice_id
    elif target_slice_id:
        active_slice_id = target_slice_id

    completed_index = max(current_index if state.state == "DONE" else current_index - 1, -1)
    if target_index >= 0 and target_status.get("status"):
        status_text = str(target_status.get("status") or "").upper()
        if (
            any(marker in status_text for marker in ["DONE", "CLOSED", "ACCEPTED", "RELEASED"])
            and not target_is_ahead_of_current
        ):
            completed_index = max(completed_index, target_index)

    items = []
    for index, item in enumerate(plan.slices):
        status_name = "pending"
        if index <= completed_index:
            status_name = "completed"
        if active_slice_id == item.slice_id:
            status_name = "active"
        elif next_slice and item.slice_id == next_slice.slice_id and status_name == "pending":
            status_name = "next"
        items.append(
            {
                "slice_id": item.slice_id,
                "title": item.title,
                "substeps": item.substeps,
                "exit_decisions": item.exit_decisions,
                "covers_backlog_tasks": item.covers_backlog_tasks,
                "status": status_name,
                "active_note": target_status.get("latest_title") if active_slice_id == item.slice_id else "",
            }
        )

    return {
        "available": True,
        "manifest": str(plan.manifest_path),
        "plan_doc": str(plan.plan_doc) if plan.plan_doc else "",
        "active_slice_id": active_slice_id,
        "current_slice_id": current.slice_id if current else "",
        "next_slice_id": next_slice.slice_id if next_slice else "",
        "target_status": target_status,
        "note": note,
        "items": items,
    }


def target_current_status(config: ProjectConfig) -> dict:
    path = config.vault_path / "CURRENT_STATUS.md"
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8", errors="replace")
    status_match = re.search(r"^status:\s*(.+)$", text, flags=re.MULTILINE)
    latest_match = re.search(r"^##\s+Latest Status\s+[-—]\s+(.+)$", text, flags=re.MULTILINE)
    ref_match = re.search(r"Active reference:\s*(.+)", text)
    return {
        "path": str(path),
        "status": status_match.group(1).strip() if status_match else "",
        "latest_title": latest_match.group(1).strip() if latest_match else "",
        "latest_reference": ref_match.group(1).strip() if ref_match else "",
    }


def _is_prelaunch_target_status(value: str) -> bool:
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


def tail_text(path: Path, limit: int = 4000) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:]


def build_operator_markdown(config: ProjectConfig, state: OrkestratorState) -> str:
    lines = [
        "# Orkestrator Operator",
        "",
        f"- Project: `{config.project}`",
        f"- Repo: `{config.repo_path}`",
        f"- Vault: `{config.vault_path}`",
        f"- State: `{state.state}`",
        f"- Active run: `{state.active_run_id or '-'}`",
        f"- Loops: `{state.loop_count}/{state.max_loops}`",
    ]
    if state.last_error:
        lines.append(f"- Last error: `{state.last_error}`")
    if state.active_run_id:
        lines.extend(
            [
                "",
                "## Handoff Inbox",
                "",
                f"- Claude: `{config.agent_path / 'inbox' / state.active_run_id / 'claude_result.md'}`",
                f"- Codex: `{config.agent_path / 'inbox' / state.active_run_id / 'codex_result.md'}`",
            ]
        )
    lines.extend(
        [
            "",
            "## Safe Commands",
            "",
            f"- Status: `ork status --repo {config.repo_path}`",
            f"- Reset: `ork reset --repo {config.repo_path} --yes`",
        ]
    )
    return "\n".join(lines) + "\n"


def list_run_files(root: Path) -> list[str]:
    files = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            files.append(str(path.relative_to(root)))
    return files


def safe_child(root: Path, name: str) -> Path:
    path = (root / name).resolve()
    root_resolved = root.resolve()
    if not is_relative_to(path, root_resolved):
        raise ValueError("unsafe path")
    return path


def is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def first(values: list[str] | None) -> str | None:
    if not values:
        return None
    return values[0]


MAX_RUN_TASK_TITLE_CHARS = 140


def first_nonempty_line(path: Path) -> str:
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip():
            return line.strip().lstrip("# ").strip()
    return path.name


def compact_run_title(value: str, limit: int = MAX_RUN_TASK_TITLE_CHARS) -> str:
    compact = " ".join(value.split())
    if len(compact) <= limit:
        return compact
    return compact[: max(1, limit - 1)].rstrip() + "…"


def read_preview(path: Path, limit: int = 12000) -> str:
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) > limit:
        return text[:limit] + "\n\n[truncated]"
    return text


def agent_activity(root: Path) -> dict:
    artifacts = root / "artifacts"
    if not artifacts.exists():
        return {}
    now = datetime.now(timezone.utc)
    active_items = []
    for path in sorted(artifacts.glob("*_active.json")):
        try:
            data = read_json(path)
        except (OSError, json.JSONDecodeError):
            continue
        data = enrich_active_agent(data, path, now)
        active_items.append(data)
    last_items = []
    for path in sorted(artifacts.glob("*_last_status.json")):
        try:
            data = read_json(path)
        except (OSError, json.JSONDecodeError):
            continue
        data = enrich_last_agent(data, path, now)
        last_items.append(data)
    active = max(active_items, key=lambda item: item.get("updated_at_epoch", 0), default=None)
    last = max(last_items, key=lambda item: item.get("updated_at_epoch", 0), default=None)
    return {
        "active": active,
        "active_agents": active_items,
        "last": last,
        "last_agents": last_items,
        "heartbeat_quiet_seconds": HEARTBEAT_QUIET_SECONDS,
        "heartbeat_stale_seconds": HEARTBEAT_STALE_SECONDS,
    }


def enrich_active_agent(data: dict, path: Path, now: datetime) -> dict:
    item = dict(data)
    stat = path.stat()
    item["path"] = str(path)
    item["updated_at_epoch"] = stat.st_mtime
    item["file_age_seconds"] = seconds_since_epoch(stat.st_mtime, now)
    started = parse_datetime(item.get("started_at"))
    last_seen = parse_datetime(item.get("last_seen_at"))
    item["elapsed_seconds"] = seconds_between(started, now)
    item["heartbeat_age_seconds"] = seconds_between(last_seen, now)
    item["pid_state"] = process_state(item.get("pid"))
    item["runtime_status"] = runtime_status(
        heartbeat_age=item.get("heartbeat_age_seconds"),
        pid_state=item.get("pid_state"),
    )
    item["runtime_hint"] = runtime_hint(item["runtime_status"])
    return item


def enrich_last_agent(data: dict, path: Path, now: datetime) -> dict:
    item = dict(data)
    stat = path.stat()
    item["path"] = str(path)
    item["updated_at_epoch"] = stat.st_mtime
    item["file_age_seconds"] = seconds_since_epoch(stat.st_mtime, now)
    completed = parse_datetime(item.get("completed_at"))
    item["completed_age_seconds"] = seconds_between(completed, now)
    return item


def parse_datetime(value: object) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def seconds_between(start: datetime | None, end: datetime) -> int | None:
    if start is None:
        return None
    return max(0, int((end - start).total_seconds()))


def seconds_since_epoch(epoch: float, now: datetime) -> int:
    return max(0, int(now.timestamp() - epoch))


def process_state(pid: object) -> str:
    try:
        parsed_pid = int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "unknown"
    if parsed_pid <= 0:
        return "unknown"
    try:
        os.kill(parsed_pid, 0)
    except ProcessLookupError:
        return "missing"
    except PermissionError:
        return "permission_denied"
    return "alive"


def runtime_status(*, heartbeat_age: int | None, pid_state: str) -> str:
    if pid_state == "missing":
        return "STALE_PROCESS_MISSING"
    if heartbeat_age is None:
        return "RUNNING_UNKNOWN_HEARTBEAT"
    if heartbeat_age > HEARTBEAT_STALE_SECONDS:
        return "STALE_HEARTBEAT"
    if heartbeat_age > HEARTBEAT_QUIET_SECONDS:
        return "RUNNING_QUIET"
    return "RUNNING"


def runtime_hint(status: str) -> str:
    if status == "RUNNING":
        return "Heartbeat is fresh; Orkestrator sees a live agent process."
    if status == "RUNNING_QUIET":
        return "Agent process is still tracked, but heartbeat is getting old; watch for another refresh."
    if status == "STALE_HEARTBEAT":
        return "Heartbeat is stale; the process may be blocked or Orkestrator may have lost updates."
    if status == "STALE_PROCESS_MISSING":
        return "Active marker remains, but the recorded PID is no longer running."
    return "Agent marker exists, but heartbeat freshness cannot be calculated."


def build_human_summary(root: Path, config: ProjectConfig, state: OrkestratorState, run_id: str) -> str:
    lines: list[str] = []
    task_path = root / "task.md"
    if task_path.exists():
        lines.append(f"Task: {first_nonempty_line(task_path)}")
    lines.append(f"State: {state.state if state.active_run_id == run_id else 'ARCHIVED_RUN'}")
    activity = agent_activity(root)
    active = activity.get("active")
    if active:
        lines.extend(
            [
                "",
                f"Активный агент: {active.get('agent', '-')} RUNNING",
                f"Стартовал: {active.get('started_at', '-')}",
                f"Heartbeat: {active.get('last_seen_at', '-')} (#{active.get('heartbeat_count', 0)})",
                f"PID: {active.get('pid', '-')}",
                f"Prompt: {active.get('prompt_path', '-')}",
            ]
        )
    elif activity.get("last"):
        last = activity["last"]
        lines.extend(
            [
                "",
                f"Последний agent process: {last.get('agent', '-')} {last.get('status', '-')}",
                f"Завершен: {last.get('completed_at', '-')}",
                f"Exit code: {last.get('exit_code', '-')}",
            ]
        )

    gate = decision_gate_for_run(config, state, run_id)
    prompt = current_prompt_info(root, config, state, run_id)
    if gate.get("available"):
        lines.extend(
            [
                "",
                "Next action: choose an operator decision in the Decision Gate below.",
                "M4 or any alternative next slice requires explicit human approval.",
            ]
        )
    elif prompt.get("available"):
        wait_hint = "After sending it, wait for Orkestrator to ingest the handoff file."
        if state.state in {"CLAUDE_WORKING", "CODEX_REVIEWING"}:
            wait_hint = "If this prompt is already sent, wait for Orkestrator to ingest the handoff file."
        if prompt.get("agent") == "Codex":
            wait_hint = (
                "If using a Codex reviewer chat, send the prompt and let Codex submit the result to the local HTTP endpoint. "
                "Codex should not edit codex_result.md or any Orkestrator handoff file."
            )
        lines.extend(
            [
                "",
                f"Next action: send the current prompt to {prompt['agent']} if it has not been sent yet.",
                f"Expected result capture: {prompt['handoff_path']}",
                wait_hint,
            ]
        )
    elif prompt.get("instruction"):
        lines.extend(["", f"Next action: {prompt['instruction']}"])

    latest = latest_agent_result(root / "artifacts")
    if latest:
        agent, result, path = latest
        lines.extend(["", f"Latest update: {agent}", f"Source: {path.name}", ""])
        report = latest_operator_report(root, agent)
        if report:
            lines.extend(["## Отчет для оператора", "", report])
            lines.extend(["", "---", "## Machine Contract", ""])
            lines.extend(render_agent_contract_summary(agent, result))
        else:
            lines.extend(render_agent_summary(agent, result))

    verification = latest_verification_summary(root / "artifacts")
    if verification:
        lines.extend(["", *verification])
        lines.append("")

    if not lines:
        return "No agent result attached yet."
    return "\n".join(lines).strip() + "\n"


def latest_agent_result(artifacts: Path) -> tuple[str, dict, Path] | None:
    candidates = [
        ("Claude", artifacts / "claude_result.json"),
        ("Codex", artifacts / "codex_result.json"),
    ]
    existing = [(agent, path) for agent, path in candidates if path.exists()]
    if not existing:
        return None
    agent, path = max(existing, key=lambda item: item[1].stat().st_mtime)
    result = read_optional_json(path)
    return (agent, result, path) if result else None


def latest_operator_report(root: Path, agent: str) -> str | None:
    stdout_path = root / "agent-output" / f"{agent.lower()}.stdout.txt"
    if not stdout_path.exists():
        return None
    text = stdout_path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return None
    nested_report = extract_nested_operator_report(text)
    if nested_report and len(nested_report) >= 40:
        return truncate_operator_report(nested_report)
    report = strip_final_json_payload(text).strip()
    if not report or report == text and _looks_like_json_only(text):
        return None
    if len(report) < 40:
        return None
    return truncate_operator_report(report)


def truncate_operator_report(report: str) -> str:
    limit = 50000
    if len(report) > limit:
        return report[:limit].rstrip() + "\n\n[operator report truncated in UI; open the agent stdout file for the full report]"
    return report


def strip_final_json_payload(text: str) -> str:
    fenced = re.search(r"\n```json\s*\n\{.*\}\s*\n```\s*$", text, flags=re.IGNORECASE | re.DOTALL)
    if fenced:
        return text[: fenced.start()]

    spans = _json_object_spans(text)
    if spans:
        start, end = spans[-1]
        suffix = text[end:].strip()
        prefix = text[:start].rstrip()
        if not suffix and prefix:
            return prefix
    return text


def _looks_like_json_only(text: str) -> bool:
    stripped = text.strip()
    if not stripped.startswith("{") or not stripped.endswith("}"):
        return False
    try:
        return isinstance(json.loads(stripped), dict)
    except json.JSONDecodeError:
        return False


def _json_object_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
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
                    spans.append((start, idx + 1))
                    start = None
    return spans


def current_prompt_info(root: Path, config: ProjectConfig, state: OrkestratorState, run_id: str) -> dict:
    if state.active_run_id != run_id:
        return {"available": False, "instruction": "Selected run is not the active run."}

    active_state = state.state
    prompt_path: Path | None = None
    agent = ""
    handoff_path: Path | str | None = None
    instruction = ""

    if active_state in {"READY_FOR_CODEX", "CODEX_REVIEWING"}:
        agent = "Codex"
        prompt_path = root / "prompts" / "codex_review.md"
        handoff_path = codex_review_http_endpoint(config, run_id)
        instruction = "Send this prompt to the Codex reviewer chat; Codex should submit the result to the HTTP endpoint."
        destination = "Dedicated Codex reviewer chat"
        not_destination = "Orkestrator development chat; Claude developer chat"
    elif active_state in {"READY_FOR_CLAUDE_CONTINUATION", "READY_FOR_CLAUDE_FIX", "CLAUDE_WORKING"}:
        agent = "Claude"
        prompt_path = root / "prompts" / f"claude_continuation_{state.loop_count}.md"
        if not prompt_path.exists():
            prompt_path = root / "prompts" / f"claude_fix_{state.loop_count}.md"
        if not prompt_path.exists() and state.loop_count == 0:
            prompt_path = root / "prompts" / "claude_task.md"
        handoff_path = config.agent_path / "inbox" / run_id / "claude_result.md"
        instruction = "Send this prompt to the Claude Code chat."
        destination = "Claude Code developer chat"
        not_destination = "Orkestrator development chat; Codex reviewer chat"
    elif active_state == "AWAITING_OPERATOR_APPROVAL":
        agent = "Claude"
        result_path = root / "artifacts" / "claude_result.json"
        if result_path.exists():
            try:
                prompt_path = ensure_operator_approval_prompt(
                    config=config,
                    run_id=run_id,
                    result=read_json(result_path),
                )
            except (OSError, ValueError, json.JSONDecodeError):
                prompt_path = root / "prompts" / "claude_operator_approval.md"
        else:
            prompt_path = root / "prompts" / "claude_operator_approval.md"
        handoff_path = config.agent_path / "inbox" / run_id / "claude_result.md"
        instruction = "Send this operator approval prompt to the Claude Code chat, then wait for the final Claude handoff."
        destination = "Claude Code developer chat"
        not_destination = "Orkestrator development chat; Codex reviewer chat"
    elif active_state == "DONE":
        codex_result_path = root / "artifacts" / "codex_result.json"
        if codex_result_path.exists():
            try:
                if codex_auto_next_option(read_json(codex_result_path)) is not None:
                    return {
                        "available": False,
                        "instruction": "Click Prepare Next Prompt to create the Codex-selected Claude prompt.",
                    }
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        return {"available": False, "instruction": "Run is done."}
    elif active_state == "BLOCKED_HUMAN" and _run_has_local_permission_blocker(root):
        agent = "Claude"
        prompt_path = root / "prompts" / f"claude_continuation_{state.loop_count}.md"
        if not prompt_path.exists():
            prompt_path = root / "prompts" / f"claude_fix_{state.loop_count}.md"
        if not prompt_path.exists():
            prompt_path = root / "prompts" / "claude_task.md"
        handoff_path = config.agent_path / "inbox" / run_id / "claude_result.md"
        instruction = (
            "Recoverable local permission blocker: run Orkestrator step/auto to retry Claude with local edit "
            "permissions, or send this same prompt to Claude Code manually."
        )
        destination = "Claude Code developer chat"
        not_destination = "Orkestrator development chat; Codex reviewer chat"
    elif active_state == "BLOCKED_WORKER":
        return {"available": False, "instruction": "Worker/runtime blocker. Inspect Work Summary and artifacts before retrying."}
    elif active_state in {"BLOCKED_HUMAN", "FAILED"}:
        return {"available": False, "instruction": f"Run is blocked in state {active_state}."}
    else:
        return {"available": False, "instruction": f"No handoff prompt is expected in state {active_state}."}

    if prompt_path is None or handoff_path is None:
        return {"available": False, "instruction": instruction or "No current prompt."}
    if not prompt_path.exists():
        return {
            "available": False,
            "agent": agent,
            "destination": destination,
            "not_destination": not_destination,
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
            "instruction": f"Click Prepare Next Prompt to create the {agent} prompt.",
        }
    source_path = _prompt_source_artifact(root, active_state)
    if source_path is not None and source_path.exists() and prompt_path.stat().st_mtime < source_path.stat().st_mtime:
        return {
            "available": False,
            "agent": agent,
            "destination": destination,
            "not_destination": not_destination,
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
            "instruction": f"Click Prepare Next Prompt to refresh the {agent} prompt from the latest agent result.",
        }
    content = prompt_path.read_text(encoding="utf-8", errors="replace")
    if active_state == "AWAITING_OPERATOR_APPROVAL":
        return {
            "available": True,
            "agent": agent,
            "destination": destination,
            "not_destination": not_destination,
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
            "instruction": instruction,
            "content": content,
        }
    if "Destination Guard" not in content:
        return {
            "available": False,
            "agent": agent,
            "destination": destination,
            "not_destination": not_destination,
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
            "instruction": f"Click Prepare Next Prompt to refresh the {agent} prompt with destination guard rules.",
        }
    if "Operator Report Contract" not in content:
        return {
            "available": False,
            "agent": agent,
            "destination": destination,
            "not_destination": not_destination,
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
            "instruction": f"Click Prepare Next Prompt to refresh the {agent} prompt with the operator report contract.",
        }
    if agent == "Codex" and ("Sandbox-Safe Codex Handoff" not in content or "HTTP Result Capture" not in content):
        return {
            "available": False,
            "agent": agent,
            "destination": destination,
            "not_destination": not_destination,
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
            "instruction": "Click Prepare Next Prompt to refresh the Codex prompt with HTTP result capture rules.",
        }
    if agent == "Codex" and ("operator_options" not in content or "selected_next_step" not in content):
        return {
            "available": False,
            "agent": agent,
            "destination": destination,
            "not_destination": not_destination,
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
            "instruction": "Click Prepare Next Prompt to refresh the Codex prompt with auto-continuation rules.",
        }
    return {
        "available": True,
        "agent": agent,
        "destination": destination,
        "not_destination": not_destination,
        "prompt_path": str(prompt_path),
        "handoff_path": str(handoff_path),
        "instruction": instruction,
        "content": content,
    }


def _prompt_source_artifact(root: Path, active_state: str) -> Path | None:
    if active_state == "READY_FOR_CODEX":
        return root / "artifacts" / "claude_result.json"
    if active_state in {"READY_FOR_CLAUDE_CONTINUATION", "READY_FOR_CLAUDE_FIX"}:
        return root / "artifacts" / "codex_result.json"
    return None


def _run_has_local_permission_blocker(root: Path) -> bool:
    result_path = root / "artifacts" / "claude_result.json"
    if not result_path.exists():
        return False
    result = read_optional_json(result_path)
    return bool(result and is_local_write_permission_blocker(result))


def render_agent_summary(agent: str, result: dict) -> list[str]:
    status = result.get("status") or result.get("verdict") or "UNKNOWN"
    next_gate = result.get("next_gate") or "-"
    if agent == "Claude" and is_local_write_permission_blocker(result):
        lines = [
            "Claude: BLOCKED by local write permissions",
            f"Next gate: {next_gate}",
            "",
            "Это не operator gate. Claude не смог начать локальные правки из-за режима запуска/permissions; Orkestrator должен повторить запуск с разрешенными local repo edits.",
        ]
        summary = result.get("summary")
        if summary:
            lines.extend(["", str(summary)])
        add_counted_list(lines, "Denied operations", result.get("permission_denials_summary"))
        add_counted_list(lines, "Obsidian logs", result.get("obsidian_logs"))
        return lines
    lines = [
        f"{agent}: {status}",
        f"Next gate: {next_gate}",
    ]
    summary = result.get("summary")
    if summary:
        lines.extend(["", str(summary)])

    if agent == "Claude":
        add_counted_list(lines, "Files changed", result.get("files_changed"))
        add_counted_list(lines, "Commands run", result.get("commands_run"))
        add_counted_list(lines, "Obsidian logs", result.get("obsidian_logs"))
        add_counted_list(lines, "Side effects", result.get("side_effects"))
    else:
        add_counted_list(lines, "Findings", result.get("findings"))
        add_counted_list(lines, "Required fixes", result.get("required_fixes"))
        add_counted_list(lines, "Risk notes", result.get("risk_notes"))
    return lines


def render_agent_contract_summary(agent: str, result: dict) -> list[str]:
    status = result.get("status") or result.get("verdict") or "UNKNOWN"
    next_gate = result.get("next_gate") or "-"
    if agent == "Claude" and is_local_write_permission_blocker(result):
        return [
            "Claude: BLOCKED by local write permissions",
            f"Next gate: {next_gate}",
            f"Denied operations: {result.get('permission_denials_count') or 0}",
        ]
    lines = [
        f"{agent}: {status}",
        f"Next gate: {next_gate}",
    ]
    add_counted_list(lines, "Obsidian logs", result.get("obsidian_logs"))
    return lines


def add_counted_list(lines: list[str], label: str, values) -> None:
    if not values:
        return
    if isinstance(values, list):
        lines.append("")
        lines.append(f"{label} ({len(values)}):")
        for item in values[:12]:
            lines.append(f"- {format_summary_item(item)}")
        if len(values) > 12:
            lines.append(f"- ... {len(values) - 12} more")
    else:
        lines.extend(["", f"{label}: {values}"])


def format_summary_item(item) -> str:
    if isinstance(item, dict):
        title = item.get("title")
        severity = item.get("severity")
        details = item.get("details")
        prefix = f"[{severity}] " if severity else ""
        if title and details:
            return f"{prefix}{title}: {details}"
        if title:
            return f"{prefix}{title}"
        return json.dumps(item, ensure_ascii=False, sort_keys=True)
    return str(item)


def latest_verification_summary(artifacts: Path) -> list[str]:
    if not artifacts.exists():
        return []
    candidates = sorted(artifacts.glob("verification-*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not candidates:
        return []
    data = read_optional_json(candidates[0])
    if not data:
        return []
    checks = data.get("checks") or []
    passed = sum(1 for check in checks if check.get("status") == "PASS")
    failed = sum(1 for check in checks if check.get("status") == "FAIL")
    skipped = sum(1 for check in checks if check.get("status") == "SKIP")
    lines = [
        f"Verification: {data.get('phase', candidates[0].stem)}",
        f"Result: {'PASS' if data.get('ok') else 'FAIL'} ({passed} pass, {failed} fail, {skipped} skip)",
    ]
    failing = [check for check in checks if check.get("status") == "FAIL"]
    if failing:
        lines.append("")
        lines.append("Failed checks:")
        for check in failing:
            lines.append(f"- {check.get('name')}: {check.get('details')}")
    return lines


def read_optional_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = read_json(path)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Orkestrator Operator</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #f6f7f9;
      --panel: #ffffff;
      --ink: #1f252e;
      --muted: #687282;
      --line: #d9dee7;
      --accent: #1e6b5c;
      --accent-2: #264f8f;
      --warn: #9a5b00;
      --bad: #a33434;
      --good: #237348;
      --code: #101820;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--ink);
      letter-spacing: 0;
    }
    header {
      height: 58px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 0 20px;
      border-bottom: 1px solid var(--line);
      background: #fff;
      position: sticky;
      top: 0;
      z-index: 2;
    }
    h1 { font-size: 18px; margin: 0; font-weight: 700; }
    h2 { font-size: 15px; margin: 0 0 12px; }
    button, input, textarea, select {
      font: inherit;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: #fff;
      color: var(--ink);
    }
    button {
      min-height: 34px;
      padding: 0 12px;
      cursor: pointer;
      font-weight: 650;
    }
    button.primary { background: var(--accent); color: #fff; border-color: var(--accent); }
    button.secondary { background: #eef4ff; border-color: #c9d8f5; color: var(--accent-2); }
    button.danger { background: #fff1f1; border-color: #e4bebe; color: var(--bad); }
    button.good { background: var(--good); color: #fff; border-color: var(--good); }
    button:disabled { opacity: .5; cursor: not-allowed; }
    input { min-height: 34px; padding: 0 10px; width: min(720px, 60vw); }
    aside input { width: 100%; }
    textarea { width: 100%; min-height: 120px; padding: 10px; resize: vertical; }
    main {
      display: grid;
      grid-template-columns: minmax(0, 320px) minmax(0, 1fr) minmax(280px, 360px);
      gap: 16px;
      padding: 16px;
      min-height: calc(100vh - 58px);
    }
    aside, section, .panel {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      min-width: 0;
    }
    aside { padding: 14px; align-self: start; position: sticky; top: 74px; }
    .roadmap-rail {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 14px;
      align-self: start;
      position: sticky;
      top: 74px;
      max-height: calc(100vh - 90px);
      overflow: auto;
      min-width: 0;
    }
    section { padding: 14px; margin-bottom: 16px; }
    .row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .stack { display: grid; gap: 10px; }
    .cards { display: grid; grid-template-columns: repeat(4, minmax(150px, 1fr)); gap: 10px; }
    .card { border: 1px solid var(--line); border-radius: 8px; padding: 12px; background: #fbfcfe; min-height: 76px; }
    .label { color: var(--muted); font-size: 12px; margin-bottom: 4px; }
    .value { font-weight: 750; overflow-wrap: anywhere; }
    .agent-runtime {
      margin-top: 10px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fbfcfe;
      padding: 12px;
      display: grid;
      gap: 10px;
    }
    .agent-runtime.running { border-color: #9fd4b4; background: #f1faf4; }
    .agent-runtime.quiet { border-color: #ead5a8; background: #fff9ec; }
    .agent-runtime.stale { border-color: #e5c1c1; background: #fff5f5; }
    .agent-runtime.completed { border-color: #c9d8f5; background: #f3f7ff; }
    .runtime-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
    .runtime-agent { font-weight: 800; font-size: 15px; }
    .runtime-status { display: inline-flex; align-items: center; gap: 6px; font-weight: 800; }
    .runtime-dot { width: 10px; height: 10px; border-radius: 50%; background: var(--muted); display: inline-block; }
    .runtime-dot.running { background: var(--good); box-shadow: 0 0 0 4px rgba(47,125,79,.12); }
    .runtime-dot.quiet { background: var(--warn); box-shadow: 0 0 0 4px rgba(176,116,0,.12); }
    .runtime-dot.stale { background: var(--bad); box-shadow: 0 0 0 4px rgba(173,46,46,.12); }
    .runtime-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px;
    }
    .worker-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
    }
    .worker-card {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fbfcfe;
      padding: 12px;
      display: grid;
      gap: 8px;
    }
    .worker-card.running { border-color: #9fd4b4; background: #f1faf4; }
    .worker-card.failed { border-color: #e5c1c1; background: #fff5f5; }
    .worker-card.timeout { border-color: #ead5a8; background: #fff9ec; }
    .worker-title { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .worker-name { font-weight: 800; }
    .runtime-metric {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: rgba(255,255,255,.74);
      padding: 8px;
      min-height: 58px;
    }
    .pill { display: inline-flex; align-items: center; min-height: 24px; padding: 0 8px; border-radius: 999px; font-size: 12px; font-weight: 750; border: 1px solid var(--line); }
    .pill.good { color: var(--good); background: #effaf4; border-color: #c8ead5; }
    .pill.warn { color: var(--warn); background: #fff7e8; border-color: #ead5a8; }
    .pill.bad { color: var(--bad); background: #fff1f1; border-color: #e5c1c1; }
    .muted { color: var(--muted); }
    .runs { list-style: none; padding: 0; margin: 0; display: grid; gap: 8px; min-width: 0; }
    .runs li { min-width: 0; overflow: hidden; }
    .runs button {
      display: block;
      width: 100%;
      min-width: 0;
      max-width: 100%;
      box-sizing: border-box;
      text-align: left;
      height: auto;
      padding: 10px;
      line-height: 1.35;
      background: #fff;
      overflow: hidden;
    }
    .runs button.active { border-color: var(--accent); box-shadow: 0 0 0 2px rgba(30,107,92,.12); }
    .run-id {
      display: block;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      max-width: 100%;
      min-width: 0;
    }
    .run-title {
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
      overflow-wrap: anywhere;
      max-height: 3.1em;
    }
    .archived-runs {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fbfcfe;
      padding: 0;
    }
    .archived-runs summary {
      cursor: pointer;
      min-height: 38px;
      padding: 0 10px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      font-weight: 750;
    }
    .archived-runs .runs {
      padding: 0 10px 10px;
      max-height: 360px;
      overflow: auto;
    }
    .run-empty {
      color: var(--muted);
      border: 1px dashed var(--line);
      border-radius: 8px;
      padding: 10px;
      background: #fbfcfe;
      font-size: 13px;
    }
    .roadmap-list { display: grid; gap: 8px; }
    .roadmap-item {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 10px;
      background: #fbfcfe;
      display: grid;
      gap: 6px;
    }
    .roadmap-item.completed { border-color: #c8ead5; background: #f5fbf7; }
    .roadmap-item.active { border-color: var(--accent); background: #f1faf4; box-shadow: 0 0 0 2px rgba(30,107,92,.12); }
    .roadmap-item.next { border-color: #c9d8f5; background: #f3f7ff; }
    .roadmap-head { display: flex; justify-content: space-between; gap: 8px; align-items: flex-start; }
    .roadmap-slice { font-weight: 850; }
    .roadmap-title { color: var(--muted); line-height: 1.35; overflow-wrap: anywhere; }
    .roadmap-substeps { margin: 0; padding-left: 18px; color: var(--muted); font-size: 12px; line-height: 1.35; }
    .roadmap-substeps li.active { color: var(--accent); font-weight: 750; }
    .roadmap-note {
      border-left: 4px solid var(--warn);
      background: #fff9ec;
      border-radius: 6px;
      padding: 8px;
      color: var(--warn);
      font-size: 12px;
      line-height: 1.35;
      margin-bottom: 10px;
    }
    pre {
      margin: 0;
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      background: var(--code);
      color: #e8edf2;
      border-radius: 8px;
      padding: 12px;
      max-height: 520px;
      overflow: auto;
      font-size: 12px;
      line-height: 1.45;
    }
    .file-list { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
    .file-list button { font-size: 12px; min-height: 28px; padding: 0 8px; }
    .toolbar { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 10px; }
    .split { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
    .notice { border-left: 4px solid var(--warn); padding: 10px; background: #fff9ec; border-radius: 6px; }
    .summary {
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 12px;
      background: #fbfcfe;
      line-height: 1.45;
    }
    .decision-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
      margin-top: 10px;
    }
    .decision-card {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fbfcfe;
      padding: 12px;
      display: grid;
      gap: 8px;
      align-content: start;
    }
    .decision-card.recommended {
      border-color: #9fd4b4;
      background: #f1faf4;
      box-shadow: inset 0 0 0 1px #c8ead5;
    }
    .decision-card.selected {
      border-color: var(--accent);
      box-shadow: 0 0 0 2px rgba(30,107,92,.16);
    }
    .decision-badge {
      display: inline-flex;
      align-items: center;
      width: fit-content;
      min-height: 22px;
      padding: 0 8px;
      border-radius: 999px;
      background: #effaf4;
      color: var(--good);
      border: 1px solid #c8ead5;
      font-size: 12px;
      font-weight: 750;
    }
    .decision-check {
      color: var(--accent);
      font-weight: 800;
      min-height: 22px;
    }
    .decision-card h3 {
      margin: 0;
      font-size: 15px;
    }
    .decision-card p {
      margin: 0;
      color: var(--muted);
      line-height: 1.45;
    }
    .prompt-meta {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 10px;
      margin-bottom: 10px;
    }
    .value.warning { color: #9b1c1c; }
    .prompt-box { max-height: 420px; }
    .compact { min-height: 0; max-height: 180px; }
    details.collapsible {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      margin-bottom: 16px;
      padding: 0;
    }
    details.collapsible > summary {
      cursor: pointer;
      padding: 14px;
      font-weight: 750;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .collapse-body { padding: 0 14px 14px; }
    @media (max-width: 900px) {
      header { height: auto; min-height: 58px; align-items: flex-start; padding: 12px; flex-direction: column; }
      input { width: 100%; }
      main { grid-template-columns: 1fr; padding: 10px; }
      aside, .roadmap-rail { position: static; max-height: none; }
      .cards, .split, .prompt-meta, .runtime-grid { grid-template-columns: 1fr; }
      .worker-grid { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Orkestrator Operator</h1>
      <div class="muted" id="subtitle">Local cockpit</div>
    </div>
    <div class="row">
      <input id="repo" aria-label="Repository path">
      <button class="primary" id="refresh">Refresh</button>
    </div>
  </header>
  <main>
    <aside>
      <div class="stack">
        <div>
          <h2>Runs</h2>
          <ul class="runs" id="activeRun"></ul>
          <details class="archived-runs" id="archivedRuns">
            <summary>
              <span>Inactive runs</span>
              <span class="muted" id="archivedRunCount">0</span>
            </summary>
            <ul class="runs" id="runs"></ul>
          </details>
        </div>
        <div>
          <h2>Safe Controls</h2>
          <div class="stack">
            <button class="secondary" id="verify">Verify Active Run</button>
            <button class="secondary" id="syncInbox">Scan Inbox Now</button>
            <button class="secondary" id="prepareNext">Prepare Next Prompt</button>
            <button class="secondary" id="autoSliceLive">Run One Slice</button>
            <button class="secondary" id="autoPlanLive">Run Full Plan</button>
            <button class="danger" id="reset">Reset State To IDLE</button>
          </div>
        </div>
        <div>
          <h2>Inbox Watch</h2>
          <label class="row"><input id="autoPoll" type="checkbox" checked style="width:auto"> Auto-poll every 7s</label>
          <pre class="compact" id="inboxPaths">Waiting for active run.</pre>
        </div>
        <div>
          <h2>Attach Agent Result</h2>
          <div class="stack">
            <select id="attachAgent" aria-label="Agent">
              <option value="claude">Claude</option>
              <option value="codex">Codex</option>
            </select>
            <input id="attachRun" aria-label="Run id" placeholder="run id">
            <textarea id="agentResult" spellcheck="false" placeholder="Paste final JSON here"></textarea>
            <button class="secondary" id="attachAgentResult">Attach To Run</button>
          </div>
        </div>
        <div>
          <h2>Start Dry-Run</h2>
          <textarea id="task" spellcheck="false" placeholder="@/absolute/path/to/task.md or task text"></textarea>
          <button class="primary" id="startDry">Start Dry-Run</button>
        </div>
        <div class="notice">
          Live actions are intentionally gated. Type <b>LIVE</b> before using them.
          <div class="row" style="margin-top:8px">
            <input id="liveConfirm" placeholder="LIVE" style="width:120px">
            <button id="startLive">Start Live</button>
            <button id="stepLive">Step Live</button>
            <button id="autoLive">Run Active Auto</button>
          </div>
        </div>
      </div>
    </aside>
    <div>
      <section>
        <div class="toolbar">
          <h2>Status</h2>
          <span id="statePill" class="pill">...</span>
        </div>
        <div class="cards" id="cards"></div>
        <div class="agent-runtime" id="agentRuntime">Agent runtime: idle.</div>
      </section>
      <section>
        <div class="toolbar">
          <h2>Worker Connectivity</h2>
          <div class="row">
            <button class="secondary" id="checkClaude">Check Claude</button>
            <button class="secondary" id="checkCodex">Check Codex</button>
            <button class="secondary" id="checkBoth">Check Both</button>
          </div>
        </div>
        <div class="worker-grid" id="workerConnectivity"></div>
      </section>
      <section>
        <div class="toolbar">
          <h2>Git Snapshot</h2>
          <span class="muted" id="head"></span>
        </div>
        <div class="split">
          <div><div class="label">Status</div><pre id="gitStatus"></pre></div>
          <div><div class="label">Diff Stat</div><pre id="diffStat"></pre></div>
        </div>
      </section>
      <section>
        <div class="toolbar">
          <h2>Work Summary</h2>
          <span class="muted" id="summaryGate"></span>
        </div>
        <div class="summary" id="humanSummary">Select a run.</div>
      </section>
      <section id="decisionSection" style="display:none">
        <div class="toolbar">
          <h2>Decision Gate</h2>
          <span class="muted" id="decisionState"></span>
        </div>
        <div class="summary" id="decisionSummary"></div>
        <div class="decision-grid" id="decisionOptions"></div>
        <div id="decisionPreviewWrap" style="display:none; margin-top:10px">
          <div class="toolbar">
            <h2>Selected Next Prompt</h2>
            <div class="row">
              <button class="secondary" id="copyDecisionPrompt">Copy Preview</button>
              <button class="good" id="launchDecision">Launch Selected Step</button>
            </div>
          </div>
          <pre class="prompt-box" id="decisionPromptPreview">Select an option.</pre>
        </div>
      </section>
      <section id="currentPromptSection">
        <div class="toolbar">
          <h2>Current Prompt</h2>
          <div class="row">
            <span class="muted" id="promptTarget">No active handoff</span>
            <button class="secondary" id="copyPrompt">Copy Prompt</button>
          </div>
        </div>
        <div class="prompt-meta">
          <div class="card"><div class="label">Send To</div><div class="value" id="promptAgent">-</div></div>
          <div class="card"><div class="label">Do Not Send To</div><div class="value warning" id="promptNotTarget">-</div></div>
          <div class="card"><div class="label">Prompt File</div><div class="value" id="promptPath">-</div></div>
          <div class="card"><div class="label">Result Capture / Handoff</div><div class="value" id="promptHandoff">-</div></div>
        </div>
        <pre class="prompt-box" id="currentPrompt">No prompt prepared.</pre>
      </section>
      <details class="collapsible">
        <summary>
          <span>Run Files</span>
          <span class="muted" id="runTitle">No run selected</span>
        </summary>
        <div class="collapse-body">
          <div class="file-list" id="files"></div>
          <pre id="viewer">Select a run file.</pre>
        </div>
      </details>
      <details class="collapsible">
        <summary>
          <span>Operator Markdown</span>
          <span class="muted">status helper</span>
        </summary>
        <div class="collapse-body">
          <pre id="operator"></pre>
        </div>
      </details>
    </div>
    <div class="roadmap-rail">
      <div class="toolbar">
        <h2>Roadmap</h2>
        <span class="muted" id="roadmapState">loading</span>
      </div>
      <div id="roadmapNote"></div>
      <div class="cards" style="grid-template-columns:1fr; margin-bottom:10px">
        <div class="card"><div class="label">Active Slice</div><div class="value" id="roadmapActive">-</div></div>
        <div class="card"><div class="label">Next Slice</div><div class="value" id="roadmapNext">-</div></div>
      </div>
      <div class="roadmap-list" id="roadmapList"></div>
      <div style="margin-top:12px">
        <div class="label">Auto Runner</div>
        <pre class="compact" id="autoRunner">No background auto runner.</pre>
      </div>
    </div>
  </main>
  <script>
    const params = new URLSearchParams(location.search);
    const repoInput = document.getElementById('repo');
    repoInput.value = params.get('repo') || '/Users/eric/ai-content-checker';
    let selectedRun = null;
    let statusData = null;
    let currentPromptText = '';
    let selectedDecisionSource = null;
    let selectedDecisionId = null;
    let selectedDecisionPrompt = '';

    function repo() { return repoInput.value.trim(); }
    function pillClass(state) {
      if (state === 'DONE' || state === 'IDLE') return 'pill good';
      if (state === 'FAILED' || state === 'BLOCKED_HUMAN' || state === 'BLOCKED_WORKER') return 'pill bad';
      return 'pill warn';
    }
    async function getJson(url) {
      const res = await fetch(url);
      return await res.json();
    }
    async function postAction(payload) {
      const res = await fetch('/api/action', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({...payload, repo: repo()})
      });
      const data = await res.json();
      if (!data.ok) alert(data.error || 'Action failed');
      await refresh();
      return data;
    }
    async function syncInbox(silent) {
      const activeRun = statusData && statusData.state && statusData.state.active_run_id;
      const res = await fetch('/api/action', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({action: 'sync_inbox', repo: repo(), run_id: activeRun || undefined})
      });
      const data = await res.json();
      if (!data.ok && !silent) alert(data.error || 'Inbox sync failed');
      await refresh();
      return data;
    }
    function card(label, value) {
      return `<div class="card"><div class="label">${escapeHtml(label)}</div><div class="value">${escapeHtml(value ?? '-')}</div></div>`;
    }
    function escapeHtml(value) {
      return String(value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }
    function formatDuration(seconds) {
      if (seconds === null || seconds === undefined) return '-';
      const value = Number(seconds);
      if (!Number.isFinite(value)) return '-';
      if (value < 60) return `${value}s`;
      const minutes = Math.floor(value / 60);
      const rest = value % 60;
      if (minutes < 60) return rest ? `${minutes}m ${rest}s` : `${minutes}m`;
      const hours = Math.floor(minutes / 60);
      const minuteRest = minutes % 60;
      return minuteRest ? `${hours}h ${minuteRest}m` : `${hours}h`;
    }
    function runtimeTone(active) {
      const status = active && active.runtime_status;
      if (status === 'RUNNING') return 'running';
      if (status === 'RUNNING_QUIET' || status === 'RUNNING_UNKNOWN_HEARTBEAT') return 'quiet';
      if (status && status.startsWith('STALE')) return 'stale';
      return 'idle';
    }
    function runtimeLabel(status) {
      if (status === 'RUNNING') return 'RUNNING';
      if (status === 'RUNNING_QUIET') return 'RUNNING · heartbeat quiet';
      if (status === 'STALE_HEARTBEAT') return 'STALE · heartbeat old';
      if (status === 'STALE_PROCESS_MISSING') return 'STALE · pid missing';
      if (status === 'RUNNING_UNKNOWN_HEARTBEAT') return 'RUNNING · heartbeat unknown';
      return status || 'IDLE';
    }
    function agentCardValue(activity, state) {
      const active = (activity || {}).active;
      const last = (activity || {}).last;
      if (active) {
        return `${active.agent || '-'} ${runtimeLabel(active.runtime_status)} · heartbeat ${formatDuration(active.heartbeat_age_seconds)} ago · pid ${active.pid || '-'}`;
      }
      if (last) {
        return `${last.agent || '-'} ${last.status || '-'} · ${formatDuration(last.completed_age_seconds)} ago · exit ${last.exit_code ?? '-'}`;
      }
      if (['CLAUDE_WORKING', 'CODEX_REVIEWING'].includes(state)) {
        return 'working · heartbeat unavailable';
      }
      return '-';
    }
    function renderAgentRuntime(activity, state) {
      const el = document.getElementById('agentRuntime');
      const active = (activity || {}).active;
      const last = (activity || {}).last;
      if (active) {
        const tone = runtimeTone(active);
        el.className = `agent-runtime ${tone}`;
        el.innerHTML = `
          <div class="runtime-head">
            <div>
              <div class="label">Agent Runtime</div>
              <div class="runtime-agent">${escapeHtml(active.agent || '-')} · ${escapeHtml(active.cwd || '')}</div>
            </div>
            <div class="runtime-status">
              <span class="runtime-dot ${tone}"></span>
              ${escapeHtml(runtimeLabel(active.runtime_status))}
            </div>
          </div>
          <div class="runtime-grid">
            <div class="runtime-metric"><div class="label">Heartbeat</div><div class="value">${escapeHtml(formatDuration(active.heartbeat_age_seconds))} ago</div></div>
            <div class="runtime-metric"><div class="label">Heartbeat Count</div><div class="value">${escapeHtml(active.heartbeat_count ?? 0)}</div></div>
            <div class="runtime-metric"><div class="label">PID</div><div class="value">${escapeHtml(active.pid || '-')} · ${escapeHtml(active.pid_state || '-')}</div></div>
            <div class="runtime-metric"><div class="label">Elapsed</div><div class="value">${escapeHtml(formatDuration(active.elapsed_seconds))}</div></div>
          </div>
          <div class="muted">${escapeHtml(active.runtime_hint || '')}</div>
        `;
        return;
      }
      if (['CLAUDE_WORKING', 'CODEX_REVIEWING'].includes(state)) {
        el.className = 'agent-runtime quiet';
        const label = state === 'CODEX_REVIEWING' ? 'Manual Codex handoff expected' : 'Manual Claude handoff or live subprocess expected';
        el.innerHTML = `
          <div class="runtime-head">
            <div>
              <div class="label">Agent Runtime</div>
              <div class="runtime-agent">${escapeHtml(label)}</div>
            </div>
            <div class="runtime-status"><span class="runtime-dot quiet"></span>NO SUBPROCESS HEARTBEAT</div>
          </div>
          <div class="muted">No *_active.json heartbeat is visible. In Shadow/Assisted Mode this means the prompt is waiting in the external worker chat; in full-auto mode it means the worker has not started or did not leave a heartbeat marker.</div>
        `;
        return;
      }
      if (last) {
        el.className = 'agent-runtime completed';
        el.innerHTML = `
          <div class="runtime-head">
            <div>
              <div class="label">Agent Runtime</div>
              <div class="runtime-agent">${escapeHtml(last.agent || '-')} finished</div>
            </div>
            <div class="runtime-status"><span class="runtime-dot"></span>${escapeHtml(last.status || 'COMPLETED')}</div>
          </div>
          <div class="runtime-grid">
            <div class="runtime-metric"><div class="label">Completed</div><div class="value">${escapeHtml(formatDuration(last.completed_age_seconds))} ago</div></div>
            <div class="runtime-metric"><div class="label">Exit Code</div><div class="value">${escapeHtml(last.exit_code ?? '-')}</div></div>
            <div class="runtime-metric"><div class="label">Stdout</div><div class="value">${escapeHtml(last.stdout_path || '-')}</div></div>
            <div class="runtime-metric"><div class="label">Result</div><div class="value">${escapeHtml(last.result_path || '-')}</div></div>
          </div>
        `;
        return;
      }
      el.className = 'agent-runtime';
      el.textContent = 'Agent runtime: idle. No Claude/Codex process is currently tracked for this run.';
    }
    function workerTone(agent) {
      if (agent && agent.active) return 'running';
      const status = agent && agent.last && agent.last.status;
      if (status === 'PASSED') return 'running';
      if (status === 'TIMEOUT') return 'timeout';
      if (status === 'FAILED' || status === 'ERROR') return 'failed';
      return '';
    }
    function workerStatusLabel(agent) {
      if (!agent) return 'UNKNOWN';
      if (!agent.executable_path) return 'CLI NOT FOUND';
      if (agent.active) {
        const heartbeat = agent.active.last_seen_at ? ` · heartbeat ${formatDuration(agent.active.file_age_seconds)} ago` : '';
        return `RUNNING${heartbeat}`;
      }
      if (agent.last) {
        return `${agent.last.status || 'UNKNOWN'} · ${formatDuration(agent.last.completed_age_seconds)} ago`;
      }
      return 'NOT CHECKED';
    }
    function workerDetails(agent) {
      if (!agent) return '-';
      const lines = [];
      lines.push(`Executable: ${agent.executable_path || agent.executable || '-'}`);
      if (agent.active) {
        lines.push(`Check: ${agent.active.check_id || '-'}`);
        lines.push(`PID: ${agent.active.pid || '-'} · heartbeat #${agent.active.heartbeat_count || 0}`);
        if (agent.active.last_stdout_line) lines.push(`stdout: ${agent.active.last_stdout_line}`);
        if (agent.active.last_stderr_line) lines.push(`stderr: ${agent.active.last_stderr_line}`);
      } else if (agent.last) {
        lines.push(`Check: ${agent.last.check_id || '-'}`);
        lines.push(`Exit: ${agent.last.exit_code ?? '-'} · elapsed ${formatDuration(agent.last.elapsed_seconds)}`);
        if (agent.last.error) lines.push(`Error: ${agent.last.error}`);
        if (agent.last.handoff_json) {
          const handoff = agent.last.handoff_json;
          lines.push(`Handoff: ${handoff.status || handoff.verdict || '-'} · ${handoff.next_gate || '-'}`);
          if (handoff.summary) lines.push(`summary: ${handoff.summary}`);
        }
        if (agent.last.stdout_preview) lines.push(`stdout: ${agent.last.stdout_preview}`);
        if (agent.last.stderr_preview) lines.push(`stderr: ${agent.last.stderr_preview}`);
      } else {
        lines.push('Run a smoke check to confirm Orkestrator can start this worker and parse its JSON response.');
      }
      return lines.join('\n');
    }
    function renderWorkerConnectivity(smoke) {
      const wrap = document.getElementById('workerConnectivity');
      const agents = (smoke && smoke.agents) || {};
      wrap.innerHTML = ['claude', 'codex'].map(name => {
        const agent = agents[name] || {};
        const tone = workerTone(agent);
        const dotTone = tone === 'failed' || tone === 'timeout' ? 'stale' : (tone === 'running' ? 'running' : '');
        return `
          <div class="worker-card ${tone}">
            <div class="worker-title">
              <div>
                <div class="label">Worker</div>
                <div class="worker-name">${escapeHtml(name === 'claude' ? 'Claude Code' : 'Codex Reviewer')}</div>
              </div>
              <div class="runtime-status"><span class="runtime-dot ${dotTone}"></span>${escapeHtml(workerStatusLabel(agent))}</div>
            </div>
            <pre class="compact">${escapeHtml(workerDetails(agent))}</pre>
          </div>
        `;
      }).join('');
    }
    function renderRoadmap(roadmap, autoRunner) {
      const stateEl = document.getElementById('roadmapState');
      const noteEl = document.getElementById('roadmapNote');
      const listEl = document.getElementById('roadmapList');
      document.getElementById('roadmapActive').textContent = roadmap && roadmap.active_slice_id || '-';
      document.getElementById('roadmapNext').textContent = roadmap && roadmap.next_slice_id || '-';
      if (!roadmap || !roadmap.available) {
        stateEl.textContent = 'not configured';
        noteEl.innerHTML = roadmap && roadmap.error ? `<div class="roadmap-note">${escapeHtml(roadmap.error)}</div>` : '';
        listEl.innerHTML = '<div class="run-empty">No roadmap manifest found.</div>';
      } else {
        stateEl.textContent = roadmap.manifest ? roadmap.manifest.split('/').pop() : 'manifest';
        const notes = [];
        if (roadmap.note) notes.push(roadmap.note);
        if (roadmap.target_status && roadmap.target_status.status) {
          notes.push(`Target status: ${roadmap.target_status.status}`);
        }
        noteEl.innerHTML = notes.map(note => `<div class="roadmap-note">${escapeHtml(note)}</div>`).join('');
        listEl.innerHTML = (roadmap.items || []).map(item => {
          const statusClass = item.status || 'pending';
          const activeSubstep = roadmap.active_slice_id === item.slice_id ? detectActiveSubstep(item, roadmap) : '';
          const substeps = (item.substeps || []).map(step => {
            const cls = activeSubstep && step.startsWith(activeSubstep) ? ' class="active"' : '';
            return `<li${cls}>${escapeHtml(step)}</li>`;
          }).join('');
          return `
            <div class="roadmap-item ${escapeHtml(statusClass)}">
              <div class="roadmap-head">
                <div>
                  <div class="roadmap-slice">${escapeHtml(item.slice_id)} · ${escapeHtml(statusClass.toUpperCase())}</div>
                  <div class="roadmap-title">${escapeHtml(item.title)}</div>
                </div>
              </div>
              ${item.active_note ? `<div class="label">${escapeHtml(item.active_note)}</div>` : ''}
              <ul class="roadmap-substeps">${substeps}</ul>
            </div>
          `;
        }).join('');
      }
      renderAutoRunner(autoRunner || {});
    }
    function detectActiveSubstep(item, roadmap) {
      const haystack = `${roadmap.target_status && roadmap.target_status.status || ''} ${roadmap.target_status && roadmap.target_status.latest_title || ''}`;
      const match = haystack.match(/M\d{1,2}[._-]\d+/i);
      if (!match) return '';
      return match[0].replace('_', '.').replace('-', '.').toUpperCase();
    }
    function renderAutoRunner(autoRunner) {
      const el = document.getElementById('autoRunner');
      if (!autoRunner || !autoRunner.available) {
        el.textContent = 'No background auto runner.';
        return;
      }
      const status = autoRunner.active ? 'RUNNING' : `pid ${autoRunner.pid_state || '-'}`;
      const lines = [
        `Scope: ${autoRunner.scope || '-'}`,
        `PID: ${autoRunner.pid || '-'} · ${status}`,
        `Started: ${autoRunner.started_at || '-'}`,
        `Log: ${autoRunner.log_path || '-'}`,
      ];
      if (autoRunner.log_tail) lines.push('', autoRunner.log_tail);
      el.textContent = lines.join('\n');
    }
    async function refresh() {
      statusData = await getJson(`/api/status?repo=${encodeURIComponent(repo())}`);
      document.getElementById('subtitle').textContent = `${statusData.project} · ${statusData.repo_path}`;
      const state = statusData.state.state;
      const pill = document.getElementById('statePill');
      pill.className = pillClass(state);
      pill.textContent = state;
      document.getElementById('cards').innerHTML = [
        card('Project', statusData.project),
        card('Run', statusData.state.active_run_id || '-'),
        card('Agent', agentCardValue(statusData.activity, state)),
        card('Loops', `${statusData.state.loop_count}/${statusData.state.max_loops}`),
        card('Vault', statusData.vault_path)
      ].join('');
      renderAgentRuntime(statusData.activity || {}, state);
      renderWorkerConnectivity(statusData.worker_smoke || {});
      renderRoadmap(statusData.roadmap || {}, statusData.auto_runner || {});
      document.getElementById('head').textContent = `${statusData.git.branch || '-'} · ${(statusData.git.head || '').slice(0, 12)}`;
      document.getElementById('gitStatus').textContent = statusData.git.status_short || '(clean)';
      document.getElementById('diffStat').textContent = statusData.git.diff_stat || '(empty)';
      document.getElementById('operator').textContent = statusData.operator_markdown || '';
      renderInbox(statusData.inbox || {});

      const runs = await getJson(`/api/runs?repo=${encodeURIComponent(repo())}`);
      const activeRun = statusData && statusData.state && statusData.state.active_run_id;
      const activeList = document.getElementById('activeRun');
      const archivedList = document.getElementById('runs');
      const archivedDetails = document.getElementById('archivedRuns');
      const archivedCount = document.getElementById('archivedRunCount');
      activeList.innerHTML = '';
      archivedList.innerHTML = '';
      const activeRuns = (runs.runs || []).filter(run => run.active);
      const archivedRuns = (runs.runs || []).filter(run => !run.active);
      archivedCount.textContent = `${archivedRuns.length}`;
      function appendRunButton(list, run) {
        const li = document.createElement('li');
        const btn = document.createElement('button');
        btn.className = run.run_id === selectedRun ? 'active' : '';
        btn.title = `${run.run_id}\n${run.task_title_full || run.task_title || ''}`;
        const activeBadge = run.active ? ' <span class="decision-badge">Active</span>' : '';
        btn.innerHTML = `<b class="run-id">${escapeHtml(run.run_id)}</b>${activeBadge}<span class="muted run-title">${escapeHtml(run.task_title)}</span>`;
        btn.onclick = () => loadRun(run.run_id);
        li.appendChild(btn);
        list.appendChild(li);
      }
      for (const run of activeRuns) appendRunButton(activeList, run);
      if (!activeRuns.length) {
        activeList.innerHTML = '<li class="run-empty">No active run.</li>';
      }
      for (const run of archivedRuns) appendRunButton(archivedList, run);
      if (!archivedRuns.length) {
        archivedList.innerHTML = '<li class="run-empty">No inactive runs.</li>';
      }
      if (selectedRun && selectedRun !== activeRun && archivedRuns.some(run => run.run_id === selectedRun)) {
        archivedDetails.open = true;
      }
      if (!selectedRun && activeRun) await loadRun(activeRun);
      else if (!selectedRun && runs.runs.length) await loadRun(runs.runs[0].run_id);
      else if (selectedRun) await loadRun(selectedRun, {keepViewer: true});
      if (!document.getElementById('attachRun').value && (selectedRun || statusData.state.active_run_id)) {
        document.getElementById('attachRun').value = selectedRun || statusData.state.active_run_id;
      }
    }
    async function loadRun(runId, options = {}) {
      selectedRun = runId;
      document.getElementById('attachRun').value = runId;
      const data = await getJson(`/api/run?repo=${encodeURIComponent(repo())}&run_id=${encodeURIComponent(runId)}`);
      document.getElementById('runTitle').textContent = runId;
      document.getElementById('summaryGate').textContent = statusData ? statusData.state.state : '';
      document.getElementById('humanSummary').textContent = data.human_summary || 'No summary yet.';
      renderCurrentPrompt(data.current_prompt || {});
      renderDecisionGate(data.decision_gate || {});
      const files = document.getElementById('files');
      files.innerHTML = '';
      for (const file of data.files || []) {
        const btn = document.createElement('button');
        btn.textContent = file;
        btn.onclick = () => loadFile(`${data.root}/${file}`);
        files.appendChild(btn);
      }
      const firstFile = (data.files || []).find(f => f.endsWith('task.md')) || (data.files || [])[0];
      if (firstFile && !options.keepViewer) await loadFile(`${data.root}/${firstFile}`);
      await refreshRunListOnly();
    }
    async function refreshRunListOnly() {
      const runs = document.querySelectorAll('#activeRun button, #runs button');
      runs.forEach(btn => {
        btn.classList.toggle('active', btn.textContent.includes(selectedRun));
      });
    }
    async function loadFile(path) {
      const data = await getJson(`/api/file?repo=${encodeURIComponent(repo())}&path=${encodeURIComponent(path)}`);
      document.getElementById('viewer').textContent = data.content || data.error || '';
    }
    function renderInbox(inbox) {
      const files = inbox.handoff_files || {};
      const pending = inbox.pending || [];
      const lines = [];
      if (files.claude) lines.push(`Claude: ${files.claude}`);
      if (files.codex) lines.push(`Codex:  ${files.codex}`);
      if (pending.length) {
        lines.push('', `Pending (${pending.length}):`);
        for (const item of pending) lines.push(`- ${item}`);
      }
      document.getElementById('inboxPaths').textContent = lines.join('\n') || 'Waiting for active run.';
    }
    function renderCurrentPrompt(prompt) {
      currentPromptText = prompt.content || '';
      document.getElementById('promptTarget').textContent = prompt.instruction || 'No active handoff';
      document.getElementById('promptAgent').textContent = prompt.destination || prompt.agent || '-';
      document.getElementById('promptNotTarget').textContent = prompt.not_destination || '-';
      document.getElementById('promptPath').textContent = prompt.prompt_path || '-';
      document.getElementById('promptHandoff').textContent = prompt.handoff_path || '-';
      document.getElementById('currentPrompt').textContent = prompt.content || prompt.instruction || 'No prompt prepared.';
      document.getElementById('copyPrompt').disabled = !prompt.content;
    }
    function renderDecisionGate(gate) {
      const section = document.getElementById('decisionSection');
      if (!gate.available) {
        section.style.display = 'none';
        document.getElementById('currentPromptSection').style.display = '';
        document.getElementById('decisionOptions').innerHTML = '';
        document.getElementById('decisionPreviewWrap').style.display = 'none';
        selectedDecisionPrompt = '';
        return;
      }
      section.style.display = '';
      document.getElementById('currentPromptSection').style.display = 'none';
      if (selectedDecisionSource !== gate.source_run_id) {
        selectedDecisionSource = gate.source_run_id;
        selectedDecisionId = gate.existing_decision ? gate.existing_decision.decision_id : null;
      }
      document.getElementById('decisionState').textContent = `${gate.source_verdict || ''} · ${gate.source_next_gate || ''}`;
      const existing = gate.existing_decision
        ? `\n\nRecorded decision: ${gate.existing_decision.label || gate.existing_decision.decision_id}`
          + (gate.existing_decision.created_run_id ? `\nCreated run: ${gate.existing_decision.created_run_id}` : '')
        : '';
      document.getElementById('decisionSummary').textContent = `${gate.summary || gate.title || ''}${existing}`;
      const options = document.getElementById('decisionOptions');
      options.innerHTML = '';
      const existingCreatesRun = Boolean(gate.existing_decision && gate.existing_decision.created_run_id);
      for (const option of gate.options || []) {
        const isSelected = option.id === selectedDecisionId || (gate.existing_decision && option.id === gate.existing_decision.decision_id);
        const card = document.createElement('div');
        card.className = `decision-card${option.recommended ? ' recommended' : ''}${isSelected ? ' selected' : ''}`;
        const title = document.createElement('h3');
        title.textContent = option.label;
        const badges = document.createElement('div');
        badges.className = 'row';
        if (option.recommended) {
          const recommended = document.createElement('span');
          recommended.className = 'decision-badge';
          recommended.textContent = 'Recommended';
          badges.appendChild(recommended);
        }
        const check = document.createElement('span');
        check.className = 'decision-check';
        check.textContent = isSelected ? '✓ Selected' : '';
        badges.appendChild(check);
        const scenario = document.createElement('p');
        scenario.textContent = option.scenario;
        const meta = document.createElement('div');
        meta.className = 'label';
        meta.textContent = `Next agent: ${option.next_agent}`;
        const btn = document.createElement('button');
        btn.className = option.recommended ? 'good' : 'secondary';
        btn.textContent = isSelected ? 'Selected' : 'Select';
        btn.disabled = existingCreatesRun;
        btn.onclick = () => {
          selectedDecisionSource = gate.source_run_id || selectedRun;
          selectedDecisionId = option.id;
          renderDecisionGate(gate);
        };
        card.appendChild(title);
        card.appendChild(badges);
        card.appendChild(scenario);
        card.appendChild(meta);
        card.appendChild(btn);
        options.appendChild(card);
      }
      const selected = (gate.options || []).find(option => option.id === selectedDecisionId);
      const previewWrap = document.getElementById('decisionPreviewWrap');
      if (selected) {
        selectedDecisionPrompt = selected.prompt_preview || '';
        previewWrap.style.display = '';
        document.getElementById('decisionPromptPreview').textContent = selectedDecisionPrompt || selected.scenario || '';
        document.getElementById('copyDecisionPrompt').disabled = !selectedDecisionPrompt;
        const launch = document.getElementById('launchDecision');
        const canRecoverRecordedNoRun = Boolean(
          gate.existing_decision
          && !gate.existing_decision.created_run_id
          && gate.existing_decision.decision_id === selected.id
          && selected.next_agent !== 'None'
        );
        launch.disabled = Boolean(existingCreatesRun || (gate.existing_decision && !canRecoverRecordedNoRun));
        launch.textContent = existingCreatesRun
          ? 'Decision Recorded'
          : (canRecoverRecordedNoRun ? 'Create Missing Run' : (selected.button || 'Launch Selected Step'));
        launch.onclick = async () => {
          if (!selectedDecisionId || (gate.existing_decision && !canRecoverRecordedNoRun)) return;
          const data = await postAction({action: 'operator_decision', run_id: gate.source_run_id || selectedRun, decision_id: selectedDecisionId});
          const nextRun = data.result && data.result.new_run_id;
          if (nextRun) selectedRun = nextRun;
          await refresh();
        };
      } else {
        selectedDecisionPrompt = '';
        previewWrap.style.display = 'none';
      }
    }
    async function copyCurrentPrompt() {
      if (!currentPromptText) return;
      try {
        await navigator.clipboard.writeText(currentPromptText);
        document.getElementById('copyPrompt').textContent = 'Copied';
        setTimeout(() => { document.getElementById('copyPrompt').textContent = 'Copy Prompt'; }, 1200);
      } catch (err) {
        alert('Clipboard copy failed. Select the prompt text manually.');
      }
    }
    document.getElementById('refresh').onclick = refresh;
    document.getElementById('copyPrompt').onclick = copyCurrentPrompt;
    document.getElementById('copyDecisionPrompt').onclick = async () => {
      if (!selectedDecisionPrompt) return;
      try {
        await navigator.clipboard.writeText(selectedDecisionPrompt);
        document.getElementById('copyDecisionPrompt').textContent = 'Copied';
        setTimeout(() => { document.getElementById('copyDecisionPrompt').textContent = 'Copy Preview'; }, 1200);
      } catch (err) {
        alert('Clipboard copy failed. Select the preview text manually.');
      }
    };
    document.getElementById('verify').onclick = () => postAction({action: 'verify', phase: 'ui'});
    document.getElementById('syncInbox').onclick = () => syncInbox(false);
    document.getElementById('prepareNext').onclick = () => postAction({action: 'prepare_next_prompt'});
    document.getElementById('checkClaude').onclick = () => postAction({action: 'worker_smoke', agent: 'claude', timeout_seconds: 60});
    document.getElementById('checkCodex').onclick = () => postAction({action: 'worker_smoke', agent: 'codex', timeout_seconds: 60});
    document.getElementById('checkBoth').onclick = () => postAction({action: 'worker_smoke', agent: 'all', timeout_seconds: 60});
    document.getElementById('reset').onclick = () => {
      if (confirm('Reset Orkestrator state to IDLE?')) postAction({action: 'reset'});
    };
    document.getElementById('attachAgentResult').onclick = () => {
      const runId = document.getElementById('attachRun').value.trim() || selectedRun || (statusData && statusData.state.active_run_id);
      const agent = document.getElementById('attachAgent').value;
      const resultJson = document.getElementById('agentResult').value.trim();
      if (!runId) return alert('Select or enter a run id');
      if (!resultJson) return alert('Paste final JSON');
      postAction({action: agent === 'codex' ? 'attach_codex' : 'attach_claude', run_id: runId, result_json: resultJson});
    };
    document.getElementById('startDry').onclick = () => {
      const task = document.getElementById('task').value.trim();
      if (!task) return alert('Add task text or @path');
      postAction({action: 'start', task});
    };
    document.getElementById('startLive').onclick = () => {
      const task = document.getElementById('task').value.trim();
      if (!task) return alert('Add task text or @path');
      postAction({action: 'start', task, live: true, confirm: document.getElementById('liveConfirm').value});
    };
    document.getElementById('stepLive').onclick = () => {
      postAction({action: 'step', live: true, confirm: document.getElementById('liveConfirm').value});
    };
    document.getElementById('autoLive').onclick = () => {
      postAction({action: 'auto', live: true, confirm: document.getElementById('liveConfirm').value, scope: 'active', max_steps: 12});
    };
    document.getElementById('autoSliceLive').onclick = () => {
      postAction({action: 'auto_background', live: true, confirm: document.getElementById('liveConfirm').value, scope: 'slice', max_steps: 0});
    };
    document.getElementById('autoPlanLive').onclick = () => {
      postAction({action: 'auto_background', live: true, confirm: document.getElementById('liveConfirm').value, scope: 'plan', max_steps: 0});
    };
    refresh();
    setInterval(() => {
      if (document.getElementById('autoPoll').checked) syncInbox(true);
      else refresh();
    }, 7000);
  </script>
</body>
</html>
"""
