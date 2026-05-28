from __future__ import annotations

from pathlib import Path
import os

from .constants import LOCK_NAME


class AgentLock:
    def __init__(self, agent_path: Path) -> None:
        self.path = agent_path / LOCK_NAME
        self.fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            self.fd = os.open(str(self.path), flags)
        except FileExistsError as exc:
            raise RuntimeError(f"Orkestrator lock already exists: {self.path}") from exc
        os.write(self.fd, str(os.getpid()).encode("utf-8"))

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    def __enter__(self) -> "AgentLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
