# Terminal Task Factory (prototype)

This repository contains a staged workflow for proposing, reviewing, specifying, implementing, and verifying terminal-agent tasks. Each new candidate samples a category and subcategory from `config/terminal-bench-4.0.0-topic-distribution.json` using the configured distribution.

The current pipeline is an orchestrated agent workflow. Model-driven roles handle bounded generation, review, implementation, solving, and reflection tasks; Python code owns schemas, package contracts, budgets, statuses, and deterministic checks.

TaskForge supports GLM-5.3-Flash as its only model. All model-backed stages use the `glm-5.3-flash` model ID. Cost meters use Z.ai's standard rates of $0.15/M uncached input, $0.03/M cached input, and $0.50/M output; rate overrides are not read. Per-stage dollar budgets, response-token caps, reasoning settings, turn limits, and time limits remain configured separately. Agent integrations live in `infra/backends`. TaskForge builds an `infra.backends.AgentSpec` from each role's launch settings; the agent adapter owns SDK options and conversations, and converts model messages into semantic observations. All model requests use the fixed Z.ai endpoint. The Docker sandbox adapter owns container launch, network and filesystem confinement, command timeouts, and cleanup. TaskForge still supplies each role's tools and resource limits, and records accounting and product artifacts. Provider SDK types, launch options, and sandbox mechanics stay out of the orchestration modules.

The current stage map is:

- **A:** weighted category/subcategory draw.
- **B:** idea generation using the reference-task and GitHub MCP servers.
- **C:** clarity and consistency edit.
- **D:** novelty review against visible tasks in the sampled subcategory.
- **E:** deterministic inventory of the pinned repository (no Docker or baseline tests).
- **F:** task-specification drafting.
- **G:** independent specification review, with up to three reviewer rounds.
- **H — Task Package Generation:** implement and verify a task package from a Stage G spec. This includes static package checks, isolated Docker verification, bounded repair when needed, and a final verification gate.
- **I — Refinement Loop:** run three solver trials per round, score them with the deterministic grader, review verifiability and difficulty, and revise tasks when needed.
- **J — Experience Card Creation:** independently distill a completed Stage I run into a reusable, evidence-grounded card for future task generation.

## Compose stages from the terminal

Use `--stages` to run any registered, dependency-valid sequence. Letters are case-insensitive and must be in alphabetical order:

```sh
python3 -m cli --stages ABCDE --mcp-config config/github-referencetask-mcp-servers.json --count 1 --output run_abcd_e
python3 -m cli --stages ABCDEFGHIJ --mcp-config config/github-referencetask-mcp-servers.json --count 1 --output complete_run
```

`--output` is the parent folder for new task runs. Each run creates a `Category_Subcategory` folder there; if the name is already present, it uses `_2`, `_3`, and so on. Every task folder stores artifacts in `Stage A/`, `Stage B/`, and so on. The default parent folder is `generated_tasks/`.

The sequence is checked against each stage's required inputs. For example, `DGA` is rejected for order. To resume, pass the existing task folder as `--output`; TaskForge checks that the prior stage is finished and loads the required artifacts from its `Stage X/` folders. The first run takes the parent folder and creates a task folder inside it; use the printed task-folder path for the continuation. For example, after `--stages ABCD --output run_abcd_e` prints `run_abcd_e/Category_Subcategory`, continue with `--stages EFGHIJ --output run_abcd_e/Category_Subcategory`. Resumed stages append to the same run record and Excel task row. `--complete` selects every currently registered stage in chronological order, so adding or removing a stage changes the complete sequence automatically:

Tool calls print only their server and tool name in the terminal. Full call inputs and outputs are saved as `tool_calls.md` under the calling agent's stage output. Stages with multiple agents use separate trajectory folders, such as `solver_trajectories/`, `judge_trajectories/`, and `reviser_trajectories/`.

```sh
python3 -m cli --complete --mcp-config config/github-referencetask-mcp-servers.json --count 1 --output complete_run
```

To add a future one-letter stage, add `stages/stage_k.py` with a `STAGE_SPEC` dictionary (`letter`, `requires`, and `provides`) and a `run_stage(context)` function. Return a dictionary whose keys satisfy the declared outputs. The registry discovers such modules automatically; removing the module removes that stage from `--complete`.

Stages A-G, H, I, and J have been exercised as parts of the task-generation and curation workflow. Stage H has produced packages that passed its automated verification gate, while other runs have remained unverified when infrastructure or package checks did not complete. Stages I and J now work correctly: Stage I runs the solve, grade, judge, and refinement loop, and Stage J turns completed Stage I evidence into validated experience cards. Current development is focused on making the benchmark questions harder. The overall benchmark-generation-and-curation workflow remains a prototype and is not yet a validated benchmark suite.

Examples of generated packages in the workspace include:

- **Zero-Downtime Reload for a Prefork TCP Daemon** — a systems task about safely reloading a prefork server; its Stage H run is marked `implementation_verified` in `stage_abci_pipeline_check_20261128_0100`.
- **Pass@k Leaderboard Audit for Two Code-Generation Models** — a benchmark-analysis task. An earlier Stage H run was blocked when Docker was unavailable; the later `stage-h-run-20261121-rerun2` is marked `implementation_verified`.
- **Rolling KV-Cache Sliding-Window Decoding in a Pure C Llama Runtime** — a systems/ML-inference task; the available Stage H output is marked `implementation_generated_unverified` in `stage_abci_two_tasks_20261128`.

These examples show the range of task ideas the pipeline can package, not a claim that every generated task is benchmark-ready. Stage H's automated verification checks package and runtime behavior; domain correctness, novelty, difficulty, and benchmark value still need further evaluation.

## Topic draws (Stage A)

Draw weighted topics without calling a model:

```sh
python3 -m cli --stages A --count 10
```

This uses the weighted hierarchical sampler and samples afresh on each invocation.

## Idea generation (Stage B)

Install model and MCP dependencies:

```sh
python3 -m pip install -e '.[stage-b]'
```

Set `GLM_API_KEY` (or `ZAI_API_KEY`), `GITHUB_TOKEN`, and the reference-catalog environment variable. Stages B-D use low reasoning effort. All standalone JSON-repair agents across the pipeline also use low reasoning effort. Stage B runs an agent runtime on GLM-5.3-Flash with a per-attempt limit of 30 minutes and $0.25; at 75% of either allowance, its next model input receives a warning to prepare its answer using available information. `budget_status` and `time_remaining` report the live allowance. Stages C and D use the Claude Code agent harness routed to GLM-5.3-Flash through TaskForge's accounting proxy. Each individual review, including reference retrieval where applicable and optional JSON repair, has a $0.25 and 30-minute allowance. Their answer warning is injected at 75% ($0.1875 or 22.5 minutes), after the first response crossing a threshold. The existing separate tool cutoff remains at $0.15 of reported spend or 20 minutes elapsed; this cutoff injects its urgent instruction and removes model-callable tools, and the host blocks pending tool calls. Stage C restarts and Stage D retries are separate reviews with fresh allowances. Across GLM-backed agents, provider-reported usage stops subsequent model requests after the configured cost cap; one in-flight request can take spend over the cap. Stage D still receives its references from the exact sampled subcategory through MCP. The reference server serves the local catalog through MCP; the GitHub server is configured read-only. The checked-in `config/github-referencetask-mcp-servers.json` uses environment-variable placeholders for the catalog path and GitHub token; set those variables before running stages that need MCP.

Agent budgets, urgent tool cutoffs, and the warning fraction are described in `config/stage_agentlimits.yaml`. Per-response model output caps are in `config/stage_modeltokenlimits.yaml`. Update those files to change limits; the pipeline reads them at process startup.

Generate one idea, drawing a topic if one is not supplied:

```sh
python3 -m cli --stages B --mcp-config config/github-referencetask-mcp-servers.json --count 1 --output stage_b_runs
```

## Run Stages A-D

This runs the weighted draw, MCP idea generation, editor, and novelty judge in sequence. Each topic draw gets at most two ideas; if both are restarted or rejected, the workflow draws another topic up to `--max-topic-draws` (hard cap 2).

```sh
python3 -m cli --stages ABCD --mcp-config config/github-referencetask-mcp-servers.json --count 1 --output stage_abcd_runs
```

The helper script runs the same workflow:

```sh
./scripts/run-stages-abcd.sh
```

Stage B outputs include `idea.json`, provenance, MCP tool-call records, and repository research. The accepted idea and the C/D review records are saved in the A-D workflow directory. Stage C has a shared limit of up to 50 experience-card calls across review/restart attempts, in addition to its per-review spend and time caps. Stage F uses a GLM-5.3-Flash agent-runtime session at low reasoning effort with a 60-minute limit and $0.50 cap. Each individual Stage G reviewer uses a separate GLM-5.3-Flash session at low reasoning effort with a 30-minute limit and $0.25 cap. Stages F and G inject a warning into the next model input after the first output crossing 75% of either limit. Both stages expose `budget_status` and `time_remaining`; their reference and experience-card MCP tools remain available in their original stages.

## Run Stages E-G

Stages E-G start from an accepted idea. Stage E checks out the selected commit and writes a deterministic inventory with summaries of eligible tracked text files; it runs no repository commands, tests, or Docker. Stage F uses that inventory to write a structured specification, and Stage G reviews and revises it, up to three times. Invalid model JSON gets one repair request with the original prompt and validation error. If the third reviewer still requests changes, the latest revised spec proceeds to Stage H for implementation, with the review-limit outcome recorded in `status.json` and `stage-g/review.json`. A reviewer request for author clarification still stops the workflow.

For a standalone accepted idea, run with the same read-only task-reference MCP configuration used by idea generation:

```sh
python3 -m cli --stages EFG --idea path/to/accepted-idea.json --mcp-config config/github-referencetask-mcp-servers.json --output stage_efg_runs
```

Stage F also uses the reference MCP to inspect a small sample from the same broad category outside the exact subcategory, for style and scope calibration; any catalog difficulty metadata and inspected task IDs are recorded in `stage-f/provenance.json`. The output contains `stage-e/preflight.json`, `stage-e/repository-inventory.json` when a repository is selected, `stage-f/task-spec.json`, per-reviewer records under `stage-g/`, and the final revised spec. To run the complete A-G workflow:

```sh
python3 -m cli --stages ABCDEFG --mcp-config config/github-referencetask-mcp-servers.json --count 1 --output stage_abcdefg_runs
```

## Stage H — Task Package Generation

Stage H runs package authoring through the Claude Agent SDK, with `glm-5.3-flash` from Z.ai as the model provider. The SDK supplies the agent loop and MCP package tools; TaskForge's local accounting proxy forwards model requests to Z.ai and meters usage. This is not an Anthropic Claude-model route: set `GLM_API_KEY` or `ZAI_API_KEY` in `.env` or the shell. There is no direct GLM chat-completions implementation or Stage H provider-selection flag. Stage H requires Docker for package verification and bounded `code_exec`: authoring commands run in a network-disabled `python:3.12-slim` container with 2 GiB memory, 2 CPUs, 128 processes, and a 10-minute per-command limit. Package preflight validates the package contract without executing task code. Generation, validation-repair, and package-repair budgets, along with per-response token caps, are set in the stage limits YAML files. Stage H records prompts, tool calls, model outputs, token usage, and estimated cost in its run artifacts.

```sh
python3 -m pip install -e '.[stage-h]'
python3 -m cli \
  --stages H \
  --output stage_abcdefg_runs/<task-folder>
```

Stage H writes its Claude Agent SDK assistant/tool transcript to `agent-transcript.jsonl`, model outputs to `model-outputs.jsonl`, and usage/cost accounting to `provenance.json`. If a session ends without final response text, Stage H makes one continuation attempt within the same cost meter before failing and preserving partial files.

Stage H builds the package's pinned runtime image and runs its configured checks. If checks fail, a separate repair path may edit package files, after which verification runs again. A final `implementation_useable` status means the automated checks passed and the package can enter solver trials. Older runs may use `implementation_verified` for the same automated status. Neither status establishes benchmark validity. Each generated package contains its own runtime settings in `authoring/verification.json` and dependency pins in `authoring/image/requirements.in`; Stage H's prompt defines their format, and TaskForge validates and applies them. The grader command must inspect the prepared workspace and report results; it must not generate missing task outputs because grading runs with the workspace read-only.

For repository-backed tasks, Stage H clones the Stage E URL and pinned commit again on the host, then mounts the complete working tree at `/workspace/repository`; `.git` metadata is omitted. The source tree is capped at 200 MiB total and 50 MiB per file. Exceeding either source cap stops package creation. Generated package artifacts have separate limits of 100 MiB total and 16 MiB per file.

To generate packages through Stage H for one or more topics, run the A-G-H sequence:

```sh
python3 -m cli --stages ABCDEFGH --mcp-config config/github-referencetask-mcp-servers.json --count 1 --max-topic-draws 2 --output stage_abch_runs
```

The campaign writes `campaign-status.json` with each candidate's result. Only Stage H packages that pass final automated verification are counted.

## Stage I — Refinement Loop

Stage I requires Docker and `GLM_API_KEY` or `ZAI_API_KEY`. It runs three independent GLM-5.3-Flash solver trials concurrently, each in a fresh copy of the same solver workspace. Each trial has a one-hour wall-clock limit, no agent-turn limit, a `$1.00` GLM cap, and a 64,000-token output cap per GLM response. The configured model is GLM-5.3-Flash. Each solver, judge, and reviser receives a warning in its next model input after the first output crossing 75% of its cost or time allowance; these warnings do not remove tools. `code_exec` commands are limited to ten minutes, and `time_remaining` reports time against the same attempt deadline. If a trial has no accepted `finish` submission, Stage I grades a snapshot of the entire final workspace; a snapshot that passes the deterministic grader and every rubric item counts as solved for difficulty scoring.

The Stage H package grader remains authoritative for rubric scores. Stage I computes the full-rubric pass count and difficulty label deterministically: `hard` is 0/3, `moderate` is 1–2/3, and `easy` is 3/3. A GLM-5.3-Flash judge receives those results and all three trajectories, may run experiments in a writable disposable copy, and returns a verifiability decision with separate `grading_issues` and `task_issues` flags, evidence-backed findings, qualitative difficulty findings, and a revision brief. The judge explicitly analyzes the traces to explain successes, recoveries, failures, and observed difficulty; it can put supported hardening changes in the revision brief at any pass count. Difficulty labels, counts, and routing are owned by the pipeline, not the judge. A complete judge assessment must establish verifiability. Verifiable moderate or hard packages are accepted immediately. Moderate is 1–2/3 passes and hard is 0/3; zero passes alone do not establish a task or grading defect. Easy (3/3) packages are revised or replaced and remain eligible for fallback retention. Unverifiable packages and verifiable 3/3 packages go to a reviser; if a package is both unverifiable and easy, it addresses both in one revision. The reviser receives a clean editable package, the judge report, deterministic trial results, and read-only judge/trial evidence. Stage I waits 120 seconds before its initial package verification and runtime image build, including when Stage I is launched directly; it also waits 120 seconds between revised rounds. During Stage I verification, it waits another 120 seconds after creating the wheelhouse directory and before Docker downloads dependencies. Stage I allows four solver/judge rounds and up to three revisions; after the limit it retains the hardest verifiable version, even if easy, or discards the task if no version is verifiable. Latest versions win ties.

Z.ai requests retry HTTP 429 responses carrying transient provider codes `1302` (request rate limit) or `1305` (temporary overload). They use five retries after the first request, with delays of 10, 30, 60, 300, and 600 seconds; a longer provider `Retry-After` value takes precedence. The accounting proxy retries upstream HTTP 500, 502, 503, and 504 responses and Z.ai error code `1234` on the same schedule. For a completed successful response with unavailable usage, TaskForge assumes `$0.005` cost and pauses the agent timer for five minutes before sending another model request. This missing-usage recovery does not apply to lost responses: the proxy replays the same request after 10/30/60/300/600-second waits, without adding the assumed cost or pausing the timer. Transient proxy transport failures use the same retry schedule. Malformed model requests are discarded and the agent is restarted with a fresh request. Malformed-request restarts, lost-response replays, and transient transport recoveries share a limit of five events per agent. Balance, quota, credential, malformed upstream request, and unknown-code errors are returned immediately. Stages C/D disable SDK retries so there is only one retry layer. Exhausted upstream/proxy retries are recorded as infrastructure failures, not solver misses. Per judge round, the GLM cap is `$0.75` with a 45-minute limit; per revision it is `$1.00` with no overall wall-clock limit. Across the maximum four rounds, the configured GLM spend ceiling is `$18.00`: `$12.00` for solver trials, `$3.00` for judging, and `$3.00` for revision. Actual usage, API retry events, all traces, scores, judge reports, snapshots, diffs, and the selected package are saved with `report.json`.

```sh
python3 -m pip install -e '.[stage-i]'
python3 -m cli --stages I --output path/to/task-folder
```

Optionally pass `--lineage-memory path/to/lineage-memory.json` to use a shared lineage file. Stage I stores package verification reports, three solver traces and deliverables per round, per-trial scores, judge/reviser artifacts, snapshots, diffs, and a top-level `report.json`.

## Stage J — Experience Card Creation

Stage J is a separate, optional command that distills a completed Stage I run into one evidence-grounded experience card. It writes its own report under `stage-j/` and appends a validated card to the shared memory file. A card-generation failure does not change the Stage I disposition.

```sh
python3 -m pip install -e '.[stage-j]'
python3 -m cli --stages J --output path/to/task-folder
```

## Run a batch end-to-end with live progress

`--complete` runs every stage registered at invocation time. `--count N` repeats that sequence for N candidates, each with a fresh topic draw. A failed candidate is recorded in its own `run.json` and the batch proceeds when the failure appears candidate-specific. Clear Docker, MCP, or provider credential/billing failures stop the batch; two consecutive failures in the same infrastructure category at the same stage also stop it. Any batch with failures exits unsuccessfully and writes `campaign.json` with the candidate failures and stop reason. Each candidate has a `Category_Subcategory[_N]/` folder under the output directory, containing that task’s run record, progress files, and stage artifacts. A verified Stage H package is stored under that task folder at `stage-h/task-package/`. The current registry includes Stage J experience-card creation after Stage I reaches a terminal disposition.

Before starting a `--complete` campaign, TaskForge runs an infrastructure preflight and saves `preflight.json` in the output directory. It checks that Docker is installed and its Linux daemon is reachable, reports Docker storage use, requires at least 5 GiB free on both the output filesystem and the Docker container filesystem, pulls and inspects the configured GitHub MCP image and a Python 3.12 image for platform compatibility, downloads a representative wheel from PyPI through Docker bridge networking, checks that the GLM and GitHub credentials are configured, and starts both MCP servers to verify their required tools. A failed check stops the campaign before Stage A. Stage H still checks the exact Python base image and task-specific dependency pins later, because those are generated during Stage H and are not known during the upfront preflight.

```sh
set -a && source .env && set +a && out="full_run_$(date +%Y%m%d_%H%M%S)" && .venv/bin/python -u -m cli --complete --mcp-config config/github-referencetask-mcp-servers.json --count 5 --output "$out"
```

Stage E requires Git and network access only to clone a selected pinned repository; it does not require Docker or baseline configuration. Use `--hide-artifacts` to print progress and saved paths without printing idea/spec contents.

### Run overnight from any directory on macOS

Install TaskForge with the dependencies for Stages B, H, I, and J, then make the environment's `bin` directory available in your shell's `PATH`:

```sh
cd "$HOME/Developer/terminal_task_factory"
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[stage-b,stage-h,stage-i,stage-j]'
export PATH="$(pwd)/.venv/bin:$PATH"
```

To make the command available in future Terminal sessions, add that `export PATH=...` line with the repository's absolute path to `~/.zshrc`, then open a new shell. `taskforge-overnight` loads credentials from the repository `.env` without printing them, resolves the Stage B configuration relative to the repository, and saves output under the repository by default. From any directory, run:

```sh
taskforge-overnight --count 1
```

To run tasks from any directory with one candidate slot per requested task, use the installed overnight command. It defaults to one task; pass `--count N` to choose another number:

```sh
taskforge-overnight --count 2
```

It runs N full A-G-H-I-J sequences, each with a fresh Stage A topic draw, loads `.env`, keeps the Mac awake with `caffeinate`, chooses a fresh output folder, and writes per-stage time and cost to `taskforge-run-tracker.xlsx`.

The command wraps the full A-G-H-I-J campaign in macOS `caffeinate -dimsu`. It runs experience-card creation as its own final stage and stores validated cards in `memory/experience_cards.jsonl`. Keep the Mac plugged in and the lid open; `caffeinate` prevents sleep while the campaign process runs. Its files are reported live in the terminal and are also indexed by `results.csv`, `progress.jsonl`, and `campaign-status.json` in the printed output directory. The command also records stage duration and estimated cost in `taskforge-run-tracker.xlsx`. The default output name uses a timestamp and automatically adds a numeric suffix if that path already exists. Stop the run with Ctrl-C.

Defaults are one full A-G-H-I-J run. `--count N` repeats the run N times; `--output PATH` chooses a run directory (relative paths are rooted in the project, and an existing path is rejected); and `--hide-artifacts` suppresses idea/spec contents in terminal output. The legacy `--baseline-config` argument is accepted but ignored. The command exits with the full campaign's status code.

## Experience cards

Stage J produces one evidence-grounded experience card from a completed Stage I run for the shared task-design memory. Authoring models can retrieve semantically relevant or random individual lessons across topics. Stage J, judge roles, and solvers cannot retrieve previous lessons. Only TaskForge appends validated cards. See [experience-card design and access](docs/experience-cards.md) for the card contents, storage path, cost cap, and access rules. Override the default `memory/experience_cards.jsonl` with `--experience-memory PATH`.

## Run time and cost workbook

TaskForge appends stage execution records to `taskforge-run-tracker.xlsx` in the project directory. `Task Summary` shows one row per tracked task, completion status, total minutes and cost, and time and cost for Stages A-J. `Stage Runs` is the append-only execution history; its `Task Folder Path` column links to the task folder. Resumed commands use the same path and tracker row. Stage I tracks solver trials, judge rounds, and revisions; Stage J tracks experience-card creation. A task is marked completed when Stages A-J have reached a terminal outcome.

Use `--tracker-workbook PATH` to point runs at a different copy of the workbook. Model costs are recorded from GLM-5.3-Flash usage and TaskForge's GLM accounting. The workbook requires the `openpyxl` dependency installed with TaskForge.

## Limits

This is an early benchmark-generation and evaluation prototype, not a validated benchmark suite. Stages I and J now work correctly, and the current development focus is increasing the difficulty of the benchmark questions. Stage H has produced both verified packages and explicitly unverified outputs. Reviewer agreement and automated passes do not independently establish domain correctness, novelty, difficulty, identifiability, or resistance to shortcuts; those require further human and empirical evaluation.

### Local difficulty operators

The bundled `infra/operator_catalog.json` provides 10 shared operators,
six shared evolution operators, and three domain operators for each of Software, Science, ML, Operations, Hardware,
and Media. The host binds the category selected in Stage A. The tools
`list_operators()` and `get_operator(name)` return summaries and full operator
definitions respectively. The latter accepts the listed ID or display name.

Stages B, F, G, and H and the Stage I judge and reviser receive these tools.
Stage I solvers and agents in C, D, and J do not. Categories absent from the
catalog receive no operator tools. Retrieval runs in the application process
and uses the existing agent SDK tool registration where required. No separate
MCP service is started for operator retrieval.
