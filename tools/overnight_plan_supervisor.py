#!/usr/bin/env python3
"""Wait for the active Orkestrator lock, then run full-plan auto.

Use this when an existing `auto --scope slice` is already inside a live worker
step and the operator wants the night run to continue through the remaining
roadmap once the current lock is released.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_lock_pid(lock_path: Path) -> int | None:
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def append(log_path: Path, line: str) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"{utc()} {line}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--poll-seconds", type=int, default=20)
    parser.add_argument("--stale-lock-seconds", type=int, default=900)
    args = parser.parse_args(argv)

    repo = Path(args.repo).expanduser().resolve()
    ork_root = Path(__file__).resolve().parents[1]
    agent = repo / ".agent"
    lock_path = agent / "lock"
    log_dir = ork_root / ".agent" / "overnight"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    supervisor_log = log_dir / f"{stamp}-plan-supervisor.log"
    auto_log = log_dir / f"{stamp}-plan-auto.log"

    append(supervisor_log, f"supervisor started repo={repo}")
    append(supervisor_log, f"waiting for lock={lock_path}")

    while lock_path.exists():
        pid = read_lock_pid(lock_path)
        age = time.time() - lock_path.stat().st_mtime
        if pid is not None and not pid_is_alive(pid) and age >= args.stale_lock_seconds:
            append(supervisor_log, f"removing stale lock pid={pid} age_seconds={int(age)}")
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass
            break
        append(supervisor_log, f"lock still active pid={pid or '-'} age_seconds={int(age)}")
        time.sleep(max(5, args.poll_seconds))

    state_path = agent / "state.json"
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            append(
                supervisor_log,
                "starting plan auto from "
                f"state={state.get('state')} run={state.get('active_run_id')}",
            )
        except Exception as exc:
            append(supervisor_log, f"could not read state before start: {exc}")

    env = dict(os.environ)
    env["PYTHONPATH"] = "src"
    command = [
        "/usr/bin/python3",
        "-m",
        "orkestrator",
        "--repo",
        str(repo),
        "auto",
        "--live",
        "--scope",
        "plan",
        "--max-steps",
        "0",
    ]
    append(supervisor_log, "exec " + " ".join(command))
    with auto_log.open("a", encoding="utf-8") as out:
        out.write(f"{utc()} START {' '.join(command)}\n")
        out.flush()
        proc = subprocess.Popen(
            command,
            cwd=str(ork_root),
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
            text=True,
        )
        code = proc.wait()
        out.write(f"{utc()} EXIT {code}\n")
    append(supervisor_log, f"plan auto exited code={code} log={auto_log}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
