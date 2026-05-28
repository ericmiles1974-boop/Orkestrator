from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from orkestrator.cli import main


class CliDryRunTests(unittest.TestCase):
    def test_init_and_run_dry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")

            self.assertEqual(
                main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]),
                0,
            )
            self.assertEqual(main(["run", "--repo", str(repo), "Safe dry task", "--dry-run"]), 0)

            self.assertTrue((repo / ".agent" / "state.json").exists())
            logs = list((vault / "logs").glob("*.md"))
            self.assertGreaterEqual(len(logs), 2)  # index + generated run log

    def test_auto_continues_ready_run_dry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
                path = vault / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok\n", encoding="utf-8")

            self.assertEqual(
                main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]),
                0,
            )
            self.assertEqual(main(["start", "--repo", str(repo), "Safe dry task", "--dry-run"]), 0)
            self.assertEqual(main(["auto", "--repo", str(repo), "--dry-run"]), 0)

            state_text = (repo / ".agent" / "state.json").read_text(encoding="utf-8")
            self.assertIn('"state": "DONE"', state_text)


if __name__ == "__main__":
    unittest.main()
