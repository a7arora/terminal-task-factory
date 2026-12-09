# TaskForge architecture

TaskForge is organized around domain packages instead of one large `taskforge/` package.

## Top-level folders

- `cli.py` is the thin root command entrypoint. It delegates to `workflows/cli.py`.
- `stages/` contains the A–J pipeline implementations and stage-specific helpers. Stages A–G are modules at the package root; Stages H, I, and J have their own subpackages.
- `workflows/` owns sequence validation, the shared `PipelineContext`, the stage registry, the sequence runner, and the CLI implementation. Existing stages still use the working legacy adapters; the `STAGE_SPEC` migration is incomplete and is intentionally preserved.
- `infra/` contains shared provider, MCP, prompt-template, subprocess, accounting, and sandbox plumbing. `infra/backends/` holds the agent and sandbox adapters.
- `memory/` contains the experience-card store and its MCP server. The default shared data file is `memory/experience_cards.jsonl`.
- `output/` contains progress reporting and the run tracker that records time and cost in the repository-root `taskforge-run-tracker.xlsx` workbook.
- `legacy/` keeps the older standalone `TaskSpec` and deterministic package-writer API, separate from the current A–J pipeline.
- `prompts/` holds model prompt templates; `config/` holds runtime configuration and pinned reference data.

## Execution path

`cli.py` → `workflows/cli.py` → `workflows/sequence_runner.py` → `stages/` → shared `infra/`, `memory/`, and `output/` services.

Each task run gets a directory under the selected output root named `Category_Subcategory`. If that name already exists, TaskForge appends `_2`, `_3`, and so on. Stage A supplies the topic when selected; a sequence starting at B draws one before Stage B begins. Later starts use topic metadata from the supplied idea or spec, Stage H manifest, or Stage I report and its linked manifest. Stage artifacts, progress files, the run record, and any completed Stage H package are stored under that task directory. A completed package is at `stage-h/task-package/` unless an explicit stage-output override is supplied.
