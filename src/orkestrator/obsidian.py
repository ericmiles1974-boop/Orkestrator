from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
import re

from .state import slugify


@dataclass
class ObsidianLog:
    number: int
    path: Path
    title: str
    status: str

    @property
    def wiki_link(self) -> str:
        rel = self.path.with_suffix("").name
        return f"[[logs/{rel}]]"


def next_log_number(vault_path: Path) -> int:
    logs_dir = vault_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    max_seen = 0
    for path in logs_dir.glob("*.md"):
        match = re.match(r"^(\d{3})-", path.name)
        if match:
            max_seen = max(max_seen, int(match.group(1)))
    return max_seen + 1


def write_obsidian_log(
    *,
    vault_path: Path,
    title: str,
    body: str,
    actor: str = "Orkestrator",
    status: str = "DONE",
    created: date | None = None,
) -> ObsidianLog:
    current = created or date.today()
    number = next_log_number(vault_path)
    slug = slugify(title)
    filename = f"{number:03d}-{current.isoformat()}-{slug}.md"
    path = vault_path / "logs" / filename
    frontmatter = f"""---
type: full_turn_log
project: Orkestrator
actor: {actor}
status: {status}
created: {current.isoformat()}
---

"""
    path.write_text(frontmatter + body.rstrip() + "\n", encoding="utf-8")
    log = ObsidianLog(number=number, path=path, title=title, status=status)
    update_logs_index(vault_path, log, current)
    return log


def update_logs_index(vault_path: Path, log: ObsidianLog, current: date) -> None:
    index_path = vault_path / "logs" / "index.md"
    index_path.parent.mkdir(parents=True, exist_ok=True)
    row = f"| {log.number:03d} | {current.isoformat()} | {log.title} | {log.status} | {log.wiki_link} |"
    if not index_path.exists():
        index_path.write_text(
            "---\ntype: logs_index\nproject: Orkestrator\n---\n\n"
            "# Logs Index\n\n"
            "| # | Date | Title | Status | Link |\n"
            "|---|---|---|---|---|\n"
            f"{row}\n",
            encoding="utf-8",
        )
        return

    text = index_path.read_text(encoding="utf-8")
    if row in text:
        return
    lines = text.splitlines()
    insert_at = None
    for idx, line in enumerate(lines):
        if line.startswith("|---"):
            insert_at = idx + 1
            break
    if insert_at is None:
        lines.extend(["", "| # | Date | Title | Status | Link |", "|---|---|---|---|---|"])
        insert_at = len(lines)
    lines.insert(insert_at, row)
    index_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def render_run_log_body(
    *,
    run_id: str,
    task: str,
    result: str,
    verification_summary: str,
    next_gate: str,
) -> str:
    return f"""# Orkestrator Run - {run_id}

> Back: [[logs/index]]

## Task

```text
{task}
```

## Result

{result}

## Verification

{verification_summary}

## Next Gate

{next_gate}
"""
