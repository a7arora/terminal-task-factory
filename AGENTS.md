# Repository guide for AI coding sessions

- Keep pipeline stages and stage-specific helpers in `stages/`; orchestration, contracts, and adapters belong in `workflows/`.
- Put shared provider, MCP, prompt-template, subprocess, and IO plumbing in `infra/`; experience-card storage and retrieval belong in `memory/`; progress and run tracking belong in `output/`.
- Keep the root `cli.py` thin and delegate command parsing and dispatch to `workflows/cli.py`.
- Preserve the current stage adapters until the `STAGE_SPEC` migration is explicitly undertaken.
- Never run git commands.
- Run `pytest` before finishing a task and report collection errors or failures as well as passing results.
