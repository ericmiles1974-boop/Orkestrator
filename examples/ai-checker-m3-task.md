# AI-Checker M3 Orkestrator Task

Execute the implementation plan:

`/Users/eric/obsidian-vault/AI-Checker/docs/model_improvement/model_research_engine_m3_hypothesis_to_candidate.md`

## Required Context

Read these first, in order:

1. `/Users/eric/obsidian-vault/AI-Checker/CURRENT_STATUS.md`
2. `/Users/eric/obsidian-vault/AI-Checker/BACKLOG.md`
3. `/Users/eric/obsidian-vault/AI-Checker/OPERATING_RULES.md`
4. `/Users/eric/obsidian-vault/AI-Checker/docs/protocols/obsidian_documentation_workflow.md`
5. `/Users/eric/obsidian-vault/AI-Checker/docs/protocols/codex_review_logging_protocol.md`
6. `/Users/eric/obsidian-vault/AI-Checker/logs/431-2026-05-22-codex-handoff-model-research-engine-m3.md`
7. `/Users/eric/obsidian-vault/AI-Checker/docs/model_improvement/model_research_engine_m3_hypothesis_to_candidate.md`

## Scope

Implement Model Research Engine M3 as one large read-only research slice:

- deterministic hypothesis registry;
- pure feature-family builders;
- candidate model/research engine;
- CLI entrypoint;
- tests;
- one frozen-snapshot research run if safe and available;
- Obsidian implementation log following AI-Checker logging rules.

## Hard Constraints

- No production model promotion.
- No DB writes or migrations.
- No vendor/LLM hypothesis generation.
- No post-publication behavioral features.
- No Railway deploy.
- No baseline promotion.
- Preserve format-aware recommendation semantics.
- Stop for Codex review after implementation + verification.

## Expected Final Gate

Claude should finish with:

- repo diff/commit status;
- tests run;
- artifacts written;
- Obsidian log path;
- explicit next gate: `READY_FOR_CODEX_REVIEW`.
