# Terminal Task Factory (prototype)

This repository contains a weighted mixed-family task generator and a staged workflow for proposing, reviewing, specifying, implementing, and verifying terminal-agent tasks. The topic sampler draws categories and subcategories from `config/terminal-bench-4.0.0-topic-distribution.json` using a reproducible seed.

The current pipeline is an orchestrated agent workflow. Model-driven roles handle bounded generation, review, implementation, solving, and reflection tasks; Python code owns schemas, package contracts, budgets, statuses, and deterministic checks.

The current stage map is:

- **A:** weighted category/subcategory draw.
- **B:** idea generation using the reference-task and GitHub MCP servers.
- **C:** clarity and consistency edit.
- **D:** novelty review against visible tasks in the sampled subcategory.
- **E:** pinned-repository baseline preflight.
- **F:** task-specification drafting.
- **G:** independent specification review, with up to three reviewer rounds.
- **H:** benchmark-value calibration; deferred and not implemented.
- **I:** implement and verify a task package from a Stage G spec. This includes static package checks, isolated Docker verification, bounded repair when needed, and a final verification gate.
- **J:** run a GLM solver on a verified Stage I package, score with the package's deterministic grader, use Claude for reflection and failure attribution, and allow bounded repair/solve rounds. The former Stage K solver/curation work has been consolidated into Stage J.

Stages A-G and I have been exercised in end-to-end campaign runs. Stage I has produced packages that passed its automated verification gate, while other runs have remained unverified when infrastructure or package checks did not complete. Stage J is the current development focus; do not treat the overall benchmark-generation-and-curation loop as fully validated. Stage H remains deferred.

Examples of generated packages in the workspace include:

- **Zero-Downtime Reload for a Prefork TCP Daemon** — a systems task about safely reloading a prefork server; its Stage I run is marked `implementation_verified` in `stage_abci_pipeline_check_20261128_0100`.
- **Pass@k Leaderboard Audit for Two Code-Generation Models** — a benchmark-analysis task. An earlier Stage I run was blocked when Docker was unavailable; the later `stage-i-run-20261121-rerun2` is marked `implementation_verified`.
- **Rolling KV-Cache Sliding-Window Decoding in a Pure C Llama Runtime** — a systems/ML-inference task; the available Stage I output is marked `implementation_generated_unverified` in `stage_abci_two_tasks_20261128`.

These examples show the range of task ideas the pipeline can package, not a claim that every generated task is benchmark-ready. Stage I's automated verification checks package and runtime behavior; domain correctness, novelty, difficulty, and benchmark value still need further evaluation.

## Topic draws (Stage A)

Draw weighted topics without calling a model:

```sh
python3 -m taskforge.cli --stage-a --seed 7 --count 10
```

`--topic-plan` is an equivalent general topic-plan view. Both use the weighted hierarchical sampler and a reproducible seed.

## Idea generation (Stage B)

Install model and MCP dependencies:

```sh
python3 -m pip install -e '.[stage-b]'
```

Set `ANTHROPIC_API_KEY`, `GITHUB_TOKEN`, and the reference-catalog environment variable. The reference server serves the local catalog through MCP; the GitHub server is configured read-only. Copy `config/stage-b-mcp.example.json` to `config/stage-b-mcp.json` and set its catalog path and token environment variables.

Generate one idea, drawing a topic if one is not supplied:

```sh
python3 -m taskforge.cli --stage-b --mcp-config config/stage-b-mcp.json --seed 7 --count 1 --output stage_b_runs
```

## Run Stages A-D

This runs the weighted draw, MCP idea generation, editor, and novelty judge in sequence. Each topic draw gets at most two ideas; if both are restarted or rejected, the workflow draws another topic up to `--max-topic-draws` (hard cap 2).

```sh
python3 -m taskforge.cli --stage-abcd --mcp-config config/stage-b-mcp.json --seed 7 --count 1 --max-topic-draws 2 --output stage_abcd_runs
```

The helper script runs the same workflow:

```sh
./scripts/run-stages-abcd.sh
```

Stage B outputs include `idea.json`, provenance, MCP tool-call records, and repository research. The accepted idea and the C/D review records are saved in the A-D workflow directory.

## Run Stages E-G

Stages E-G start from an accepted idea. Stage E records whether repository preflight passes or is not applicable; Stage F writes a structured specification; Stage G reviews and revises it, up to three times. Invalid model JSON gets one repair request with the original prompt and validation error. If the third reviewer still requests changes, the latest revised spec proceeds to Stage I for implementation, with the review-limit outcome recorded in `status.json` and `stage-g/review.json`. A reviewer request for author clarification still stops the workflow.

For a standalone accepted idea, run:

```sh
python3 -m taskforge.cli --stage-efg --idea path/to/accepted-idea.json --baseline-config config/stage-e-baseline.example.json --output stage_efg_runs
```

Omit `--baseline-config` when `repository_selection` is null. The output contains `stage-e/preflight.json`, `stage-f/task-spec.json`, per-reviewer records under `stage-g/`, and the final revised spec. To run the complete A-G workflow:

```sh
python3 -m taskforge.cli --stage-abcdefg --mcp-config config/stage-b-mcp.json --seed 7 --count 1 --max-topic-draws 2 --output stage_abcdefg_runs
```

## Run Stage I: implement a Stage G specification

The default Stage I route uses the Claude Agent SDK (Claude Code runtime) through a localhost accounting proxy to GLM-5.3-Flash at Z.ai's Anthropic-compatible endpoint. Set `GLM_API_KEY` or `ZAI_API_KEY` in `.env` or the shell. The proxy binds to `127.0.0.1`, records token usage and estimated spend, and blocks further requests if completed responses are missing usage data. It cannot stop a request already in flight, so a run can exceed its configured cap by that request's cost. Stage I requires Docker and runs shell commands in a network-disabled container with resource limits; TaskForge's role-aware package-writing tools remain available. Package preflight validates the package contract and verification manifest without executing task code. Stage I generation defaults to a `$1.75` cap; the code currently defaults the separate validation-repair bucket to `$0.01` (`GLM_STAGE_I_REPAIR_MAX_COST_USD` can override it). A transient generation failure may be retried up to two times; all three attempts share the same generation meter. Unknown-usage, authentication, invalid-request, and exhausted-budget errors stop rather than retrying. Stage I records prompts, tool calls, outputs, token usage, and estimated cost in its run artifacts. Direct GLM and Anthropic provider options remain available via `TASKFORGE_STAGE_I_PROVIDER`.

```sh
python3 -m pip install -e '.[stage-i]'
python3 -m taskforge.cli \
  --stage-i \
  --spec stage_abcdefg_runs/<generation>/<task-slug>/stage-g/revised-task-spec.json \
  --approval-status stage_abcdefg_runs/<generation>/<task-slug>/status.json \
  --stage-i-output stage_abcdefg_runs/<generation>/<task-slug>/stage-i
```

To use the preserved Claude Stage I implementation for a run, set `TASKFORGE_STAGE_I_PROVIDER=claude` before the same command. GLM Stage I writes its request/tool transcript to `agent-transcript.jsonl`, token usage, configured rates, and estimated spend to `provenance.json`, and leaves partial files plus an `implementation_failed` status if generation stops early.

Stage I builds the package's pinned runtime image and runs its configured checks. If checks fail, a separate repair path may edit package files, after which verification runs again. Only a final `implementation_verified` status counts as an automated pass. That status does not establish domain correctness, identifiability, or benchmark value. Runtime settings live in `authoring/verification.json`; example configuration is in `config/stage-j.example.json` and `config/stage-j-requirements.example.in`. The grader command must inspect the prepared workspace and report results; it must not generate missing task outputs because grading runs with the workspace read-only.

To generate an initial package while skipping deferred Stage H calibration, use the A-G-I campaign. It counts generated packages and tries fresh candidates up to `--max-i-candidates`:

```sh
python3 -m taskforge.cli --stage-abci --mcp-config config/stage-b-mcp.json --seed 7 --count 1 --max-topic-draws 2 --max-i-candidates 5 --output stage_abci_runs
```

The campaign writes `campaign-status.json` with each candidate's result. Only Stage I packages that pass final automated verification are counted.

## Run Stage J: solver, scoring, reflection, and curation

Stage J requires Docker, `anthropic` and `ANTHROPIC_API_KEY` for reflection/attribution, plus `GLM_API_KEY` or `ZAI_API_KEY` for the solver and repair agent. The package's Stage I grader is run against each solver submission and determines rubric scores; Stage J does not ask Sonnet to award points. Grader checks map to rubric indexes for item-level scoring; when an older package lacks complete mappings, Stage J uses the grader's overall pass/fail verdict for positive rubric items. Claude is still used for loophole reflection and failure attribution. By default, Claude Code's agent runtime uses GLM-5.3-Flash through the localhost accounting proxy; its `code_exec`, `finish`, and `abandon` tools bridge to the network-disabled Docker workspace. Each solve attempt has a one-hour wall-clock limit, no agent-turn limit, a `$1.75` GLM spend cap, and a 64,000-token output cap per GLM response. If a repair leads to another solve attempt, its `$1.75` budget starts over. The solver spend cap applies per attempt, so cumulative solver spend across four rounds can reach $7.00. `code_exec` commands are limited to ten minutes each. Set `TASKFORGE_STAGE_J_SOLVER=glm` to use the direct GLM solver harness.

The repair agent uses the Stage I Claude Code + GLM runtime, with a 30-minute limit, no turn limit, a `$0.75` GLM spend cap per repair round, and a 64,000-token output cap per response. Its editable copy includes the full task package, including the reference solution and grader. It sees the solver's original deliverable and trajectory in a read-only baseline snapshot; the repair process preserves before and after snapshots and a file diff. Anchors and the historical solver deliverable are protected. Changes to the task, references, rubric, solution, grader, or authoring files are checked in a fresh verification and solver round. Up to three repairs can occur, so repair spend can reach $2.25 and combined Stage J solver-plus-repair GLM spend can reach $9.25. Claude Sonnet 5.5 reflects on apparent full-credit passes and attributes findings; those Anthropic charges are separate. The full solver and repair trajectories are saved with their results, and solved tasks are labeled `glm_solved`.

```sh
python3 -m pip install -e '.[stage-j]'
python3 -m taskforge.cli --stage-j \
  --stage-i-output path/to/stage-i-output \
  --stage-j-output path/to/new-stage-j-run
```

Optionally pass `--lineage-memory path/to/lineage-memory.json` to use a shared lineage file. Stage J stores verification reports, solver traces and deliverables, scores, reflection, attribution, repairs, and a top-level `report.json`.

## Run a batch end-to-end with live progress

`--stage-full` creates candidates sequentially through A-G, I, and J (H remains deferred). It prints each completed stage, displays the generated idea before C reviews it, and displays the final revised spec before I begins package implementation. Terminal output stays in the scrollback while later model calls run. The output directory has one `candidate-NNNN/` folder per attempt, `results.csv` (one row per attempt, including discarded candidates), `progress.jsonl`, `progress-status.json`, and `campaign-status.json`. The CSV distinguishes `glm_solved` from `benchmark_retained`.

```sh
set -a && source .env && set +a && out="full_run_$(date +%Y%m%d_%H%M%S)" && .venv/bin/python -u -m taskforge.cli --stage-full --mcp-config config/stage-b-mcp.json --seed 21 --count 5 --max-candidates 15 --output "$out"
```

`--count` is the number of retained questions requested; `--max-candidates` bounds attempts in case candidates fail or are discarded. Pass `--baseline-config` when repository-backed ideas need a Stage E baseline. Use `--hide-artifacts` to print progress and saved paths without printing idea/spec contents.

## Limits

This is an early benchmark-generation and evaluation prototype, not a validated benchmark suite. Stages A-G and I have been run together in campaigns, and Stage I has produced verified packages as well as explicitly unverified outputs. Stage J's solve/grade/reflect/attribute/repair loop is under active development. Stage H is deferred. Reviewer agreement and automated passes do not independently establish domain correctness, novelty, difficulty, identifiability, or resistance to shortcuts; those require further human and empirical evaluation.
