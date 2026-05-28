from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
import re

from .artifacts import RunPaths, read_json, write_json, write_text
from .config import ProjectConfig
from .constants import RUNS_DIR
from .git_tools import capture_git_snapshot
from .locks import AgentLock
from .prompts import claude_task_prompt
from .roadmap import default_manifest_path, detect_slice_id, detect_substep_id, load_roadmap_plan
from .state import MachineState, OrkestratorState, new_run_id, utc_now


@dataclass(frozen=True)
class DecisionOption:
    id: str
    label: str
    button: str
    next_agent: str
    scenario: str
    run_title: str | None
    recommended: bool = False
    task: str | None = None
    requires_operator: bool = False

    def to_dict(self) -> dict:
        data = asdict(self)
        data.pop("task", None)
        return data


M4_DECISION_OPTIONS = [
    DecisionOption(
        id="go_m4_runtime_integration",
        label="GO M4: Runtime Integration",
        button="Approve M4 Prompt",
        next_agent="Claude",
        run_title="AI-Checker M4 runtime integration",
        scenario=(
            "Переход к M4 как к отдельному safe implementation slice. Claude получает задачу "
            "подключить `story_tail_calibrated_route` как production candidate/runtime path, "
            "но без production activation: без baseline promotion, без recompute/apply production rows, "
            "без DB/R2 writes, migrations, Railway deploy и train/promote scripts. После реализации "
            "обязателен Codex review и отдельный human approval перед любым production apply."
        ),
        recommended=True,
    ),
    DecisionOption(
        id="m4_design_plan_first",
        label="M4 Plan First",
        button="Prepare Planning Prompt",
        next_agent="Claude",
        run_title="AI-Checker M4 implementation plan",
        scenario=(
            "Сначала сделать docs-only M4 design plan: architecture, files to touch, validation gates, "
            "rollback strategy, operator approval points, and exact no-go boundaries. Код runtime не менять. "
            "Этот вариант подходит, если нужно согласовать M4 before implementation."
        ),
    ),
    DecisionOption(
        id="research_iteration_before_m4",
        label="Research Iteration Before M4",
        button="Prepare Research Prompt",
        next_agent="Claude",
        run_title="AI-Checker M3.1 research iteration before M4",
        scenario=(
            "Не переходить к runtime integration сразу. Запустить еще одну read-only research итерацию: "
            "расширить candidate set вокруг story-routed/tier-capped подхода, проверить дополнительные "
            "hypotheses, segment/tail-risk behavior и только потом вернуться к M4 decision. "
            "Production wiring и activation остаются запрещены."
        ),
    ),
    DecisionOption(
        id="hold_m3_close",
        label="Hold / Close M3",
        button="Record Hold Decision",
        next_agent="None",
        run_title=None,
        scenario=(
            "Зафиксировать, что M3 принят как research slice, но следующий шаг пока не стартует. "
            "Orkestrator не создает новый prompt. M4 можно будет открыть позже отдельным операторским решением."
        ),
    ),
]


M5_DECISION_OPTIONS = [
    DecisionOption(
        id="go_m5_runtime_shadow_validation",
        label="GO M5: Runtime Shadow",
        button="Approve M5 Prompt",
        next_agent="Claude",
        run_title="AI-Checker M5 runtime shadow validation",
        scenario=(
            "Переход к M5 как к read-only runtime shadow slice. Claude получает задачу "
            "подключить candidate shadow logging и `validate.py --candidate=story_tail_calibrated_route`, "
            "но без production activation: без model promotion, baseline promotion, recompute/apply, "
            "DB/R2 writes, migrations, Railway deploy и vendor calls. После реализации обязателен Codex review."
        ),
        recommended=True,
    ),
    DecisionOption(
        id="m5_design_plan_first",
        label="M5 Plan First",
        button="Prepare M5 Planning Prompt",
        next_agent="Claude",
        run_title="AI-Checker M5 runtime shadow plan",
        scenario=(
            "Сначала сделать docs-only M5 implementation plan: где логировать shadow predictions, "
            "как расширить validate.py, какие таблицы/поля нужны позже, какие approval gates и rollback "
            "points. Код runtime не менять."
        ),
    ),
    DecisionOption(
        id="candidate_choice_before_m5",
        label="Candidate Choice Before M5",
        button="Prepare Candidate Decision Prompt",
        next_agent="Claude",
        run_title="AI-Checker candidate choice before M5",
        scenario=(
            "Перед M5 отдельно зафиксировать candidate-choice решение: оставить M4 fallback "
            "`story_tail_calibrated_route`, перейти на M3.1 top OOF `story_tail_calibrated_interactions_route`, "
            "или выбрать chrono-positive `segment_prior_story_route`. Это docs/research decision slice без runtime wiring."
        ),
    ),
    DecisionOption(
        id="hold_m5",
        label="Hold Before M5",
        button="Record Hold Decision",
        next_agent="None",
        run_title=None,
        scenario=(
            "Зафиксировать, что M4/M4.1 закрыты, но M5 пока не стартует. Orkestrator не создает "
            "новый prompt. M5 можно будет открыть позже отдельным операторским решением."
        ),
    ),
]


CSV_FORWARD_EVAL_DECISION_OPTIONS = [
    DecisionOption(
        id="go_csv_coverage_preflight",
        label="GO A0: CSV Coverage Preflight",
        button="Prepare A0 Prompt",
        next_agent="Claude",
        run_title="AI-Checker A0 CSV coverage mapping preflight",
        scenario=(
            "Следующий шаг из актуального Codex review: read-only A0 preflight для CSV April 19-22. "
            "Claude проверяет schema/date/PV/url/id uniqueness, сопоставляет article ids с DB/latest "
            "feature mart только read-only, классифицирует rows as already analyzed / missing analysis / "
            "missing outcomes / eligible for forward-eval и готовит отчет. Forward-eval, mart export, "
            "analysis enqueue, DB writes и model recalculation остаются отдельными gates."
        ),
        recommended=True,
    ),
    DecisionOption(
        id="plan_csv_forward_eval",
        label="Plan CSV Forward-Eval First",
        button="Prepare CSV Plan",
        next_agent="Claude",
        run_title="AI-Checker CSV forward-eval plan",
        scenario=(
            "Сначала docs-only план A0/A1: как использовать CSV как outcomes/source input, какие поля "
            "маппить, как подтвердить coverage, когда разрешать forward-eval, и какие human GO нужны "
            "для mart export, analysis enqueue, DB/R2 writes или model recalculation."
        ),
    ),
    DecisionOption(
        id="hold_after_csv_review",
        label="Hold CSV Evidence Track",
        button="Record Hold Decision",
        next_agent="None",
        run_title=None,
        scenario=(
            "Зафиксировать, что Codex review принят и рекомендует A0 CSV coverage/mapping preflight, "
            "но новый prompt пока не создавать."
        ),
    ),
]


GENERIC_DONE_DECISION_OPTIONS = [
    DecisionOption(
        id="continue_safe_next_slice",
        label="Continue: Safe Next Slice",
        button="Prepare Claude Follow-up",
        next_agent="Claude",
        run_title="AI-Checker safe next slice",
        scenario=(
            "Продолжить после accepted Codex review. Claude получает follow-up задачу: прочитать "
            "последний Codex review, CURRENT_STATUS/BACKLOG и выполнить только следующий очевидный "
            "safe slice. Если следующий шаг неоднозначен или требует доступа/деплоя/DB/R2/production GO, "
            "Claude должен задокументировать blocker/options и передать результат на Codex review; "
            "`BLOCKED_HUMAN` допустим только для финальной приемки крупного slice или значимого "
            "production deploy/promotion/baseline gate."
        ),
        recommended=True,
    ),
    DecisionOption(
        id="plan_safe_next_slice",
        label="Plan Next Slice First",
        button="Prepare Planning Prompt",
        next_agent="Claude",
        run_title="AI-Checker next safe slice plan",
        scenario=(
            "Не начинать реализацию сразу. Claude должен подготовить docs-only план следующего safe slice "
            "на основе последнего Codex review, логов, CURRENT_STATUS и BACKLOG: цель, scope, риски, "
            "no-go boundaries, verification и operator gates."
        ),
    ),
    DecisionOption(
        id="hold_after_acceptance",
        label="Hold / Close For Now",
        button="Record Hold Decision",
        next_agent="None",
        run_title=None,
        scenario=(
            "Зафиксировать, что последний Codex review принят (`DONE`), но новый run пока не стартует. "
            "Следующий шаг можно будет открыть позже отдельным операторским решением."
        ),
    ),
]


DECISION_OPTIONS = (
    M4_DECISION_OPTIONS
    + M5_DECISION_OPTIONS
    + CSV_FORWARD_EVAL_DECISION_OPTIONS
    + GENERIC_DONE_DECISION_OPTIONS
)


SLICE_POLICY_DOC = "/Users/eric/obsidian-vault/AI-Checker/OPERATING_RULES.md"
FORBIDDEN_DECIMAL_SLICE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:M)?\d+\.\d+\.\d+(?:[-.][A-Za-z0-9_]+)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
FORBIDDEN_DECIMAL_SUBSTEP_RE = re.compile(
    r"(?<![A-Za-z0-9])M\d+\.(?:[4-9]|\d{2,})(?:[-.][A-Za-z0-9_]+)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
FORBIDDEN_M_SLUG_SLICE_RE = re.compile(
    r"(?<![A-Za-z0-9])M\d+[-_]\d+[-_]\d+(?:[-_][A-Za-z0-9]+)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
FORBIDDEN_M_SLUG_SUBSTEP_RE = re.compile(
    r"(?<![A-Za-z0-9])M\d+[-_](?:[4-9]|\d{2,})(?:[-_][A-Za-z0-9]+)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
FORBIDDEN_BARE_SLUG_SLICE_RE = re.compile(
    r"(?<![A-Za-z0-9_-])\d{1,2}[-_]\d+[-_]\d+(?:[-_][A-Za-z0-9]+)?(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)


def decision_gate_for_run(config: ProjectConfig, state: OrkestratorState, run_id: str) -> dict:
    run_paths = RunPaths.existing(config.agent_path, run_id)
    existing_decision = run_paths.artifacts / "operator_decision.json"
    source = _decision_source(run_paths)
    result_path = source[0] if source else None
    if existing_decision.exists() and result_path is not None and result_path.exists():
        result = read_json(result_path)
        verdict = _decision_verdict(result)
        next_gate = str(result.get("next_gate") or "").upper()
        decision = read_json(existing_decision)
        report_text = _source_report_text(run_paths, result_path)
        task_text = _read_text(run_paths.root / "task.md")
        dynamic_options = _dynamic_options_from_result(result)
        gate_kind = str(
            decision.get("gate_kind")
            or _gate_kind_for_result(result, report_text, task_text)
            or "generic"
        )
        return _decision_gate_payload(
            config=config,
            source_run_id=run_id,
            gate_kind=gate_kind,
            verdict=verdict,
            next_gate=next_gate,
            source_summary=str(result.get("summary") or ""),
            dynamic_options=dynamic_options,
            existing_decision=decision,
        )

    if (
        state.active_run_id != run_id
        or state.machine_state not in {MachineState.DONE, MachineState.BLOCKED_HUMAN}
        or result_path is None
        or not result_path.exists()
    ):
        return {"available": False}

    result = read_json(result_path)
    verdict = _decision_verdict(result)
    next_gate = str(result.get("next_gate") or "").upper()
    report_text = _source_report_text(run_paths, result_path)
    task_text = _read_text(run_paths.root / "task.md")
    dynamic_options = _dynamic_options_from_result(result)
    if codex_auto_next_option(result) is not None:
        return {"available": False, "auto_next_available": True}
    gate_kind = _gate_kind_for_result(result, report_text, task_text)
    if next_gate != "DONE" or gate_kind is None:
        return {"available": False}

    return _decision_gate_payload(
        config=config,
        source_run_id=run_id,
        gate_kind=gate_kind,
        verdict=verdict,
        next_gate=next_gate,
        source_summary=str(result.get("summary") or ""),
        dynamic_options=dynamic_options,
        existing_decision=None,
    )


def _decision_gate_payload(
    *,
    config: ProjectConfig,
    source_run_id: str,
    gate_kind: str,
    verdict: str,
    next_gate: str,
    source_summary: str,
    dynamic_options: list[DecisionOption],
    existing_decision: dict | None,
) -> dict:
    if gate_kind == "m5":
        title = "M4/M4.1 closed. Operator decision required for M5."
        summary = (
            "Claude/Codex закрыли M4/M4.1 (`DONE`). Следующий шаг M5 — runtime shadow + "
            "validation gate wiring — требует явного операторского GO, потому что он приближает "
            "candidate к live shadow telemetry, но production activation все еще запрещена."
        )
        options = M5_DECISION_OPTIONS
    elif gate_kind == "m4":
        title = "M3 accepted. Operator decision required for next slice."
        summary = (
            "Codex закрыл M3 как research-only (`ACCEPTED` / `DONE`). Следующий шаг M4 "
            "требует явного операторского GO, потому что он приближает работу к runtime integration "
            "и production-adjacent validation."
        )
        options = M4_DECISION_OPTIONS
    elif gate_kind == "dynamic" and dynamic_options:
        title = "Codex review accepted. Choose the review-specific next step."
        summary = (
            "Codex вернул актуальные operator options для этого review. Orkestrator показывает "
            "именно эти варианты, а не фиксированный набор из прошлых milestones. "
            f"Codex summary: {source_summary}"
        )
        options = dynamic_options
    elif gate_kind == "csv_forward_eval":
        title = "CSV evidence review accepted. Operator decision required for A0/A1."
        summary = (
            "Актуальный Codex review рекомендует начинать не с model recalculation, а с read-only "
            "CSV coverage/mapping preflight. Это отдельный evidence track: сначала подтвердить "
            "schema/date/PV/url/id uniqueness и coverage against DB/latest feature mart, затем "
            "решать, можно ли запускать forward-eval. "
            f"Codex summary: {source_summary}"
        )
        options = CSV_FORWARD_EVAL_DECISION_OPTIONS
    else:
        title = "Codex review accepted. Operator decision required for the next step."
        summary = (
            "Codex закрыл текущий review как `ACCEPTED` / `DONE`, но следующий milestone не был "
            "распознан как специальный M4/M5 gate. В Shadow/Assisted Mode Orkestrator не должен "
            "оставлять оператора в тупике: выбери, продолжать ли следующий safe slice, сначала "
            "запросить план, или зафиксировать паузу. "
            f"Codex summary: {source_summary}"
        )
        options = GENERIC_DONE_DECISION_OPTIONS
    return {
        "available": True,
        "title": title,
        "summary": summary,
        "gate_kind": gate_kind,
        "source_run_id": source_run_id,
        "source_verdict": verdict,
        "source_next_gate": next_gate,
        "existing_decision": existing_decision,
        "options": [decision_option_payload(config, source_run_id, option) for option in options],
    }


def decision_option_payload(config: ProjectConfig, source_run_id: str, option: DecisionOption) -> dict:
    data = option.to_dict()
    data["prompt_preview"] = render_decision_prompt_preview(config=config, source_run_id=source_run_id, option=option)
    return data


def render_decision_prompt_preview(*, config: ProjectConfig, source_run_id: str, option: DecisionOption) -> str:
    if option.next_agent == "None" or option.run_title is None:
        return (
            f"# {option.label}\n\n"
            "Этот вариант не создает следующий prompt. Orkestrator только фиксирует решение оператора "
            "в `operator_decision.json`, а следующий шаг можно будет открыть позже."
        )
    task = render_decision_task(config=config, source_run_id=source_run_id, option=option)
    before = capture_git_snapshot(config.repo_path)
    prompt = claude_task_prompt(
        config=config,
        run_id=f"PREVIEW-{option.id}",
        task=task,
        before=before,
    )
    return (
        "# Preview only\n\n"
        "Это preview. Реальный run id и handoff path будут созданы после нажатия `Launch Selected Step`.\n\n"
        f"{prompt}"
    )


def prepare_decision_prompt(*, config: ProjectConfig, source_run_id: str, decision_id: str) -> dict:
    with AgentLock(config.agent_path):
        state = _load_state(config)
        gate = decision_gate_for_run(config, state, source_run_id)
        if not gate.get("available"):
            raise RuntimeError("No operator decision gate is available for this run.")

        source_paths = RunPaths.existing(config.agent_path, source_run_id)
        option = option_by_id(decision_id) or _dynamic_option_by_id(source_paths, decision_id)
        if option is None:
            raise RuntimeError(f"Unknown decision option: {decision_id}")

        return _create_next_run_from_option(
            config=config,
            state=state,
            source_paths=source_paths,
            source_run_id=source_run_id,
            option=option,
            gate_kind=str(gate.get("gate_kind") or ""),
            decision_maker="operator",
            record_filename="operator_decision.json",
        )


def codex_auto_next_option(result: dict) -> DecisionOption | None:
    if _codex_requires_operator(result):
        return None
    next_gate = str(result.get("next_gate") or "").upper()
    options = _dynamic_options_from_result(result)
    candidates = [
        option
        for option in options
        if option.next_agent != "None" and option.run_title is not None and not option.requires_operator
    ]
    if not candidates:
        return None
    recommended = [option for option in candidates if option.recommended]
    selected = recommended[0] if recommended else candidates[0]
    if next_gate in {
        "READY_FOR_CLAUDE_NEXT",
        "READY_FOR_NEXT_SLICE",
        "READY_FOR_CLAUDE",
        "CONTINUE",
        # Legacy reviewer compatibility only. Current prompts forbid this
        # route and ask Codex to return READY_FOR_CLAUDE_NEXT with a
        # normal continuation/pre-release/release bundle instead.
        "READY_FOR_CLAUDE_FIX",
    }:
        return selected
    if next_gate == "DONE" and recommended:
        return selected
    return None


def prepare_codex_auto_next_prompt(
    *,
    config: ProjectConfig,
    source_run_id: str,
    state: OrkestratorState | None = None,
) -> dict:
    source_paths = RunPaths.existing(config.agent_path, source_run_id)
    source = _decision_source(source_paths)
    if source is None or not source[0].exists():
        return {"ok": False, "auto_advanced": False, "message": "No Codex result found."}
    result = read_json(source[0])
    option = codex_auto_next_option(result)
    if option is None:
        return {"ok": True, "auto_advanced": False, "message": "No Codex-selected next Claude step."}
    route_guard = _roadmap_route_guard_for_selected_next_step(
        config=config,
        source_run_id=source_run_id,
        option=option,
    )
    if route_guard:
        write_json(source_paths.artifacts / "roadmap_auto_route_guard.json", route_guard)
        return {
            "ok": True,
            "auto_advanced": False,
            "message": route_guard["message"],
            "route_guard": route_guard,
        }
    pause = _roadmap_pause_for_selected_next_step(
        config=config,
        source_run_id=source_run_id,
        option=option,
    )
    if pause:
        write_json(source_paths.artifacts / "roadmap_pause.json", pause)
        return {
            "ok": True,
            "auto_advanced": False,
            "message": pause["message"],
            "roadmap_pause": pause,
        }
    active_state = state or _load_state(config)
    violations = validate_decision_option_for_routing(config=config, option=option)
    if violations:
        payload = _slice_policy_violation_payload(
            source_run_id=source_run_id,
            option=option,
            violations=violations,
            decision_maker="codex",
        )
        write_json(source_paths.artifacts / "slice_policy_violation.json", payload)
        return {
            "ok": False,
            "auto_advanced": False,
            "message": "Codex selected_next_step violates AI-Checker large-slice policy.",
            "policy_violation": payload,
        }
    return _create_next_run_from_option(
        config=config,
        state=active_state,
        source_paths=source_paths,
        source_run_id=source_run_id,
        option=option,
        gate_kind="codex_auto",
        decision_maker="codex",
        record_filename="codex_next_step.json",
        auto_advanced=True,
    )


def _create_next_run_from_option(
    *,
    config: ProjectConfig,
    state: OrkestratorState,
    source_paths: RunPaths,
    source_run_id: str,
    option: DecisionOption,
    gate_kind: str,
    decision_maker: str,
    record_filename: str,
    auto_advanced: bool = False,
) -> dict:
    violations = validate_decision_option_for_routing(config=config, option=option)
    if violations:
        payload = _slice_policy_violation_payload(
            source_run_id=source_run_id,
            option=option,
            violations=violations,
            decision_maker=decision_maker,
        )
        write_json(source_paths.artifacts / "slice_policy_violation.json", payload)
        raise RuntimeError(payload["message"])

    decision_record = {
        "decided_at": utc_now(),
        "decision_maker": decision_maker,
        "source_run_id": source_run_id,
        "decision_id": option.id,
        "label": option.label,
        "scenario": option.scenario,
        "next_agent": option.next_agent,
        "gate_kind": gate_kind,
        "auto_advanced": auto_advanced,
    }
    write_json(source_paths.artifacts / record_filename, decision_record)

    if option.next_agent == "None" or option.run_title is None:
        return {
            "ok": True,
            "auto_advanced": auto_advanced,
            "decision": decision_record,
            "state": asdict(state),
            "message": "Decision recorded. No next prompt was created.",
        }

    task = render_decision_task(config=config, source_run_id=source_run_id, option=option)
    before = capture_git_snapshot(config.repo_path)
    next_run_id = new_run_id(option.run_title or option.label)
    run_paths = RunPaths.create(config.agent_path, next_run_id)
    (config.agent_path / "inbox" / next_run_id).mkdir(parents=True, exist_ok=True)

    write_text(run_paths.root / "task.md", task.rstrip() + "\n")
    write_json(run_paths.snapshots / "before.json", before.to_dict())
    write_json(
        run_paths.root / "run.json",
        {
            "run_id": next_run_id,
            "task": task,
            "source_run_id": source_run_id,
            "source_decision": decision_record,
            "operator_decision": decision_record if decision_maker == "operator" else None,
            "manual_shadow": True,
        },
    )
    write_json(run_paths.artifacts / "source_decision.json", decision_record)
    if decision_maker == "operator":
        write_json(run_paths.artifacts / "source_operator_decision.json", decision_record)

    state.reset_to_idle()
    state.transition(MachineState.CLAUDE_WORKING, run_id=next_run_id)
    state.save(config.state_path)

    prompt = claude_task_prompt(config=config, run_id=next_run_id, task=task, before=before)
    prompt_path = run_paths.prompts / "claude_task.md"
    write_text(prompt_path, prompt)
    handoff_path = config.agent_path / "inbox" / next_run_id / "claude_result.md"

    decision_record.update(
        {
            "created_run_id": next_run_id,
            "prompt_path": str(prompt_path),
            "handoff_path": str(handoff_path),
        }
    )
    write_json(source_paths.artifacts / record_filename, decision_record)
    if decision_maker == "operator":
        write_json(run_paths.artifacts / "source_operator_decision.json", decision_record)
    write_json(run_paths.artifacts / "source_decision.json", decision_record)

    return {
        "ok": True,
        "auto_advanced": auto_advanced,
        "decision": decision_record,
        "new_run_id": next_run_id,
        "agent": "Claude",
        "prompt_path": str(prompt_path),
        "handoff_path": str(handoff_path),
        "state": asdict(state),
    }


def option_by_id(decision_id: str) -> DecisionOption | None:
    for option in DECISION_OPTIONS:
        if option.id == decision_id:
            return option
    return None


def render_decision_task(*, config: ProjectConfig, source_run_id: str, option: DecisionOption) -> str:
    if option.task or option.id == "run_a1_after_mart_extension" or option_by_id(option.id) is None:
        return _render_dynamic_decision_task(config=config, source_run_id=source_run_id, option=option)

    if option.id == "go_m4_runtime_integration":
        return f"""# AI-Checker M4 Candidate Promotion + Runtime Integration

Operator decision: `{option.id}`
Source M3 run: `{source_run_id}`
Repo: `{config.repo_path}`
Vault: `{config.vault_path}`

## Goal

Start M4 as a separate safe implementation slice after M3 was accepted by Codex.

Wire the M3 research winner `story_tail_calibrated_route` toward runtime/candidate integration, but do not activate it in production.

## Required Context

Read first:

1. `{config.vault_path / "CURRENT_STATUS.md"}`
2. `{config.vault_path / "BACKLOG.md"}`
3. `{config.vault_path / "OPERATING_RULES.md"}`
4. `{config.vault_path / "docs" / "Claude_reply_format.md"}`
5. `{config.vault_path / "logs" / "435-2026-05-22-codex-review-m3-chronological-backtest-fix.md"}`
6. `{config.vault_path / "docs" / "audit" / "reviews" / "codex_review_434_m3_chronological_backtest_fix.md"}`

## Scope

- Identify the runtime integration points for the active readiness/model path.
- Implement the minimal production-candidate wiring needed to evaluate `story_tail_calibrated_route` outside the research engine.
- Preserve format-aware recommendation semantics.
- Add validation guardrails for same-cohort comparison, tail-risk, and chronological behavior before any production apply.
- Add focused tests for the new runtime/candidate path.
- Update target Obsidian logs/status/index/backlog.

## Hard Constraints

- No production model promotion.
- No baseline promotion.
- No `scripts/train_readiness_v2.py`.
- No `scripts/promote_baseline.py`.
- No recompute/apply of production rows.
- No DB writes, R2 writes, migrations, vendor/LLM calls, or Railway deploy.
- Stop for Codex review after implementation and verification.

## Expected Final Gate

End with `READY_FOR_CODEX_REVIEW`.
"""

    if option.id == "m4_design_plan_first":
        return f"""# AI-Checker M4 Design Plan Before Implementation

Operator decision: `{option.id}`
Source M3 run: `{source_run_id}`
Repo: `{config.repo_path}`
Vault: `{config.vault_path}`

## Goal

Create a docs-only M4 implementation plan before runtime code changes.

## Required Context

Read first:

1. `{config.vault_path / "CURRENT_STATUS.md"}`
2. `{config.vault_path / "BACKLOG.md"}`
3. `{config.vault_path / "OPERATING_RULES.md"}`
4. `{config.vault_path / "docs" / "Claude_reply_format.md"}`
5. `{config.vault_path / "logs" / "435-2026-05-22-codex-review-m3-chronological-backtest-fix.md"}`
6. `{config.vault_path / "docs" / "audit" / "reviews" / "codex_review_434_m3_chronological_backtest_fix.md"}`

## Scope

- Draft the M4 architecture and implementation plan.
- Name concrete files/modules likely to change.
- Define validation gates, rollback plan, and operator approval points.
- Separate research winner, runtime candidate, validation candidate, and production activation.
- Update target Obsidian logs/status/index/backlog.

## Hard Constraints

- Docs/planning only.
- No runtime code changes.
- No DB/R2 writes, migrations, vendor/LLM calls, Railway deploy, production recompute/apply, model promotion, or baseline promotion.

## Expected Final Gate

End with `READY_FOR_CODEX_REVIEW` for Codex review of the M4 plan.
"""

    if option.id == "research_iteration_before_m4":
        return f"""# AI-Checker M3.1 Research Iteration Before M4

Operator decision: `{option.id}`
Source M3 run: `{source_run_id}`
Repo: `{config.repo_path}`
Vault: `{config.vault_path}`

## Goal

Run one more read-only research iteration before deciding on M4 runtime integration.

## Required Context

Read first:

1. `{config.vault_path / "CURRENT_STATUS.md"}`
2. `{config.vault_path / "BACKLOG.md"}`
3. `{config.vault_path / "OPERATING_RULES.md"}`
4. `{config.vault_path / "docs" / "Claude_reply_format.md"}`
5. `{config.vault_path / "logs" / "435-2026-05-22-codex-review-m3-chronological-backtest-fix.md"}`
6. `{config.vault_path / "docs" / "audit" / "reviews" / "codex_review_434_m3_chronological_backtest_fix.md"}`

## Scope

- Extend the candidate set around story-routed and tier-capped approaches.
- Evaluate whether abstract-kindness, per-format calibration, or segment-specific variants improve on `story_tail_calibrated_route`.
- Preserve true chronological backtest semantics.
- Keep the work read-only and research-only.
- Regenerate research artifacts if safe and available.
- Update target Obsidian logs/status/index/backlog.

## Hard Constraints

- No runtime production wiring.
- No production model promotion.
- No baseline promotion.
- No DB/R2 writes, migrations, vendor/LLM calls, Railway deploy, or production recompute/apply.

## Expected Final Gate

End with `READY_FOR_CODEX_REVIEW`.
"""

    if option.id == "go_m5_runtime_shadow_validation":
        return f"""# AI-Checker M5 Runtime Shadow + Validation Gate Wiring

Operator decision: `{option.id}`
Source M4/M4.1 run: `{source_run_id}`
Repo: `{config.repo_path}`
Vault: `{config.vault_path}`

## Goal

Start M5 as a separate safe implementation slice after M4/M4.1 were accepted.

Wire `story_tail_calibrated_route` into read-only runtime shadow evaluation and extend validation so the candidate can be compared against the active model without production activation.

## Required Context

Read first:

1. `{config.vault_path / "CURRENT_STATUS.md"}`
2. `{config.vault_path / "BACKLOG.md"}`
3. `{config.vault_path / "OPERATING_RULES.md"}`
4. `{config.vault_path / "docs" / "Claude_reply_format.md"}`
5. `{config.vault_path / "logs" / "441-2026-05-22-codex-review-m4-1-runtime-shadow-contract-fix.md"}`
6. `{config.vault_path / "logs" / "440-2026-05-22-m4-1-runtime-shadow-contract-fix.md"}`
7. `{config.vault_path / "logs" / "439-2026-05-22-codex-review-m4-runtime-integration.md"}`
8. `{config.vault_path / "logs" / "438-2026-05-22-m4-runtime-integration-candidate-shadow-and-gate.md"}`

## Scope

- Add read-only runtime shadow wiring for candidate predictions alongside the active model.
- Extend `scripts/validate.py` with a candidate validation path such as `--candidate=story_tail_calibrated_route`.
- Preserve M4 guard semantics: same-cohort, tail-risk, and chronological behavior.
- Keep shadow output clearly non-production and non-promotional.
- Add focused tests for runtime shadow logging/validation behavior.
- Update target Obsidian logs/status/index/backlog.

## Hard Constraints

- No production model activation.
- No production model promotion.
- No baseline promotion.
- No recompute/apply of production rows.
- No DB/R2 writes unless the operator separately grants explicit GO for a read-only-shadow persistence design.
- No migrations unless separately approved.
- No vendor/LLM calls.
- No Railway deploy.
- Stop for Codex review after implementation and verification.

## Expected Final Gate

End with `READY_FOR_CODEX_REVIEW`.
"""

    if option.id == "m5_design_plan_first":
        return f"""# AI-Checker M5 Runtime Shadow Design Plan

Operator decision: `{option.id}`
Source M4/M4.1 run: `{source_run_id}`
Repo: `{config.repo_path}`
Vault: `{config.vault_path}`

## Goal

Create a docs-only M5 implementation plan before runtime shadow code changes.

## Required Context

Read first:

1. `{config.vault_path / "CURRENT_STATUS.md"}`
2. `{config.vault_path / "BACKLOG.md"}`
3. `{config.vault_path / "OPERATING_RULES.md"}`
4. `{config.vault_path / "docs" / "Claude_reply_format.md"}`
5. `{config.vault_path / "logs" / "441-2026-05-22-codex-review-m4-1-runtime-shadow-contract-fix.md"}`
6. `{config.vault_path / "logs" / "440-2026-05-22-m4-1-runtime-shadow-contract-fix.md"}`

## Scope

- Design M5 runtime shadow architecture.
- Specify exact runtime/API/worker/validate.py touch points.
- Define telemetry shape, validation outputs, approval gates, and rollback strategy.
- Explicitly separate runtime shadow, validation gate, and future production activation.
- Update target Obsidian logs/status/index/backlog.

## Hard Constraints

- Docs/planning only.
- No runtime code changes.
- No DB/R2 writes, migrations, vendor/LLM calls, Railway deploy, production recompute/apply, model promotion, or baseline promotion.

## Expected Final Gate

End with `READY_FOR_CODEX_REVIEW`.
"""

    if option.id == "candidate_choice_before_m5":
        return f"""# AI-Checker Candidate Choice Before M5

Operator decision: `{option.id}`
Source M4/M4.1 run: `{source_run_id}`
Repo: `{config.repo_path}`
Vault: `{config.vault_path}`

## Goal

Before M5 runtime shadow wiring, produce a focused candidate-choice decision brief.

## Required Context

Read first:

1. `{config.vault_path / "CURRENT_STATUS.md"}`
2. `{config.vault_path / "BACKLOG.md"}`
3. `{config.vault_path / "OPERATING_RULES.md"}`
4. `{config.vault_path / "docs" / "Claude_reply_format.md"}`
5. `{config.vault_path / "logs" / "441-2026-05-22-codex-review-m4-1-runtime-shadow-contract-fix.md"}`
6. `{config.vault_path / "logs" / "437-2026-05-22-codex-review-m3-1-research-iteration.md"}`
7. `{config.vault_path / "logs" / "436-2026-05-22-m3-1-research-iteration-five-new-candidates.md"}`

## Scope

- Compare the M5 candidate options:
  - `story_tail_calibrated_route` — M4 conservative fallback already wired.
  - `story_tail_calibrated_interactions_route` — M3.1 top OOF candidate.
  - `segment_prior_story_route` — M3.1 chrono-positive alternative.
- Recommend which candidate should be shadowed first in M5.
- Identify code/artifact deltas if the candidate changes before M5.
- Keep this slice docs/research-only unless the prompt explicitly asks otherwise.
- Update target Obsidian logs/status/index/backlog.

## Hard Constraints

- No runtime shadow wiring.
- No production model activation or promotion.
- No baseline promotion.
- No DB/R2 writes, migrations, vendor/LLM calls, Railway deploy, or production recompute/apply.

## Expected Final Gate

End with `READY_FOR_CODEX_REVIEW`.
"""

    if option.id == "go_csv_coverage_preflight":
        return f"""# AI-Checker A0 CSV Coverage / Mapping Preflight

Operator decision: `{option.id}`
Source accepted run: `{source_run_id}`
Repo: `{config.repo_path}`
Vault: `{config.vault_path}`
CSV input: `/Users/eric/Downloads/Articles_BS_18-22_04_2026.csv`

## Goal

Run the next safe slice recommended by Codex review: a read-only A0 coverage/mapping preflight for the April 19-22 CSV before any mart export, forward-eval, analysis enqueue, DB/R2 write, production recompute/apply, or model recalculation.

## Required Context

Read first:

1. `{config.vault_path / "CURRENT_STATUS.md"}`
2. `{config.vault_path / "BACKLOG.md"}`
3. `{config.vault_path / "OPERATING_RULES.md"}`
4. `{config.vault_path / "docs" / "Claude_reply_format.md"}`
5. `{config.vault_path / "logs" / "index.md"}`
6. `{config.agent_path / "runs" / source_run_id / "agent-output" / "codex.stdout.txt"}`
7. `{config.agent_path / "runs" / source_run_id / "artifacts" / "codex_result.json"}`
8. `{config.agent_path / "runs" / source_run_id / "task.md"}`
9. `/Users/eric/Downloads/Articles_BS_18-22_04_2026.csv`

## Scope

- Validate CSV schema, parsed date range, PV/url/article_id completeness, uniqueness, and row counts.
- Use parsed dates from the file, not filename inference. Codex observed April 19-22, 2026.
- Compare CSV article ids against the DB/latest feature mart only through read-only access if credentials/artifacts are already available.
- Classify rows as already analyzed / missing analysis / missing outcomes / eligible for forward-eval.
- Report format/rubric/author/date/PV distribution and identify coverage gaps.
- Produce the exact proposed next A1 forward-eval command(s) only if A0 confirms enough coverage.
- Update target Obsidian logs/status/index/backlog.

## Hard Constraints

- Read-only preflight only.
- No mart export unless this prompt is later amended with explicit operator GO.
- No analysis enqueue.
- No model recalculation.
- No production activation, promotion, baseline promotion, production recompute/apply.
- No DB/R2 writes, migrations, vendor/LLM calls, or Railway deploy.
- Stop for Codex review after implementation and verification.

## Expected Final Gate

End with `READY_FOR_CODEX_REVIEW`.
"""

    if option.id == "plan_csv_forward_eval":
        return f"""# AI-Checker CSV Forward-Eval Evidence Plan

Operator decision: `{option.id}`
Source accepted run: `{source_run_id}`
Repo: `{config.repo_path}`
Vault: `{config.vault_path}`
CSV input: `/Users/eric/Downloads/Articles_BS_18-22_04_2026.csv`

## Goal

Create a docs-only plan for using the April 19-22 CSV as a future read-only evidence input before any forward-eval or model recalculation.

## Required Context

Read first:

1. `{config.vault_path / "CURRENT_STATUS.md"}`
2. `{config.vault_path / "BACKLOG.md"}`
3. `{config.vault_path / "OPERATING_RULES.md"}`
4. `{config.vault_path / "docs" / "Claude_reply_format.md"}`
5. `{config.vault_path / "logs" / "index.md"}`
6. `{config.agent_path / "runs" / source_run_id / "agent-output" / "codex.stdout.txt"}`
7. `{config.agent_path / "runs" / source_run_id / "artifacts" / "codex_result.json"}`
8. `{config.agent_path / "runs" / source_run_id / "task.md"}`
9. `/Users/eric/Downloads/Articles_BS_18-22_04_2026.csv`

## Scope

- Design A0 CSV coverage/mapping preflight.
- Design A1 forward-eval evidence step after A0 passes.
- Define exact no-go boundaries and human GO points for mart export, analysis enqueue, DB/R2 writes, model recalculation, production recompute/apply, and promotion.
- Recommend the smallest safe implementation slice.
- Update target Obsidian logs/status/index/backlog.

## Hard Constraints

- Docs/planning only.
- No runtime code changes.
- No mart export, forward-eval execution, model recalculation, DB/R2 writes, migrations, vendor/LLM calls, Railway deploy, production recompute/apply, activation, or promotion.

## Expected Final Gate

End with `READY_FOR_CODEX_REVIEW`.
"""

    if option.id == "continue_safe_next_slice":
        return f"""# AI-Checker Continue After Accepted Codex Review

Operator decision: `{option.id}`
Source accepted run: `{source_run_id}`
Repo: `{config.repo_path}`
Vault: `{config.vault_path}`

## Goal

Continue from the latest accepted Codex review as one bounded safe implementation slice.

Use the latest Codex review, target Obsidian status/backlog, and repo state to identify the next obvious safe step. If the next step is ambiguous, production-adjacent, requires credentials/access, deploys, DB/R2 writes, migrations, vendor calls, or a separate explicit GO not present in this prompt, do not perform that action; document the exact blocker/options and end with `READY_FOR_CODEX_REVIEW` so Codex can review and route the next step.

## Required Context

Read first:

1. `{config.vault_path / "CURRENT_STATUS.md"}`
2. `{config.vault_path / "BACKLOG.md"}`
3. `{config.vault_path / "OPERATING_RULES.md"}`
4. `{config.vault_path / "docs" / "Claude_reply_format.md"}`
5. `{config.vault_path / "logs" / "index.md"}`
6. `{config.agent_path / "runs" / source_run_id / "agent-output" / "codex.stdout.txt"}`
7. `{config.agent_path / "runs" / source_run_id / "artifacts" / "codex_result.json"}`
8. `{config.agent_path / "runs" / source_run_id / "task.md"}`

## Scope

- Determine the next safe slice from the accepted Codex review and current project backlog.
- Implement only that bounded safe slice if it is clearly implied and does not cross any hard constraint.
- Prefer read-only, validation, observability, documentation, or test-hardening work over production-changing work.
- Keep the implementation small enough for a single Codex review turn.
- Update target Obsidian logs/status/index/backlog.
- Stop for Codex review after implementation and verification.

## Hard Constraints

- No production model activation.
- No production model promotion.
- No baseline promotion.
- No recompute/apply of production rows.
- No DB/R2 writes unless this prompt contains explicit human GO for that exact write.
- No migrations unless separately approved.
- No vendor/LLM calls.
- No Railway deploy.
- No destructive git commands.

## Expected Final Gate

End with `READY_FOR_CODEX_REVIEW`. Use `BLOCKED_HUMAN` only for whole-slice operator acceptance or significant production deploy/promotion/baseline gates.
"""

    if option.id == "plan_safe_next_slice":
        return f"""# AI-Checker Plan Next Safe Slice After Accepted Codex Review

Operator decision: `{option.id}`
Source accepted run: `{source_run_id}`
Repo: `{config.repo_path}`
Vault: `{config.vault_path}`

## Goal

Create a docs-only plan for the next safe slice after the latest accepted Codex review.

## Required Context

Read first:

1. `{config.vault_path / "CURRENT_STATUS.md"}`
2. `{config.vault_path / "BACKLOG.md"}`
3. `{config.vault_path / "OPERATING_RULES.md"}`
4. `{config.vault_path / "docs" / "Claude_reply_format.md"}`
5. `{config.vault_path / "logs" / "index.md"}`
6. `{config.agent_path / "runs" / source_run_id / "agent-output" / "codex.stdout.txt"}`
7. `{config.agent_path / "runs" / source_run_id / "artifacts" / "codex_result.json"}`
8. `{config.agent_path / "runs" / source_run_id / "task.md"}`

## Scope

- Summarize what the latest accepted run actually completed.
- Identify 2-4 plausible next slices with tradeoffs, risks, and required operator gates.
- Recommend one next safe slice.
- Produce a concrete implementation prompt outline for the recommended slice.
- Update target Obsidian logs/status/index/backlog.

## Hard Constraints

- Docs/planning only.
- No runtime code changes.
- No production activation/promotion/baseline promotion.
- No DB/R2 writes, migrations, vendor/LLM calls, Railway deploy, or production recompute/apply.

## Expected Final Gate

End with `READY_FOR_CODEX_REVIEW` for Codex review of the plan.
"""

    raise RuntimeError(f"Decision option does not create a prompt: {option.id}")


def _render_dynamic_decision_task(*, config: ProjectConfig, source_run_id: str, option: DecisionOption) -> str:
    task = (option.task or "").strip()
    if task:
        return task.replace("{{source_run_id}}", source_run_id)
    if option.id == "run_a1_after_mart_extension":
        return _render_a1_mart_forward_eval_task(config=config, source_run_id=source_run_id, option=option)
    return f"""# {option.label}

Operator decision: `{option.id}`
Source accepted run: `{source_run_id}`
Repo: `{config.repo_path}`
Vault: `{config.vault_path}`

## Goal

{option.scenario}

## Required Context

Read first:

1. `{config.vault_path / "CURRENT_STATUS.md"}`
2. `{config.vault_path / "BACKLOG.md"}`
3. `{config.vault_path / "OPERATING_RULES.md"}`
4. `{config.vault_path / "docs" / "Claude_reply_format.md"}`
5. `{config.vault_path / "logs" / "index.md"}`
6. `{config.agent_path / "runs" / source_run_id / "agent-output" / "codex.stdout.txt"}`
7. `{config.agent_path / "runs" / source_run_id / "artifacts" / "codex_result.json"}`
8. `{config.agent_path / "runs" / source_run_id / "task.md"}`

## Scope

- Execute only this operator-approved safe slice.
- Follow the latest Codex review's no-go boundaries and recommendations.
- If the work requires missing access, deploy, DB/R2 writes, model recalculation, production activation, or any explicit human GO not present in this prompt, do not perform that action. Document the exact blocker/options and end with `READY_FOR_CODEX_REVIEW` so Codex can review and route the next step.
- Update target Obsidian logs/status/index/backlog.
- Stop for Codex review after implementation and verification.

## Expected Final Gate

End with `READY_FOR_CODEX_REVIEW`. Use `BLOCKED_HUMAN` only for final whole-slice operator acceptance or significant production deploy/promotion/baseline gates.
"""


def _render_a1_mart_forward_eval_task(
    *,
    config: ProjectConfig,
    source_run_id: str,
    option: DecisionOption,
) -> str:
    return f"""# AI-Checker A1 Mart Extension + Forward-Eval

Operator decision: `{option.id}`
Source accepted run: `{source_run_id}`
Repo: `{config.repo_path}`
Vault: `{config.vault_path}`
CSV input: `/Users/eric/Downloads/Articles_BS_18-22_04_2026.csv`

## Goal

Execute the operator-approved Track 1 after A0 was accepted: extend/export the local feature mart safely, confirm the April 19-22 CSV rows are present, and run candidate forward-eval for `story_tail_calibrated_route` when the exported mart has enough eligible rows.

## Required Context

Read first:

1. `{config.vault_path / "CURRENT_STATUS.md"}`
2. `{config.vault_path / "BACKLOG.md"}`
3. `{config.vault_path / "OPERATING_RULES.md"}`
4. `{config.vault_path / "docs" / "Claude_reply_format.md"}`
5. `{config.vault_path / "logs" / "index.md"}`
6. `{config.agent_path / "runs" / source_run_id / "agent-output" / "codex.stdout.txt"}`
7. `{config.agent_path / "runs" / source_run_id / "artifacts" / "codex_result.json"}`
8. `{config.agent_path / "runs" / source_run_id / "task.md"}`
9. `/Users/eric/Downloads/Articles_BS_18-22_04_2026.csv`

## Scope

- Verify the A0 Codex review conclusion: the CSV is clean, 32 rows are April 19-22, and the existing frozen mart does not contain these rows.
- Identify the correct local mart export command from the existing repo scripts/docs.
- Run mart export only if it is read-only against DB and writes only local artifacts under `REPORTS/model_feature_mart/`.
- Confirm the newest mart contains April 19-22 rows and classify the 32 CSV article ids as:
  - present / missing from mart;
  - with `actual_pv` / missing outcome;
  - with complete derived vector / missing feature analysis;
  - eligible / not eligible for forward-eval.
- If enough eligible rows exist, run:

```bash
.venv/bin/python scripts/forward_eval_candidate.py \\
  --features REPORTS/model_feature_mart/<NEW_TS>/features.jsonl \\
  --published-after 2026-04-19 \\
  --published-before 2026-04-23
```

- If safe and supported by the current repo, also run:

```bash
.venv/bin/python scripts/validate.py \\
  --candidate=story_tail_calibrated_route --no-gate
```

- Summarize active vs candidate evidence, tail-risk behavior, listicle/story distribution, and whether the 32-row window is sufficient for decision-making.
- Update target Obsidian logs/status/index/backlog.

## Hard Constraints

- No production activation.
- No production model promotion.
- No baseline promotion.
- No production recompute/apply.
- No analysis enqueue or worker batch.
- No DB writes; DB access must be SELECT/read-only only.
- No R2 writes.
- No migrations.
- No vendor/LLM calls.
- No Railway deploy or variable changes.
- No train/promote scripts.
- No code/runtime changes unless a tiny docs-only or report-only adjustment is required; prefer command execution and documentation.
- If the mart export command is not clearly read-only, do not run it; document the blocker and end with `READY_FOR_CODEX_REVIEW` for Codex review.
- If eligible rows are missing because analysis/outcomes are absent, provide exact missing-id buckets and end with `READY_FOR_CODEX_REVIEW`. Do not enqueue analysis yourself unless this prompt contains explicit GO.

## Expected Final Gate

End with `READY_FOR_CODEX_REVIEW` after A1 verification or blocker documentation. Use `BLOCKED_HUMAN` only for whole-slice operator acceptance or significant production deploy/promotion/baseline gates.
"""


def _dynamic_option_by_id(run_paths: RunPaths, decision_id: str) -> DecisionOption | None:
    source = _decision_source(run_paths)
    if source is None or not source[0].exists():
        return None
    result = read_json(source[0])
    for option in _dynamic_options_from_result(result):
        if option.id == decision_id:
            return option
    return None


def validate_decision_option_for_routing(*, config: ProjectConfig, option: DecisionOption) -> list[str]:
    """Enforce AI-Checker's large-slice naming policy before creating a run.

    The prompt can tell Codex not to create sub-sub-slices, but full-auto needs
    a hard stop too. We validate the fields that become run ids, labels, UI
    options, and Claude task headings. This avoids creating run ids like
    ``m5-2-2-fix`` from Codex output.
    """
    if config.project != "AI-Checker":
        return []
    if option.next_agent == "None" or option.run_title is None:
        return []

    violations: list[str] = []
    strict_fields = {
        "id": option.id,
        "label": option.label,
        "run_title": option.run_title or "",
        "scenario": option.scenario,
    }
    for field, value in strict_fields.items():
        if field == "scenario":
            tokens = _forbidden_slice_tokens_ignoring_policy_prohibitions(str(value), strict=True)
        else:
            tokens = _forbidden_slice_tokens(str(value), strict=True)
        if tokens:
            violations.append(f"{field} contains forbidden sub-sub-slice token(s): {', '.join(tokens)}")

    task = (option.task or "").strip()
    if task:
        task_tokens = _forbidden_task_slice_tokens(task)
        if task_tokens:
            violations.append(
                "task contains forbidden sub-sub-slice token(s) in headings/slice markers: "
                + ", ".join(task_tokens)
            )

    closed_slice_tokens = _closed_manual_slice_tokens(config=config, option=option)
    for token in closed_slice_tokens:
        violations.append(
            f"option routes to {token}, which is marked manual/closed for Orkestrator auto-routing"
        )

    return violations


def _closed_manual_slice_tokens(*, config: ProjectConfig, option: DecisionOption) -> list[str]:
    closed = _closed_manual_slice_ids(config)
    if not closed:
        return []
    tokens: list[str] = []
    for value in [option.id, option.label, option.run_title or "", option.scenario, option.task or ""]:
        found = detect_slice_id(str(value))
        if found and found in closed and found not in tokens:
            tokens.append(found)
    return tokens


def _closed_manual_slice_ids(config: ProjectConfig) -> set[str]:
    try:
        data = read_json(default_manifest_path(config))
    except Exception:
        return set()
    policy = data.get("policy") or {}
    renumbering = data.get("renumbering") or {}
    values: list[str] = []
    for key in [
        "manual_closed_slices",
        "closed_manual_slices",
        "forbidden_auto_slices",
        "external_manual_slices",
    ]:
        raw = policy.get(key) or renumbering.get(key) or []
        if isinstance(raw, str):
            values.append(raw)
        elif isinstance(raw, list):
            values.extend(str(item) for item in raw)
    for item in data.get("roadmap") or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "")
        auto_routing = str(item.get("auto_routing") or "")
        if _looks_closed_for_auto(status) or auto_routing.upper() == "FORBIDDEN":
            values.append(str(item.get("slice") or ""))
    values.extend(_current_status_closed_slice_ids(config))
    return {found for value in values if (found := detect_slice_id(str(value)))}


def _closed_manual_substep_ids(config: ProjectConfig) -> set[str]:
    try:
        data = read_json(default_manifest_path(config))
    except Exception:
        data = {}
    policy = data.get("policy") or {}
    values: list[str] = []
    for key in [
        "manual_closed_substeps",
        "closed_manual_substeps",
        "forbidden_auto_substeps",
        "external_manual_substeps",
        "operator_completed_substeps",
    ]:
        raw = policy.get(key) or []
        if isinstance(raw, str):
            values.append(raw)
        elif isinstance(raw, list):
            values.extend(str(item) for item in raw)
    for item in data.get("roadmap") or []:
        if isinstance(item, dict):
            raw = item.get("precompleted_substeps") or []
            if isinstance(raw, str):
                values.append(raw)
            elif isinstance(raw, list):
                values.extend(str(value) for value in raw)
    values.extend(_current_status_closed_substep_ids(config))
    return {found for value in values if (found := detect_substep_id(str(value)))}


def _roadmap_route_guard_for_selected_next_step(
    *,
    config: ProjectConfig,
    source_run_id: str,
    option: DecisionOption,
) -> dict | None:
    """Prevent full-auto from creating known-bad or manually closed reruns.

    Codex can only see the latest review context. Orkestrator also knows the
    global roadmap and target-vault state, so it owns this transport guard:
    closed/manual substeps are skipped, and repeated permission-denied loops
    are stopped before another identical Claude run is created.
    """
    if config.project != "AI-Checker":
        return None
    option_substep = _option_substep_id(option)
    option_slice = _option_slice_id(option)
    source_substep = _source_run_substep_id(config=config, source_run_id=source_run_id)
    source_slice = detect_slice_id(source_substep or source_run_id)
    closed_substeps = _closed_manual_substep_ids(config)
    closed_slices = _closed_manual_slice_ids(config)

    if option_substep and option_substep in closed_substeps:
        return _route_guard_payload(
            source_run_id=source_run_id,
            option=option,
            action="skip_to_next_roadmap_slice",
            reason=(
                f"{option_substep} is marked closed/manual for Orkestrator auto-routing. "
                "Do not create another Claude run for this substep."
            ),
            source_substep=source_substep,
            option_substep=option_substep,
            option_slice=option_slice,
        )
    if option_slice and option_slice in closed_slices:
        return _route_guard_payload(
            source_run_id=source_run_id,
            option=option,
            action="skip_to_next_roadmap_slice",
            reason=(
                f"{option_slice} is marked closed/manual for Orkestrator auto-routing. "
                "Do not create another Claude run for this slice."
            ),
            source_substep=source_substep,
            option_substep=option_substep,
            option_slice=option_slice,
        )

    if option_substep:
        existing_count = _substep_run_count(config=config, substep_id=option_substep)
        budget = _substep_run_budget(config=config, substep_id=option_substep)
        if budget >= 0 and existing_count >= budget:
            return _route_guard_payload(
                source_run_id=source_run_id,
                option=option,
                action=_substep_budget_action(config=config),
                reason=(
                    f"{option_substep} already has {existing_count} Orkestrator run(s), "
                    f"which meets the configured full-auto budget of {budget}. "
                    "Do not create another run with the same substep number; route to the next allowed "
                    "substep/slice or stop for review instead of looping on micro-fixes."
                ),
                source_substep=source_substep,
                option_substep=option_substep,
                option_slice=option_slice,
            )

    redirect_guard = _manifest_redirect_route_guard(
        config=config,
        source_run_id=source_run_id,
        option=option,
        source_substep=source_substep,
        source_slice=source_slice,
        option_substep=option_substep,
        option_slice=option_slice,
    )
    if redirect_guard:
        return redirect_guard

    blocker_key = option_substep or source_substep
    blocker_budget = _substep_run_budget(config=config, substep_id=blocker_key) if blocker_key else 1
    if (
        blocker_key
        and option_substep == source_substep
        and blocker_budget > 0
        and _persistent_execution_blocker_count(config=config, substep_id=blocker_key) >= blocker_budget
        and _option_mentions_execution_permission(option)
    ):
        return _route_guard_payload(
            source_run_id=source_run_id,
            option=option,
            action="block_worker",
            reason=(
                f"{blocker_key} has repeated execution/approval blockers in prior Claude turns "
                f"at the configured full-auto budget of {blocker_budget}. Orkestrator will not "
                "create another same-profile retry without a changed execution path."
            ),
            source_substep=source_substep,
            option_substep=option_substep,
            option_slice=option_slice,
        )
    return None


def _substep_run_budget(*, config: ProjectConfig, substep_id: str) -> int:
    """Return max auto-created runs allowed for a roadmap substep.

    AI-Checker's operating model treats `M23.1`, `M23.2`, `M23.3` as bounded
    substeps, not buckets for unlimited follow-up fixes. The default is one
    Orkestrator run per substep; the manifest can explicitly raise or disable
    the limit for unusual recovery windows.
    """
    default_budget = 1
    try:
        data = read_json(default_manifest_path(config))
    except Exception:
        return default_budget
    policy = data.get("policy") or {}
    raw_default = policy.get("max_auto_runs_per_substep")
    budget = _coerce_int(raw_default, default_budget)
    overrides = policy.get("substep_run_budgets") or policy.get("max_auto_runs_by_substep") or {}
    if isinstance(overrides, dict):
        for key, value in overrides.items():
            if detect_substep_id(str(key)) == substep_id:
                return _coerce_int(value, budget)
    unlimited = _rule_substep_ids(
        policy,
        "unlimited_auto_substeps",
        "allow_repeated_substeps",
        "repeatable_substeps",
    )
    if substep_id in unlimited:
        return -1
    return budget


def _substep_budget_action(*, config: ProjectConfig) -> str:
    try:
        data = read_json(default_manifest_path(config))
    except Exception:
        return "block_worker"
    policy = data.get("policy") or {}
    action = str(policy.get("substep_budget_exceeded_action") or "").strip()
    return action or "block_worker"


def _coerce_int(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _substep_run_count(*, config: ProjectConfig, substep_id: str) -> int:
    runs_dir = config.agent_path / RUNS_DIR
    if not runs_dir.exists():
        return 0
    count = 0
    for root in runs_dir.iterdir():
        if not root.is_dir():
            continue
        found = detect_substep_id(root.name)
        if found is None:
            found = detect_substep_id(_run_detection_text(root))
        if found == substep_id:
            count += 1
    return count


def _run_detection_text(root: Path) -> str:
    return "\n".join(
        [
            _read_text(root / "task.md")[:5000],
            _read_text(root / "run.json")[:12000],
            _read_text(root / "artifacts" / "source_decision.json")[:8000],
        ]
    )


def _manifest_redirect_route_guard(
    *,
    config: ProjectConfig,
    source_run_id: str,
    option: DecisionOption,
    source_substep: str | None,
    source_slice: str | None,
    option_substep: str | None,
    option_slice: str | None,
) -> dict | None:
    try:
        data = read_json(default_manifest_path(config))
    except Exception:
        return None
    policy = data.get("policy") or {}
    raw_rules = policy.get("redirect_after_substeps") or policy.get("route_after_substeps") or []
    if isinstance(raw_rules, dict):
        rules = [raw_rules]
    elif isinstance(raw_rules, list):
        rules = [item for item in raw_rules if isinstance(item, dict)]
    else:
        rules = []

    for rule in rules:
        source_matches = _rule_matches_source(rule, source_substep=source_substep, source_slice=source_slice)
        target_matches = _rule_matches_target(rule, option_substep=option_substep, option_slice=option_slice)
        if not (source_matches and target_matches):
            continue
        reason = str(
            rule.get("reason")
            or "The roadmap manifest redirects this selected next step to the next allowed roadmap slice."
        )
        action = str(rule.get("action") or "skip_to_next_roadmap_slice")
        return _route_guard_payload(
            source_run_id=source_run_id,
            option=option,
            action=action,
            reason=reason,
            source_substep=source_substep,
            option_substep=option_substep,
            option_slice=option_slice,
        )
    return None


def _rule_matches_source(rule: dict, *, source_substep: str | None, source_slice: str | None) -> bool:
    wanted_substeps = _rule_substep_ids(rule, "source_substep", "source_substeps", "after_substep", "after_substeps")
    wanted_slices = _rule_slice_ids(rule, "source_slice", "source_slices", "after_slice", "after_slices")
    if wanted_substeps and source_substep not in wanted_substeps:
        return False
    if wanted_slices and source_slice not in wanted_slices:
        return False
    return bool(wanted_substeps or wanted_slices)


def _rule_matches_target(rule: dict, *, option_substep: str | None, option_slice: str | None) -> bool:
    blocked_substeps = _rule_substep_ids(
        rule,
        "block_next_substep",
        "block_next_substeps",
        "blocked_next_substep",
        "blocked_next_substeps",
        "target_substep",
        "target_substeps",
    )
    blocked_slices = _rule_slice_ids(
        rule,
        "block_next_slice",
        "block_next_slices",
        "blocked_next_slice",
        "blocked_next_slices",
        "target_slice",
        "target_slices",
    )
    if blocked_substeps and option_substep in blocked_substeps:
        return True
    if blocked_slices and option_slice in blocked_slices:
        return True
    return not blocked_substeps and not blocked_slices


def _rule_substep_ids(rule: dict, *keys: str) -> set[str]:
    return {
        found
        for value in _rule_values(rule, *keys)
        if (found := detect_substep_id(str(value)))
    }


def _rule_slice_ids(rule: dict, *keys: str) -> set[str]:
    return {
        found
        for value in _rule_values(rule, *keys)
        if (found := detect_slice_id(str(value)))
    }


def _rule_values(rule: dict, *keys: str) -> list[str]:
    values: list[str] = []
    for key in keys:
        raw = rule.get(key)
        if raw is None:
            continue
        if isinstance(raw, str):
            values.append(raw)
        elif isinstance(raw, list):
            values.extend(str(item) for item in raw)
    return values


def _route_guard_payload(
    *,
    source_run_id: str,
    option: DecisionOption,
    action: str,
    reason: str,
    source_substep: str | None,
    option_substep: str | None,
    option_slice: str | None,
) -> dict:
    return {
        "ok": True,
        "kind": "roadmap_auto_route_guard",
        "action": action,
        "source_run_id": source_run_id,
        "source_substep": source_substep,
        "decision_id": option.id,
        "label": option.label,
        "run_title": option.run_title,
        "option_slice": option_slice,
        "option_substep": option_substep,
        "reason": reason,
        "message": f"Roadmap auto-route guard: {reason}",
    }


def _looks_closed_for_auto(value: str) -> bool:
    upper = value.upper()
    return any(
        marker in upper
        for marker in (
            "CLOSED",
            "RELEASED",
            "OPERATOR_CLOSED",
            "FORBIDDEN",
            "MANUAL",
        )
    )


def _current_status_closed_slice_ids(config: ProjectConfig) -> list[str]:
    text = _read_text(config.vault_path / "CURRENT_STATUS.md")
    values: list[str] = []
    for line in text.splitlines():
        lower = line.lower()
        if not any(marker in lower for marker in ("closed", "complete", "do not route", "do not create")):
            continue
        if "auto-routing" not in lower and "do not route" not in lower and "do not create" not in lower:
            continue
        if detect_substep_id(line):
            continue
        found = detect_slice_id(line)
        if found:
            values.append(found)
    return values


def _current_status_closed_substep_ids(config: ProjectConfig) -> list[str]:
    text = _read_text(config.vault_path / "CURRENT_STATUS.md")
    values: list[str] = []
    for line in text.splitlines():
        lower = line.lower()
        if not _line_marks_substep_closed_for_auto(lower):
            continue
        for found in _strict_substep_ids(line):
            if found not in values:
                values.append(found)
    return values


def _line_marks_substep_closed_for_auto(lower_line: str) -> bool:
    """Return True only for explicit closed/manual auto-routing markers.

    Status files often contain guardrail text such as "Do not create M23.1.1".
    That forbids a sub-sub-slice, but it must not close the valid parent
    substep M23.1. Keep this predicate intentionally narrow so Codex can route
    normal release-closure/pre-release continuations inside an open substep.
    """
    return (
        "closed for orkestrator auto-routing" in lower_line
        or "closed/manual for orkestrator auto-routing" in lower_line
        or "manual for orkestrator auto-routing" in lower_line
        or "operator_closed" in lower_line
        or "do not route another" in lower_line
        or ("seven attempts" in lower_line and "do not route" in lower_line)
    )


def _strict_substep_ids(line: str) -> list[str]:
    result: list[str] = []
    for match in re.finditer(r"\bM(\d{1,2})\.(\d{1,2})(?!\.)\b", line, flags=re.IGNORECASE):
        value = f"M{int(match.group(1))}.{int(match.group(2))}"
        if value not in result:
            result.append(value)
    return result


def _persistent_execution_blocker_count(*, config: ProjectConfig, substep_id: str) -> int:
    runs_dir = config.agent_path / RUNS_DIR
    if not runs_dir.exists():
        return 0
    count = 0
    for root in runs_dir.iterdir():
        if not root.is_dir():
            continue
        haystack = "\n".join(
            [
                root.name,
                _read_text(root / "task.md")[:5000],
                _read_text(root / "artifacts" / "claude_result.json")[:12000],
                _read_text(root / "agent-output" / "claude.stdout.txt")[:12000],
            ]
        )
        if detect_substep_id(haystack) != substep_id:
            continue
        if _text_has_execution_permission_blocker(haystack):
            count += 1
    return count


def _option_mentions_execution_permission(option: DecisionOption) -> bool:
    text = "\n".join([option.id, option.label, option.run_title or "", option.scenario, option.task or ""])
    return _text_has_execution_permission_blocker(text) or any(
        token in text.lower()
        for token in (
            "execution-enabled",
            "execution enabled",
            "permissioned",
            "python/script execution",
            "python execution",
            "requires approval",
        )
    )


def _text_has_execution_permission_blocker(text: str) -> bool:
    lower = text.lower()
    return (
        "this command requires approval" in lower
        or "python_execution" in lower
        or "execution_permission" in lower
        or "permission classifier" in lower
        or "posix_spawn" in lower
    )


def _roadmap_pause_for_selected_next_step(
    *,
    config: ProjectConfig,
    source_run_id: str,
    option: DecisionOption,
) -> dict | None:
    try:
        plan = load_roadmap_plan(config)
    except Exception:
        return None
    source_substep = _source_run_substep_id(config=config, source_run_id=source_run_id)
    if not source_substep or source_substep not in plan.pause_after_substep_ids:
        return None
    source_slice = detect_slice_id(source_substep)
    option_substep = _option_substep_id(option)
    option_slice = _option_slice_id(option)
    if option_substep == source_substep:
        return None
    if option_slice == source_slice and option_substep is None:
        return None
    return {
        "ok": True,
        "kind": "roadmap_operator_pause",
        "source_run_id": source_run_id,
        "source_substep": source_substep,
        "decision_id": option.id,
        "label": option.label,
        "run_title": option.run_title,
        "option_slice": option_slice,
        "option_substep": option_substep,
        "message": (
            f"Roadmap auto-routing paused after {source_substep} by operator request. "
            "The selected next step was recorded but not launched."
        ),
    }


def _source_run_substep_id(*, config: ProjectConfig, source_run_id: str) -> str | None:
    run_paths = RunPaths.existing(config.agent_path, source_run_id)
    return (
        detect_substep_id(source_run_id)
        or detect_substep_id(_read_text(run_paths.root / "task.md"))
        or detect_substep_id(_read_text(run_paths.root / "run.json"))
        or detect_substep_id(_read_text(run_paths.artifacts / "source_decision.json"))
    )


def _option_slice_id(option: DecisionOption) -> str | None:
    for value in [option.id, option.label, option.run_title or "", option.scenario, option.task or ""]:
        found = detect_slice_id(str(value))
        if found:
            return found
    return None


def _option_substep_id(option: DecisionOption) -> str | None:
    for value in [option.id, option.label, option.run_title or "", option.scenario, option.task or ""]:
        found = detect_substep_id(str(value))
        if found:
            return found
    return None


def _slice_policy_violation_payload(
    *,
    source_run_id: str,
    option: DecisionOption,
    violations: list[str],
    decision_maker: str,
) -> dict:
    return {
        "ok": False,
        "kind": "slice_policy_violation",
        "source_run_id": source_run_id,
        "decision_maker": decision_maker,
        "decision_id": option.id,
        "label": option.label,
        "run_title": option.run_title,
        "violations": violations,
        "message": (
            "Codex/Operator next step violates AI-Checker large-slice policy. "
            "Use only N.1/N.2/N.3 slice names; do not create M5.2.1/M5.2.2-style micro-runs. "
            f"See {SLICE_POLICY_DOC}."
        ),
    }


def _forbidden_task_slice_tokens(task: str) -> list[str]:
    relevant_lines: list[str] = []
    for line in task.splitlines():
        stripped = line.strip()
        lowered = stripped.lower()
        if (
            stripped.startswith("#")
            or "slice" in lowered
            or "milestone" in lowered
            or "operator decision" in lowered
            or "run title" in lowered
            or "m5." in lowered
            or "m4." in lowered
            or "m3." in lowered
        ):
            relevant_lines.append(stripped)

    tokens: list[str] = []
    for line in relevant_lines:
        for token in _forbidden_slice_tokens_ignoring_policy_prohibitions(line, strict=True):
            if token not in tokens:
                tokens.append(token)
    return tokens


def _forbidden_slice_tokens_ignoring_policy_prohibitions(value: str, *, strict: bool) -> list[str]:
    tokens: list[str] = []
    for line in value.splitlines() or [value]:
        for segment in _slice_policy_segments(line):
            segment_tokens = _forbidden_slice_tokens(segment, strict=strict)
            if not segment_tokens or _line_is_slice_policy_prohibition(segment):
                continue
            for token in segment_tokens:
                if token not in tokens:
                    tokens.append(token)
    return tokens


def _slice_policy_segments(line: str) -> list[str]:
    """Split policy text without splitting decimal slice tokens.

    Codex often writes compact constraints such as
    ``no M16.4, M16.3.1, or fix-only micro-slice``. Those references are
    useful guardrails, not routing requests. At the same time a mixed sentence
    like ``do not create M16.3.1; create M16.3.2`` should still reject the
    second clause. Segmenting on clause punctuation keeps both cases precise.
    """
    return [part.strip() for part in re.split(r"[;|]|\.(?=\s|$)", line) if part.strip()]


def _line_is_slice_policy_prohibition(line: str) -> bool:
    lowered = line.lower()
    line_tokens = _forbidden_slice_tokens(line, strict=True)
    if not line_tokens:
        return False
    first_token_index = min(
        index
        for token in line_tokens
        if (index := lowered.find(token.lower())) >= 0
    )
    prefix = lowered[:first_token_index]
    prohibition_prefix_markers = (
        "do not",
        "don't",
        "without",
        "avoid",
        "forbid",
        "forbidden",
        "prohibit",
        "prohibited",
        "no",
    )
    if any(re.search(rf"\b{re.escape(marker)}\b", prefix) for marker in prohibition_prefix_markers):
        return True
    suffix = lowered[first_token_index:]
    prohibition_suffix_markers = (
        "remain forbidden",
        "remains forbidden",
        "stay forbidden",
        "stays forbidden",
        "remain prohibited",
        "remains prohibited",
        "not allowed",
        "forbidden",
        "prohibited",
    )
    if any(marker in suffix for marker in prohibition_suffix_markers):
        return True
    prohibition_markers = (
        "do not create",
        "do not use",
        "do not return",
        "do not start",
        "do not propose",
        "don't create",
        "don't use",
        "without creating",
        "avoid creating",
        "no sub-sub-slice",
        "no sub-sub slice",
        "no micro-slice",
        "no micro slice",
        "no fix-only",
    )
    if any(marker in lowered for marker in prohibition_markers):
        return True
    if "no " in lowered and any(
        marker in lowered for marker in ("sub-sub", "micro-slice", "micro slice", "fix-only")
    ):
        return True
    return bool(re.search(r"\bno\b.{0,120}\bM?\d+[\._-]\d+[\._-]\d+\b", line, flags=re.IGNORECASE))


def _forbidden_slice_tokens(value: str, *, strict: bool) -> list[str]:
    tokens: list[str] = []
    patterns = [
        FORBIDDEN_DECIMAL_SLICE_RE,
        FORBIDDEN_DECIMAL_SUBSTEP_RE,
        FORBIDDEN_M_SLUG_SLICE_RE,
        FORBIDDEN_M_SLUG_SUBSTEP_RE,
    ]
    if strict:
        # Dynamic option ids often arrive already slugified. Require the M prefix
        # or a 1-2 digit major number to avoid flagging dates such as 2026_05_23.
        patterns.append(FORBIDDEN_BARE_SLUG_SLICE_RE)
    for pattern in patterns:
        for match in pattern.finditer(value):
            token = match.group(0)
            if token not in tokens:
                tokens.append(token)
    return tokens


def _dynamic_options_from_result(result: dict) -> list[DecisionOption]:
    raw_options = result.get("operator_options") or result.get("operator_decisions") or []
    selected_next_step = result.get("selected_next_step") or result.get("next_step")
    if isinstance(selected_next_step, dict):
        raw_options = [selected_next_step, *raw_options]
    if not isinstance(raw_options, list):
        return []
    options: list[DecisionOption] = []
    seen: set[str] = set()
    for raw in raw_options:
        if not isinstance(raw, dict):
            continue
        option_id = _clean_dynamic_option_id(str(raw.get("id") or ""))
        if not option_id or option_id in seen:
            continue
        label = str(raw.get("label") or option_id.replace("_", " ").title()).strip()
        scenario = str(raw.get("scenario") or raw.get("description") or "").strip()
        if not label or not scenario:
            continue
        requested_agent = str(raw.get("next_agent") or "Claude").strip().lower()
        next_agent = "None" if requested_agent in {"none", "hold", "operator", "human"} else "Claude"
        if option_id == "run_a1_after_mart_extension":
            next_agent = "Claude"
        run_title_value = raw.get("run_title")
        if option_id == "run_a1_after_mart_extension":
            run_title = str(run_title_value or "AI-Checker A1 mart extension forward eval").strip()
        else:
            run_title = None if next_agent == "None" else str(run_title_value or label).strip()
        default_button = "Record Decision" if next_agent == "None" else "Prepare Prompt"
        if option_id == "run_a1_after_mart_extension":
            default_button = "Prepare A1 Claude Prompt"
        button = str(raw.get("button") or default_button).strip()
        task = str(raw.get("task") or raw.get("prompt_task") or "").strip() or None
        requires_operator = bool(
            raw.get("requires_operator")
            or raw.get("operator_required")
            or raw.get("human_gate")
            or raw.get("operator_gate")
        )
        options.append(
            DecisionOption(
                id=option_id,
                label=label,
                button=button,
                next_agent=next_agent,
                run_title=run_title,
                scenario=scenario,
                recommended=bool(raw.get("recommended")),
                task=task,
                requires_operator=requires_operator,
            )
        )
        seen.add(option_id)
    return options[:6]


def _codex_requires_operator(result: dict) -> bool:
    next_gate = str(result.get("next_gate") or "").upper()
    if next_gate == "BLOCKED_HUMAN":
        return True
    return bool(
        result.get("requires_operator")
        or result.get("operator_required")
        or result.get("human_gate")
        or result.get("operator_gate")
    )


def _clean_dynamic_option_id(value: str) -> str:
    cleaned = "".join(char.lower() if char.isalnum() else "_" for char in value.strip())
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    return cleaned.strip("_")


def _looks_like_next_slice_gate(result: dict, report_text: str) -> bool:
    haystack = " ".join(
        [
            str(result.get("summary") or ""),
            " ".join(str(item) for item in result.get("risk_notes") or []),
            report_text,
        ]
    ).lower()
    return "m4" in haystack and ("operator" in haystack or "human" in haystack or "go" in haystack)


def _gate_kind_for_result(result: dict, report_text: str, task_text: str) -> str | None:
    verdict = _decision_verdict(result)
    if verdict not in {"ACCEPTED", "ACCEPTED_WITH_FIXES", "IMPLEMENTED"}:
        return None
    if _dynamic_options_from_result(result):
        return "dynamic"
    haystack = " ".join(
        [
            str(result.get("summary") or ""),
            str(result.get("next_recommended_slice") or ""),
            " ".join(str(item) for item in result.get("risk_notes") or []),
            report_text,
        ]
    ).lower()
    task_haystack = task_text.lower()
    if _looks_like_csv_forward_eval_gate(haystack):
        return "csv_forward_eval"
    if (
        "m5" in haystack
        and ("operator" in haystack or "go" in haystack)
        and "m4" in task_haystack
        and "m5" not in task_haystack
    ):
        return "m5"
    if (
        "m4" in haystack
        and ("operator" in haystack or "human" in haystack or "go" in haystack)
        and "m3" in task_haystack
        and "m4" not in task_haystack
    ):
        return "m4"
    return "generic"


def _looks_like_csv_forward_eval_gate(haystack: str) -> bool:
    return (
        ("csv" in haystack or "articles_bs" in haystack or "articles_bs_18-22" in haystack)
        and ("forward-eval" in haystack or "forward_eval" in haystack or "coverage" in haystack)
    )


def _decision_source(run_paths: RunPaths) -> tuple[Path, str] | None:
    candidates = [
        (run_paths.artifacts / "claude_result.json", "claude"),
        (run_paths.artifacts / "codex_result.json", "codex"),
    ]
    existing = [(path, agent) for path, agent in candidates if path.exists()]
    if not existing:
        return None
    return max(existing, key=lambda item: item[0].stat().st_mtime)


def _source_report_text(run_paths: RunPaths, result_path: Path) -> str:
    agent = "claude" if result_path.name.startswith("claude_") else "codex"
    return _read_text(run_paths.agent_output / f"{agent}.stdout.txt")


def _decision_verdict(result: dict) -> str:
    return str(result.get("verdict") or result.get("status") or "").upper()


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _load_state(config: ProjectConfig) -> OrkestratorState:
    if config.state_path.exists():
        return OrkestratorState.load(config.state_path)
    return OrkestratorState.initial(config.project, max_loops=config.max_loops)
