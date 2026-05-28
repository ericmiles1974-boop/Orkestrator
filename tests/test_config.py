from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from orkestrator.config import ProjectConfig, render_default_config


class ConfigTests(unittest.TestCase):
    def test_render_and_load_default_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            agent = repo / ".agent"
            agent.mkdir(parents=True)
            vault.mkdir()
            config_path = agent / "config.toml"
            config_path.write_text(render_default_config("Demo", repo, vault), encoding="utf-8")

            config = ProjectConfig.load(repo)

            self.assertEqual(config.project, "Demo")
            self.assertEqual(config.repo_path, repo.resolve())
            self.assertEqual(config.vault_path, vault.resolve())
            self.assertTrue(config.dry_run_default)
            self.assertIn("CURRENT_STATUS.md", config.required_start_files)
            self.assertFalse(config.readonly_probe.enabled)
            self.assertTrue(config.readonly_probe.run_before_codex)

    def test_missing_vault_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ProjectConfig.from_dict({"project": {"name": "Demo"}, "paths": {"repo_path": "."}})

    def test_load_readonly_probe_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            agent = repo / ".agent"
            agent.mkdir(parents=True)
            vault.mkdir()
            config_path = agent / "config.toml"
            config_path.write_text(
                """
[project]
name = "Demo"

[paths]
repo_path = "{repo}"
vault_path = "{vault}"
agent_dir = ".agent"

[readonly_probe]
enabled = true
run_before_codex = true
railway_status = true
db_snapshot = true
timeout_seconds = 77
python_executable = ".venv/bin/python"
""".format(repo=repo, vault=vault),
                encoding="utf-8",
            )

            config = ProjectConfig.load(repo)

            self.assertTrue(config.readonly_probe.enabled)
            self.assertTrue(config.readonly_probe.railway_status)
            self.assertTrue(config.readonly_probe.db_snapshot)
            self.assertEqual(config.readonly_probe.timeout_seconds, 77)


if __name__ == "__main__":
    unittest.main()
