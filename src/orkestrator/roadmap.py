from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re

from .artifacts import write_json, write_text
from .config import ProjectConfig
from .constants import RUNS_DIR
from .state import OrkestratorState


DEFAULT_ROADMAP_MANIFEST = "docs/roadmap/m28_m32_forward_eval_retrain_manifest.json"
COMPATIBILITY_ROADMAP_MANIFESTS = (
    "docs/roadmap/m9_m23_orkestrator_overnight_manifest.json",
    "docs/roadmap/m9_m22_orkestrator_overnight_manifest.json",
    "docs/roadmap/m9_m18_orkestrator_overnight_manifest.json",
    "docs/roadmap/m9_m17_orkestrator_overnight_manifest.json",
)


@dataclass(frozen=True)
class RoadmapSlice:
    slice_id: str
    title: str
    substeps: list[str]
    covers_backlog_tasks: list[str]
    exit_decisions: list[str]
    start_substep: str | None = None

    @property
    def first_substep(self) -> str:
        return self.start_substep or (self.substeps[0] if self.substeps else f"{self.slice_id}.1 {self.title}")


@dataclass(frozen=True)
class RoadmapPlan:
    manifest_path: Path
    plan_doc: Path | None
    launch_seed_slice: str | None
    pause_after_slice_ids: frozenset[str]
    pause_after_substep_ids: frozenset[str]
    auto_forbidden_slice_ids: frozenset[str]
    slices: list[RoadmapSlice]

    def slice_ids(self) -> list[str]:
        return [item.slice_id for item in self.slices]

    def by_id(self, slice_id: str) -> RoadmapSlice | None:
        wanted = slice_id.upper()
        for item in self.slices:
            if item.slice_id.upper() == wanted:
                return item
        return None

    def index_of(self, slice_id: str | None) -> int:
        if not slice_id:
            return -1
        wanted = slice_id.upper()
        for index, item in enumerate(self.slices):
            if item.slice_id.upper() == wanted:
                return index
        return -1

    def after_id(self, slice_id: str | None) -> RoadmapSlice | None:
        index = self.index_of(slice_id)
        if index < 0 or index + 1 >= len(self.slices):
            return None
        return self.slices[index + 1]

    def next_auto_after_id(self, slice_id: str | None) -> RoadmapSlice | None:
        index = self.index_of(slice_id)
        if index < 0:
            candidates = self.slices
        else:
            candidates = self.slices[index + 1 :]
        for item in candidates:
            if item.slice_id not in self.auto_forbidden_slice_ids:
                return item
        return None


def default_manifest_path(config: ProjectConfig) -> Path:
    for relative_path in (DEFAULT_ROADMAP_MANIFEST, *COMPATIBILITY_ROADMAP_MANIFESTS):
        path = config.vault_path / relative_path
        if path.exists():
            return path
    return config.vault_path / DEFAULT_ROADMAP_MANIFEST


def load_roadmap_plan(config: ProjectConfig, manifest_path: str | Path | None = None) -> RoadmapPlan:
    path = Path(manifest_path).expanduser().resolve() if manifest_path else default_manifest_path(config)
    data = json.loads(path.read_text(encoding="utf-8"))
    policy = data.get("policy") or {}
    plan_doc_value = data.get("plan_doc")
    plan_doc = Path(plan_doc_value).expanduser().resolve() if plan_doc_value else None
    launch_seed = (data.get("launch_seed") or {}).get("slice")
    launch_seed_slice = None
    if launch_seed:
        launch_seed_slice = detect_slice_id(str(launch_seed)) or str(launch_seed).upper()
    slices = [
        RoadmapSlice(
            slice_id=str(item.get("slice") or "").upper(),
            title=str(item.get("title") or "").strip(),
            substeps=[str(value) for value in item.get("substeps") or []],
            covers_backlog_tasks=[str(value) for value in item.get("covers_backlog_tasks") or []],
            exit_decisions=[str(value) for value in item.get("exit_decisions") or []],
            start_substep=_coerce_optional_string(item.get("start_substep") or item.get("resume_substep")),
        )
        for item in data.get("roadmap") or []
        if item.get("slice")
    ]
    if not slices:
        raise ValueError(f"Roadmap manifest has no slices: {path}")
    return RoadmapPlan(
        manifest_path=path,
        plan_doc=plan_doc,
        launch_seed_slice=launch_seed_slice,
        pause_after_slice_ids=frozenset(_policy_slice_ids(policy, "operator_pause_after_slices")),
        pause_after_substep_ids=frozenset(_policy_substep_ids(policy, "operator_pause_after_substeps")),
        auto_forbidden_slice_ids=frozenset(_auto_forbidden_slice_ids(data)),
        slices=slices,
    )


def next_roadmap_slice_for_state(config: ProjectConfig, state: OrkestratorState, plan: RoadmapPlan) -> RoadmapSlice | None:
    current = current_roadmap_slice(config=config, state=state, plan=plan)
    if current is None:
        seed = plan.launch_seed_slice
        candidate = plan.by_id(seed) if seed else plan.slices[0]
        if candidate and candidate.slice_id in plan.auto_forbidden_slice_ids:
            return plan.next_auto_after_id(candidate.slice_id)
        return candidate
    return plan.next_auto_after_id(current.slice_id)


def current_roadmap_slice(config: ProjectConfig, state: OrkestratorState, plan: RoadmapPlan) -> RoadmapSlice | None:
    if state.active_run_id:
        run_root = config.agent_path / RUNS_DIR / state.active_run_id
        found = detect_slice_id(state.active_run_id)
        if found is None and run_root.exists():
            found = detect_slice_id(_run_text_for_detection(run_root))
        if found:
            item = plan.by_id(found)
            if item is not None:
                return item

    runs_dir = config.agent_path / RUNS_DIR
    if runs_dir.exists():
        for root in sorted([path for path in runs_dir.iterdir() if path.is_dir()], reverse=True):
            found = detect_slice_id(root.name) or detect_slice_id(_run_text_for_detection(root))
            if found:
                item = plan.by_id(found)
                if item is not None:
                    return item
    return None


def current_run_substep_id(config: ProjectConfig, state: OrkestratorState) -> str | None:
    if not state.active_run_id:
        return None
    run_root = config.agent_path / RUNS_DIR / state.active_run_id
    found = detect_substep_id(state.active_run_id)
    if found is None and run_root.exists():
        found = detect_substep_id(_run_text_for_detection(run_root))
    return found


def should_pause_after_current_run(
    *,
    config: ProjectConfig,
    state: OrkestratorState,
    plan: RoadmapPlan,
) -> bool:
    substep = current_run_substep_id(config=config, state=state)
    if substep and substep in plan.pause_after_substep_ids:
        return True
    current = current_roadmap_slice(config=config, state=state, plan=plan)
    return bool(current and current.slice_id in plan.pause_after_slice_ids)


def detect_slice_id(value: str) -> str | None:
    patterns = [
        r"\bM(\d{1,2})(?:\.\d+)?\b",
        r"(?<![A-Za-z0-9])m(\d{1,2})(?:[-_]\d+)?(?![A-Za-z0-9])",
    ]
    for pattern in patterns:
        match = re.search(pattern, value, flags=re.IGNORECASE)
        if match:
            return f"M{int(match.group(1))}"
    return None


def detect_substep_id(value: str) -> str | None:
    patterns = [
        r"\bM(\d{1,2})\.(\d{1,2})\b",
        r"(?<![A-Za-z0-9])m(\d{1,2})[-_](\d{1,2})(?![A-Za-z0-9])",
    ]
    for pattern in patterns:
        match = re.search(pattern, value, flags=re.IGNORECASE)
        if match:
            return f"M{int(match.group(1))}.{int(match.group(2))}"
    return None


def _policy_slice_ids(policy: dict, key: str) -> list[str]:
    raw = policy.get(key) or []
    values = [raw] if isinstance(raw, str) else raw
    if not isinstance(values, list):
        return []
    result: list[str] = []
    for value in values:
        found = detect_slice_id(str(value))
        if found and found not in result:
            result.append(found)
    return result


def _policy_substep_ids(policy: dict, key: str) -> list[str]:
    raw = policy.get(key) or []
    values = [raw] if isinstance(raw, str) else raw
    if not isinstance(values, list):
        return []
    result: list[str] = []
    for value in values:
        found = detect_substep_id(str(value))
        if found and found not in result:
            result.append(found)
    return result


def _auto_forbidden_slice_ids(data: dict) -> list[str]:
    policy = data.get("policy") or {}
    values: list[str] = []
    for key in [
        "manual_closed_slices",
        "closed_manual_slices",
        "forbidden_auto_slices",
        "external_manual_slices",
    ]:
        raw = policy.get(key) or []
        if isinstance(raw, str):
            values.append(raw)
        elif isinstance(raw, list):
            values.extend(str(item) for item in raw)
    for item in data.get("roadmap") or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").upper()
        auto_routing = str(item.get("auto_routing") or "").upper()
        if auto_routing == "FORBIDDEN" or any(
            marker in status for marker in ("CLOSED", "RELEASED", "OPERATOR_CLOSED", "FORBIDDEN")
        ):
            values.append(str(item.get("slice") or ""))
    result: list[str] = []
    for value in values:
        found = detect_slice_id(str(value))
        if found and found not in result:
            result.append(found)
    return result


def write_next_slice_task(config: ProjectConfig, plan: RoadmapPlan, roadmap_slice: RoadmapSlice) -> Path:
    task = render_next_slice_task(config=config, plan=plan, roadmap_slice=roadmap_slice)
    path = config.agent_path / "roadmap" / f"{roadmap_slice.slice_id.lower()}_1_task.md"
    write_text(path, task.rstrip() + "\n")
    write_json(
        config.agent_path / "roadmap" / "last_next_slice.json",
        {
            "slice": roadmap_slice.slice_id,
            "title": roadmap_slice.title,
            "start_substep": roadmap_slice.first_substep,
            "task_path": str(path),
            "manifest": str(plan.manifest_path),
            "plan_doc": str(plan.plan_doc) if plan.plan_doc else None,
        },
    )
    return path


def render_next_slice_task(*, config: ProjectConfig, plan: RoadmapPlan, roadmap_slice: RoadmapSlice) -> str:
    template = _template_from_plan_doc(plan=plan, roadmap_slice=roadmap_slice)
    if template:
        return _append_roadmap_context(config=config, plan=plan, roadmap_slice=roadmap_slice, task=template)
    return _generic_slice_task(config=config, plan=plan, roadmap_slice=roadmap_slice)


def _template_from_plan_doc(*, plan: RoadmapPlan, roadmap_slice: RoadmapSlice) -> str | None:
    if plan.plan_doc is None or not plan.plan_doc.exists():
        return None
    text = plan.plan_doc.read_text(encoding="utf-8", errors="replace")
    substep = roadmap_slice.first_substep.split(" ", 1)[0]
    headings = [
        f"### Next Slice Template: {substep}",
        f"### Launch Task: {substep}",
        f"### Continuation Template: {substep}",
    ]
    for heading in headings:
        start = text.find(heading)
        if start < 0:
            continue
        fence_start = text.find("```markdown", start)
        if fence_start < 0:
            fence_start = text.find("```", start)
        if fence_start < 0:
            continue
        body_start = text.find("\n", fence_start)
        fence_end = text.find("```", body_start + 1)
        if body_start < 0 or fence_end < 0:
            continue
        template = text[body_start + 1 : fence_end].strip()
        if template:
            return template
    return None


def _append_roadmap_context(
    *,
    config: ProjectConfig,
    plan: RoadmapPlan,
    roadmap_slice: RoadmapSlice,
    task: str,
) -> str:
    return (
        task.rstrip()
        + "\n\n"
        + _roadmap_context_block(config=config, plan=plan, roadmap_slice=roadmap_slice)
    )


def _generic_slice_task(*, config: ProjectConfig, plan: RoadmapPlan, roadmap_slice: RoadmapSlice) -> str:
    substep = roadmap_slice.first_substep
    next_substep = _next_substep_label(roadmap_slice=roadmap_slice, current_substep=substep)
    covered = "\n".join(f"- {item}" for item in roadmap_slice.covers_backlog_tasks) or "- See roadmap plan."
    exits = " | ".join(roadmap_slice.exit_decisions) or "DONE"
    return f"""# AI-Checker {substep}

## Goal

Start {roadmap_slice.slice_id} — {roadmap_slice.title} — from the accepted roadmap after the prior major slice closed.

## Scope

- Execute only the first substep for this major slice: `{substep}`.
- Use the roadmap plan and current target-vault status to produce the detailed implementation/review path.
- Covered backlog areas:
{covered}
- End this substep with enough evidence for Codex to choose the next safe `{next_substep}` continuation, close/defer the slice, or route to a real operator gate.

## Exit Decisions

This major slice eventually exits with one of: `{exits}`.

## Expected Final Gate

READY_FOR_CODEX_REVIEW
{_roadmap_context_block(config=config, plan=plan, roadmap_slice=roadmap_slice)}
"""


def _roadmap_context_block(*, config: ProjectConfig, plan: RoadmapPlan, roadmap_slice: RoadmapSlice) -> str:
    return f"""## Roadmap Runner Context

This task was generated by Orkestrator roadmap mode.

- Manifest: `{plan.manifest_path}`
- Plan doc: `{plan.plan_doc or '-'}`
- Target slice: `{roadmap_slice.slice_id}`
- Target repo: `{config.repo_path}`
- Target vault: `{config.vault_path}`

## Required Context

Read first:

1. `{config.vault_path / 'docs/protocols/claude_code_worker_protocol.md'}`
2. `{config.vault_path / 'OPERATING_RULES.md'}`
3. `{config.vault_path / 'docs/protocols/orkestrator_full_auto_process_protocol.md'}`
4. `{config.vault_path / 'docs/protocols/obsidian_documentation_workflow.md'}`
5. `{config.vault_path / 'docs/Claude_reply_format.md'}`
6. `{config.vault_path / 'CURRENT_STATUS.md'}`
7. `{config.vault_path / 'BACKLOG.md'}`
8. `{config.vault_path / 'logs/index.md'}`
9. `{plan.plan_doc or plan.manifest_path}`

## Roadmap Constraints

- Work only inside `{roadmap_slice.slice_id}` unless Codex explicitly closes this slice and chooses the next major slice.
- Do not create sub-sub-slices such as `{roadmap_slice.slice_id}.1.1`, `{roadmap_slice.slice_id}.2.1`, or fix-only micro-runs.
- Use only `{roadmap_slice.slice_id}.1`, `{roadmap_slice.slice_id}.2`, and `{roadmap_slice.slice_id}.3` naming inside this major slice.
- End normal intermediate work with `READY_FOR_CODEX_REVIEW`.
- Use `BLOCKED_HUMAN` only for a real operator gate under `OPERATING_RULES.md`, not for routine missing data, local writes, tests, or reviewable blockers.
"""


def _run_text_for_detection(root: Path) -> str:
    parts = [root.name]
    for rel in ["task.md", "run.json", "artifacts/source_decision.json"]:
        path = root / rel
        if path.exists() and path.is_file():
            parts.append(path.read_text(encoding="utf-8", errors="replace")[:4000])
    return "\n".join(parts)


def _coerce_optional_string(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _next_substep_label(*, roadmap_slice: RoadmapSlice, current_substep: str) -> str:
    current_id = detect_substep_id(current_substep)
    if current_id:
        for index, item in enumerate(roadmap_slice.substeps):
            if detect_substep_id(item) == current_id and index + 1 < len(roadmap_slice.substeps):
                return roadmap_slice.substeps[index + 1]
        match = re.match(r"^M(\d{1,2})\.(\d{1,2})$", current_id)
        if match:
            return f"M{int(match.group(1))}.{int(match.group(2)) + 1}"
    return f"{roadmap_slice.slice_id}.2"
