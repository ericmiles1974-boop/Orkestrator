from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
from typing import Sequence

from .config import ProjectConfig


@dataclass(frozen=True)
class ExecutorResult:
    slice_id: str
    argv: list[str]
    exit_code: int
    stdout: str
    stderr: str


def normalize_executor_slice_id(slice_id: str) -> str:
    value = (slice_id or "").strip().lower().replace("_", ".").replace("-", ".")
    if value in {"m19.2", "m19.2.controlled.execution"}:
        return "m19.2"
    raise ValueError(f"No allowlisted executor for slice {slice_id!r}")


def m19_2_executor_script_path() -> Path:
    # src/orkestrator/allowlisted_executors.py -> repo root / tools
    return Path(__file__).resolve().parents[2] / "tools" / "m19_2_manual_executor.py"


def build_m19_2_executor_argv(
    *,
    repo: Path,
    full_data_r2_key: str | None = None,
    output_dir: Path | None = None,
    execute_db: bool = False,
    apply_ingest: bool = False,
    commit_jobs: bool = False,
    stop_after_dry_run: bool = False,
) -> list[str]:
    argv = [
        sys.executable,
        str(m19_2_executor_script_path()),
        "--repo",
        str(repo),
    ]
    if output_dir is not None:
        argv.extend(["--output-dir", str(output_dir)])
    if full_data_r2_key:
        argv.extend(["--full-data-r2-key", full_data_r2_key])
    if execute_db:
        argv.append("--execute-db")
    if apply_ingest:
        argv.append("--apply")
    if commit_jobs:
        argv.append("--commit-jobs")
    if stop_after_dry_run:
        argv.append("--stop-after-dry-run")
    return argv


def run_allowlisted_executor(
    *,
    config: ProjectConfig,
    slice_id: str,
    full_data_r2_key: str | None = None,
    output_dir: Path | None = None,
    execute_db: bool = False,
    apply_ingest: bool = False,
    commit_jobs: bool = False,
    stop_after_dry_run: bool = False,
    extra_env: dict[str, str] | None = None,
) -> ExecutorResult:
    normalized = normalize_executor_slice_id(slice_id)
    if normalized != "m19.2":
        raise AssertionError("unreachable")
    argv = build_m19_2_executor_argv(
        repo=config.repo_path,
        full_data_r2_key=full_data_r2_key,
        output_dir=output_dir,
        execute_db=execute_db,
        apply_ingest=apply_ingest,
        commit_jobs=commit_jobs,
        stop_after_dry_run=stop_after_dry_run,
    )
    env = None
    if extra_env:
        import os

        env = dict(os.environ)
        env.update(extra_env)
    result = subprocess.run(
        argv,
        cwd=str(Path(__file__).resolve().parents[2]),
        env=env,
        text=True,
        capture_output=True,
    )
    return ExecutorResult(
        slice_id=normalized,
        argv=argv,
        exit_code=result.returncode,
        stdout=result.stdout,
        stderr=result.stderr,
    )


def render_argv(argv: Sequence[str]) -> str:
    return " ".join(_quote(part) for part in argv)


def _quote(value: str) -> str:
    safe = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_@%+=:,./-")
    if value and all(ch in safe for ch in value):
        return value
    return "'" + value.replace("'", "'\"'\"'") + "'"
