from __future__ import annotations

from datetime import datetime, timezone
import unittest

from orkestrator.state import MachineState, OrkestratorState, new_run_id


class StateTests(unittest.TestCase):
    def test_initial_state(self) -> None:
        state = OrkestratorState.initial("Demo")
        self.assertEqual(state.state, MachineState.IDLE.value)
        self.assertEqual(state.loop_count, 0)

    def test_valid_transition(self) -> None:
        state = OrkestratorState.initial("Demo")
        state.transition(MachineState.CLAUDE_WORKING, run_id="run-1")
        self.assertEqual(state.state, MachineState.CLAUDE_WORKING.value)
        self.assertEqual(state.active_run_id, "run-1")

    def test_invalid_transition_rejected(self) -> None:
        state = OrkestratorState.initial("Demo")
        with self.assertRaises(ValueError):
            state.transition(MachineState.DONE)

    def test_run_id_slug(self) -> None:
        run_id = new_run_id(
            "Implement Claude/Codex orchestration!",
            now=datetime(2026, 5, 21, 19, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(run_id, "20260521-190000-implement-claude-codex-orchestration")


if __name__ == "__main__":
    unittest.main()
