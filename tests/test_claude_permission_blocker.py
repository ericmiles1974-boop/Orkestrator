from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from orkestrator.agents import extract_agent_result, is_execution_permission_blocker, is_local_write_permission_blocker
from orkestrator.artifacts import RunPaths
from orkestrator.cli import main
from orkestrator.config import ProjectConfig
from orkestrator.state import OrkestratorState
from orkestrator.target_docs import ensure_claude_turn_log
from orkestrator.ui import api_status, latest_operator_report


class ClaudePermissionBlockerTests(unittest.TestCase):
    def test_extract_agent_result_normalizes_local_write_permission_wrapper(self) -> None:
        wrapper = _permission_wrapper()

        result = extract_agent_result(json.dumps(wrapper))

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["block_type"], "local_write_permission_denied")
        self.assertEqual(result["next_gate"], "LOCAL_PERMISSION_RETRY")
        self.assertTrue(is_local_write_permission_blocker(result))
        self.assertIn("scripts/new_file.py", result["permission_denials_summary"][0]["path"])

    def test_extract_agent_result_normalizes_execution_permission_wrapper(self) -> None:
        wrapper = _execution_permission_wrapper()

        result = extract_agent_result(json.dumps(wrapper))

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["block_type"], "execution_permission_denied")
        self.assertEqual(result["next_gate"], "LOCAL_PERMISSION_RETRY")
        self.assertTrue(is_execution_permission_blocker(result))
        self.assertFalse(is_local_write_permission_blocker(result))
        self.assertIn("python3", result["permission_denials_summary"][0]["command"])

    def test_latest_operator_report_extracts_claude_wrapper_result_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "agent-output"
            output.mkdir()
            (output / "claude.stdout.txt").write_text(json.dumps(_permission_wrapper()), encoding="utf-8")

            report = latest_operator_report(root, "Claude")

            self.assertIsNotNone(report)
            assert report is not None
            self.assertIn("blocked on all write operations", report)
            self.assertNotIn('"permission_denials"', report)

    def test_claude_turn_log_for_permission_blocker_is_human_readable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, vault = _init_repo(tmp)
            self.assertEqual(main(["start", "--repo", str(repo), "Permission task", "--dry-run"]), 0)
            config = ProjectConfig.load(repo)
            run_id = api_status(repo)["state"]["active_run_id"]
            self.assertIsNotNone(run_id)
            run_paths = RunPaths.existing(config.agent_path, str(run_id))
            raw = _permission_wrapper()
            stdout = json.dumps(raw)
            result = extract_agent_result(stdout)
            assert result is not None
            (run_paths.agent_output / "claude.stdout.txt").write_text(stdout, encoding="utf-8")
            ensure_claude_turn_log(
                config=config,
                run_paths=run_paths,
                run_id=str(run_id),
                result=result,
                stdout=stdout,
            )

            log_paths = [Path(item) for item in result["obsidian_logs"] if "/logs/" in item and not item.endswith("logs/index.md")]
            self.assertTrue(log_paths)
            text = log_paths[0].read_text(encoding="utf-8")
            self.assertIn("Permission Block Diagnosis", text)
            self.assertIn("blocked on all write operations", text)
            self.assertIn("Machine Contract Summary", text)
            self.assertNotIn("## Machine Result", text)
            self.assertNotIn('"permission_denials"', text)
            self.assertTrue((run_paths.artifacts / "claude_result.json").exists())

    def test_auto_recovers_blocked_human_local_permission_run_and_retries_claude(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _vault = _init_repo(tmp)
            self.assertEqual(main(["start", "--repo", str(repo), "Recover permission task", "--dry-run"]), 0)
            config = ProjectConfig.load(repo)
            state = OrkestratorState.load(config.state_path)
            run_id = state.active_run_id
            self.assertIsNotNone(run_id)
            run_paths = RunPaths.existing(config.agent_path, str(run_id))
            result = extract_agent_result(json.dumps(_permission_wrapper()))
            assert result is not None
            (run_paths.artifacts / "claude_result.json").write_text(
                json.dumps(result),
                encoding="utf-8",
            )
            state.state = "BLOCKED_HUMAN"
            state.last_error = "Claude result is not ready for Codex review."
            state.save(config.state_path)

            self.assertEqual(main(["step", "--repo", str(repo), "--dry-run"]), 0)

            state = OrkestratorState.load(config.state_path)
            self.assertEqual(state.state, "READY_FOR_CODEX")
            self.assertTrue((run_paths.artifacts / "local_permission_retry.json").exists())

    def test_auto_recovers_execution_permission_run_with_bypass_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _vault = _init_repo(tmp)
            self.assertEqual(main(["start", "--repo", str(repo), "Execution permission task", "--dry-run"]), 0)
            config = ProjectConfig.load(repo)
            state = OrkestratorState.load(config.state_path)
            run_id = state.active_run_id
            self.assertIsNotNone(run_id)
            run_paths = RunPaths.existing(config.agent_path, str(run_id))
            result = extract_agent_result(json.dumps(_execution_permission_wrapper()))
            assert result is not None
            (run_paths.artifacts / "claude_result.json").write_text(
                json.dumps(result),
                encoding="utf-8",
            )
            state.state = "BLOCKED_HUMAN"
            state.last_error = "Claude result is not ready for Codex review."
            state.save(config.state_path)

            self.assertEqual(main(["step", "--repo", str(repo), "--dry-run"]), 0)

            state = OrkestratorState.load(config.state_path)
            self.assertEqual(state.state, "READY_FOR_CODEX")
            override_path = run_paths.artifacts / "claude_permission_override.json"
            self.assertTrue(override_path.exists())
            override = json.loads(override_path.read_text(encoding="utf-8"))
            self.assertEqual(override["permission_mode"], "bypassPermissions")
            run_record = json.loads((run_paths.artifacts / "claude_run.json").read_text(encoding="utf-8"))
            self.assertIn("bypassPermissions", run_record["command"])


def _init_repo(tmp: str) -> tuple[Path, Path]:
    root = Path(tmp)
    repo = root / "repo"
    vault = root / "vault"
    repo.mkdir()
    for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
        path = vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("ok\n", encoding="utf-8")
    assert main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]) == 0
    return repo, vault


def _permission_wrapper() -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": (
            "I'm being blocked on all write operations. Could you approve write permissions so I can "
            "create the necessary files?"
        ),
        "permission_denials": [
            {
                "tool_name": "Write",
                "tool_input": {
                    "file_path": "/tmp/repo/scripts/new_file.py",
                    "content": "print('hello')\n",
                },
            }
        ],
        "session_id": "test-session",
    }


def _execution_permission_wrapper() -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "Python execution blocked: This command requires approval",
        "permission_denials": [
            {
                "tool_name": "Bash",
                "tool_input": {
                    "command": "python3 --version",
                    "description": "Check Python execution",
                },
            }
        ],
        "session_id": "test-session",
    }
