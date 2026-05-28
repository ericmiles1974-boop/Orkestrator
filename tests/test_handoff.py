from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from orkestrator.cli import main
from orkestrator.config import ProjectConfig
from orkestrator.handoff import prepare_next_prompt
from orkestrator.state import OrkestratorState


class HandoffTests(unittest.TestCase):
    def test_prepare_next_prompt_for_codex_shadow_review(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "Review handoff task", "--dry-run"]), 0)
            config = ProjectConfig.load(repo)

            result = prepare_next_prompt(config=config)

            self.assertTrue(result["ok"], result)
            self.assertEqual(result["agent"], "codex")
            self.assertTrue(Path(result["prompt_path"]).exists())
            self.assertIn("/api/handoff/codex", result["handoff_path"])
            self.assertIn("run_id=", result["handoff_path"])
            prompt_text = Path(result["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("Destination Guard", prompt_text)
            self.assertIn("dedicated Codex reviewer chat", prompt_text)
            self.assertIn("Do not paste this prompt into", prompt_text)
            self.assertIn("Operator Report Contract", prompt_text)
            self.assertIn("Sandbox-Safe Codex Handoff", prompt_text)
            self.assertIn("HTTP Result Capture", prompt_text)
            self.assertIn("do **not** edit or create Orkestrator handoff files", prompt_text)
            self.assertIn("Do not write `.agent/inbox` or the legacy external dropzone", prompt_text)
            self.assertIn("primarily in Russian", prompt_text)
            self.assertIn('"obsidian_logs": []', prompt_text)
            self.assertIn('"operator_options": [', prompt_text)
            state = OrkestratorState.load(config.state_path)
            self.assertEqual(state.state, "CODEX_REVIEWING")

            second = prepare_next_prompt(config=config)

            self.assertTrue(second["ok"], second)
            self.assertTrue(second["already_prepared"])
            self.assertEqual(second["prompt_path"], result["prompt_path"])
            state = OrkestratorState.load(config.state_path)
            self.assertEqual(state.state, "CODEX_REVIEWING")

    def test_prepare_next_prompt_for_operator_approval_returns_claude_prompt(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "M5.2 approval task", "--dry-run"]), 0)
            config = ProjectConfig.load(repo)
            state = OrkestratorState.load(config.state_path)
            run_id = state.active_run_id
            self.assertIsNotNone(run_id)
            state.state = "AWAITING_OPERATOR_APPROVAL"
            state.save(config.state_path)

            result_path = repo / ".agent" / "runs" / str(run_id) / "artifacts" / "claude_result.json"
            result_path.write_text(
                json.dumps(
                    {
                        "status": "BLOCKED",
                        "phase": "blocked_on_explicit_chat_go_for_railway_mutation",
                        "summary": "Claude needs explicit operator approval.",
                        "next_gate": "BLOCKED_HUMAN",
                        "block_detail": {
                            "blocking_command": "railway variable set CANDIDATE_SHADOW_ENABLED=true",
                            "what_unblocks": "Operator says GO.",
                        },
                    }
                ),
                encoding="utf-8",
            )

            result = prepare_next_prompt(config=config)

            self.assertTrue(result["ok"], result)
            self.assertEqual(result["agent"], "claude")
            self.assertTrue(result["approval"])
            prompt_path = Path(result["prompt_path"])
            self.assertTrue(prompt_path.exists())
            self.assertIn("Operator Approval For Claude Code", prompt_path.read_text(encoding="utf-8"))
            state = OrkestratorState.load(config.state_path)
            self.assertEqual(state.state, "CLAUDE_WORKING")

    def test_prepare_next_prompt_for_continuation_uses_continuation_prompt(self) -> None:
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
            self.assertEqual(main(["start", "--repo", str(repo), "Continuation handoff task", "--dry-run"]), 0)
            config = ProjectConfig.load(repo)
            state = OrkestratorState.load(config.state_path)
            run_id = state.active_run_id
            self.assertIsNotNone(run_id)
            state.state = "READY_FOR_CLAUDE_CONTINUATION"
            state.loop_count = 1
            state.save(config.state_path)

            run_root = repo / ".agent" / "runs" / str(run_id)
            codex_stdout = run_root / "agent-output" / "codex.stdout.txt"
            codex_stdout.parent.mkdir(parents=True, exist_ok=True)
            codex_stdout.write_text("Codex review continuation requirements.\n", encoding="utf-8")

            result = prepare_next_prompt(config=config)

            self.assertTrue(result["ok"], result)
            self.assertEqual(result["agent"], "claude")
            prompt_path = Path(result["prompt_path"])
            self.assertEqual(prompt_path.name, "claude_continuation_1.md")
            prompt_text = prompt_path.read_text(encoding="utf-8")
            self.assertIn("Codex Review Continuation Requirements", prompt_text)
            self.assertNotIn("Codex Review Requiring Fixes", prompt_text)
            state = OrkestratorState.load(config.state_path)
            self.assertEqual(state.state, "CLAUDE_WORKING")


if __name__ == "__main__":
    unittest.main()
