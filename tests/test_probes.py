from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from orkestrator.artifacts import RunPaths
from orkestrator.config import ProjectConfig, ReadOnlyProbeConfig
from orkestrator.prompts import codex_review_prompt
from orkestrator.probes import run_pre_codex_readonly_probe
from orkestrator.git_tools import GitSnapshot


class ReadOnlyProbeTests(unittest.TestCase):
    def test_db_snapshot_probe_writes_skipped_artifacts_without_db_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            vault.mkdir()
            run_paths = RunPaths.create(repo / ".agent", "run-1")
            config = ProjectConfig(
                project="Demo",
                repo_path=repo,
                vault_path=vault,
                readonly_probe=ReadOnlyProbeConfig(
                    enabled=True,
                    railway_status=False,
                    db_snapshot=True,
                    timeout_seconds=30,
                ),
            )

            with patch.dict("os.environ", {"DATABASE_URL": "", "RAILWAY_DATABASE_URL": ""}, clear=False):
                manifest = run_pre_codex_readonly_probe(config=config, run_paths=run_paths, run_id="run-1")

            self.assertIsNotNone(manifest)
            self.assertEqual(manifest["status"], "SKIPPED")
            db_md = run_paths.artifacts / "db_readonly_snapshot.md"
            db_json = run_paths.artifacts / "db_readonly_snapshot.json"
            manifest_path = run_paths.artifacts / "pre_codex_readonly_probe.json"
            self.assertTrue(db_md.exists())
            self.assertTrue(db_json.exists())
            self.assertTrue(manifest_path.exists())
            self.assertIn("DATABASE_URL/RAILWAY_DATABASE_URL", db_md.read_text(encoding="utf-8"))

    def test_codex_prompt_links_readonly_probe_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            vault.mkdir()
            config = ProjectConfig(project="Demo", repo_path=repo, vault_path=vault)
            snapshot = GitSnapshot(
                repo_path=str(repo),
                is_git_repo=True,
                branch="main",
                head="abc123",
                status_short="",
                diff_stat="",
                untracked=[],
            )

            prompt = codex_review_prompt(
                config=config,
                run_id="run-1",
                task="Review task",
                before=snapshot,
                after=snapshot,
                verification_path=repo / ".agent" / "runs" / "run-1" / "artifacts" / "verification-claude.json",
                readonly_probe={
                    "status": "OK",
                    "artifacts": {
                        "manifest": "/tmp/pre_codex_readonly_probe.json",
                        "railway_probe": "/tmp/railway_probe.json",
                        "db_readonly_snapshot": "/tmp/db_readonly_snapshot.md",
                        "db_readonly_snapshot_json": "/tmp/db_readonly_snapshot.json",
                    },
                },
            )

            self.assertIn("Independent Orkestrator Read-only Probe", prompt)
            self.assertIn("/tmp/railway_probe.json", prompt)
            self.assertIn("/tmp/db_readonly_snapshot.md", prompt)
            self.assertIn("second evidence source", prompt)


if __name__ == "__main__":
    unittest.main()
