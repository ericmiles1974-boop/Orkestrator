from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from orkestrator.cli import main
from orkestrator.config import ProjectConfig
from orkestrator.decisions import (
    DecisionOption,
    prepare_codex_auto_next_prompt,
    validate_decision_option_for_routing,
)
from orkestrator.ui import api_codex_handoff, api_status


class SlicePolicyTests(unittest.TestCase):
    def test_validator_allows_major_slice_decimal_level(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, vault = _init_repo(tmp)
            config = ProjectConfig.load(repo)
            option = DecisionOption(
                id="m5_2_runtime_release",
                label="M5.2 Runtime Release",
                button="Prepare Prompt",
                next_agent="Claude",
                scenario="Bundle fixes into the allowed M5.2 release step.",
                run_title="AI-Checker M5.2 runtime release",
                recommended=True,
                task="# AI-Checker M5.2 Runtime Release\n\n## Goal\n\nRelease the allowed slice.\n",
            )

            self.assertEqual(validate_decision_option_for_routing(config=config, option=option), [])

    def test_validator_rejects_sub_sub_slice_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _vault = _init_repo(tmp)
            config = ProjectConfig.load(repo)
            option = DecisionOption(
                id="m5_2_2_fix",
                label="M5.2.2 Fix",
                button="Prepare Prompt",
                next_agent="Claude",
                scenario="Create M5.2.2-fix as a micro-run.",
                run_title="AI-Checker M5.2.2 derived-v1 fix",
                recommended=True,
                task="# AI-Checker M5.2.2 Derived-v1 Fix\n\n## Goal\n\nDo the micro fix.\n",
            )

            violations = validate_decision_option_for_routing(config=config, option=option)

            self.assertTrue(violations)
            self.assertTrue(any("run_title" in item for item in violations))
            self.assertTrue(any("task contains" in item for item in violations))

    def test_validator_allows_forbidden_token_in_policy_prohibition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _vault = _init_repo(tmp)
            config = ProjectConfig.load(repo)
            option = DecisionOption(
                id="m11_3_recommendation_semantics_finalization",
                label="M11.3 Recommendation Semantics Finalization",
                button="Prepare Prompt",
                next_agent="Claude",
                scenario="Bundle the review findings without creating M11.2.1-style micro-runs.",
                run_title="AI-Checker M11.3 recommendation semantics finalization",
                recommended=True,
                task=(
                    "# AI-Checker M11.3 Recommendation Semantics Finalization\n\n"
                    "## Hard Constraints\n\n"
                    "Do not create M11.2.1 or any sub-sub-slice.\n"
                ),
            )

            self.assertEqual(validate_decision_option_for_routing(config=config, option=option), [])

    def test_validator_allows_negated_micro_slice_examples_in_scenario(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _vault = _init_repo(tmp)
            config = ProjectConfig.load(repo)
            option = DecisionOption(
                id="m16_3_release_readiness_completion",
                label="M16.3 Draft Workflow Release Readiness Completion",
                button="Prepare Prompt",
                next_agent="Claude",
                scenario=(
                    "Continue inside the existing M16.3 bundle; "
                    "no M16.4, M16.3.1, or fix-only micro-slice."
                ),
                run_title="M16.3 Draft Workflow Release Readiness Completion",
                recommended=True,
                task="# AI-Checker M16.3 Draft Workflow Release Readiness Completion\n",
            )

            self.assertEqual(validate_decision_option_for_routing(config=config, option=option), [])

    def test_validator_allows_negated_no_m16_4_or_m16_3_1_constraints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _vault = _init_repo(tmp)
            config = ProjectConfig.load(repo)
            option = DecisionOption(
                id="m16_3_release_readiness_completion",
                label="M16.3 Draft Workflow Release Readiness Completion",
                button="Prepare Prompt",
                next_agent="Claude",
                scenario="Hard constraints: no M16.4 or M16.3.1 naming; continue inside M16.3.",
                run_title="M16.3 Draft Workflow Release Readiness Completion",
                recommended=True,
                task=(
                    "# AI-Checker M16.3 Draft Workflow Release Readiness Completion\n\n"
                    "## Hard Constraints\n\n"
                    "No M16.4 or M16.3.1 naming.\n"
                ),
            )

            self.assertEqual(validate_decision_option_for_routing(config=config, option=option), [])

    def test_validator_allows_forbidden_suffix_constraints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _vault = _init_repo(tmp)
            config = ProjectConfig.load(repo)
            option = DecisionOption(
                id="m16_3_release_readiness_completion",
                label="M16.3 Draft Workflow Release Readiness Completion",
                button="Prepare Prompt",
                next_agent="Claude",
                scenario=(
                    "Production writes, deploys, M16.4 naming, and M16.3.1 naming "
                    "remain forbidden."
                ),
                run_title="M16.3 Draft Workflow Release Readiness Completion",
                recommended=True,
                task="# AI-Checker M16.3 Draft Workflow Release Readiness Completion\n",
            )

            self.assertEqual(validate_decision_option_for_routing(config=config, option=option), [])

    def test_validator_rejects_true_mixed_clause_after_policy_prohibition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _vault = _init_repo(tmp)
            config = ProjectConfig.load(repo)
            option = DecisionOption(
                id="m16_3_release_readiness_completion",
                label="M16.3 Draft Workflow Release Readiness Completion",
                button="Prepare Prompt",
                next_agent="Claude",
                scenario="Do not create M16.3.1; create M16.3.2 as the next micro-run.",
                run_title="M16.3 Draft Workflow Release Readiness Completion",
                recommended=True,
                task="# AI-Checker M16.3 Draft Workflow Release Readiness Completion\n",
            )

            violations = validate_decision_option_for_routing(config=config, option=option)

            self.assertTrue(violations)
            self.assertTrue(any("scenario" in item and "M16.3.2" in item for item in violations))

    def test_validator_rejects_true_m16_4_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _vault = _init_repo(tmp)
            config = ProjectConfig.load(repo)
            option = DecisionOption(
                id="m16_4_extra_polish",
                label="M16.4 Extra Polish",
                button="Prepare Prompt",
                next_agent="Claude",
                scenario="Start an extra M16.4 polishing pass.",
                run_title="M16.4 Extra Polish",
                recommended=True,
                task="# AI-Checker M16.4 Extra Polish\n",
            )

            violations = validate_decision_option_for_routing(config=config, option=option)

            self.assertTrue(violations)
            self.assertTrue(any("M16.4" in item or "m16_4_extra" in item for item in violations))

    def test_validator_allows_csv_date_range_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _vault = _init_repo(tmp)
            config = ProjectConfig.load(repo)
            option = DecisionOption(
                id="m13_1_evidence_recheck",
                label="M13.1 Evidence Recheck",
                button="Prepare Prompt",
                next_agent="Claude",
                scenario=(
                    "Use `/Users/eric/Downloads/Articles_BS_18-22_04_2026.csv` "
                    "as read-only evidence input."
                ),
                run_title="M13.1 Evidence Recheck",
                recommended=True,
                task=(
                    "# AI-Checker M13.1 Evidence Recheck\n\n"
                    "CSV input: `/Users/eric/Downloads/Articles_BS_18-22_04_2026.csv`\n"
                ),
            )

            self.assertEqual(validate_decision_option_for_routing(config=config, option=option), [])

    def test_validator_rejects_manual_closed_roadmap_slice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, vault = _init_repo(tmp)
            manifest = vault / "docs" / "roadmap" / "m9_m18_orkestrator_overnight_manifest.json"
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(
                json.dumps({"policy": {"manual_closed_slices": ["M12"]}, "roadmap": [{"slice": "M12"}]}),
                encoding="utf-8",
            )
            config = ProjectConfig.load(repo)
            option = DecisionOption(
                id="m12_2_drain_monitor",
                label="M12.2 Drain Monitor",
                button="Prepare Prompt",
                next_agent="Claude",
                scenario="Return to a manual slice.",
                run_title="AI-Checker M12.2 drain monitor",
                recommended=True,
                task="# AI-Checker M12.2 Drain Monitor\n",
            )

            violations = validate_decision_option_for_routing(config=config, option=option)

            self.assertTrue(violations)
            self.assertTrue(any("manual/closed" in item for item in violations))

    def test_codex_auto_next_rejects_invalid_sub_sub_slice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, vault = _init_repo(tmp)
            self.assertEqual(main(["start", "--repo", str(repo), "Slice policy task", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]
            body = (
                "# Codex Review\n\nAccepted but returned invalid micro-slice metadata.\n\n"
                + json.dumps(
                    {
                        "verdict": "ACCEPTED",
                        "summary": "Accepted, but next step violates slice policy.",
                        "findings": [],
                        "required_fixes": [],
                        "risk_notes": [],
                        "obsidian_logs": [
                            str(vault / "logs" / "001-codex.md"),
                            str(vault / "logs" / "index.md"),
                        ],
                        "selected_next_step": {
                            "id": "m5_2_2_fix",
                            "label": "M5.2.2 Fix",
                            "button": "Prepare Prompt",
                            "next_agent": "Claude",
                            "scenario": "Create a forbidden M5.2.2 micro-fix.",
                            "run_title": "AI-Checker M5.2.2 derived-v1 fix",
                            "recommended": True,
                            "requires_operator": False,
                            "task": "# AI-Checker M5.2.2 Derived-v1 Fix\n\n## Goal\n\nDo the micro fix.\n",
                        },
                        "operator_options": [],
                        "next_gate": "READY_FOR_CLAUDE_NEXT",
                    }
                )
            )

            response = api_codex_handoff(repo, run_id, body)

            self.assertFalse(response["ok"], response)
            status = api_status(repo)
            self.assertEqual(status["state"]["state"], "FAILED")
            self.assertIn("large-slice policy", status["state"]["last_error"])
            violation_path = repo / ".agent" / "runs" / run_id / "artifacts" / "slice_policy_violation.json"
            self.assertTrue(violation_path.exists())
            violation = json.loads(violation_path.read_text(encoding="utf-8"))
            self.assertEqual(violation["kind"], "slice_policy_violation")
            self.assertEqual(violation["decision_id"], "m5_2_2_fix")

    def test_codex_auto_next_accepts_policy_constraints_as_constraints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, vault = _init_repo(tmp)
            self.assertEqual(main(["start", "--repo", str(repo), "Slice policy task", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]
            run_root = repo / ".agent" / "runs" / run_id
            result = {
                "verdict": "FIX_REQUESTED",
                "summary": "Route continuation inside M16.3 with explicit no-micro-slice constraints.",
                "findings": [{"severity": "medium", "summary": "Needs release-readiness completion."}],
                "required_fixes": ["Complete the M16.3 release-readiness bundle."],
                "risk_notes": [],
                "obsidian_logs": [
                    str(vault / "logs" / "001-codex.md"),
                    str(vault / "logs" / "index.md"),
                ],
                "selected_next_step": {
                    "id": "m16_3_release_readiness_completion",
                    "label": "M16.3 Draft Workflow Release Readiness Completion",
                    "button": "Prepare Prompt",
                    "next_agent": "Claude",
                    "scenario": (
                        "Keep the work inside existing M16.3 bundle; "
                        "no M16.4, M16.3.1, or fix-only micro-slice."
                    ),
                    "run_title": "M16.3 Draft Workflow Release Readiness Completion",
                    "recommended": True,
                    "requires_operator": False,
                    "task": (
                        "# AI-Checker M16.3 Draft Workflow Release Readiness Completion\n\n"
                        "## Hard Constraints\n\n"
                        "No M16.4 or M16.3.1 naming.\n\n"
                        "## Expected Final Gate\n\n"
                        "READY_FOR_CODEX_REVIEW\n"
                    ),
                },
                "operator_options": [],
                "next_gate": "READY_FOR_CLAUDE_NEXT",
            }
            (run_root / "artifacts" / "codex_result.json").write_text(json.dumps(result), encoding="utf-8")

            response = prepare_codex_auto_next_prompt(
                config=ProjectConfig.load(repo),
                source_run_id=run_id,
            )

            self.assertTrue(response["ok"], response)
            self.assertTrue(response["auto_advanced"], response)
            self.assertIn("m16-3-draft-workflow-release-readiness-completion", response["new_run_id"])

    def test_codex_auto_next_pauses_at_operator_pause_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, vault = _init_repo(tmp)
            manifest = vault / "docs" / "roadmap" / "m9_m22_orkestrator_overnight_manifest.json"
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(
                json.dumps(
                    {
                        "policy": {"operator_pause_after_substeps": ["M17.3"]},
                        "roadmap": [
                            {"slice": "M17", "title": "Controlled Data", "substeps": ["M17.3 Closure"]},
                            {"slice": "M18", "title": "Next", "substeps": ["M18.1 Next"]},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(main(["start", "--repo", str(repo), "# AI-Checker M17.3 Done", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]
            run_root = repo / ".agent" / "runs" / run_id
            result = {
                "verdict": "ACCEPTED",
                "summary": "M17.3 accepted; M18 would normally be next.",
                "findings": [],
                "required_fixes": [],
                "risk_notes": [],
                "obsidian_logs": [
                    str(vault / "logs" / "001-codex.md"),
                    str(vault / "logs" / "index.md"),
                ],
                "selected_next_step": {
                    "id": "m18_1_next",
                    "label": "M18.1 Next",
                    "button": "Prepare Prompt",
                    "next_agent": "Claude",
                    "scenario": "Start M18.1 after M17.3 closure.",
                    "run_title": "M18.1 Next",
                    "recommended": True,
                    "requires_operator": False,
                    "task": "# AI-Checker M18.1 Next\n",
                },
                "operator_options": [],
                "next_gate": "READY_FOR_CLAUDE_NEXT",
            }
            (run_root / "artifacts" / "codex_result.json").write_text(json.dumps(result), encoding="utf-8")

            response = prepare_codex_auto_next_prompt(
                config=ProjectConfig.load(repo),
                source_run_id=run_id,
            )

            self.assertTrue(response["ok"], response)
            self.assertFalse(response["auto_advanced"], response)
            self.assertEqual(response["roadmap_pause"]["source_substep"], "M17.3")
            self.assertEqual(response["roadmap_pause"]["option_slice"], "M18")
            self.assertFalse(any("m18-1" in path.name for path in (repo / ".agent" / "runs").iterdir()))

    def test_codex_auto_next_skips_current_status_closed_substep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, vault = _init_repo(tmp)
            manifest = vault / "docs" / "roadmap" / "m9_m23_orkestrator_overnight_manifest.json"
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(
                json.dumps(
                    {
                        "roadmap": [
                            {"slice": "M19", "title": "LowPV", "substeps": ["M19.2 Execution"]},
                            {"slice": "M20", "title": "Retrain Lab", "substeps": ["M20.1 Design"]},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (vault / "CURRENT_STATUS.md").write_text(
                "M19.2 is closed for Orkestrator auto-routing. Do not route another Claude turn into M19.2.\n",
                encoding="utf-8",
            )
            self.assertEqual(
                main(["start", "--repo", str(repo), "# AI-Checker M19.2 Permissioned Preflight Completion", "--dry-run"]),
                0,
            )
            run_id = api_status(repo)["state"]["active_run_id"]
            body = (
                "# Codex Review\n\nBlocked, but M19.2 is now externally closed.\n\n"
                + json.dumps(
                    {
                        "verdict": "BLOCKED",
                        "summary": "Same M19.2 permission blocker.",
                        "findings": [],
                        "required_fixes": [],
                        "risk_notes": ["This command requires approval"],
                        "obsidian_logs": [
                            str(vault / "logs" / "001-codex.md"),
                            str(vault / "logs" / "index.md"),
                        ],
                        "selected_next_step": {
                            "id": "m19_2_permissioned_preflight_completion",
                            "label": "M19.2 Permissioned Preflight Completion",
                            "button": "Prepare Prompt",
                            "next_agent": "Claude",
                            "scenario": "Retry M19.2 after Python permission blocker.",
                            "run_title": "M19.2 Permissioned Preflight Completion",
                            "recommended": True,
                            "requires_operator": False,
                            "task": "# M19.2 Permissioned Preflight Completion\n",
                        },
                        "operator_options": [],
                        "next_gate": "READY_FOR_CLAUDE_NEXT",
                    }
                )
            )

            response = api_codex_handoff(repo, run_id, body)

            self.assertTrue(response["ok"], response)
            self.assertEqual(response["status"]["state"]["state"], "DONE")
            guard_path = repo / ".agent" / "runs" / run_id / "artifacts" / "roadmap_auto_route_guard.json"
            self.assertTrue(guard_path.exists())
            guard = json.loads(guard_path.read_text(encoding="utf-8"))
            self.assertEqual(guard["action"], "skip_to_next_roadmap_slice")
            self.assertEqual(guard["option_substep"], "M19.2")
            m19_runs = [path for path in (repo / ".agent" / "runs").iterdir() if "m19-2" in path.name]
            self.assertEqual(len(m19_runs), 1)

    def test_codex_auto_next_blocks_repeated_parent_substep_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, vault = _init_repo(tmp)
            manifest = vault / "docs" / "roadmap" / "m9_m23_orkestrator_overnight_manifest.json"
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(
                json.dumps({"roadmap": [{"slice": "M23", "title": "Daily Outcomes", "substeps": ["M23.1 Upload"]}]}),
                encoding="utf-8",
            )
            (vault / "CURRENT_STATUS.md").write_text(
                (
                    "status: M23_1_RELEASE_CLOSURE_FIX_REQUESTED\n\n"
                    "Next safe action: M23.1 Admin CSV Upload Release Closure. "
                    "Do not create `M23.1.1`. Do not start M23.2 until Codex accepts.\n"
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                main(["start", "--repo", str(repo), "# AI-Checker M23.1 Admin CSV Upload Pre-Release", "--dry-run"]),
                0,
            )
            run_id = api_status(repo)["state"]["active_run_id"]
            run_root = repo / ".agent" / "runs" / run_id
            result = {
                "verdict": "FIX_REQUESTED",
                "summary": "Needs M23.1 release closure, but no sub-sub-slice.",
                "findings": [{"severity": "P1", "issue": "Race remains"}],
                "required_fixes": ["Close the M23.1 release closure race."],
                "risk_notes": [],
                "obsidian_logs": [
                    str(vault / "logs" / "001-codex.md"),
                    str(vault / "logs" / "index.md"),
                ],
                "selected_next_step": {
                    "id": "m23_1_admin_csv_upload_release_closure",
                    "label": "M23.1 Admin CSV Upload Release Closure",
                    "button": "Prepare Prompt",
                    "next_agent": "Claude",
                    "scenario": "Continue inside M23.1; no M23.1.1 and no M23.2.",
                    "run_title": "M23.1 Admin CSV Upload Release Closure",
                    "recommended": True,
                    "requires_operator": False,
                    "task": "# AI-Checker M23.1 Admin CSV Upload Release Closure\n\nDo not create M23.1.1.\n",
                },
                "operator_options": [],
                "next_gate": "READY_FOR_CLAUDE_NEXT",
            }
            (run_root / "artifacts" / "codex_result.json").write_text(json.dumps(result), encoding="utf-8")

            response = prepare_codex_auto_next_prompt(config=ProjectConfig.load(repo), source_run_id=run_id)

            self.assertTrue(response["ok"], response)
            self.assertFalse(response["auto_advanced"], response)
            self.assertEqual(response["route_guard"]["action"], "block_worker")
            self.assertEqual(response["route_guard"]["option_substep"], "M23.1")
            self.assertIn("already has 1 Orkestrator run", response["route_guard"]["reason"])
            self.assertTrue((run_root / "artifacts" / "roadmap_auto_route_guard.json").exists())
            m23_1_runs = [path for path in (repo / ".agent" / "runs").iterdir() if "m23-1" in path.name]
            self.assertEqual(len(m23_1_runs), 1)

    def test_codex_auto_next_allows_repeated_parent_substep_when_manifest_budget_allows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, vault = _init_repo(tmp)
            manifest = vault / "docs" / "roadmap" / "m9_m23_orkestrator_overnight_manifest.json"
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(
                json.dumps(
                    {
                        "policy": {"max_auto_runs_per_substep": 2},
                        "roadmap": [{"slice": "M23", "title": "Daily Outcomes", "substeps": ["M23.1 Upload"]}],
                    }
                ),
                encoding="utf-8",
            )
            (vault / "CURRENT_STATUS.md").write_text(
                (
                    "status: M23_1_RELEASE_CLOSURE_FIX_REQUESTED\n\n"
                    "Next safe action: M23.1 Admin CSV Upload Release Closure. "
                    "Do not create `M23.1.1`. Do not start M23.2 until Codex accepts.\n"
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                main(["start", "--repo", str(repo), "# AI-Checker M23.1 Admin CSV Upload Pre-Release", "--dry-run"]),
                0,
            )
            run_id = api_status(repo)["state"]["active_run_id"]
            run_root = repo / ".agent" / "runs" / run_id
            result = {
                "verdict": "FIX_REQUESTED",
                "summary": "Needs M23.1 release closure, but no sub-sub-slice.",
                "findings": [{"severity": "P1", "issue": "Race remains"}],
                "required_fixes": ["Close the M23.1 release closure race."],
                "risk_notes": [],
                "obsidian_logs": [
                    str(vault / "logs" / "001-codex.md"),
                    str(vault / "logs" / "index.md"),
                ],
                "selected_next_step": {
                    "id": "m23_1_admin_csv_upload_release_closure",
                    "label": "M23.1 Admin CSV Upload Release Closure",
                    "button": "Prepare Prompt",
                    "next_agent": "Claude",
                    "scenario": "Continue inside M23.1; no M23.1.1 and no M23.2.",
                    "run_title": "M23.1 Admin CSV Upload Release Closure",
                    "recommended": True,
                    "requires_operator": False,
                    "task": "# AI-Checker M23.1 Admin CSV Upload Release Closure\n\nDo not create M23.1.1.\n",
                },
                "operator_options": [],
                "next_gate": "READY_FOR_CLAUDE_NEXT",
            }
            (run_root / "artifacts" / "codex_result.json").write_text(json.dumps(result), encoding="utf-8")

            response = prepare_codex_auto_next_prompt(config=ProjectConfig.load(repo), source_run_id=run_id)

            self.assertTrue(response["ok"], response)
            self.assertTrue(response["auto_advanced"], response)
            self.assertIn("m23-1-admin-csv-upload-release-closure", response["new_run_id"])
            self.assertFalse((run_root / "artifacts" / "roadmap_auto_route_guard.json").exists())

    def test_codex_auto_next_redirects_after_manifest_substep_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, vault = _init_repo(tmp)
            manifest = vault / "docs" / "roadmap" / "m9_m23_orkestrator_overnight_manifest.json"
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(
                json.dumps(
                    {
                        "policy": {
                            "redirect_after_substeps": [
                                {
                                    "source_substep": "M23.1",
                                    "block_next_substeps": ["M23.2", "M23.3"],
                                    "action": "skip_to_next_roadmap_slice",
                                    "reason": (
                                        "M23.1 may release, but M23.2/M23.3 must wait for "
                                        "production model drift reconciliation."
                                    ),
                                }
                            ]
                        },
                        "roadmap": [
                            {
                                "slice": "M23",
                                "title": "Daily Outcomes",
                                "substeps": ["M23.1 Upload", "M23.2 Apply", "M23.3 Eval"],
                            },
                            {
                                "slice": "M24",
                                "title": "Production Model Drift Reconciliation",
                                "substeps": ["M24.1 Drift Inventory"],
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                main(["start", "--repo", str(repo), "# AI-Checker M23.1 Admin CSV Upload Release Package", "--dry-run"]),
                0,
            )
            run_id = api_status(repo)["state"]["active_run_id"]
            run_root = repo / ".agent" / "runs" / run_id
            result = {
                "verdict": "ACCEPTED",
                "summary": "M23.1 accepted, but selected M23.2 before drift reconciliation.",
                "findings": [],
                "required_fixes": [],
                "risk_notes": [],
                "obsidian_logs": [
                    str(vault / "logs" / "001-codex.md"),
                    str(vault / "logs" / "index.md"),
                ],
                "selected_next_step": {
                    "id": "m23_2_automatic_outcome_apply",
                    "label": "M23.2 Automatic Outcome Apply",
                    "button": "Prepare Prompt",
                    "next_agent": "Claude",
                    "scenario": "Start M23.2 after M23.1.",
                    "run_title": "M23.2 Automatic Outcome Apply",
                    "recommended": True,
                    "requires_operator": False,
                    "task": "# AI-Checker M23.2 Automatic Outcome Apply\n",
                },
                "operator_options": [],
                "next_gate": "READY_FOR_CLAUDE_NEXT",
            }
            (run_root / "artifacts" / "codex_result.json").write_text(json.dumps(result), encoding="utf-8")

            response = prepare_codex_auto_next_prompt(config=ProjectConfig.load(repo), source_run_id=run_id)

            self.assertTrue(response["ok"], response)
            self.assertFalse(response["auto_advanced"], response)
            self.assertEqual(response["route_guard"]["action"], "skip_to_next_roadmap_slice")
            self.assertEqual(response["route_guard"]["source_substep"], "M23.1")
            self.assertEqual(response["route_guard"]["option_substep"], "M23.2")
            self.assertIn("drift reconciliation", response["route_guard"]["reason"])
            self.assertFalse(any("m23-2" in path.name for path in (repo / ".agent" / "runs").iterdir()))

    def test_codex_auto_next_blocks_repeated_permission_loop_without_closed_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, vault = _init_repo(tmp)
            config = ProjectConfig.load(repo)
            manifest = vault / "docs" / "roadmap" / "m9_m23_orkestrator_overnight_manifest.json"
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(
                json.dumps({"roadmap": [{"slice": "M20", "title": "Retrain", "substeps": ["M20.2 Train"]}]}),
                encoding="utf-8",
            )
            for suffix in ["a", "b"]:
                root = repo / ".agent" / "runs" / f"20260526-12000{suffix}-m20-2-train"
                (root / "artifacts").mkdir(parents=True)
                (root / "agent-output").mkdir(parents=True)
                (root / "task.md").write_text("# AI-Checker M20.2 Train\n", encoding="utf-8")
                (root / "artifacts" / "claude_result.json").write_text(
                    json.dumps(
                        {
                            "status": "BLOCKED",
                            "block_type": "python_execution_denied",
                            "summary": "This command requires approval",
                            "next_gate": "READY_FOR_CODEX_REVIEW",
                        }
                    ),
                    encoding="utf-8",
                )
            self.assertEqual(main(["start", "--repo", str(repo), "# AI-Checker M20.2 Train", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]
            run_root = repo / ".agent" / "runs" / run_id
            result = {
                "verdict": "BLOCKED",
                "summary": "Repeated permission blocker.",
                "findings": [],
                "required_fixes": [],
                "risk_notes": ["This command requires approval"],
                "obsidian_logs": [
                    str(vault / "logs" / "001-codex.md"),
                    str(vault / "logs" / "index.md"),
                ],
                "selected_next_step": {
                    "id": "m20_2_permissioned_train",
                    "label": "M20.2 Permissioned Train",
                    "button": "Prepare Prompt",
                    "next_agent": "Claude",
                    "scenario": "Retry after Python execution permission blocker.",
                    "run_title": "M20.2 Permissioned Train",
                    "recommended": True,
                    "requires_operator": False,
                    "task": "# M20.2 Permissioned Train\n\nPython execution must work.\n",
                },
                "operator_options": [],
                "next_gate": "READY_FOR_CLAUDE_NEXT",
            }
            (run_root / "artifacts" / "codex_result.json").write_text(json.dumps(result), encoding="utf-8")

            response = prepare_codex_auto_next_prompt(config=config, source_run_id=run_id)

            self.assertTrue(response["ok"], response)
            self.assertFalse(response["auto_advanced"], response)
            self.assertEqual(response["route_guard"]["action"], "block_worker")
            self.assertFalse(any("m20-2-permissioned-train" in path.name for path in (repo / ".agent" / "runs").iterdir()))


def _init_repo(tmp: str) -> tuple[Path, Path]:
    root = Path(tmp)
    repo = root / "repo"
    vault = root / "vault"
    repo.mkdir()
    for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
        path = vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("ok\n", encoding="utf-8")
    assert main(["init", "--repo", str(repo), "--project", "AI-Checker", "--vault", str(vault)]) == 0
    return repo, vault


if __name__ == "__main__":
    unittest.main()
