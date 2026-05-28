from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from orkestrator.config import ProjectConfig
from orkestrator.git_tools import GitSnapshot
from orkestrator.inbox import render_operator_approval_prompt
from orkestrator.prompts import claude_continuation_prompt, claude_task_prompt, codex_review_prompt


class PromptKnowledgeBaseTests(unittest.TestCase):
    def test_claude_task_prompt_contains_mandatory_knowledge_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(Path(tmp))
            prompt = claude_task_prompt(
                config=config,
                run_id="run-1",
                task="# Task\n\nDo safe work.",
                before=_snapshot(config.repo_path),
            )

            self.assertIn("Mandatory Knowledge Base (Read Before Work)", prompt)
            self.assertIn("OPERATING_RULES.md", prompt)
            self.assertIn("claude_code_worker_protocol.md", prompt)
            self.assertIn("orkestrator_full_auto_process_protocol.md", prompt)
            self.assertIn("obsidian_documentation_workflow.md", prompt)
            self.assertIn("Claude_reply_format.md", prompt)

    def test_codex_review_prompt_contains_review_protocols_and_http_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(Path(tmp))
            verification = config.repo_path / ".agent" / "runs" / "run-1" / "artifacts" / "verification-claude.json"
            verification.parent.mkdir(parents=True)
            prompt = codex_review_prompt(
                config=config,
                run_id="run-1",
                task="# Task\n\nReview safe work.",
                before=_snapshot(config.repo_path),
                after=_snapshot(config.repo_path),
                verification_path=verification,
            )

            self.assertIn("Mandatory Knowledge Base (Read Before Work)", prompt)
            self.assertIn("OPERATING_RULES.md", prompt)
            self.assertIn("codex_reviewer_worker_protocol.md", prompt)
            self.assertIn("codex_review_logging_protocol.md", prompt)
            self.assertIn("orkestrator_full_auto_process_protocol.md", prompt)
            self.assertIn("HTTP Result Capture", prompt)
            self.assertIn("Do not return `READY_FOR_CLAUDE_FIX`", prompt)

    def test_claude_continuation_and_operator_approval_prompts_keep_knowledge_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(Path(tmp))
            continuation_prompt = claude_continuation_prompt(
                config=config,
                run_id="run-1",
                task="# Task\n\nContinue safe issue.",
                review_text="Codex requested a safe continuation.",
            )
            approval_prompt = render_operator_approval_prompt(
                config=config,
                run_id="run-1",
                result={
                    "block_detail": {"blocking_command": "railway restart", "what_unblocks": "GO"},
                    "exact_commands_ready_to_fire_on_chat_go": ["railway restart"],
                },
            )

            self.assertIn("Codex Review Continuation Requirements", continuation_prompt)
            self.assertNotIn("Codex Review Requiring Fixes", continuation_prompt)

            for prompt in [continuation_prompt, approval_prompt]:
                self.assertIn("Mandatory Knowledge Base (Read Before Work)", prompt)
                self.assertIn("OPERATING_RULES.md", prompt)
                self.assertIn("claude_code_worker_protocol.md", prompt)
                self.assertIn("orkestrator_full_auto_process_protocol.md", prompt)


def _config(root: Path) -> ProjectConfig:
    repo = root / "repo"
    vault = root / "vault"
    repo.mkdir()
    vault.mkdir()
    return ProjectConfig(project="Demo", repo_path=repo, vault_path=vault)


def _snapshot(repo: Path) -> GitSnapshot:
    return GitSnapshot(
        repo_path=str(repo),
        is_git_repo=True,
        branch="main",
        head="abc123",
        status_short="",
        diff_stat="",
        untracked=[],
    )


if __name__ == "__main__":
    unittest.main()
