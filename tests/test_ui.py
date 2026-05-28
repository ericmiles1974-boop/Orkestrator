from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from orkestrator.cli import main
from orkestrator.ui import INDEX_HTML, api_action, api_codex_handoff, api_run, api_runs, api_status


class UiTests(unittest.TestCase):
    def test_runs_sidebar_has_active_and_collapsed_inactive_sections(self) -> None:
        self.assertIn('id="activeRun"', INDEX_HTML)
        self.assertIn('id="archivedRuns"', INDEX_HTML)
        self.assertIn('id="archivedRunCount"', INDEX_HTML)
        self.assertIn("Inactive runs", INDEX_HTML)
        self.assertIn("activeRuns", INDEX_HTML)
        self.assertIn("archivedRuns", INDEX_HTML)
        self.assertIn('id="workerConnectivity"', INDEX_HTML)
        self.assertIn('id="checkClaude"', INDEX_HTML)
        self.assertIn('id="checkCodex"', INDEX_HTML)
        self.assertIn('id="autoSliceLive"', INDEX_HTML)
        self.assertIn('id="autoPlanLive"', INDEX_HTML)
        self.assertIn('id="roadmapList"', INDEX_HTML)
        self.assertIn('id="autoRunner"', INDEX_HTML)

    def test_worker_connectivity_dry_smoke_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")

            self.assertEqual(main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]), 0)
            self.assertEqual(main(["worker-check", "--repo", str(repo), "--agent", "all", "--dry-run"]), 0)

            smoke = api_status(repo)["worker_smoke"]

            self.assertEqual(smoke["agents"]["claude"]["last"]["status"], "PASSED")
            self.assertEqual(smoke["agents"]["codex"]["last"]["status"], "PASSED")
            self.assertIn("claude", smoke["agents"]["claude"]["configured_command"][0])
            self.assertIn("codex", smoke["agents"]["codex"]["configured_command"][0])

    def test_ui_status_and_runs_for_dry_run_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")

            self.assertEqual(main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]), 0)
            self.assertEqual(main(["start", "--repo", str(repo), "Safe UI task", "--dry-run"]), 0)

            status = api_status(repo)
            self.assertEqual(status["state"]["state"], "READY_FOR_CODEX")
            runs = api_runs(repo)["runs"]
            self.assertEqual(len(runs), 1)
            run = api_run(repo, runs[0]["run_id"])
            self.assertIn("prompts/claude_task.md", run["files"])
            claude_prompt = repo / ".agent" / "runs" / runs[0]["run_id"] / "prompts" / "claude_task.md"
            self.assertIn("claude_code_worker_protocol.md", claude_prompt.read_text(encoding="utf-8"))
            self.assertFalse(run["current_prompt"]["available"])
            self.assertIn("Prepare Next Prompt", run["current_prompt"]["instruction"])

            self.assertEqual(main(["prepare-next-prompt", "--repo", str(repo)]), 0)
            run = api_run(repo, runs[0]["run_id"])
            self.assertTrue(run["current_prompt"]["available"])
            self.assertEqual(run["current_prompt"]["agent"], "Codex")
            self.assertEqual(run["current_prompt"]["destination"], "Dedicated Codex reviewer chat")
            self.assertIn("Orkestrator development chat", run["current_prompt"]["not_destination"])
            self.assertIn("/api/handoff/codex", run["current_prompt"]["handoff_path"])
            self.assertIn("codex_reviewer_worker_protocol.md", run["current_prompt"]["content"])

            prompt_path = Path(run["current_prompt"]["prompt_path"])
            state_path = repo / ".agent" / "state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["state"] = "READY_FOR_CODEX"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            time.sleep(0.01)
            claude_result = repo / ".agent" / "runs" / runs[0]["run_id"] / "artifacts" / "claude_result.json"
            os.utime(claude_result, None)

            run = api_run(repo, runs[0]["run_id"])
            self.assertFalse(run["current_prompt"]["available"])
            self.assertIn("refresh the Codex prompt", run["current_prompt"]["instruction"])
            self.assertEqual(run["current_prompt"]["prompt_path"], str(prompt_path))

    def test_roadmap_does_not_mark_future_target_status_completed_while_current_slice_is_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")
            (vault / "CURRENT_STATUS.md").write_text(
                """---
status: M19_1_ACCEPTED_WITH_FIXES_READY_FOR_M18_1
---

# Current Status

## Latest Status — 2026-05-26 (Log 610: Codex Review M19.1 Low-PV Coverage Inventory)
""",
                encoding="utf-8",
            )
            manifest = vault / "docs" / "roadmap" / "m9_m22_orkestrator_overnight_manifest.json"
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(
                json.dumps(
                    {
                        "roadmap": [
                            {
                                "slice": "M18",
                                "title": "Admin Batches",
                                "substeps": ["M18.1 Admin Batches Dashboard Productionization"],
                            },
                            {
                                "slice": "M19",
                                "title": "Low-PV",
                                "substeps": ["M19.1 Inventory", "M19.2 Enqueue", "M19.3 Close"],
                            },
                            {
                                "slice": "M20",
                                "title": "Evidence",
                                "substeps": ["M20.1 Evidence"],
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]), 0)
            self.assertEqual(
                main(
                    [
                        "start",
                        "--repo",
                        str(repo),
                        "# AI-Checker M18.1 Admin Batches Dashboard Productionization",
                        "--dry-run",
                    ]
                ),
                0,
            )

            roadmap = api_status(repo)["roadmap"]
            items = {item["slice_id"]: item for item in roadmap["items"]}

            self.assertEqual(roadmap["active_slice_id"], "M18")
            self.assertEqual(roadmap["next_slice_id"], "M19")
            self.assertEqual(items["M18"]["status"], "active")
            self.assertEqual(items["M19"]["status"], "next")
            self.assertEqual(items["M20"]["status"], "pending")

    def test_agent_activity_reports_running_and_stale_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")

            self.assertEqual(main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]), 0)
            self.assertEqual(main(["start", "--repo", str(repo), "Runtime heartbeat task", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]
            active_path = repo / ".agent" / "runs" / run_id / "artifacts" / "claude_active.json"
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            active_path.write_text(
                json.dumps(
                    {
                        "agent": "claude",
                        "status": "RUNNING",
                        "pid": os.getpid(),
                        "started_at": now,
                        "last_seen_at": now,
                        "heartbeat_count": 3,
                        "cwd": str(repo),
                    }
                ),
                encoding="utf-8",
            )

            activity = api_run(repo, run_id)["activity"]

            self.assertEqual(activity["active"]["runtime_status"], "RUNNING")
            self.assertEqual(activity["active"]["pid_state"], "alive")
            self.assertLessEqual(activity["active"]["heartbeat_age_seconds"], 2)

            old = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
            active_path.write_text(
                json.dumps(
                    {
                        "agent": "claude",
                        "status": "RUNNING",
                        "pid": os.getpid(),
                        "started_at": old,
                        "last_seen_at": old,
                        "heartbeat_count": 3,
                        "cwd": str(repo),
                    }
                ),
                encoding="utf-8",
            )

            activity = api_run(repo, run_id)["activity"]

            self.assertEqual(activity["active"]["runtime_status"], "STALE_HEARTBEAT")
            self.assertGreaterEqual(activity["active"]["heartbeat_age_seconds"], 60)

    def test_active_run_prompt_is_visible_while_preview_run_is_selected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")

            self.assertEqual(main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]), 0)
            self.assertEqual(main(["start", "--repo", str(repo), "Active prompt task", "--dry-run"]), 0)
            active_run_id = api_status(repo)["state"]["active_run_id"]
            self.assertEqual(main(["prepare-next-prompt", "--repo", str(repo)]), 0)

            preview_root = repo / ".agent" / "runs" / "PREVIEW-enable_m5_2_shadow_canary"
            preview_root.mkdir(parents=True)
            (preview_root / "run.json").write_text(
                json.dumps({"run_id": preview_root.name, "dry_run": True}),
                encoding="utf-8",
            )
            (preview_root / "task.md").write_text("# Preview run\n", encoding="utf-8")

            runs = api_runs(repo)["runs"]
            self.assertEqual(runs[0]["run_id"], active_run_id)
            self.assertTrue(runs[0]["active"])

            preview = api_run(repo, preview_root.name)

            self.assertFalse(preview["viewing_active_run"])
            self.assertEqual(preview["active_run_id"], active_run_id)
            self.assertTrue(preview["current_prompt"]["available"], preview["current_prompt"])
            self.assertEqual(preview["current_prompt"]["agent"], "Codex")
            self.assertIn(active_run_id, preview["current_prompt"]["prompt_path"])
            self.assertNotIn("Selected run is not the active run", preview["current_prompt"]["instruction"])

    def test_done_run_exposes_operator_decision_gate_and_prepares_next_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")

            self.assertEqual(main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]), 0)
            self.assertEqual(main(["run", "--repo", str(repo), "M3 accepted task", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]
            run_root = repo / ".agent" / "runs" / run_id
            codex_result = {
                "verdict": "ACCEPTED",
                "summary": "M3 accepted. Recommended next slice if operator gives GO: M4.",
                "findings": [],
                "required_fixes": [],
                "risk_notes": ["M4 requires explicit human GO before runtime integration."],
                "obsidian_logs": [
                    str(vault / "logs" / "002-codex.md"),
                    str(vault / "logs" / "index.md"),
                ],
                "next_gate": "DONE",
            }
            (run_root / "artifacts" / "codex_result.json").write_text(
                json.dumps(codex_result), encoding="utf-8"
            )
            (run_root / "agent-output" / "codex.stdout.txt").write_text(
                "# Codex Review\n\nRecommended next slice if operator gives GO: M4.\n\n"
                + json.dumps(codex_result),
                encoding="utf-8",
            )

            run = api_run(repo, run_id)
            gate = run["decision_gate"]
            self.assertTrue(gate["available"], gate)
            self.assertEqual(gate["source_verdict"], "ACCEPTED")
            self.assertIn("go_m4_runtime_integration", [item["id"] for item in gate["options"]])
            recommended = [item for item in gate["options"] if item["id"] == "go_m4_runtime_integration"][0]
            self.assertTrue(recommended["recommended"])
            self.assertIn("Preview only", recommended["prompt_preview"])

            response = api_action(
                repo,
                {
                    "action": "operator_decision",
                    "run_id": run_id,
                    "decision_id": "m4_design_plan_first",
                },
            )

            self.assertTrue(response["ok"], response)
            next_run_id = response["result"]["new_run_id"]
            status = api_status(repo)
            self.assertEqual(status["state"]["state"], "CLAUDE_WORKING")
            self.assertEqual(status["state"]["active_run_id"], next_run_id)
            next_run = api_run(repo, next_run_id)
            self.assertTrue(next_run["current_prompt"]["available"])
            self.assertEqual(next_run["current_prompt"]["agent"], "Claude")
            self.assertIn("M4 Design Plan", next_run["current_prompt"]["content"])
            self.assertIn("Operator Report Contract", next_run["current_prompt"]["content"])

            self.assertEqual(main(["auto", "--repo", str(repo), "--dry-run"]), 0)
            self.assertEqual(api_status(repo)["state"]["state"], "DONE")

            source_run = api_run(repo, run_id)
            self.assertTrue(source_run["decision_gate"]["available"])
            self.assertEqual(source_run["decision_gate"]["existing_decision"]["decision_id"], "m4_design_plan_first")
            self.assertEqual(source_run["decision_gate"]["existing_decision"]["created_run_id"], next_run_id)

    def test_codex_advisory_is_hidden_and_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")

            self.assertEqual(main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]), 0)
            self.assertEqual(main(["start", "--repo", str(repo), "Main task", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]

            run = api_run(repo, run_id)
            self.assertNotIn("advisory", run)
            response = api_action(
                repo,
                {
                    "action": "create_codex_advisory",
                    "run_id": run_id,
                    "question": "Should be disabled?",
                },
            )
            self.assertFalse(response["ok"], response)
            self.assertIn("unknown action", response["error"])

    def test_codex_http_handoff_attaches_review_without_dropzone_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")

            self.assertEqual(main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]), 0)
            self.assertEqual(main(["start", "--repo", str(repo), "HTTP handoff task", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]
            body = (
                "# Codex Review\n\nHTTP handoff accepted.\n\n"
                + json.dumps(
                    {
                        "verdict": "ACCEPTED",
                        "summary": "HTTP Codex handoff accepted.",
                        "findings": [],
                        "required_fixes": [],
                        "risk_notes": [],
                        "next_gate": "DONE",
                    }
                )
            )

            response = api_codex_handoff(repo, run_id, body)

            self.assertTrue(response["ok"], response)
            self.assertEqual(api_status(repo)["state"]["state"], "DONE")
            result_path = repo / ".agent" / "runs" / run_id / "artifacts" / "codex_result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(result["verdict"], "ACCEPTED")
            self.assertIn("obsidian_logs", result)

            run = api_run(repo, run_id)
            gate = run["decision_gate"]
            self.assertTrue(gate["available"], gate)
            self.assertEqual(gate["gate_kind"], "generic")
            self.assertIn("continue_safe_next_slice", [item["id"] for item in gate["options"]])

            response = api_action(
                repo,
                {
                    "action": "operator_decision",
                    "run_id": run_id,
                    "decision_id": "continue_safe_next_slice",
                },
            )

            self.assertTrue(response["ok"], response)
            next_run_id = response["result"]["new_run_id"]
            next_run = api_run(repo, next_run_id)
            self.assertTrue(next_run["current_prompt"]["available"])
            self.assertIn("Continue After Accepted Codex Review", next_run["current_prompt"]["content"])
            self.assertIn("Destination Guard", next_run["current_prompt"]["content"])

    def test_csv_forward_eval_review_gets_review_specific_decision_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")

            self.assertEqual(main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]), 0)
            self.assertEqual(main(["start", "--repo", str(repo), "Plan next safe slice", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]
            body = (
                "# Codex Review\n\n"
                "Plan accepted. Use the attached Articles_BS CSV for A0 CSV coverage / mapping "
                "preflight before forward-eval, mart export, DB writes, or model recalculation.\n\n"
                + json.dumps(
                    {
                        "verdict": "ACCEPTED",
                        "summary": (
                            "With the attached April 19-22 CSV, Track 1 should begin with a "
                            "read-only CSV coverage/mapping preflight before mart export, "
                            "forward-eval, DB writes, or model recalculation."
                        ),
                        "findings": [],
                        "required_fixes": [],
                        "risk_notes": [
                            "The CSV is an outcomes/source file, not a feature mart.",
                            "Model recalculation remains a separate explicit human GO gate.",
                        ],
                        "next_gate": "DONE",
                    }
                )
            )

            response = api_codex_handoff(repo, run_id, body)

            self.assertTrue(response["ok"], response)
            run = api_run(repo, run_id)
            gate = run["decision_gate"]
            self.assertTrue(gate["available"], gate)
            self.assertEqual(gate["gate_kind"], "csv_forward_eval")
            option_ids = [item["id"] for item in gate["options"]]
            self.assertIn("go_csv_coverage_preflight", option_ids)
            self.assertNotIn("go_m5_runtime_shadow_validation", option_ids)

            response = api_action(
                repo,
                {
                    "action": "operator_decision",
                    "run_id": run_id,
                    "decision_id": "go_csv_coverage_preflight",
                },
            )

            self.assertTrue(response["ok"], response)
            next_run = api_run(repo, response["result"]["new_run_id"])
            self.assertIn("A0 CSV Coverage / Mapping Preflight", next_run["current_prompt"]["content"])
            self.assertIn("Articles_BS_18-22_04_2026.csv", next_run["current_prompt"]["content"])

    def test_codex_operator_options_drive_done_decision_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")

            self.assertEqual(main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]), 0)
            self.assertEqual(main(["start", "--repo", str(repo), "Arbitrary accepted review", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]
            body = (
                "# Codex Review\n\nAccepted with custom next options.\n\n"
                + json.dumps(
                    {
                        "verdict": "ACCEPTED",
                        "summary": "Use the custom branch-specific next steps from this review.",
                        "findings": [],
                        "required_fixes": [],
                        "risk_notes": [],
                        "operator_options": [
                            {
                                "id": "go_custom_evidence_scan",
                                "label": "GO Custom Evidence Scan",
                                "button": "Prepare Evidence Prompt",
                                "next_agent": "Claude",
                                "scenario": "Run only the custom evidence scan from this review.",
                                "run_title": "AI-Checker custom evidence scan",
                                "recommended": True,
                                "task": "# AI-Checker Custom Evidence Scan\n\n## Goal\n\nRun this custom evidence scan only.\n",
                            },
                            {
                                "id": "hold_custom_review",
                                "label": "Hold Custom Review",
                                "button": "Record Hold",
                                "next_agent": "None",
                                "scenario": "Record hold for this custom review.",
                                "run_title": None,
                                "recommended": False,
                                "task": None,
                            },
                        ],
                        "next_gate": "DONE",
                    }
                )
            )

            response = api_codex_handoff(repo, run_id, body)

            self.assertTrue(response["ok"], response)
            status = api_status(repo)
            self.assertEqual(status["state"]["state"], "CLAUDE_WORKING")
            next_run_id = status["state"]["active_run_id"]
            self.assertNotEqual(next_run_id, run_id)
            source_run = api_run(repo, run_id)
            self.assertFalse(source_run["decision_gate"]["available"], source_run["decision_gate"])
            codex_next_step = repo / ".agent" / "runs" / run_id / "artifacts" / "codex_next_step.json"
            self.assertTrue(codex_next_step.exists())
            self.assertEqual(json.loads(codex_next_step.read_text(encoding="utf-8"))["decision_id"], "go_custom_evidence_scan")

            next_run = api_run(repo, next_run_id)
            self.assertIn("AI-Checker Custom Evidence Scan", next_run["current_prompt"]["content"])

    def test_run_a1_operator_option_creates_claude_prompt_even_if_codex_marks_operator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")

            self.assertEqual(main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]), 0)
            self.assertEqual(main(["start", "--repo", str(repo), "A0 accepted review", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]
            body = (
                "# Codex Review\n\nA0 accepted with A1 track.\n\n"
                + json.dumps(
                    {
                        "verdict": "ACCEPTED",
                        "summary": "A0 accepted; Track 1 should extend mart and run A1.",
                        "findings": [],
                        "required_fixes": [],
                        "risk_notes": [],
                        "operator_options": [
                            {
                                "id": "run_a1_after_mart_extension",
                                "label": "Track 1: mart extension plus A1",
                                "button": "Run A1",
                                "next_agent": "None",
                                "scenario": (
                                    "Operator extends the feature mart, confirms April 19-22 rows exist, "
                                    "then runs forward_eval_candidate.py."
                                ),
                                "run_title": None,
                                "recommended": True,
                                "task": None,
                            }
                        ],
                        "next_gate": "DONE",
                    }
                )
            )

            response = api_codex_handoff(repo, run_id, body)

            self.assertTrue(response["ok"], response)
            status = api_status(repo)
            self.assertEqual(api_status(repo)["state"]["state"], "CLAUDE_WORKING")
            next_run = api_run(repo, status["state"]["active_run_id"])
            self.assertIn("AI-Checker A1 Mart Extension + Forward-Eval", next_run["current_prompt"]["content"])
            self.assertIn("No production activation", next_run["current_prompt"]["content"])


if __name__ == "__main__":
    unittest.main()
