from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
try:  # Python 3.11+
    import tomllib  # type: ignore
except ModuleNotFoundError:  # pragma: no cover - exercised on older system Pythons
    tomllib = None

from .constants import (
    CONFIG_NAME,
    DEFAULT_AGENT_DIR,
    DEFAULT_FORBIDDEN_PATTERNS,
    DEFAULT_MAX_LOOPS,
    DEFAULT_REQUIRED_START_FILES,
)


@dataclass
class AgentCommand:
    executable: str
    args: list[str] = field(default_factory=list)
    sandbox: str | None = None


@dataclass
class ReadOnlyProbeConfig:
    enabled: bool = False
    run_before_codex: bool = True
    railway_status: bool = False
    db_snapshot: bool = False
    timeout_seconds: int = 120
    python_executable: str = ".venv/bin/python"


@dataclass
class ProjectConfig:
    project: str
    repo_path: Path
    vault_path: Path
    agent_dir: str = DEFAULT_AGENT_DIR
    max_loops: int = DEFAULT_MAX_LOOPS
    dry_run_default: bool = True
    required_start_files: list[str] = field(default_factory=lambda: list(DEFAULT_REQUIRED_START_FILES))
    forbidden_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_FORBIDDEN_PATTERNS))
    test_commands: list[str] = field(default_factory=list)
    claude: AgentCommand = field(default_factory=lambda: AgentCommand("claude", ["-p", "--output-format", "json"]))
    codex: AgentCommand = field(default_factory=lambda: AgentCommand("codex", ["exec", "-s", "read-only"]))
    readonly_probe: ReadOnlyProbeConfig = field(default_factory=ReadOnlyProbeConfig)

    @property
    def agent_path(self) -> Path:
        return self.repo_path / self.agent_dir

    @property
    def config_path(self) -> Path:
        return self.agent_path / CONFIG_NAME

    @property
    def state_path(self) -> Path:
        return self.agent_path / "state.json"

    @classmethod
    def load(cls, repo_path: Path, config_path: Path | None = None) -> "ProjectConfig":
        repo_path = repo_path.expanduser().resolve()
        path = config_path or (repo_path / DEFAULT_AGENT_DIR / CONFIG_NAME)
        data = load_toml(path.read_text(encoding="utf-8"))
        return cls.from_dict(data, repo_path=repo_path)

    @classmethod
    def from_dict(cls, data: dict, *, repo_path: Path | None = None) -> "ProjectConfig":
        project_data = data.get("project", {})
        paths_data = data.get("paths", {})
        safety_data = data.get("safety", {})
        agents_data = data.get("agents", {})
        verification_data = data.get("verification", {})
        probe_data = data.get("readonly_probe", {})

        resolved_repo = Path(paths_data.get("repo_path") or repo_path or ".").expanduser().resolve()
        vault_value = paths_data.get("vault_path")
        if not vault_value:
            raise ValueError("paths.vault_path is required")
        vault_path = Path(vault_value).expanduser().resolve()

        claude_data = agents_data.get("claude", {})
        codex_data = agents_data.get("codex", {})

        return cls(
            project=project_data.get("name", "Unnamed"),
            repo_path=resolved_repo,
            vault_path=vault_path,
            agent_dir=paths_data.get("agent_dir", DEFAULT_AGENT_DIR),
            max_loops=int(project_data.get("max_loops", DEFAULT_MAX_LOOPS)),
            dry_run_default=bool(project_data.get("dry_run_default", True)),
            required_start_files=list(project_data.get("required_start_files", DEFAULT_REQUIRED_START_FILES)),
            forbidden_patterns=list(safety_data.get("forbidden_patterns", DEFAULT_FORBIDDEN_PATTERNS)),
            test_commands=list(verification_data.get("test_commands", [])),
            claude=AgentCommand(
                executable=claude_data.get("executable", "claude"),
                args=list(claude_data.get("args", ["-p", "--output-format", "json"])),
                sandbox=claude_data.get("sandbox"),
            ),
            codex=AgentCommand(
                executable=codex_data.get("executable", "codex"),
                args=list(codex_data.get("args", ["exec", "-s", "read-only"])),
                sandbox=codex_data.get("sandbox", "read-only"),
            ),
            readonly_probe=ReadOnlyProbeConfig(
                enabled=bool(probe_data.get("enabled", False)),
                run_before_codex=bool(probe_data.get("run_before_codex", True)),
                railway_status=bool(probe_data.get("railway_status", False)),
                db_snapshot=bool(probe_data.get("db_snapshot", False)),
                timeout_seconds=int(probe_data.get("timeout_seconds", 120)),
                python_executable=str(probe_data.get("python_executable", ".venv/bin/python")),
            ),
        )


def render_default_config(project: str, repo_path: Path, vault_path: Path) -> str:
    repo = repo_path.expanduser().resolve()
    vault = vault_path.expanduser().resolve()
    forbidden = "\n".join(f'  "{item}",' for item in DEFAULT_FORBIDDEN_PATTERNS)
    required = "\n".join(f'  "{item}",' for item in DEFAULT_REQUIRED_START_FILES)
    return f"""# Orkestrator project config.

[project]
name = "{project}"
max_loops = {DEFAULT_MAX_LOOPS}
dry_run_default = true
required_start_files = [
{required}
]

[paths]
repo_path = "{repo}"
vault_path = "{vault}"
agent_dir = ".agent"

[agents.claude]
executable = "claude"
args = ["-p", "--output-format", "json", "--permission-mode", "bypassPermissions"]

[agents.codex]
executable = "codex"
args = ["exec", "-s", "read-only"]
sandbox = "read-only"

[verification]
test_commands = []

[readonly_probe]
enabled = false
run_before_codex = true
railway_status = false
db_snapshot = false
timeout_seconds = 120
python_executable = ".venv/bin/python"

[safety]
forbidden_patterns = [
{forbidden}
]
"""


def load_toml(text: str) -> dict:
    if tomllib is not None:
        return tomllib.loads(text)
    return parse_simple_toml(text)


def parse_simple_toml(text: str) -> dict:
    """Parse the small TOML subset Orkestrator writes by default.

    This keeps the CLI usable on older system Python builds without adding a
    runtime dependency. It intentionally supports only sections, strings,
    integers, booleans, and string arrays.
    """
    data: dict = {}
    current: dict = data
    pending_key: str | None = None
    pending_values: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if pending_key is not None:
            if line.startswith("]"):
                current[pending_key] = pending_values
                pending_key = None
                pending_values = []
                continue
            value = line.rstrip(",")
            if value:
                pending_values.append(_parse_scalar(value))
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line.strip("[]")
            current = data
            for part in section.split("."):
                current = current.setdefault(part, {})
            continue
        if "=" not in line:
            continue
        key, value = [part.strip() for part in line.split("=", 1)]
        if value == "[":
            pending_key = key
            pending_values = []
            continue
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            if not inner:
                current[key] = []
            else:
                current[key] = [_parse_scalar(part.strip()) for part in inner.split(",") if part.strip()]
            continue
        current[key] = _parse_scalar(value)
    if pending_key is not None:
        current[pending_key] = pending_values
    return data


def _parse_scalar(value: str):
    cleaned = value.split("#", 1)[0].strip().rstrip(",")
    if cleaned.startswith('"') and cleaned.endswith('"'):
        return cleaned[1:-1]
    if cleaned in {"true", "false"}:
        return cleaned == "true"
    try:
        return int(cleaned)
    except ValueError:
        return cleaned
