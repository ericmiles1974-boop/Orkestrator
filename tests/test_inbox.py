from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from orkestrator.cli import main
from orkestrator.config import ProjectConfig
from orkestrator.artifacts import RunPaths
from orkestrator.inbox import consume_claude_handoff_file_unlocked, sync_inbox
from orkestrator.review_dropzone import codex_review_dropzone_path
from orkestrator.state import OrkestratorState


class InboxTests(unittest.TestCase):
    def test_cli_can_prefer_claude_inbox_handoff_over_transport_wrapper(self) -> None:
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
            config = ProjectConfig.load(repo)
            run_paths = RunPaths.create(config.agent_path, "run-1")
            inbox = repo / ".agent" / "inbox" / "run-1"
            inbox.mkdir(parents=True, exist_ok=True)
            (run_paths.agent_output / "claude.stdout.txt").write_text(
                json.dumps(
                    {
                        "type": "result",
                        "result": "All work is done, but this is only a transport wrapper.",
                        "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "python3 script.py"}}],
                    }
                ),
                encoding="utf-8",
            )
            (run_paths.artifacts / "claude_result.json").write_text(
                json.dumps({"status": "UNKNOWN", "summary": "wrapper"}),
                encoding="utf-8",
            )
            (inbox / "claude_result.md").write_text(
                "# Claude Report\n\nDone.\n\n"
                + json.dumps(
                    {
                        "status": "IMPLEMENTED",
                        "summary": "Inbox handoff wins.",
                        "files_changed": [],
                        "commands_run": [],
                        "obsidian_logs": [
                            str(vault / "logs" / "001-claude.md"),
                            str(vault / "logs" / "index.md"),
                        ],
                        "side_effects": [],
                        "next_gate": "READY_FOR_CODEX_REVIEW",
                    }
                ),
                encoding="utf-8",
            )

            parsed = consume_claude_handoff_file_unlocked(config=config, run_id="run-1", run_paths=run_paths)

            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual(parsed["status"], "IMPLEMENTED")
            self.assertEqual(parsed["next_gate"], "READY_FOR_CODEX_REVIEW")
            self.assertFalse((inbox / "claude_result.md").exists())
            self.assertTrue((inbox / "processed").exists())
            self.assertTrue((run_paths.agent_output / "claude.stdout.before-inbox.txt").exists())
            imported = json.loads((run_paths.artifacts / "claude_result.json").read_text(encoding="utf-8"))
            self.assertEqual(imported["summary"], "Inbox handoff wins.")

    def test_sync_inbox_ingests_claude_and_codex_handoffs(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "Inbox task", "--dry-run"]), 0)
            run_id = next((repo / ".agent" / "runs").iterdir()).name
            self.assertEqual(main(["reset", "--repo", str(repo), "--yes"]), 0)

            inbox = repo / ".agent" / "inbox" / run_id
            inbox.mkdir(parents=True, exist_ok=True)
            (inbox / "claude_result.md").write_text(
                "Claude is done.\n\n"
                + json.dumps(
                    {
                        "status": "IMPLEMENTED",
                        "summary": "Inbox Claude result.",
                        "files_changed": [],
                        "commands_run": [],
                        "obsidian_logs": [
                            str(vault / "logs" / "001-claude.md"),
                            str(vault / "logs" / "index.md"),
                        ],
                        "side_effects": [],
                        "next_gate": "READY_FOR_CODEX",
                    }
                ),
                encoding="utf-8",
            )

            config = ProjectConfig.load(repo)
            result = sync_inbox(config=config, run_id=run_id)
            self.assertTrue(result["ok"], result)
            state = OrkestratorState.load(config.state_path)
            self.assertEqual(state.state, "READY_FOR_CODEX")
            self.assertFalse((inbox / "claude_result.md").exists())

            (inbox / "codex_result.md").write_text(
                json.dumps(
                    {
                        "verdict": "ACCEPTED",
                        "summary": "Inbox Codex review accepted.",
                        "findings": [],
                        "required_fixes": [],
                        "risk_notes": [],
                        "obsidian_logs": [
                            str(vault / "logs" / "002-codex.md"),
                            str(vault / "logs" / "index.md"),
                        ],
                        "next_gate": "DONE",
                    }
                ),
                encoding="utf-8",
            )

            result = sync_inbox(config=config, run_id=run_id)
            self.assertTrue(result["ok"], result)
            state = OrkestratorState.load(config.state_path)
            self.assertEqual(state.state, "DONE")
            self.assertFalse((inbox / "codex_result.md").exists())

    def test_sync_inbox_ingests_codex_dropzone_without_agent_inbox_write(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "Dropzone task", "--dry-run"]), 0)
            config = ProjectConfig.load(repo)
            run_id = OrkestratorState.load(config.state_path).active_run_id
            self.assertIsNotNone(run_id)
            self.assertEqual(main(["prepare-next-prompt", "--repo", str(repo)]), 0)

            dropzone = codex_review_dropzone_path(config, str(run_id))
            self.assertFalse(dropzone.exists())
            dropzone.parent.mkdir(parents=True, exist_ok=True)
            dropzone.write_text(
                "# Codex Review\n\nAccepted from dropzone.\n\n"
                + json.dumps(
                    {
                        "verdict": "ACCEPTED",
                        "summary": "Dropzone Codex review accepted.",
                        "findings": [],
                        "required_fixes": [],
                        "risk_notes": [],
                        "next_gate": "DONE",
                    }
                ),
                encoding="utf-8",
            )

            result = sync_inbox(config=config, run_id=str(run_id))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["processed"][0]["agent"], "codex_dropzone")
            state = OrkestratorState.load(config.state_path)
            self.assertEqual(state.state, "DONE")
            codex_result = repo / ".agent" / "runs" / str(run_id) / "artifacts" / "codex_result.json"
            parsed = json.loads(codex_result.read_text(encoding="utf-8"))
            self.assertIn("obsidian_logs", parsed)
            self.assertTrue((repo / ".agent" / "runs" / str(run_id) / "artifacts" / "codex_dropzone_import.json").exists())

    def test_sync_inbox_detects_claude_operator_approval_artifact(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "M5.2 Shadow Canary", "--dry-run"]), 0)
            config = ProjectConfig.load(repo)
            state = OrkestratorState.load(config.state_path)
            run_id = state.active_run_id
            self.assertIsNotNone(run_id)

            state.state = "BLOCKED_HUMAN"
            state.last_error = "Manual Claude result is not ready for Codex review."
            state.save(config.state_path)
            result_path = repo / ".agent" / "runs" / str(run_id) / "artifacts" / "claude_result.json"
            result_path.write_text(
                json.dumps(
                    {
                        "status": "BLOCKED",
                        "phase": "blocked_on_explicit_chat_go_for_railway_mutation",
                        "summary": "Claude needs explicit operator GO for bounded Railway env wiring.",
                        "next_gate": "BLOCKED_HUMAN",
                        "next_gate_reason": "Requires explicit operator approval phrase in chat.",
                        "block_detail": {
                            "blocking_command": (
                                "railway variable set --service ai-checker-worker "
                                "--environment production --skip-deploys CANDIDATE_SHADOW_ENABLED=true"
                            ),
                            "what_unblocks": "Operator says GO execute the canary.",
                        },
                        "exact_commands_ready_to_fire_on_chat_go": [
                            "railway variable set --service ai-checker-worker --environment production --skip-deploys CANDIDATE_SHADOW_ENABLED=true",
                        ],
                    }
                ),
                encoding="utf-8",
            )

            result = sync_inbox(config=config, run_id=str(run_id))

            self.assertTrue(result["ok"], result)
            self.assertEqual(result["processed"][0]["event"], "operator_approval_required")
            state = OrkestratorState.load(config.state_path)
            self.assertEqual(state.state, "AWAITING_OPERATOR_APPROVAL")
            prompt_path = repo / ".agent" / "runs" / str(run_id) / "prompts" / "claude_operator_approval.md"
            approval_path = repo / ".agent" / "runs" / str(run_id) / "artifacts" / "operator_approval_request.json"
            self.assertTrue(prompt_path.exists())
            self.assertTrue(approval_path.exists())
            prompt_text = prompt_path.read_text(encoding="utf-8")
            self.assertIn("GO execute the bounded current task continuation.", prompt_text)
            self.assertIn("railway variable set", prompt_text)
            self.assertIn("End with `next_gate: \"READY_FOR_CODEX_REVIEW\"`", prompt_text)

    def test_sync_inbox_routes_claude_approval_handoff_to_operator_gate(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "M5.2 Shadow Canary", "--dry-run"]), 0)
            config = ProjectConfig.load(repo)
            state = OrkestratorState.load(config.state_path)
            run_id = state.active_run_id
            self.assertIsNotNone(run_id)
            state.state = "CLAUDE_WORKING"
            state.save(config.state_path)

            inbox = repo / ".agent" / "inbox" / str(run_id)
            inbox.mkdir(parents=True, exist_ok=True)
            handoff = inbox / "claude_result.md"
            handoff.write_text(
                "# Claude blocked\n\n"
                + json.dumps(
                    {
                        "status": "BLOCKED",
                        "summary": "Awaiting explicit operator GO for bounded canary.",
                        "next_gate": "BLOCKED_HUMAN",
                    }
                ),
                encoding="utf-8",
            )

            result = sync_inbox(config=config, run_id=str(run_id))

            self.assertTrue(result["ok"], result)
            self.assertEqual(result["processed"][0]["agent"], "claude")
            self.assertEqual(result["processed"][0]["result"]["event"], "operator_approval_required")
            state = OrkestratorState.load(config.state_path)
            self.assertEqual(state.state, "AWAITING_OPERATOR_APPROVAL")
            self.assertFalse(handoff.exists())
            self.assertTrue((inbox / "processed").exists())
            prompt_path = repo / ".agent" / "runs" / str(run_id) / "prompts" / "claude_operator_approval.md"
            self.assertTrue(prompt_path.exists())

    def test_sync_inbox_does_not_let_selected_archived_run_steal_active_state(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "Active task", "--dry-run"]), 0)
            config = ProjectConfig.load(repo)
            state = OrkestratorState.load(config.state_path)
            active_run_id = state.active_run_id
            self.assertIsNotNone(active_run_id)
            state.state = "AWAITING_OPERATOR_APPROVAL"
            state.save(config.state_path)

            archived_run_id = "PREVIEW-archived-task"
            inbox = repo / ".agent" / "inbox" / archived_run_id
            inbox.mkdir(parents=True, exist_ok=True)
            (inbox / "claude_result.md").write_text(
                json.dumps(
                    {
                        "status": "BLOCKED",
                        "summary": "Archived preview wants GO.",
                        "next_gate": "BLOCKED_HUMAN",
                    }
                ),
                encoding="utf-8",
            )

            result = sync_inbox(config=config, run_id=archived_run_id)

            self.assertTrue(result["ok"], result)
            self.assertEqual(result["skipped"]["reason"], "sync_inbox only mutates the active run")
            state = OrkestratorState.load(config.state_path)
            self.assertEqual(state.active_run_id, active_run_id)
            self.assertEqual(state.state, "AWAITING_OPERATOR_APPROVAL")
            self.assertTrue((inbox / "claude_result.md").exists())


if __name__ == "__main__":
    unittest.main()
