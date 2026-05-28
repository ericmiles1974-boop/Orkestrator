from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from orkestrator.cli import main
from orkestrator.ui import api_action, api_run, api_runs, api_status


class ManualAttachTests(unittest.TestCase):
    def test_attach_claude_result_moves_idle_shadow_run_to_codex_gate(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "Shadow task", "--dry-run"]), 0)
            run_id = api_runs(repo)["runs"][0]["run_id"]
            self.assertEqual(main(["reset", "--repo", str(repo), "--yes"]), 0)

            result_text = (
                "# Отчет для оператора\n\n"
                "Подробный русский отчет о выполненной работе, тестах, логах и следующем гейте.\n\n"
                + json.dumps(
                    {
                        "status": "IMPLEMENTED",
                        "summary": "Manual Claude result.",
                        "files_changed": ["src/example.py"],
                        "commands_run": ["pytest -q"],
                        "obsidian_logs": [
                            str(vault / "logs" / "001-demo.md"),
                            str(vault / "logs" / "index.md"),
                        ],
                        "side_effects": [],
                        "next_gate": "READY_FOR_CODEX",
                    }
                )
            )

            response = api_action(
                repo,
                {
                    "action": "attach_claude",
                    "run_id": run_id,
                    "result_json": result_text,
                },
            )

            self.assertTrue(response["ok"], response)
            status = api_status(repo)
            self.assertEqual(status["state"]["state"], "READY_FOR_CODEX")
            self.assertEqual(status["state"]["active_run_id"], run_id)
            result_path = repo / ".agent" / "runs" / run_id / "artifacts" / "claude_result.json"
            self.assertEqual(json.loads(result_path.read_text(encoding="utf-8"))["status"], "IMPLEMENTED")
            summary = api_run(repo, run_id)["human_summary"]
            self.assertIn("Подробный русский отчет", summary)
            self.assertIn("Machine Contract", summary)

    def test_attach_claude_implemented_blocked_human_still_goes_to_codex_review(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "Intermediate blocker", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]
            result_text = (
                "# Claude result\n\nAsync dependency is still draining; Codex should review the handoff.\n\n"
                + json.dumps(
                    {
                        "status": "IMPLEMENTED",
                        "summary": "Implemented slice with async dependency notes.",
                        "files_changed": [],
                        "commands_run": [],
                        "obsidian_logs": [
                            str(vault / "logs" / "002-async.md"),
                            str(vault / "logs" / "index.md"),
                        ],
                        "side_effects": [],
                        "next_gate": "BLOCKED_HUMAN",
                    }
                )
            )

            response = api_action(
                repo,
                {
                    "action": "attach_claude",
                    "run_id": run_id,
                    "result_json": result_text,
                },
            )

            self.assertTrue(response["ok"], response)
            status = api_status(repo)
            self.assertEqual(status["state"]["state"], "READY_FOR_CODEX")
            self.assertIsNone(status["state"]["last_error"])

    def test_attach_claude_result_auto_writes_target_turn_log(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "Claude attach task", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]

            result_text = (
                "# Claude Report\n\nРабота выполнена, лог пишет Orkestrator.\n\n"
                + json.dumps(
                    {
                        "status": "IMPLEMENTED",
                        "summary": "Manual Claude implemented.",
                        "files_changed": [],
                        "commands_run": [],
                        "side_effects": [],
                        "next_gate": "READY_FOR_CODEX_REVIEW",
                    }
                )
            )
            response = api_action(
                repo,
                {
                    "action": "attach_claude",
                    "run_id": run_id,
                    "result_json": result_text,
                },
            )

            self.assertTrue(response["ok"], response)
            result_path = repo / ".agent" / "runs" / run_id / "artifacts" / "claude_result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertIn("obsidian_logs", result)
            log_paths = result["obsidian_logs"]
            self.assertTrue(any(path.endswith("logs/index.md") for path in log_paths))
            turn_logs = [Path(path) for path in log_paths if "/logs/" in path and not path.endswith("logs/index.md")]
            self.assertTrue(turn_logs)
            self.assertTrue(turn_logs[0].exists())
            self.assertIn("Manual Claude implemented", turn_logs[0].read_text(encoding="utf-8"))
            self.assertNotIn('"type": "result"', turn_logs[0].read_text(encoding="utf-8"))

    def test_attach_claude_accepts_claude_wrapper_json_stdout(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "Claude wrapper task", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]
            inner = json.dumps(
                {
                    "status": "IMPLEMENTED",
                    "summary": "Nested Claude wrapper result.",
                    "files_changed": [],
                    "commands_run": [],
                    "side_effects": [],
                    "next_gate": "READY_FOR_CODEX_REVIEW",
                }
            )
            result_text = json.dumps({"type": "result", "result": f"# Report\n\n{inner}"})

            response = api_action(
                repo,
                {
                    "action": "attach_claude",
                    "run_id": run_id,
                    "result_json": result_text,
                },
            )

            self.assertTrue(response["ok"], response)
            result_path = repo / ".agent" / "runs" / run_id / "artifacts" / "claude_result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(result["summary"], "Nested Claude wrapper result.")
            self.assertEqual(api_status(repo)["state"]["state"], "READY_FOR_CODEX")
            turn_logs = [Path(path) for path in result["obsidian_logs"] if "/logs/" in path and not path.endswith("logs/index.md")]
            log_text = turn_logs[0].read_text(encoding="utf-8")
            self.assertIn("# Report", log_text)
            self.assertNotIn('"type": "result"', log_text)

    def test_attach_claude_done_closeout_exposes_m5_operator_gate(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "M4 closure", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]

            result_text = (
                "# Claude result — M4/M4.1 closed\n\n"
                "M4/M4.1 закрыты. Требуется решение оператора: дать GO на M5 или выбрать иной путь.\n\n"
                + json.dumps(
                    {
                        "status": "IMPLEMENTED",
                        "summary": "M4/M4.1 closed after Codex acceptance.",
                        "files_changed": [],
                        "commands_run": [],
                        "obsidian_logs": [
                            str(vault / "logs" / "010-m4-closeout.md"),
                            str(vault / "logs" / "index.md"),
                        ],
                        "side_effects": [],
                        "m4_status": "CLOSED — accepted by Codex.",
                        "next_recommended_slice": "M5 — Runtime Shadow + Validation Gate Wiring. Awaiting operator GO.",
                        "next_gate": "DONE",
                    }
                )
            )

            response = api_action(
                repo,
                {
                    "action": "attach_claude",
                    "run_id": run_id,
                    "result_json": result_text,
                },
            )

            self.assertTrue(response["ok"], response)
            status = api_status(repo)
            self.assertEqual(status["state"]["state"], "DONE")
            run = api_run(repo, run_id)
            gate = run["decision_gate"]
            self.assertTrue(gate["available"], gate)
            self.assertEqual(gate["gate_kind"], "m5")
            self.assertIn("M5", gate["title"])
            option_ids = [item["id"] for item in gate["options"]]
            self.assertIn("go_m5_runtime_shadow_validation", option_ids)
            self.assertIn("hold_m5", option_ids)

    def test_attach_codex_result_auto_writes_target_review_log(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "Codex attach task", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]

            result_text = (
                "# Codex Review\n\nРевью принято, блокеров нет.\n\n"
                + json.dumps(
                    {
                        "verdict": "ACCEPTED",
                        "summary": "Manual Codex accepted.",
                        "findings": [],
                        "required_fixes": [],
                        "risk_notes": [],
                        "next_gate": "DONE",
                    }
                )
            )
            response = api_action(
                repo,
                {
                    "action": "attach_codex",
                    "run_id": run_id,
                    "result_json": result_text,
                },
            )

            self.assertTrue(response["ok"], response)
            status = api_status(repo)
            self.assertEqual(status["state"]["state"], "DONE")
            result_path = repo / ".agent" / "runs" / run_id / "artifacts" / "codex_result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertIn("obsidian_logs", result)
            log_paths = result["obsidian_logs"]
            self.assertTrue(any(path.endswith("logs/index.md") for path in log_paths))
            turn_logs = [Path(path) for path in log_paths if "/logs/" in path and not path.endswith("logs/index.md")]
            self.assertTrue(turn_logs)
            self.assertTrue(turn_logs[0].exists())
            self.assertIn("Manual Codex accepted", turn_logs[0].read_text(encoding="utf-8"))

    def test_attach_codex_blocked_without_human_gate_becomes_worker_block(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "Worker blocked task", "--dry-run"]), 0)
            run_id = api_status(repo)["state"]["active_run_id"]

            result_text = json.dumps(
                {
                    "verdict": "BLOCKED",
                    "summary": "Python execution is unavailable under the current worker profile.",
                    "findings": [],
                    "required_fixes": ["Fix worker runtime before retry."],
                    "risk_notes": ["No operator product decision is requested."],
                    "operator_options": [],
                    "selected_next_step": None,
                    "next_gate": "DONE",
                }
            )

            response = api_action(
                repo,
                {
                    "action": "attach_codex",
                    "run_id": run_id,
                    "result_json": result_text,
                },
            )

            self.assertTrue(response["ok"], response)
            status = api_status(repo)
            self.assertEqual(status["state"]["state"], "BLOCKED_WORKER")
            self.assertEqual(status["state"]["last_error"], "Manual Codex verdict: BLOCKED")


if __name__ == "__main__":
    unittest.main()
