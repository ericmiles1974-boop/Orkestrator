from __future__ import annotations

from datetime import date
from pathlib import Path
import tempfile
import unittest

from orkestrator.obsidian import next_log_number, write_obsidian_log


class ObsidianTests(unittest.TestCase):
    def test_write_log_and_update_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "logs").mkdir()
            (vault / "logs" / "index.md").write_text(
                "# Logs Index\n\n| # | Date | Title | Status | Link |\n|---|---|---|---|---|\n",
                encoding="utf-8",
            )

            log = write_obsidian_log(
                vault_path=vault,
                title="Dry Run Complete",
                body="# Dry Run Complete\n",
                status="DONE",
                created=date(2026, 5, 21),
            )

            self.assertEqual(log.number, 1)
            self.assertTrue(log.path.exists())
            index = (vault / "logs" / "index.md").read_text(encoding="utf-8")
            self.assertIn("Dry Run Complete", index)
            self.assertEqual(next_log_number(vault), 2)


if __name__ == "__main__":
    unittest.main()
