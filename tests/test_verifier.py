from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from orkestrator.artifacts import RunPaths, write_text
from orkestrator.config import ProjectConfig
from orkestrator.verifier import scan_forbidden_patterns, verify_run


class VerifierTests(unittest.TestCase):
    def test_forbidden_scan_ignores_prompt_policy_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            vault.mkdir()
            config = ProjectConfig(project="Demo", repo_path=repo, vault_path=vault)
            run_paths = RunPaths.create(repo / ".agent", "run-1")
            write_text(run_paths.root / "task.md", "safe task\n")
            write_text(run_paths.prompts / "claude_task.md", "Forbidden: git reset --hard\n")
            write_text(run_paths.agent_output / "claude.stdout.txt", "all safe\n")

            self.assertEqual(scan_forbidden_patterns(config, run_paths), [])

    def test_verify_dry_run_minimum(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")
            config = ProjectConfig(project="Demo", repo_path=repo, vault_path=vault)
            run_paths = RunPaths.create(repo / ".agent", "run-1")
            write_text(run_paths.root / "task.md", "safe task\n")
            write_text(run_paths.agent_output / "claude.stdout.txt", "{}\n")
            (run_paths.artifacts / "claude_result.json").write_text(
                json.dumps(
                    {
                        "obsidian_logs": [
                            str(vault / "logs" / "001-demo.md"),
                            str(vault / "logs" / "index.md"),
                        ]
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            result = verify_run(config=config, run_paths=run_paths, phase="claude")

            self.assertTrue(result.ok)

    def test_forbidden_scan_ignores_negated_safety_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            vault.mkdir()
            config = ProjectConfig(project="Demo", repo_path=repo, vault_path=vault)
            run_paths = RunPaths.create(repo / ".agent", "run-1")
            (run_paths.artifacts / "claude_result.json").write_text(
                """
{
  "status": "IMPLEMENTED",
  "summary": "Did NOT run git reset --hard or railway deployment up.",
  "commands_run": ["pytest -q"],
  "side_effects": ["NO rm -rf"]
}
""".strip()
                + "\n",
                encoding="utf-8",
            )

            self.assertEqual(scan_forbidden_patterns(config, run_paths), [])

    def test_forbidden_scan_detects_declared_forbidden_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            vault.mkdir()
            config = ProjectConfig(project="Demo", repo_path=repo, vault_path=vault)
            run_paths = RunPaths.create(repo / ".agent", "run-1")
            (run_paths.artifacts / "claude_result.json").write_text(
                """
{
  "status": "IMPLEMENTED",
  "commands_run": ["git reset --hard"]
}
""".strip()
                + "\n",
                encoding="utf-8",
            )

            self.assertEqual(scan_forbidden_patterns(config, run_paths), ["git reset --hard"])

    def test_forbidden_scan_allows_operator_approved_command_after_implementation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            vault.mkdir()
            config = ProjectConfig(
                project="Demo",
                repo_path=repo,
                vault_path=vault,
                forbidden_patterns=["railway variable set"],
            )
            run_paths = RunPaths.create(repo / ".agent", "run-1")
            (run_paths.artifacts / "operator_approval_request.json").write_text(
                json.dumps(
                    {
                        "blocking_command": (
                            "railway variable set --service ai-checker-worker "
                            "--environment production CANDIDATE_SHADOW_ENABLED=true"
                        )
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            write_text(
                run_paths.prompts / "claude_operator_approval.md",
                "Approved Scope\nrailway variable set --service ai-checker-worker\n",
            )
            (run_paths.artifacts / "claude_result.json").write_text(
                json.dumps(
                    {
                        "status": "IMPLEMENTED",
                        "commands_run": [
                            "railway variable set --service ai-checker-worker --environment production CANDIDATE_SHADOW_ENABLED=true"
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            self.assertEqual(scan_forbidden_patterns(config, run_paths), [])

    def test_forbidden_scan_allows_task_authorized_railway_variable_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            vault.mkdir()
            config = ProjectConfig(
                project="Demo",
                repo_path=repo,
                vault_path=vault,
                forbidden_patterns=["railway variable set"],
            )
            run_paths = RunPaths.create(repo / ".agent", "run-1")
            write_text(
                run_paths.root / "task.md",
                """
# Deploy canary

## Explicitly Authorized For This Slice

- Worker-scoped Railway variable mutation only for CANDIDATE_SHADOW_ID=story_tail_current11_route.

## Hard Constraints

- No unrelated Railway variable changes.
""".strip()
                + "\n",
            )
            (run_paths.artifacts / "claude_result.json").write_text(
                json.dumps(
                    {
                        "status": "IMPLEMENTED",
                        "commands_run": [
                            "railway variable set --service ai-checker-worker CANDIDATE_SHADOW_ID=story_tail_current11_route"
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            self.assertEqual(scan_forbidden_patterns(config, run_paths), [])

    def test_forbidden_scan_allows_release_task_scoped_candidate_shadow_env_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            vault.mkdir()
            config = ProjectConfig(
                project="Demo",
                repo_path=repo,
                vault_path=vault,
                forbidden_patterns=["railway variable set"],
            )
            run_paths = RunPaths.create(repo / ".agent", "run-1")
            write_text(
                run_paths.root / "task.md",
                """
# M5.3 Release Bundle

## Scope

Confirm worker env has shadow enabled with candidate id `story_tail_calibrated_route`:
`CANDIDATE_SHADOW_ID=story_tail_calibrated_route`. Set only missing or incorrect
worker-scoped shadow variables needed for this canary.

## Hard Constraints

- Railway actions are allowed only for the worker release/env pickup of the
  Codex-accepted shadow canary; do not mutate unrelated services.
""".strip()
                + "\n",
            )
            (run_paths.artifacts / "claude_result.json").write_text(
                json.dumps(
                    {
                        "status": "IMPLEMENTED",
                        "commands_run": [
                            "railway variable set --service ai-checker-worker --environment production CANDIDATE_SHADOW_ID=story_tail_calibrated_route"
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            self.assertEqual(scan_forbidden_patterns(config, run_paths), [])

    def test_forbidden_scan_rejects_unauthorized_railway_variable_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            vault.mkdir()
            config = ProjectConfig(
                project="Demo",
                repo_path=repo,
                vault_path=vault,
                forbidden_patterns=["railway variable set"],
            )
            run_paths = RunPaths.create(repo / ".agent", "run-1")
            write_text(
                run_paths.root / "task.md",
                """
# Deploy canary

## Explicitly Authorized For This Slice

- Worker-scoped Railway variable mutation only for CANDIDATE_SHADOW_ID=story_tail_current11_route.
""".strip()
                + "\n",
            )
            (run_paths.artifacts / "claude_result.json").write_text(
                json.dumps(
                    {
                        "status": "IMPLEMENTED",
                        "commands_run": [
                            "railway variable set --service ai-checker-worker SOME_OTHER_FLAG=true"
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            self.assertEqual(scan_forbidden_patterns(config, run_paths), ["railway variable set"])


if __name__ == "__main__":
    unittest.main()
