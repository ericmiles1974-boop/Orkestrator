from pathlib import Path
import unittest

from orkestrator.allowlisted_executors import (
    build_m19_2_executor_argv,
    normalize_executor_slice_id,
)


class AllowlistedExecutorTests(unittest.TestCase):
    def test_normalize_m19_2_aliases(self) -> None:
        self.assertEqual(normalize_executor_slice_id("M19.2"), "m19.2")
        self.assertEqual(normalize_executor_slice_id("m19_2"), "m19.2")
        self.assertEqual(normalize_executor_slice_id("m19-2"), "m19.2")

    def test_reject_unknown_slice(self) -> None:
        with self.assertRaises(ValueError):
            normalize_executor_slice_id("M20")

    def test_build_m19_2_executor_argv_is_narrow(self) -> None:
        argv = build_m19_2_executor_argv(
            repo=Path("/repo"),
            full_data_r2_key="artimprover/ai-checker/prod/articles/outcomes/Full_Data.csv",
            output_dir=Path("/repo/REPORTS/model_evidence_m19/run"),
            execute_db=True,
            apply_ingest=True,
            commit_jobs=True,
        )
        rendered = " ".join(argv)
        self.assertIn("tools/m19_2_manual_executor.py", rendered)
        self.assertIn("--repo /repo", rendered)
        self.assertIn("--full-data-r2-key artimprover/ai-checker/prod/articles/outcomes/Full_Data.csv", rendered)
        self.assertIn("--execute-db", argv)
        self.assertIn("--apply", argv)
        self.assertIn("--commit-jobs", argv)
        self.assertNotIn("promote_baseline", rendered)
        self.assertNotIn("railway", rendered)


if __name__ == "__main__":
    unittest.main()
