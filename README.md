# Orkestrator

Local orchestration layer for a disciplined Claude Code + Codex workflow.

Orkestrator is intentionally boring infrastructure: it stores machine state in
`.agent/`, launches agents through their CLIs, verifies claims against Git and
the filesystem, and writes audit logs to Obsidian.

## Quick Start

```bash
cd /path/to/target-repo
python -m orkestrator init \
  --project "Example" \
  --repo . \
  --vault /Users/eric/obsidian-vault/Orkestrator

python -m orkestrator run "Add a tiny README note" --dry-run
python -m orkestrator status
```

The default mode is safe for bootstrapping: dry-runs do not call Claude or
Codex. Live calls are explicit.

## Core Commands

| Command | Purpose |
|---|---|
| `init` | Create `.agent/config.toml`, `.agent/state.json`, and run folders. |
| `status` | Print current Orkestrator state. |
| `start` | Start a run and execute the Claude builder step. |
| `step` | Continue from `READY_FOR_CODEX` or `READY_FOR_CLAUDE_FIX`. |
| `run` | Execute start plus bounded review/fix steps. |
| `auto` | Continue the active run, one full roadmap slice, or the whole roadmap plan. |
| `verify` | Capture Git and artifact verification. |
| `reset` | Reset `.agent/state.json` back to `IDLE` after a manual/dry preparation run. |
| `write-log` | Write an Obsidian log entry and update `logs/index.md`. |
| `vscode` | Generate `.vscode/tasks.json` helpers. |
| `doctor` | Check local Claude/Codex/Git availability. |
| `ui` | Run the local browser Operator UI. |

## Operator UI

```bash
cd /Users/eric/claude-code/orkestrator
PYTHONPATH=src /usr/bin/python3 -m orkestrator ui \
  --repo /Users/eric/ai-content-checker \
  --host 127.0.0.1 \
  --port 8765
```

Open:

```text
http://127.0.0.1:8765/?repo=/Users/eric/ai-content-checker
```

The UI shows project state, Git snapshot, runs, prompts, stdout/stderr,
artifacts, and safe controls. Live controls require typing `LIVE`.

## Roadmap Auto Modes

For target projects that keep a roadmap manifest in the Obsidian vault, `auto`
can run at three scopes:

```bash
# Continue only the currently active run/slice handoffs.
PYTHONPATH=src /usr/bin/python3 -m orkestrator \
  --repo /Users/eric/ai-content-checker \
  auto --live --scope active --max-steps 12

# Start the next roadmap slice, finish that full major slice, then stop.
PYTHONPATH=src /usr/bin/python3 -m orkestrator \
  --repo /Users/eric/ai-content-checker \
  auto --live --scope slice --max-steps 0

# Keep starting the next roadmap slice until the manifest is complete or a real operator blocker appears.
PYTHONPATH=src /usr/bin/python3 -m orkestrator \
  --repo /Users/eric/ai-content-checker \
  auto --live --scope plan --max-steps 0
```

By default, roadmap mode reads:

```text
<vault>/docs/roadmap/m9_m18_orkestrator_overnight_manifest.json
```

Pass `--manifest /absolute/path/to/manifest.json` to use another plan. A
`--max-steps` value of `0` means no worker-transition limit; Orkestrator still
stops on `BLOCKED_HUMAN`, `BLOCKED_WORKER`, `FAILED`, or manifest completion.

## Design Constraints

- Agents do not talk directly to each other.
- Git and filesystem verification beat agent claims.
- Obsidian is audit memory, not technical proof.
- Codex defaults to read-only review.
- Review loops are bounded.
- Risky actions require explicit human GO in the task/config.
