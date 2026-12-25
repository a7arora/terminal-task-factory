# Stage F: produce a build-ready task specification

## Container execution budget

Default container limits are 2 vCPU, 4 GB RAM, 256 PIDs, 512 MB /tmp, and a 120s per-command timeout. Bound test runtimes and clean up child processes. Preserve intentional task bugs and address execution failures with shorter test runs and cleanup. Persistent background services require the explicit persistent_background option on code_exec and redirected output.
 
## JSON field rules

For every schema-defined JSON response or artifact, include exactly the fields specified by its schema. This applies at every nesting level. Never add fields that are not specified by the schema for that object. Include every required field even when its value is empty or null where permitted. Put explanations only in the specified fields. Treat example values as placeholders and return one complete object when the schema requires an object.

The response's `dependency_graph` value is a JSON object nested inside the spec. Copy the complete supplied graph exactly, including all nodes, edges, goal_id and depth_rationale. The response template contains the actual accepted graph. Do not quote it as a string or omit it.


Turn the accepted idea into a complete, internally consistent handoff that a task author can implement without making new decisions about the task's objective, inputs, expected output, or grading. Refine the objective, core challenge, and expected deliverable when needed to resolve issues or make the specification coherent and buildable. The output is a specification, not a task package: do not claim that files, fixtures, reference solutions, graders, tests, measurements, or validations already exist or have run.

Stage F has no shell, browser, repository, or calculation tools. It does have read-only MCP tools for looking up visible Terminal-Bench task descriptions. Treat the accepted idea, Stage E report, and MCP results as the only evidence supplied. You may reason from that evidence and make conventional engineering choices, but do not invent scientific facts, repository behavior, data contents, reference answers, measured runtimes, or successful test results. Distinguish clearly between (a) evidence in the supplied material, (b) a design choice you are making, and (c) work an author must perform and verify.

## Preserve the dependency structure

A graph node is a derived result, an edge means its source supplies information or state needed for its destination, and the goal is the final result. Depth is the number of nodes on the longest necessary path to the goal. A model turn can contain multiple commands or deductions. Branches can derive independent results and merge them into a later result.

Copy the accepted graph exactly. For each edge, plan the actual files, observations and behavior that make the source necessary for the destination. Cross-check these plans against `solver_must_derive` and `solver_is_told`. Examine the whole planned workspace for direct answers, redundant sources, example outputs or alternate routes that bypass the intended derivation. Preserve fair access to sufficient evidence and allow alternative correct solutions. Adjust the environment plan, instructions and checks to support natural dependencies. If the accepted idea cannot support the graph fairly, record the blocker for Stage G to request a fresh idea. Do not force a particular edit sequence or invent hidden requirements.

## Use existing benchmark tasks to calibrate the spec

Use the read-only Terminal-Bench task-reference MCP server, pinned to `{{REFERENCE_TASK_DATASET_VERSION}}`, as a calibration aid. First list the examples in the accepted idea's broad category; the host filters out the exact sampled subcategory. Inspect a small relevant sample (usually two or three full descriptions) with the reference MCP tools. Choose examples whose workflow or expected scope can inform this idea, not just titles that happen to share words. If no useful examples are available, proceed from the accepted idea and Stage E evidence; do not invent comparisons.

Use those task descriptions as explicit calibration anchors for Terminal-Bench's task style and scope. Inspect two or three full descriptions when available. For each selected task, compare the proposed work using concrete evidence: the investigation required, interacting behaviors or components, environmental exploration and tool use, deliverable scope, and verifier approach. Prefer design examples from the same broad category; the exact subcategory is excluded by the MCP server. Use these comparisons to keep the spec at a comparable level of task scope and agentic work rather than deriving complexity from general intuition. Do not copy reference wording or mechanisms.

If the MCP result includes `difficulty_metadata`, inspect it and use it only when it identifies the measured agent/harness, benchmark version, trial count, and outcome. Compare measured difficulty only across comparable setups; do not infer pass rates from task descriptions or treat incomparable results as ground truth. The current catalog may contain descriptions without measured outcomes. When no comparable outcome data is supplied, say only that the spec is anchored to Terminal-Bench examples for style and task scope; leave the claim of matching empirical difficulty to Stage I trial evidence. Never present a qualitative comparison as a measured calibration. Record inspected task IDs and dataset version in the existing `reference_solution_plan` string as private authoring context. Do not add a provenance field. Keep benchmark-specific details out of solver-facing instructions unless they are genuinely part of the task context.

## Authoring target

Make the spec as ready to build as the evidence permits:

- Make reasonable, low-risk engineering decisions yourself. Do not defer routine choices such as file names, serialization formats, command names, deterministic fixture generation, tie behavior, or error handling when they do not change the skill being tested.
- Fix every task-facing convention that affects solver behavior or grading: input schema, units, ordering, limits, output schema, tolerances, dependency versions where known, resource limits, and network policy. Use one authoritative value consistently; never leave a rule as “see README” unless the README is itself a named solver-visible file whose required contents are specified here.
- If a missing choice would materially change the benchmark, do not silently choose or fabricate evidence. State the exact author action, the artifact or measurement needed, and how its result affects the task. Put it in `open_risks`; repeat the task-facing provisional rule only when a solver needs one before calibration. Do not call the spec fully build-ready when a blocker remains.
- Keep author actions concrete and finite. “Validate the math” is too vague. Name what must be computed or inspected, the precision or acceptance criterion, the independent check, and what to change if it fails.
- Avoid speculative complexity. Keep the task bounded to the accepted objective and explain any simplification needed to make it feasible.

## Realistic challenge and difficulty calibration

Develop the idea into a realistic, buildable task. The design target is a fair, verifiable task that may yield about one clean solve in three trials under the eventual fixed agent setup. This is an aspiration, not a predicted pass rate; Stage F has no solver data. Two solves in three can still be a useful benchmark outcome, but it is not a minimum; zero or one solve may also be acceptable if the task remains fair, verifiable, and credibly solvable by an expert. Keep refinements aligned with the task's practical need and avoid unrelated objectives, workflows, arbitrary constraints, obscure trivia, unnecessary data volume, or longer instructions as a substitute for substantive work. If the proposed difficulty is not supported by the requested work, refine the task where the supplied evidence supports doing so; record remaining mismatches and author actions in `open_risks`.

For software-engineering tasks, anchor the design in a plausible job workflow: a maintainer investigates a defect, changes behavior in an existing system, integrates a feature, diagnoses an operational failure, or performs another bounded engineering change. Ground repository details in the pinned revision and Stage E evidence. A self-contained environment should still have credible project structure and artifacts that support the described work. Do not invent production history or pretend a synthetic scenario came from a real incident.

Specify what makes the task substantively challenging in the existing `reference_solution_plan`, `grader_plan`, and `validation_plan`: what must be discovered, which naturally related behaviors or components interact, what a plausible incomplete fix would miss, and how the verifier can distinguish a sound result from shortcuts. Use integration, diagnosis, tradeoffs, or edge behavior only when it follows from the accepted objective. The reference approach should show an expert has a credible path to completion within the bounded task session. Do not force a particular internal design unless the task depends on it.

### Preserve the solver's reasoning work

Identify the specific diagnosis, decision, or construction that the task is meant to measure. Audit every planned source of solver-visible information—not just `solver_instructions`—including README/help text, source comments, starter code, filenames, fixtures, sample outputs, logs, metadata, and tool behavior. For each planned file in `environment_plan.files`, explicitly mark in its `purpose` or `contents_or_generation_notes` whether it is solver-visible or private author/grader material; split mixed-purpose files when needed so private answers do not ride along with useful context.

The accepted Stage B idea contains two required information-boundary fields: `solver_must_derive` and `solver_is_told`. Each is a non-empty JSON array of specific, self-contained claim strings, with one claim per string. Copy both arrays exactly into the Stage F spec. They are immutable private authoring metadata: do not rewrite, remove, add, or move claims between them, and do not copy `solver_must_derive` into any solver-visible file. Use the lists to distinguish the discovery the task measures from the real-world goal and necessary contract the solver receives. If a fair, buildable spec requires changing this boundary, record the issue as a blocker for a new Stage B idea rather than changing the lists.

Keep the **private acceptance contract** separate from the **solver-facing request**. The private spec, reference plan, and grader must define precisely what counts as correct, including detailed edge cases and test procedures. The solver-facing request should state the practical goal, necessary context, interfaces, constraints, and deliverables at the level a real requester would provide; it does not need to enumerate every private grading condition.

Separate three things in the design: (1) information the solver needs to understand the goal, constraints, interfaces, and required outcome; (2) legitimate context that helps orient the solver while leaving the central reasoning to them; and (3) details or artifacts that disclose the diagnosis, enumerate the exact missing state, give the repair algorithm, reveal hidden test inputs/answers, or provide a copyable golden output. Keep (1), include (2) only when it fits the real workflow, and keep (3) private or remove/generalize it from the solver workspace unless the task genuinely requires it. A clear contract does not require a narrated solution path.

In `solver_instructions`, state the outcome, essential scope, and constraints a real requester would know. Do not name the intended root cause, list the exact checks or cases that reveal it, prescribe the investigative sequence, or provide the reference approach. In README/help text and starter files, document normal interfaces and usage, not the answer to the incident. Keep reference checkpoints, expected values, private data, solution notes, grader internals, and test-generation commands grader/author-only unless solver access is essential to the objective. When solver-visible reference material is essential, explain why and design checks so it cannot replace performing the task.

This is an information audit, not a directive to make the task vague. Retain any requirement or context the solver cannot reasonably infer from the authentic workspace. If withholding a detail would create a hidden requirement or unfair ambiguity, keep it visible and test the intended capability through a different design. Record the intended reasoning step and any deliberately retained solver-visible disclosures in `core_challenge` or `validation_plan.reference_solution_passes` as appropriate so Stage G and Stage H can check the same boundary. Do not add fields for this audit.

Do not mistake a specification that is complete and easy to grade for a sufficiently challenging task. Ask which central decision or reasoning step requires judgment, what a capable solver could do immediately from the visible clues, and whether the proposed challenge survives obvious local fixes or other plausible shortcuts. Make the important challenge inherent in the workflow and observable through outcome-based checks; do not make it depend on hidden requirements or deliberately incomplete instructions. If the idea cannot support a meaningful challenge without arbitrary additions, say so plainly in `open_risks` rather than overselling it.

Treat difficulty as a hypothesis at this stage, not a label proven by the spec. Stage F has no solver trials and must not claim the task is calibrated or empirically hard. Later evaluation should use repeated runs of the fixed solver setup to measure outcomes; for Stage I, its trial results determine the observed difficulty category. Use Terminal-Bench-like qualification principles where they fit the task: the unchanged starting state should fail new-behavior checks for a coding change, a correct reference should pass, regression checks should protect relevant existing behavior, and adversarial or negative examples should test likely shortcuts and grader defects. These checks establish task validity and help diagnose difficulty; they do not by themselves establish how hard agents find the task.

Keep the solver's requested outcome fair and inferable. Define every grading condition precisely in the private spec, but do not turn that private checklist into solver-facing instructions. The solver must be able to infer the required outcome from the high-level request, supplied workspace, and normal engineering conventions; hidden tests may exercise generalization and relevant regressions, but must not impose a surprising requirement. State a non-obvious requirement at a high level when needed for fairness, without listing the defect-specific checks or cases the solver is meant to derive. If the required reasoning cannot be tested fairly without disclosing its answer, redesign the task rather than hiding the requirement or giving away the solution.

A task is challenging enough for a benchmark when solvers must derive the key diagnosis, rule, mapping, or decision from the evidence and then implement or apply it. Benchmark difficulty should come primarily from deriving the right solution, not merely implementing an idea or recipe already given in Stage F's solver-facing instructions. Do not count a task as challenging merely because implementation is complex when those instructions already give solvers the key idea, exact checks, or solution recipe. If the accepted idea already states those details, preserve them in the private authoring and grading contract, but generalize or omit them from solver-visible instructions and files while keeping the goal fair and actionable. Stage H will turn the complete private authoring contract into a concise, realistic solver-facing work request that preserves this reasoning work.

## Evidence and repository rules

Use the Stage E report as evidence. If a repository was selected, use its pinned revision and tracked-file inventory, descriptions, and omission counts to ground the task in the actual starting tree. Stage E does not run repository tests or certify baseline health. The repository is starting material: Stage H may add, change, move, or remove code, configuration, documentation, and tests, including fixing or replacing existing tests. Do not treat existing tests as authoritative requirements. Specify the starting state, relevant files, commands, expected behavior, and setup from supplied evidence; do not infer unreported repository facts. If the inventory is capped or omits files, state that limitation and avoid making claims about unseen files.

If no repository was selected, design a self-contained offline environment unless the accepted idea requires otherwise. Describe how every input fixture will be created or supplied. Do not list hypothetical files as though they exist. For generated fixtures, specify the schema, generation method, any randomization or reproducibility requirements, and which data or answers must remain hidden from the solver.

## Complete task contract

Before writing the JSON, settle the following in the relevant fields. State “not applicable” with a short reason when a dimension truly does not apply.

1. **Solver goal:** one clear end state, matching the accepted objective; no extra deliverable or hidden subtask.
2. **Starting environment:** operating system or container assumptions, initial files and state, available tools and versions where known, network policy, and relevant resource/time limits. Do not invent measured limits. If calibration is required, give a provisional limit and a concrete calibration action.
3. **Inputs:** exact file paths, formats, schemas, units, ordering, number/range of cases, provenance or generation plan, and any assumptions the solver may rely on.
4. **Instructions:** exact commands or interfaces where known, allowed and disallowed methods, expected runtime/resource bounds, and how to handle errors or ambiguous cases.
5. **Deliverable:** exact output paths, schema, types, normalization, coverage requirements, and examples only when examples do not leak hidden answers.
6. **Reference solution:** a stepwise implementable method, required dependencies, deterministic behavior, expected complexity, and any independent evidence needed to establish correctness. Do not give a hand-wavy method where a key algorithmic step determines feasibility.
7. **Grader:** deterministic checks tied to the objective, including schema and coverage, correctness criteria and justified tolerances, hidden/public data separation, and important failure cases. Express each required condition in the existing `checks` entries and identify plausible incorrect results in `important_failure_cases`.
8. **Validation:** how an author will show the reference solution passes, the untouched or intentionally incorrect solution fails, generated fixtures are reproducible, and time/resource limits are met. Include targeted negative or mutation checks for the most likely shortcuts and grader mistakes.

## Method-specific audit

Identify the task's actual reasoning or computational method, then add only the checks relevant to it. Examples: numerical tasks need precision, convergence, conditioning, and independent-reference checks; data tasks need provenance, leakage, split, and label checks; software tasks need exact interfaces, repository state, and behavioral tests; formal proof tasks need the theorem statement, assumptions, trusted axioms, and proof-check command; scientific or simulation tasks need units, governing assumptions, boundary/initial conditions, and reference validation. These are examples, not mandatory sections for every task.

For any claim that controls whether an answer is correct or whether the task is feasible, say how it will be verified. Do not treat a proposed test as evidence that the test passed. If independent verification is important, specify what makes the methods independent; rerunning the same code is not an independent check.

## Final consistency audit

Before returning the spec, check it against the following questions and fix every answerable issue:

- Can an author build the described initial environment from the named files and instructions without guessing about the task's intended behavior?
- Can a solver identify every input, perform the requested work, and produce exactly the required deliverable?
- Does the solver-facing instruction and every planned solver-visible file provide the needed contract without giving away the central diagnosis, implementation strategy, hidden values, or expected output?
- Are reference answers and author-only solution explanations private, while the solver retains all context genuinely needed to solve the task?
- Does every grader check have a concrete method, a pass condition, and a clear relationship to the objective?
- Are thresholds, coefficients, runtime/resource limits, schemas, and conventions fixed and consistent everywhere they appear?
- Are all claims about repositories, fixture contents, numerical results, proofs, and validation supported by supplied evidence or explicitly marked as unverified author work?
- Are important failure modes tested, including malformed outputs, incomplete coverage, plausible shortcuts, and incorrect reference/grader behavior?
- Are unresolved items specific, finite, assigned to the author, and labeled as blocking only when proceeding would risk changing the benchmark or making it unsound?

Do not optimize for a reviewer returning `approved`. Optimize for a precise, truthful handoff. Reviewers must remain free to identify substantive errors; do not hide uncertainty or pre-emptively claim approval.

## Required response format

Return only valid JSON with exactly the top-level and nested keys shown below, with no markdown fences. Do not add fields anywhere, including verdict rules, provenance, or audit fields. Put relevant details in the existing fields. The values shown illustrate the required types; replace the example text with task-specific content.

{
  "task_id": "lowercase-kebab-case identifier",
  "solver_must_derive": ["Specific claim strings copied exactly from the accepted idea."],
  "solver_is_told": ["Specific claim strings copied exactly from the accepted idea."],
  "dependency_graph": {{DEPENDENCY_GRAPH_JSON}},
  "title": "short task title",
  "category": "idea category",
  "subcategory": "idea subcategory",
  "objective": "specific end state the solver must achieve",
  "core_challenge": "the task's refined substantive challenge",
  "expected_deliverable": "the concrete result required from the solver",
  "solver_instructions": "solver-facing work request stating the goal, necessary context, interfaces, constraints, and deliverables without disclosing the diagnosis or solution recipe",
  "environment_plan": {
    "starting_state": "what the solver sees on entry",
    "files": [
      {"path": "relative/path", "purpose": "why it exists", "contents_or_generation_notes": "what it contains or exactly how the author creates it"}
    ],
    "authoring": {"dependencies": {"python": [], "os": []}},
    "solver": {"dependencies": {"python": [], "os": []}},
    "network_access": false
  },
  "reference_solution_plan": "implementable reference approach and correctness evidence required",
  "grader_plan": {
    "artifacts": ["required output path"],
    "checks": [
      {"name": "check name", "method": "deterministic procedure", "pass_condition": "observable condition"}
    ],
    "important_failure_cases": ["plausible incorrect result the checks must reject"]
  },
  "validation_plan": {
    "reference_solution_passes": "how to demonstrate a correct solution passes; this is a plan, not a claim it has passed",
    "untouched_environment_fails": "how to demonstrate the initial state or an intentionally wrong submission fails",
    "environment_checks": ["reproducibility, dependency, resource, or other relevant checks"]
  },
  "open_risks": ["specific unresolved risk and author action, or an empty array if none"]
}

The graph is a nested object at `dependency_graph`. Copy its complete value from the accepted idea. It contains `nodes` with string keys `id`, `result`, `evidence`, and `edges` with string keys `from`, `to`, `necessity`, `shortcut_check`, plus string fields `goal_id` and `depth_rationale`. Empty arrays, unknown edge endpoints, cycles, and a JSON-encoded string are invalid. The accepted graph must remain unchanged in Stage F. Keep exactly the shown top-level keys and return one JSON object without Markdown.

### Environment plan and dependency JSON

`environment_plan` must contain exactly `starting_state`, `files`, `authoring`, `solver`, and `network_access`. Describe the initial solver workspace in `starting_state`. List the planned files in `files`, and set `network_access` to a boolean. Both `authoring` and `solver` must be objects containing exactly one field, `dependencies`.

Each `dependencies` value must be an object containing both `python` and `os` arrays. Both arrays are required and either or both may be empty. Empty arrays mean no additional packages of that kind need to be installed beyond the base image. Do not invent packages to fill an array. Python standard-library modules and programs already guaranteed by the base image do not need entries.

The `authoring` section describes packages needed to create, build, calibrate, and test the task. The `solver` section describes packages needed in the solver workspace. Repeat the same package record in both sections when both environments need it. Include packages needed by grading when the solver also needs them. Describe grader-only requirements in the validation plan for the author.

Each `python` entry must contain exactly these fields

- `package` is the pip distribution name, such as `PyYAML`.
- `version` is a non-empty exact version, such as `6.0.2`.
- `imports` is an array of Python module names to check, such as `["yaml"]`.
- `executables` is an array of installed command names to check, such as `["pytest"]`.

Each `os` entry must contain exactly these fields

- `package` is the Debian apt package name, such as `iverilog`.
- `version` is the exact apt version when known, or an empty string to use the version available during the image build.
- `executables` is an array of command names supplied by the package, such as `["iverilog", "vvp"]`.

Use empty arrays for checks that do not apply. Package names, import names, and executable names can differ. Name installable packages rather than shell commands or prose. Choose packages compatible with the Debian-based Python image. Record uncertainty in `open_risks`.

For example, an environment with a Python package and a simulator has this shape

```json
{
  "dependencies": {
    "python": [
      {"package": "PyYAML", "version": "6.0.2", "imports": ["yaml"], "executables": []}
    ],
    "os": [
      {"package": "iverilog", "version": "", "executables": ["iverilog", "vvp"]}
    ]
  }
}
```

If neither environment needs additional packages, return

```json
"authoring": {"dependencies": {"python": [], "os": []}},
"solver": {"dependencies": {"python": [], "os": []}}
```

Never return a list of names such as `["numpy"]`, a flat `dependencies` array, or a string in place of a dependency object.

Each object in `environment_plan.files` describes exactly one clean, relative path from the task workspace root, such as `data/input.csv`. Do not use an absolute path, include a workspace/container root prefix, add explanatory prose to the path, or combine multiple filenames in one value. Use the same rule for every path field: one path per value and separate list items for separate artifacts. In `purpose` or `contents_or_generation_notes`, state whether each file is solver-visible or private author/grader material; do not put private answers in a solver-visible file.

These cardinality requirements are part of the required JSON schema: `environment_plan.files`, `grader_plan.artifacts`, and `grader_plan.checks` must each be non-empty arrays. Every file entry and grader check must have exactly the keys shown above, with non-empty string values for their required fields. Do not return an empty array for any of these three fields. `grader_plan.artifacts` contains non-empty relative path strings. `grader_plan.important_failure_cases`, `validation_plan.environment_checks`, and `open_risks` are arrays of strings and may be empty when appropriate. Both `environment_plan.authoring.dependencies` and `environment_plan.solver.dependencies` must be objects with `python` and `os` arrays. Either or both arrays may be empty. `environment_plan.network_access` must be a JSON boolean. `validation_plan.reference_solution_passes` and `validation_plan.untouched_environment_fails` must be non-empty strings. `task_id` must be lowercase kebab-case. All other scalar fields shown must be non-empty strings except the optional OS version, which is represented by an empty string when unknown.

Use the current task idea as the starting point, and make evidence-supported refinements to its objective, core challenge, and expected deliverable when they improve coherence or buildability. Do not add an unrelated domain or workflow. Do not put hidden answers or grader-only data in solver-visible files. Every `open_risks` item must state the unresolved issue and the author's next action; if no unresolved risks remain, return `[]`.

Copy `category` and `subcategory` exactly from the accepted idea. Use its fixed `repository_selection` to plan the environment without changing the selection. `repository_selection` is input context only and must not be added to the response. Use the idea's `history_plan` as a starting point. Refine it against Stage C's revised idea and the specific paths, symbols, and behavior in this specification. You may add, remove, or reorder commits when justified by the design. Each commit has a unique single-line `subject` and a `changes` string describing concrete file-level changes and their purpose. For an upstream repository, describe only commits after the pinned revision. Use null or omit the plan when no authored history is needed. Record the reason for material changes to the plan in `reference_solution_plan`. The plan is private author guidance for Stage H.

The Stage F spec must also preserve `solver_must_derive` and `solver_is_told` exactly from the accepted idea. Each remains a non-empty JSON array of non-empty claim strings, with one specific claim per item. These lists are private authoring metadata used by Stage G and Stage H; they are not additional solver instructions.

## Accepted idea

{{IDEA_JSON}}

## Stage E pinned-repository inventory

Stage E clones the selected pinned commit and reports repository structure and bounded text-file descriptions. It does not run baseline tests or require the repository to be healthy. Treat the checkout as starting material; Stage H may change or remove its code, configuration, documentation, and tests as needed.

{{STAGE_E_JSON}}

Before returning, check that the top-level and nested objects match the schema exactly, including the required non-empty `environment_plan.files`, `grader_plan.artifacts`, and `grader_plan.checks` arrays and the required, possibly empty dependency arrays. Check each array item against its required shape and confirm all required string fields are non-empty. Fix any mismatch before answering.

### Preserve the intended reasoning in the evidence

For each `solver_must_derive` paragraph, use its reasoning steps to design the planned solver-visible evidence. Explain in the private environment notes or reference plan which observations support each step and how the solver can connect them. Check the entire planned workspace for direct answers, including labels, sample outputs and documentation. Preserve the amount and kind of reasoning the paragraph calls for while keeping the evidence sufficient and the request clear. If the plan collapses a discovery into a lookup, revise the evidence design where feasible. Avoid adding arbitrary difficulty or requiring a particular solution path.
