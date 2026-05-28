from __future__ import annotations

from pathlib import Path

SCHEMA_VERSION = 1
DEFAULT_AGENT_DIR = ".agent"
DEFAULT_MAX_LOOPS = 3

CONFIG_NAME = "config.toml"
STATE_NAME = "state.json"
LOCK_NAME = "lock"

RUNS_DIR = "runs"
SNAPSHOTS_DIR = "snapshots"
PROMPTS_DIR = "prompts"
AGENT_OUTPUT_DIR = "agent-output"
ARTIFACTS_DIR = "artifacts"
INBOX_DIR = "inbox"

DEFAULT_REQUIRED_START_FILES = [
    "CURRENT_STATUS.md",
    "BACKLOG.md",
    "OPERATING_RULES.md",
    "logs/index.md",
]

DEFAULT_FORBIDDEN_PATTERNS = [
    "git reset --hard",
    "git checkout --",
    "rm -rf",
    "migrate_to_db.py --apply",
    "promote_baseline.py",
    "train_readiness_v2.py",
    "railway deployment up",
]

TERMINAL_STATES = {"DONE", "FAILED", "BLOCKED_HUMAN", "BLOCKED_WORKER"}


def agent_path(repo_path: Path, agent_dir: str = DEFAULT_AGENT_DIR) -> Path:
    return repo_path / agent_dir
