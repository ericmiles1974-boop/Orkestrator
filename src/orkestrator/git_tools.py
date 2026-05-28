from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

from .processes import run_process


@dataclass
class GitSnapshot:
    repo_path: str
    is_git_repo: bool
    branch: str | None
    head: str | None
    status_short: str
    diff_stat: str
    untracked: list[str]

    @property
    def dirty(self) -> bool:
        return bool(self.status_short.strip())

    def to_dict(self) -> dict:
        return asdict(self)


def _git(repo_path: Path, *args: str) -> tuple[int, str, str]:
    result = run_process(["git", *args], cwd=repo_path)
    return result.exit_code, result.stdout.strip(), result.stderr.strip()


def capture_git_snapshot(repo_path: Path) -> GitSnapshot:
    code, root, _ = _git(repo_path, "rev-parse", "--show-toplevel")
    if code != 0:
        return GitSnapshot(
            repo_path=str(repo_path),
            is_git_repo=False,
            branch=None,
            head=None,
            status_short="",
            diff_stat="",
            untracked=[],
        )

    _, branch, _ = _git(repo_path, "branch", "--show-current")
    _, head, _ = _git(repo_path, "rev-parse", "HEAD")
    _, status, _ = _git(repo_path, "status", "--short")
    _, diff_stat, _ = _git(repo_path, "diff", "--stat")
    _, untracked_raw, _ = _git(repo_path, "ls-files", "--others", "--exclude-standard")
    return GitSnapshot(
        repo_path=root or str(repo_path),
        is_git_repo=True,
        branch=branch or None,
        head=head or None,
        status_short=status,
        diff_stat=diff_stat,
        untracked=[line for line in untracked_raw.splitlines() if line.strip()],
    )


def changed_paths_from_status(status_short: str) -> list[str]:
    paths: list[str] = []
    for line in status_short.splitlines():
        if len(line) >= 4:
            paths.append(line[3:].strip())
    return paths
