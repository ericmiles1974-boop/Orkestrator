from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Sequence


CLI_PATH_PREFIXES = (
    "/usr/local/bin",
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
)


@dataclass
class ProcessResult:
    command: list[str] | str
    cwd: str
    exit_code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def to_dict(self) -> dict:
        return asdict(self)


def run_process(
    command: Sequence[str],
    *,
    cwd: Path,
    timeout: int | None = None,
    active_path: Path | None = None,
    active_payload: dict | None = None,
    live_stdout_path: Path | None = None,
    live_stderr_path: Path | None = None,
) -> ProcessResult:
    command_list = list(command)
    env = cli_env()
    if command_list:
        command_list[0] = resolve_cli_executable(command_list[0], env=env)
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    live_state = _initial_live_state(
        live_stdout_path=live_stdout_path,
        live_stderr_path=live_stderr_path,
    )
    proc = subprocess.Popen(
        command_list,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    if active_path is None and live_stdout_path is None and live_stderr_path is None:
        stdout, stderr = proc.communicate(timeout=timeout)
        return ProcessResult(
            command=command_list,
            cwd=str(cwd),
            exit_code=proc.returncode,
            stdout=stdout,
            stderr=stderr,
        )
    if active_path is not None:
        payload = {
            "status": "RUNNING",
            "pid": proc.pid,
            "command": command_list,
            "cwd": str(cwd),
            "started_at": started,
            "last_seen_at": started,
            "heartbeat_count": 0,
        }
        payload.update(_live_state_payload(live_state))
        payload.update(active_payload or {})
        active_path.parent.mkdir(parents=True, exist_ok=True)
        active_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    stdout, stderr = _stream_with_heartbeat(
        proc,
        timeout=timeout,
        active_path=active_path,
        active_payload=active_payload,
        started=started,
        command_list=command_list,
        cwd=cwd,
        live_state=live_state,
    )
    return ProcessResult(
        command=command_list,
        cwd=str(cwd),
        exit_code=proc.returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _initial_live_state(
    *,
    live_stdout_path: Path | None,
    live_stderr_path: Path | None,
) -> dict:
    for path in [live_stdout_path, live_stderr_path]:
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")
    return {
        "lock": threading.Lock(),
        "stdout_chunks": [],
        "stderr_chunks": [],
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "stdout_lines": 0,
        "stderr_lines": 0,
        "last_stdout_line": "",
        "last_stderr_line": "",
        "last_output_at": None,
        "live_stdout_path": str(live_stdout_path) if live_stdout_path is not None else None,
        "live_stderr_path": str(live_stderr_path) if live_stderr_path is not None else None,
    }


def _stream_with_heartbeat(
    proc: subprocess.Popen[str],
    *,
    timeout: int | None,
    active_path: Path | None,
    active_payload: dict | None,
    started: str,
    command_list: list[str],
    cwd: Path,
    live_state: dict,
) -> tuple[str, str]:
    deadline = time.monotonic() + timeout if timeout is not None else None
    heartbeat_count = 0
    stdout_thread = threading.Thread(
        target=_read_pipe,
        args=(proc.stdout, "stdout", live_state),
        name=f"orkestrator-stdout-{proc.pid}",
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_read_pipe,
        args=(proc.stderr, "stderr", live_state),
        name=f"orkestrator-stderr-{proc.pid}",
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            proc.kill()
            proc.wait()
            stdout_thread.join(timeout=1)
            stderr_thread.join(timeout=1)
            _close_pipe(proc.stdout)
            _close_pipe(proc.stderr)
            raise subprocess.TimeoutExpired(command_list, timeout)
        if proc.poll() is not None:
            stdout_thread.join(timeout=2)
            stderr_thread.join(timeout=2)
            _close_pipe(proc.stdout)
            _close_pipe(proc.stderr)
            return _live_output(live_state, "stdout"), _live_output(live_state, "stderr")

        heartbeat_count += 1
        if active_path is not None:
            payload = {
                "status": "RUNNING",
                "pid": proc.pid,
                "command": command_list,
                "cwd": str(cwd),
                "started_at": started,
                "last_seen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "heartbeat_count": heartbeat_count,
            }
            payload.update(_live_state_payload(live_state))
            payload.update(active_payload or {})
            active_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        time.sleep(2.0)


def _close_pipe(pipe) -> None:
    if pipe is None:
        return
    try:
        pipe.close()
    except OSError:
        pass


def _read_pipe(pipe, stream_name: str, live_state: dict) -> None:
    if pipe is None:
        return
    path_key = f"live_{stream_name}_path"
    chunks_key = f"{stream_name}_chunks"
    bytes_key = f"{stream_name}_bytes"
    lines_key = f"{stream_name}_lines"
    last_line_key = f"last_{stream_name}_line"
    path_value = live_state.get(path_key)
    live_path = Path(path_value) if path_value else None
    while True:
        chunk = pipe.readline()
        if chunk == "":
            break
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        encoded_len = len(chunk.encode("utf-8", errors="replace"))
        with live_state["lock"]:
            live_state[chunks_key].append(chunk)
            live_state[bytes_key] += encoded_len
            live_state[lines_key] += 1
            live_state[last_line_key] = _truncate_line(chunk)
            live_state["last_output_at"] = now
        if live_path is not None:
            with live_path.open("a", encoding="utf-8") as handle:
                handle.write(chunk)
                handle.flush()


def _live_output(live_state: dict, stream_name: str) -> str:
    with live_state["lock"]:
        return "".join(live_state[f"{stream_name}_chunks"])


def _live_state_payload(live_state: dict) -> dict:
    with live_state["lock"]:
        last_output_at = live_state.get("last_output_at")
        last_output_age_seconds = None
        if last_output_at:
            parsed = datetime.fromisoformat(str(last_output_at))
            last_output_age_seconds = max(0, int((datetime.now(timezone.utc) - parsed).total_seconds()))
        return {
            "live_stdout_path": live_state.get("live_stdout_path"),
            "live_stderr_path": live_state.get("live_stderr_path"),
            "stdout_bytes": live_state.get("stdout_bytes", 0),
            "stderr_bytes": live_state.get("stderr_bytes", 0),
            "stdout_lines": live_state.get("stdout_lines", 0),
            "stderr_lines": live_state.get("stderr_lines", 0),
            "last_stdout_line": live_state.get("last_stdout_line", ""),
            "last_stderr_line": live_state.get("last_stderr_line", ""),
            "last_output_at": last_output_at,
            "last_output_age_seconds": last_output_age_seconds,
        }


def _truncate_line(line: str, limit: int = 500) -> str:
    text = line.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "..."


def run_shell(
    command: str,
    *,
    cwd: Path,
    timeout: int | None = None,
) -> ProcessResult:
    proc = subprocess.run(
        command,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=True,
        check=False,
        env=cli_env(),
    )
    return ProcessResult(
        command=command,
        cwd=str(cwd),
        exit_code=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


def cli_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment that can find Homebrew/local CLIs under launchd."""
    env = dict(base or os.environ)
    path_parts = [part for part in env.get("PATH", "").split(os.pathsep) if part]
    for prefix in reversed(CLI_PATH_PREFIXES):
        if prefix not in path_parts:
            path_parts.insert(0, prefix)
    env["PATH"] = os.pathsep.join(path_parts)
    return env


def resolve_cli_executable(executable: str, *, env: dict[str, str] | None = None) -> str:
    """Resolve tool executables that are commonly hidden from non-login shells."""
    path = Path(executable).expanduser()
    if path.is_absolute() or "/" in executable:
        if path.exists():
            return str(path)
        fallback = _vscode_codex_executable() if path.name == "codex" else None
        return str(fallback) if fallback else executable
    found = shutil.which(executable, path=(env or cli_env()).get("PATH"))
    if found:
        return found
    if executable == "codex":
        fallback = _vscode_codex_executable()
        if fallback:
            return str(fallback)
    return executable


def _vscode_codex_executable() -> Path | None:
    candidates: list[Path] = []
    for extensions_root in [
        Path.home() / ".vscode" / "extensions",
        Path.home() / ".vscode-insiders" / "extensions",
    ]:
        if not extensions_root.exists():
            continue
        candidates.extend(
            path
            for path in extensions_root.glob("openai.chatgpt-*/bin/macos-*/codex")
            if path.is_file()
        )
    if not candidates:
        return None
    return max(candidates, key=lambda path: (path.stat().st_mtime, str(path)))
