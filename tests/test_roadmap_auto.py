from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from orkestrator.cli import _target_vault_status_slice_id, main
from orkestrator.config import ProjectConfig
from orkestrator.roadmap import default_manifest_path
from orkestrator.state import MachineState, OrkestratorState


class RoadmapAutoTests(unittest.TestCase):
    def test_default_manifest_prefers_m28_and_falls_back_to_m9_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            vault = root / "vault"
            repo.mkdir()
            roadmap_dir = vault / "docs" / "roadmap"
            roadmap_dir.mkdir(parents=True)
            m22 = roadmap_dir / "m9_m22_orkestrator_overnight_manifest.json"
            m23 = roadmap_dir / "m9_m23_orkestrator_overnight_manifest.json"
            m28 = roadmap_dir / "m28_m32_forward_eval_retrain_manifest.json"
            m22.write_text("{}", encoding="utf-8")
            config = ProjectConfig(project="Demo", repo_path=repo, vault_path=vault)

            self.assertEqual(default_manifest_path(config), m22)

            m23.write_text("{}", encoding="utf-8")
            self.assertEqual(default_manifest_path(config), m23)

            m28.write_text("{}", encoding="utf-8")
            self.assertEqual(default_manifest_path(config), m28)

    def test_scope_slice_starts_next_manifest_slice_and_stops_after_it_closes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, manifest = _init_repo_with_manifest(tmp)

            self.assertEqual(main(["run", "--repo", str(repo), "# AI-Checker M11.3 Closed", "--dry-run"]), 0)
            self.assertEqual(
                main(
                    [
                        "auto",
                        "--repo",
                        str(repo),
                        "--dry-run",
                        "--scope",
                        "slice",
                        "--manifest",
                        str(manifest),
                        "--max-steps",
                        "10",
                    ]
                ),
                0,
            )

            state = OrkestratorState.load(repo / ".agent" / "state.json")
            self.assertEqual(state.state, "DONE")
            self.assertIn("m12-1", state.active_run_id or "")
            run_names = [path.name for path in (repo / ".agent" / "runs").iterdir() if path.is_dir()]
            self.assertFalse(any("m13-1" in name for name in run_names))

    def test_scope_plan_continues_across_manifest_slices_until_plan_complete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, manifest = _init_repo_with_manifest(tmp)

            self.assertEqual(main(["run", "--repo", str(repo), "# AI-Checker M11.3 Closed", "--dry-run"]), 0)
            self.assertEqual(
                main(
                    [
                        "auto",
                        "--repo",
                        str(repo),
                        "--dry-run",
                        "--scope",
                        "plan",
                        "--manifest",
                        str(manifest),
                        "--max-steps",
                        "20",
                    ]
                ),
                0,
            )

            state = OrkestratorState.load(repo / ".agent" / "state.json")
            self.assertEqual(state.state, "DONE")
            self.assertIn("m13-1", state.active_run_id or "")

    def test_scope_slice_accepts_substep_launch_seed_when_no_prior_run_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, manifest = _init_repo_with_manifest(tmp, launch_seed="M12.1")
            state = OrkestratorState.load(repo / ".agent" / "state.json")
            state.state = MachineState.DONE.value
            state.save(repo / ".agent" / "state.json")

            self.assertEqual(
                main(
                    [
                        "auto",
                        "--repo",
                        str(repo),
                        "--dry-run",
                        "--scope",
                        "slice",
                        "--manifest",
                        str(manifest),
                        "--max-steps",
                        "10",
                    ]
                ),
                0,
            )

            state = OrkestratorState.load(repo / ".agent" / "state.json")
            self.assertEqual(state.state, "DONE")
            self.assertIn("m12-1", state.active_run_id or "")

    def test_manifest_start_substep_resumes_a_partially_completed_slice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, manifest = _init_repo_with_manifest(
                tmp,
                m12_start_substep="M12.2 Promotion Continue",
            )

            self.assertEqual(main(["run", "--repo", str(repo), "# AI-Checker M11.3 Closed", "--dry-run"]), 0)
            self.assertEqual(
                main(
                    [
                        "auto",
                        "--repo",
                        str(repo),
                        "--dry-run",
                        "--scope",
                        "slice",
                        "--manifest",
                        str(manifest),
                        "--max-steps",
                        "10",
                    ]
                ),
                0,
            )

            state = OrkestratorState.load(repo / ".agent" / "state.json")
            self.assertEqual(state.state, "DONE")
            self.assertIn("m12-2", state.active_run_id or "")
            task_text = (repo / ".agent" / "roadmap" / "m12_1_task.md").read_text(encoding="utf-8")
            self.assertIn("M12.2 Promotion Continue", task_text)
            self.assertIn("M12.3 Promotion Close", task_text)

    def test_scope_plan_pauses_after_operator_pause_substep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, manifest = _init_repo_with_manifest(
                tmp,
                pause_after_substeps=["M13.1"],
                include_m14=True,
            )

            self.assertEqual(main(["run", "--repo", str(repo), "# AI-Checker M13.1 Closed", "--dry-run"]), 0)
            self.assertEqual(
                main(
                    [
                        "auto",
                        "--repo",
                        str(repo),
                        "--dry-run",
                        "--scope",
                        "plan",
                        "--manifest",
                        str(manifest),
                        "--max-steps",
                        "20",
                    ]
                ),
                0,
            )

            state = OrkestratorState.load(repo / ".agent" / "state.json")
            self.assertEqual(state.state, "DONE")
            self.assertIn("m13-1", state.active_run_id or "")
            run_names = [path.name for path in (repo / ".agent" / "runs").iterdir() if path.is_dir()]
            self.assertFalse(any("m14-1" in name for name in run_names))

    def test_ready_to_start_target_status_is_not_treated_as_completed_slice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _manifest = _init_repo_with_manifest(tmp, launch_seed="M27")
            vault = repo.parent / "vault"
            (vault / "CURRENT_STATUS.md").write_text(
                "status: M28_M32_READY_TO_START\n",
                encoding="utf-8",
            )
            config = ProjectConfig(project="Demo", repo_path=repo, vault_path=vault)

            self.assertIsNone(_target_vault_status_slice_id(config))


def _init_repo_with_manifest(
    tmp: str,
    *,
    launch_seed: str = "M11",
    pause_after_substeps: list[str] | None = None,
    include_m14: bool = False,
    m12_start_substep: str | None = None,
) -> tuple[Path, Path]:
    root = Path(tmp)
    repo = root / "repo"
    vault = root / "vault"
    repo.mkdir()
    for rel in ["CURRENT_STATUS.md", "BACKLOG.md", "OPERATING_RULES.md", "logs/index.md"]:
        path = vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("ok\n", encoding="utf-8")
    plan_doc = vault / "docs" / "roadmap" / "plan.md"
    plan_doc.parent.mkdir(parents=True, exist_ok=True)
    plan_doc.write_text(
        """# Test Roadmap

### Next Slice Template: M12.1

```markdown
# AI-Checker M12.1 Promotion Readiness Gate

## Goal
Test M12.

## Expected Final Gate
READY_FOR_CODEX_REVIEW
```

### Next Slice Template: M13.1

```markdown
# AI-Checker M13.1 Report Polish

## Goal
Test M13.

## Expected Final Gate
READY_FOR_CODEX_REVIEW
```
""",
        encoding="utf-8",
    )
    roadmap = [
        {"slice": "M11", "title": "Closed", "substeps": ["M11.1 Closed"]},
        {
            "slice": "M12",
            "title": "Promotion",
            "substeps": [
                "M12.1 Promotion Gate",
                "M12.2 Promotion Continue",
                "M12.3 Promotion Close",
            ],
            **({"start_substep": m12_start_substep} if m12_start_substep else {}),
        },
        {"slice": "M13", "title": "Polish", "substeps": ["M13.1 Report Polish"]},
    ]
    if launch_seed == "M27":
        roadmap = [
            {"slice": "M27", "title": "Closed", "substeps": ["M27.1 Closed"]},
            {"slice": "M28", "title": "Audit", "substeps": ["M28.1 Audit"]},
            {"slice": "M29", "title": "Backfill", "substeps": ["M29.1 Backfill"]},
        ]
    if include_m14:
        roadmap.append({"slice": "M14", "title": "Later", "substeps": ["M14.1 Later"]})
    manifest = vault / "docs" / "roadmap" / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "plan_doc": str(plan_doc),
                "launch_seed": {"slice": launch_seed},
                "policy": {"operator_pause_after_substeps": pause_after_substeps or []},
                "roadmap": roadmap,
            }
        ),
        encoding="utf-8",
    )
    assert main(["init", "--repo", str(repo), "--project", "Demo", "--vault", str(vault)]) == 0
    return repo, manifest


if __name__ == "__main__":
    unittest.main()
