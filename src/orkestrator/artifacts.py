from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

from .constants import (
    AGENT_OUTPUT_DIR,
    ARTIFACTS_DIR,
    PROMPTS_DIR,
    RUNS_DIR,
    SNAPSHOTS_DIR,
)


@dataclass(frozen=True)
class RunPaths:
    root: Path
    snapshots: Path
    prompts: Path
    agent_output: Path
    artifacts: Path

    @classmethod
    def create(cls, agent_path: Path, run_id: str) -> "RunPaths":
        root = agent_path / RUNS_DIR / run_id
        paths = cls(
            root=root,
            snapshots=root / SNAPSHOTS_DIR,
            prompts=root / PROMPTS_DIR,
            agent_output=root / AGENT_OUTPUT_DIR,
            artifacts=root / ARTIFACTS_DIR,
        )
        for path in [
            paths.root,
            paths.snapshots,
            paths.prompts,
            paths.agent_output,
            paths.artifacts,
        ]:
            path.mkdir(parents=True, exist_ok=True)
        return paths

    @classmethod
    def existing(cls, agent_path: Path, run_id: str) -> "RunPaths":
        root = agent_path / RUNS_DIR / run_id
        return cls(
            root=root,
            snapshots=root / SNAPSHOTS_DIR,
            prompts=root / PROMPTS_DIR,
            agent_output=root / AGENT_OUTPUT_DIR,
            artifacts=root / ARTIFACTS_DIR,
        )


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def append_json_event(path: Path, event: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")
