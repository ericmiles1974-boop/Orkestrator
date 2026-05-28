from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
import json
from pathlib import Path
import re

from .constants import DEFAULT_MAX_LOOPS, SCHEMA_VERSION


class MachineState(str, Enum):
    IDLE = "IDLE"
    CLAUDE_WORKING = "CLAUDE_WORKING"
    VERIFYING_CLAUDE_OUTPUT = "VERIFYING_CLAUDE_OUTPUT"
    READY_FOR_CODEX = "READY_FOR_CODEX"
    CODEX_REVIEWING = "CODEX_REVIEWING"
    VERIFYING_CODEX_OUTPUT = "VERIFYING_CODEX_OUTPUT"
    READY_FOR_CLAUDE_CONTINUATION = "READY_FOR_CLAUDE_CONTINUATION"
    READY_FOR_CLAUDE_FIX = "READY_FOR_CLAUDE_FIX"
    AWAITING_OPERATOR_APPROVAL = "AWAITING_OPERATOR_APPROVAL"
    BLOCKED_HUMAN = "BLOCKED_HUMAN"
    BLOCKED_WORKER = "BLOCKED_WORKER"
    DONE = "DONE"
    FAILED = "FAILED"


ALLOWED_TRANSITIONS: dict[MachineState, set[MachineState]] = {
    MachineState.IDLE: {MachineState.CLAUDE_WORKING},
    MachineState.CLAUDE_WORKING: {
        MachineState.VERIFYING_CLAUDE_OUTPUT,
        MachineState.AWAITING_OPERATOR_APPROVAL,
        MachineState.FAILED,
        MachineState.BLOCKED_HUMAN,
    },
    MachineState.VERIFYING_CLAUDE_OUTPUT: {
        MachineState.CLAUDE_WORKING,
        MachineState.READY_FOR_CODEX,
        MachineState.DONE,
        MachineState.BLOCKED_HUMAN,
        MachineState.FAILED,
    },
    MachineState.READY_FOR_CODEX: {MachineState.CODEX_REVIEWING},
    MachineState.CODEX_REVIEWING: {
        MachineState.VERIFYING_CODEX_OUTPUT,
        MachineState.FAILED,
        MachineState.BLOCKED_HUMAN,
        MachineState.BLOCKED_WORKER,
    },
    MachineState.VERIFYING_CODEX_OUTPUT: {
        MachineState.DONE,
        MachineState.READY_FOR_CLAUDE_CONTINUATION,
        MachineState.READY_FOR_CLAUDE_FIX,
        MachineState.BLOCKED_HUMAN,
        MachineState.BLOCKED_WORKER,
        MachineState.FAILED,
    },
    MachineState.READY_FOR_CLAUDE_CONTINUATION: {
        MachineState.CLAUDE_WORKING,
        MachineState.BLOCKED_HUMAN,
    },
    MachineState.READY_FOR_CLAUDE_FIX: {
        MachineState.CLAUDE_WORKING,
        MachineState.BLOCKED_HUMAN,
    },
    MachineState.AWAITING_OPERATOR_APPROVAL: {
        MachineState.CLAUDE_WORKING,
        MachineState.READY_FOR_CODEX,
        MachineState.BLOCKED_HUMAN,
        MachineState.FAILED,
    },
    MachineState.BLOCKED_HUMAN: {
        MachineState.IDLE,
        MachineState.CLAUDE_WORKING,
        MachineState.AWAITING_OPERATOR_APPROVAL,
        MachineState.READY_FOR_CODEX,
        MachineState.DONE,
        MachineState.FAILED,
    },
    MachineState.BLOCKED_WORKER: {
        MachineState.IDLE,
        MachineState.CLAUDE_WORKING,
        MachineState.READY_FOR_CODEX,
        MachineState.BLOCKED_HUMAN,
        MachineState.FAILED,
    },
    MachineState.DONE: {MachineState.IDLE},
    MachineState.FAILED: {MachineState.IDLE},
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def slugify(value: str, max_len: int = 56) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", value.strip().lower()).strip("-")
    return (cleaned or "task")[:max_len].strip("-") or "task"


def new_run_id(title: str, now: datetime | None = None) -> str:
    current = now or datetime.now(timezone.utc)
    stamp = current.strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{slugify(title)}"


@dataclass
class OrkestratorState:
    schema_version: int
    project: str
    state: str
    active_run_id: str | None
    loop_count: int
    max_loops: int
    last_transition: str
    last_error: str | None = None

    @classmethod
    def initial(cls, project: str, max_loops: int = DEFAULT_MAX_LOOPS) -> "OrkestratorState":
        return cls(
            schema_version=SCHEMA_VERSION,
            project=project,
            state=MachineState.IDLE.value,
            active_run_id=None,
            loop_count=0,
            max_loops=max_loops,
            last_transition=utc_now(),
        )

    @classmethod
    def load(cls, path: Path) -> "OrkestratorState":
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(**data)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(asdict(self), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    @property
    def machine_state(self) -> MachineState:
        return MachineState(self.state)

    def transition(
        self,
        target: MachineState,
        *,
        run_id: str | None = None,
        error: str | None = None,
        increment_loop: bool = False,
    ) -> None:
        current = self.machine_state
        if target not in ALLOWED_TRANSITIONS[current]:
            raise ValueError(f"Invalid transition: {current.value} -> {target.value}")
        self.state = target.value
        if run_id is not None:
            self.active_run_id = run_id
        if increment_loop:
            self.loop_count += 1
        self.last_error = error
        self.last_transition = utc_now()

    def reset_to_idle(self) -> None:
        self.state = MachineState.IDLE.value
        self.active_run_id = None
        self.loop_count = 0
        self.last_error = None
        self.last_transition = utc_now()
