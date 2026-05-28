from __future__ import annotations

from pathlib import Path

from .config import ProjectConfig
from .git_tools import GitSnapshot
from .review_dropzone import codex_review_http_endpoint


def destination_guard(*, target: str, wrong_targets: str) -> str:
    return f"""## Destination Guard

Send/paste this prompt only into: `{target}`.
Do not paste this prompt into: `{wrong_targets}`.
If this prompt appears in the wrong chat, stop and tell the operator to send it to the correct destination.
"""


def render_required_docs(config: ProjectConfig) -> str:
    rows = []
    for rel in config.required_start_files:
        rows.append(f"- `{config.vault_path / rel}`")
    return "\n".join(rows)


def worker_protocol_path(config: ProjectConfig, *, agent: str) -> Path:
    name = (
        "claude_code_worker_protocol.md"
        if agent == "claude"
        else "codex_reviewer_worker_protocol.md"
    )
    return config.vault_path / "docs" / "protocols" / name


def render_worker_protocol_requirement(config: ProjectConfig, *, agent: str) -> str:
    role = "Claude Code worker" if agent == "claude" else "Codex reviewer worker"
    path = worker_protocol_path(config, agent=agent)
    return f"""## Worker Protocol To Read First

Before doing any task-specific work, read and follow the {role} protocol:

```text
{path}
```
"""


def render_mandatory_knowledge_base(config: ProjectConfig, *, agent: str) -> str:
    """Render the stateless-worker context pack every live prompt must carry."""
    entries = mandatory_knowledge_paths(config, agent=agent)
    rows = "\n".join(f"{index}. `{path}` — {note}" for index, (path, note) in enumerate(entries, start=1))
    conditional = _conditional_knowledge_paths(config)
    conditional_rows = ""
    if conditional:
        conditional_rows = "\n\nConditional project/domain protocols to read when the task touches the named area:\n\n"
        conditional_rows += "\n".join(f"- `{path}` — {note}" for path, note in conditional)

    return f"""## Mandatory Knowledge Base (Read Before Work)

Full-auto workers are stateless. Do not rely on memory from previous chats or turns. Before doing task-specific work, read these target-vault documents in order and follow them as active instructions:

{rows}

If task text conflicts with these docs, follow the latest `OPERATING_RULES.md`, role protocol, Orkestrator full-auto protocol, and the explicit constraints in this prompt. If a listed file is unavailable in your environment, say that explicitly in the final report and continue using the rest of the prompt.
{conditional_rows}
"""


def mandatory_knowledge_paths(config: ProjectConfig, *, agent: str) -> list[tuple[Path, str]]:
    role_name = "Claude Code worker protocol" if agent == "claude" else "Codex reviewer worker protocol"
    base: list[tuple[Path, str]] = [
        (worker_protocol_path(config, agent=agent), f"role-specific {role_name}; read first"),
        (config.vault_path / "OPERATING_RULES.md", "project operating rules and human-gate policy"),
        (
            config.vault_path / "docs" / "protocols" / "orkestrator_full_auto_process_protocol.md",
            "closed-loop Claude-Orkestrator-Codex process and state transitions",
        ),
        (
            config.vault_path / "docs" / "protocols" / "obsidian_documentation_workflow.md",
            "target-vault logging and documentation workflow",
        ),
        (config.vault_path / "docs" / "Claude_reply_format.md", "operator-facing Markdown report format"),
        (config.vault_path / "CURRENT_STATUS.md", "latest project status and active gate"),
        (config.vault_path / "BACKLOG.md", "task backlog and slice status"),
        (config.vault_path / "logs" / "index.md", "latest turn logs and review history"),
    ]
    if agent == "codex":
        base.append(
            (
                config.vault_path / "docs" / "protocols" / "codex_review_logging_protocol.md",
                "Codex review log format and target-vault review duties",
            )
        )

    for rel in config.required_start_files:
        path = config.vault_path / rel
        base.append((path, "configured required start file"))
    return _dedupe_paths(base)


def _conditional_knowledge_paths(config: ProjectConfig) -> list[tuple[Path, str]]:
    candidates = [
        (
            config.vault_path / "docs" / "protocols" / "daily_outcome_ingest_forward_eval.md",
            "read for outcomes/PV ingest, article CSV coverage, feature mart extension, or forward-eval tasks",
        )
    ]
    return [(path, note) for path, note in candidates if path.exists()]


def _dedupe_paths(entries: list[tuple[Path, str]]) -> list[tuple[Path, str]]:
    seen: set[str] = set()
    deduped: list[tuple[Path, str]] = []
    for path, note in entries:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        deduped.append((path, note))
    return deduped


def render_forbidden(config: ProjectConfig) -> str:
    return "\n".join(f"- `{item}`" for item in config.forbidden_patterns)


def render_operator_report_reference(config: ProjectConfig) -> str:
    reference = config.vault_path / "docs" / "Claude_reply_format.md"
    if reference.exists():
        return f"- Report format reference: `{reference}`"
    return "- Report format reference: use the Operator Report Contract below."


def operator_report_contract(config: ProjectConfig, *, agent: str) -> str:
    json_role = "Claude implementation/fix JSON" if agent == "claude" else "Codex review JSON"
    codex_sandbox_note = ""
    if agent == "codex":
        codex_sandbox_note = """
### Sandbox-Safe Codex Handoff

If you are running inside Orkestrator CLI, print the complete Markdown report and final JSON to stdout. Orkestrator will capture stdout and write `.agent` artifacts itself.

If you are working in a separate VS Code/Codex chat, do **not** edit or create Orkestrator handoff files, including `codex_result.md`. File edits trigger repeated approval prompts in VS Code. Submit the complete Markdown report and final JSON to the local Orkestrator HTTP result endpoint from this prompt. Orkestrator will write `.agent` artifacts and update state itself.

For target-project Obsidian docs, prefer direct Obsidian/MCP/file tools when they are available without approval prompts. If the environment asks for shell-write approval, do not block on it: include the intended log paths and the full review report in your final answer. Orkestrator will create a basic Codex review log and update `logs/index.md` when needed.
"""
    return f"""## Operator Report Contract

The final handoff must contain two layers:

1. A human-readable Markdown report for the operator, written primarily in Russian. Keep English identifiers, code names, file paths, commands, metrics, and verdict constants unchanged.
2. The required concise JSON object for Orkestrator as the final parseable object in the file.

{render_operator_report_reference(config)}

The Markdown report should be detailed enough that the operator can understand the work without opening raw artifacts. Use this structure when applicable:

- `Что сделано в этом turn'e` — context, prior finding/task, and the concrete result.
- `Fix` / `Review` — important code or review deltas with file paths and named contracts.
- `Тесты` — new/changed tests and what each one protects.
- `Verification` — exact commands and pass/fail counts.
- domain-specific result tables when the task produced research/model/deploy artifacts.
- `Что получилось` — operator-level conclusions and risks.
- `Stack логов` — links/paths to the target project's Obsidian logs and review docs.
- `Side effects` — commit/push/deploy/DB/R2/vendor/LLM/migration/promotion checklist.
- `Чем сейчас заблокирован` / `Next gates` — who must act next and what decision is needed.

Target-project Obsidian logging is mandatory and is separate from Orkestrator's own logs. After every Claude or Codex turn, keep the target vault's normal documentation workflow:

- create or update a turn log under `{config.vault_path / "logs"}`;
- update `{config.vault_path / "logs" / "index.md"}`;
- update `{config.vault_path / "CURRENT_STATUS.md"}`;
- update `{config.vault_path / "BACKLOG.md"}` when task status changes;
- update any protocol-specific docs such as audit/review notes when the target project requires them.

If your environment cannot write one of these files, say that explicitly in the Markdown report and in the JSON `side_effects` or `risk_notes`, with the exact missing path and proposed content location.

The final {json_role} must still include the existing machine fields. Also include `obsidian_logs` with the concrete target-vault paths you wrote or updated.

### Gate Status Policy

- Intermediate slices, async dependency reports, missing-data reports, design questions, model/baseline/WebUI changes, branch choices inside an approved slice, and ordinary fixes should go to Codex review first.
- Claude should end those turns with `next_gate: "READY_FOR_CODEX_REVIEW"`, not `BLOCKED_HUMAN`.
- Codex is the decision-maker for safe next steps inside the approved project direction. Do not ask the operator to choose routine implementation, research, model-evidence, baseline, or WebUI-styling branches; choose the best option and send it forward to Claude.
- `BLOCKED_HUMAN` is reserved for final whole-slice operator acceptance, significant strategic direction changes, or an explicit human GO for a major production release/deploy gate.
- This policy supersedes older task text that says to stop with `BLOCKED_HUMAN` for missing data, missing access, design questions, or other intermediate blockers; those should be documented and reviewed by Codex first.
- If an earlier handoff used `BLOCKED_HUMAN` for an intermediate blocker, treat it as reviewable by Codex and call out the corrected gate in the review.

{codex_sandbox_note}
"""


def claude_task_prompt(
    *,
    config: ProjectConfig,
    run_id: str,
    task: str,
    before: GitSnapshot,
) -> str:
    return f"""You are Claude Code working as the builder agent under Orkestrator.

{destination_guard(target="Claude Code developer chat for this project", wrong_targets="Orkestrator development chat or Codex reviewer chat")}

Run id: `{run_id}`
Project: `{config.project}`
Repo: `{config.repo_path}`
Obsidian vault: `{config.vault_path}`

{render_mandatory_knowledge_base(config, agent="claude")}

## Task

{task}

## Forbidden Unless Explicitly Authorized

{render_forbidden(config)}

## Local Edit Permission Contract

Orkestrator runs Claude with local repo edit permission for the approved task scope. Creating/editing files inside `{config.repo_path}` and writing target-project docs inside `{config.vault_path}` are allowed for this task unless a forbidden action below is involved.

Do not stop for operator permission for ordinary local code edits, test files, generated local artifacts, or target Obsidian docs. If a Claude Code permission classifier blocks a local write anyway, report it as `status: "BLOCKED"`, `block_type: "local_write_permission_denied"`, and `next_gate: "READY_FOR_CODEX_REVIEW"` so Orkestrator/Codex can diagnose the transport issue. Do not mark routine local-write permission failures as strategic `BLOCKED_HUMAN`.

## Orkestrator Handoff File

If you are working in a separate chat under Shadow/Assisted Mode, write your final answer to:

```text
{config.agent_path / "inbox" / run_id / "claude_result.md"}
```

Use the required JSON object at the end of that file. This instruction is already part of the prompt; the operator should not need to append any extra handoff instructions. Orkestrator will poll this path and attach the result automatically.

{operator_report_contract(config, agent="claude")}

## Repo Snapshot Before Work

```text
branch: {before.branch}
head: {before.head}
dirty: {before.dirty}
status:
{before.status_short or "(clean)"}
```

## Required Output

1. Implement only the scoped task.
2. Run focused verification when practical.
3. Write/update the target project's Obsidian log if docs are required.
4. Do not perform forbidden actions unless the task itself or the Codex-selected next step explicitly authorizes that exact action.
5. Use `next_gate: "READY_FOR_CODEX_REVIEW"` for normal intermediate slice completion, missing-data reports, async dependency reports, design questions, and fix handoffs that should be reviewed by Codex.
6. Use `next_gate: "BLOCKED_HUMAN"` only when the next action truly requires operator acceptance of the whole major slice or an explicit human GO for a significant deploy/promotion/baseline/production action.
7. End with a concise JSON object containing:

```json
{{
  "status": "IMPLEMENTED | BLOCKED | FAILED",
  "summary": "...",
  "files_changed": [],
  "commands_run": [],
  "obsidian_logs": [],
  "side_effects": [],
  "next_gate": "READY_FOR_CODEX_REVIEW | BLOCKED_HUMAN"
}}
```
"""


def codex_review_prompt(
    *,
    config: ProjectConfig,
    run_id: str,
    task: str,
    before: GitSnapshot,
    after: GitSnapshot,
    verification_path: Path,
    dropzone_path: Path | None = None,
    readonly_probe: dict | None = None,
) -> str:
    review_context = read_optional_prompt_text(
        verification_path.parent.parent / "operator-context" / "codex_review_context.md"
    )
    operator_context_block = f"""
## Additional Operator Review Context

The operator added these extra notes/insights for this Codex review:

{review_context}
""" if review_context.strip() else ""
    dropzone = dropzone_path or (config.repo_path / "REPORTS" / "orkestrator_handoffs" / run_id / "codex_result.md")
    http_endpoint = codex_review_http_endpoint(config, run_id)
    probe_block = render_readonly_probe_block(readonly_probe)

    return f"""You are Codex working as the reviewer agent under Orkestrator.

{destination_guard(target="dedicated Codex reviewer chat for this project", wrong_targets="Orkestrator development chat or Claude developer chat")}

Run id: `{run_id}`
Project: `{config.project}`
Repo: `{config.repo_path}`
Obsidian vault: `{config.vault_path}`

{render_mandatory_knowledge_base(config, agent="codex")}

## Original Task

{task}

## Operator Gate Override

If the original task text says to stop with `BLOCKED_HUMAN` for missing data, missing access, design questions, ambiguous next steps, routine model/baseline/WebUI decisions, or other intermediate blockers, treat that as outdated. The current operator policy is: Codex should decide the best safe next step inside the approved project direction and route it to Claude. Reserve `BLOCKED_HUMAN` only for final whole-slice operator acceptance, significant strategic direction changes, or major production release/deploy gates.

## AI-Checker Large-Slice Naming Policy

AI-Checker work must use only major slice substeps `N.1`, `N.2`, and `N.3`. Do not return `selected_next_step`, `operator_options`, `run_title`, route labels, or task headings that create sub-sub-slices such as `M5.2.1`, `M5.2.2`, `5.2.1.1`, or `M5.2.2-fix`. Bundle review findings into the next allowed `N.2`/`N.3` continuation/pre-release/release step or accept/reject/defer the hypothesis before starting a genuinely new slice.

If the active roadmap manifest or `CURRENT_STATUS.md` marks a slice/substep as closed, manual, forbidden for auto-routing, or says not to route/create another run there, do not route Orkestrator back into that slice/substep via `selected_next_step` or `operator_options`. Treat findings in that slice as external/manual project memory and choose the next allowed non-closed slice instead.

If the same substep has already hit the same execution/approval blocker multiple times, do not select another same-profile retry. Either choose the next allowed non-closed roadmap step when the blocked substep was externally closed, or return `BLOCKED` with clear worker/environment evidence instead of creating an infinite review/development loop.

Orkestrator enforces this policy and will reject invalid next-step metadata instead of creating a bad run id.

## Review Inputs

- Verification artifact: `{verification_path}`
- Claude result artifact: `{verification_path.parent / "claude_result.json"}`
- Before commit: `{before.head}`
- After commit: `{after.head}`
- Review range: `{before.head}..{after.head}`
- Current branch: `{after.branch}`
- Orkestrator HTTP result endpoint, preferred: `{http_endpoint}`
- Legacy external dropzone fallback, do not use unless operator explicitly asks: `{dropzone}`
- Internal Orkestrator inbox, do not write directly: `{config.agent_path / "inbox" / run_id / "codex_result.md"}`

{probe_block}

## Git Status After Claude

```text
{after.status_short or "(clean)"}
```

## Diff Stat

```text
{after.diff_stat or "(empty)"}
```

{operator_context_block}

## Forbidden Unless Explicitly Authorized

{render_forbidden(config)}

## Review Instructions

Review for bugs, unsafe side effects, missing tests, missing docs, state drift, and forbidden actions.
Use the before/after commit range as the primary review surface when the working tree is clean.
Default to read-only verification. Do not modify the repo unless the operator explicitly asked for review fixes.
Do not write the internal `.agent/inbox` handoff file yourself from a sandboxed Codex chat.
Use the Independent Orkestrator Read-only Probe artifacts as a second evidence source when they are available. Compare them against Claude's claimed Railway/DB state and call out mismatches. Do not attempt direct Railway/DB network access from the Codex sandbox in full-auto; if the probe failed or was skipped, record that as a residual evidence gap instead of blocking on direct access.
When the implementation is accepted, choose the next safe step yourself whenever it is within the approved project direction. Do not return an operator choice list for routine continuation. Return a Claude-ready `selected_next_step` and set `next_gate: "READY_FOR_CLAUDE_NEXT"`. Use operator choices only for final major-slice acceptance, major production release/deploy gates, or significant strategic direction changes.

If review finds defects that Claude must address, do not create a standalone `fix` route, `fix` run title, or `READY_FOR_CLAUDE_FIX` gate. Treat the finding as the next bounded continuation inside the current approved large slice: include a Claude-ready `selected_next_step`, keep `requires_operator: false`, set `next_gate: "READY_FOR_CLAUDE_NEXT"`, and name it as a normal continuation/pre-release/release bundle under the allowed `N.1`/`N.2`/`N.3` policy. Use `required_fixes` as review evidence, but do not make the route itself a fix-only micro-step.

If Orkestrator runs you via CLI, stdout is captured automatically.

### HTTP Result Capture

If this prompt was pasted into a separate Codex-reviewer chat, do not edit `codex_result.md` and do not use file edit/apply_patch/native file-write tools for Orkestrator handoff. Instead, submit the full review Markdown report and final JSON to:

```text
{http_endpoint}
```

Use an HTTP POST with the complete report as the raw request body. If your tool supports stdin, the intended command shape is:

```text
curl -sS -X POST --data-binary @- '{http_endpoint}'
```

Do not write `.agent/inbox` or the legacy external dropzone unless the operator explicitly asks for that fallback. After a successful HTTP POST, Orkestrator will attach the result, write `.agent` artifacts, update target review logs when needed, and move the state forward.

{operator_report_contract(config, agent="codex")}

Return a concise JSON object as your final answer:

```json
{{
  "verdict": "ACCEPTED | ACCEPTED_WITH_FIXES | FIX_REQUESTED | BLOCKED | REJECTED | DISCUSSION_ONLY",
  "summary": "...",
  "findings": [],
  "required_fixes": [],
  "risk_notes": [],
  "obsidian_logs": [],
  "selected_next_step": {{
    "id": "short_snake_case_action_id",
    "label": "Chosen next step label",
    "button": "Prepare Prompt",
    "next_agent": "Claude",
    "scenario": "Why this is the best safe continuation and what remains forbidden.",
    "run_title": "Short title for the next run",
    "recommended": true,
    "requires_operator": false,
    "task": "Full bounded Markdown task for Claude with required context, scope, hard constraints, and expected final gate."
  }},
  "operator_options": [
    {{
      "id": "short_snake_case_action_id",
      "label": "Human-readable option label",
      "button": "Button text",
      "next_agent": "Claude | None",
      "scenario": "What this option means, why/when to choose it, and what stays forbidden.",
      "run_title": "Short title for the next run, or null when next_agent is None",
      "recommended": true,
      "requires_operator": true,
      "task": "Full Markdown task for Claude when next_agent is Claude; null when next_agent is None."
    }}
  ],
  "next_gate": "READY_FOR_CLAUDE_NEXT | DONE | BLOCKED_HUMAN"
}}
```

When the review is `ACCEPTED` and safe continuation is possible, set `next_gate: "READY_FOR_CLAUDE_NEXT"` and include exactly one `selected_next_step` with a complete bounded Markdown `task`. Orkestrator will create the next Claude run automatically.

When the review is `FIX_REQUESTED` or `ACCEPTED_WITH_FIXES`, still prefer `next_gate: "READY_FOR_CLAUDE_NEXT"` with exactly one `selected_next_step` that bundles those findings into the next allowed continuation/pre-release/release slice. Do not return `READY_FOR_CLAUDE_FIX`.

Use `next_gate: "DONE"` only when the whole major slice is complete and should wait for operator acceptance, or when no further safe internal work should be started.

Use `operator_options` only for real human gates: final major-slice acceptance, significant strategic direction changes, or major production release/deploy gates. If you include `operator_options`, set `requires_operator: true` on those options.

Legacy compatibility: if you accidentally return `next_gate: "DONE"` with a `recommended` Claude `operator_options` item and no `requires_operator`/`human_gate` marker, Orkestrator will treat that recommended option as Codex-selected and create the next Claude run automatically. Avoid relying on this; prefer `selected_next_step`.
"""


def render_readonly_probe_block(readonly_probe: dict | None) -> str:
    if not readonly_probe:
        return "## Independent Orkestrator Read-only Probe\n\n- Status: `not_configured`\n- Artifacts: none\n"
    artifacts = readonly_probe.get("artifacts") if isinstance(readonly_probe.get("artifacts"), dict) else {}
    lines = [
        "## Independent Orkestrator Read-only Probe",
        "",
        f"- Status: `{readonly_probe.get('status', 'UNKNOWN')}`",
        f"- Manifest: `{artifacts.get('manifest', '-')}`",
        f"- Railway probe: `{artifacts.get('railway_probe', '-')}`",
        f"- DB snapshot: `{artifacts.get('db_readonly_snapshot', '-')}`",
        f"- DB snapshot JSON: `{artifacts.get('db_readonly_snapshot_json', '-')}`",
        "",
        "Codex reviewer instruction: treat these files as independent evidence collected by Orkestrator before review. They may confirm, contradict, or fail to verify Claude's Railway/DB claims. Report mismatches explicitly.",
        "",
    ]
    return "\n".join(lines)


def read_optional_prompt_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def claude_continuation_prompt(
    *,
    config: ProjectConfig,
    run_id: str,
    task: str,
    review_text: str,
) -> str:
    return f"""You are Claude Code working as the builder agent under Orkestrator.

{destination_guard(target="Claude Code developer chat for this project", wrong_targets="Orkestrator development chat or Codex reviewer chat")}

Run id: `{run_id}`
Project: `{config.project}`
Repo: `{config.repo_path}`
Obsidian vault: `{config.vault_path}`

{render_mandatory_knowledge_base(config, agent="claude")}

## Original Task

{task}

## Codex Review Continuation Requirements

{review_text}

## Instructions

Continue the approved large slice using the Codex findings above as bounded continuation requirements.
Do not create or name a separate `fix` subslice, `fix` run, or `fix` milestone. Fold the required changes into the current allowed `N.1`/`N.2`/`N.3` slice path, preserve unrelated user changes, and run focused verification.
Update Obsidian logs/status when the target project's workflow requires it. The target-project log title should describe the substantive continuation or release/pre-release work, not a standalone fix-only micro-step.

## Local Edit Permission Contract

Orkestrator runs Claude with local repo edit permission for the approved task scope. Creating/editing files inside `{config.repo_path}` and writing target-project docs inside `{config.vault_path}` are allowed for this task unless a forbidden action below is involved.

Do not stop for operator permission for ordinary local code edits, test files, generated local artifacts, or target Obsidian docs. If a Claude Code permission classifier blocks a local write anyway, report it as `status: "BLOCKED"`, `block_type: "local_write_permission_denied"`, and `next_gate: "READY_FOR_CODEX_REVIEW"` so Orkestrator/Codex can diagnose the transport issue. Do not mark routine local-write permission failures as strategic `BLOCKED_HUMAN`.

If you are working in a separate chat under Shadow/Assisted Mode, write your final answer to:

```text
{config.agent_path / "inbox" / run_id / "claude_result.md"}
```

This instruction is already part of the prompt; the operator should not need to append any extra handoff instructions.

{operator_report_contract(config, agent="claude")}

## Forbidden Unless Explicitly Authorized

{render_forbidden(config)}

End with the same JSON object shape used by the first Claude step.
"""


def claude_fix_prompt(
    *,
    config: ProjectConfig,
    run_id: str,
    task: str,
    review_text: str,
) -> str:
    """Backward-compatible alias for legacy imports.

    The generated prompt intentionally uses continuation semantics rather than
    standalone fix-step semantics.
    """
    return claude_continuation_prompt(config=config, run_id=run_id, task=task, review_text=review_text)
