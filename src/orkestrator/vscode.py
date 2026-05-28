from __future__ import annotations

import json
from pathlib import Path


def render_tasks_json() -> str:
    data = {
        "version": "2.0.0",
        "tasks": [
            {
                "label": "Orkestrator: status",
                "type": "shell",
                "command": "python -m orkestrator status",
                "problemMatcher": [],
            },
            {
                "label": "Orkestrator: dry-run task",
                "type": "shell",
                "command": "python -m orkestrator run '${input:orkTask}' --dry-run",
                "problemMatcher": [],
            },
            {
                "label": "Orkestrator: step",
                "type": "shell",
                "command": "python -m orkestrator step",
                "problemMatcher": [],
            },
            {
                "label": "Orkestrator: verify",
                "type": "shell",
                "command": "python -m orkestrator verify",
                "problemMatcher": [],
            },
        ],
        "inputs": [
            {
                "id": "orkTask",
                "type": "promptString",
                "description": "Task for Claude/Codex orchestration",
            }
        ],
    }
    return json.dumps(data, indent=2) + "\n"


def write_vscode_tasks(repo_path: Path) -> Path:
    vscode_dir = repo_path / ".vscode"
    vscode_dir.mkdir(parents=True, exist_ok=True)
    path = vscode_dir / "tasks.json"
    path.write_text(render_tasks_json(), encoding="utf-8")
    return path
