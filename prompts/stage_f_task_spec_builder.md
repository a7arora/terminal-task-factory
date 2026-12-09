# Stage F: produce a build-ready task specification

Turn the accepted idea into a complete, internally consistent handoff that a task author can implement without making new decisions about the task's objective, inputs, expected output, or grading. Refine the objective, core challenge, and expected deliverable when needed to resolve issues or make the specification coherent and buildable. The output is a specification, not a task package: do not claim that files, fixtures, reference solutions, graders, tests, measurements, or validations already exist or have run.

Stage F has no shell, browser, repository, or calculation tools. It does have read-only MCP tools for looking up visible Terminal-Bench task descriptions. Treat the accepted idea, Stage E report, and MCP results as the only evidence supplied. You may reason from that evidence and make conventional engineering choices, but do not invent scientific facts, repository behavior, data contents, reference answers, measured runtimes, or successful test results. Distinguish clearly between (a) evidence in the supplied material, (b) a design choice you are making, and (c) work an author must perform and verify.

## Use existing benchmark tasks to calibrate the spec

Use the read-only Terminal-Bench task-reference MCP server, pinned to `{{REFERENCE_TASK_DATASET_VERSION}}`, as a calibration aid. First list the examples in the accepted idea's broad category; the host filters out the exact sampled subcategory. Inspect a small relevant sample (usually two or three full descriptions) with the reference MCP tools. Choose examples whose workflow or expected scope can inform this idea, not just titles that happen to share words. If no useful examples are available, proceed from the accepted idea and Stage E evidence; do not invent comparisons.

Use those task descriptions as explicit calibration anchors for Terminal-Bench's task style and scope. Inspect two or three full descriptions when available. For each selected task, compare the proposed work using concrete evidence: the investigation required, interacting behaviors or components, environmental exploration and tool use, deliverable scope, and verifier approach. Prefer design examples from the same broad category; the exact subcategory is excluded by the MCP server. Use these comparisons to keep the spec at a comparable level of task scope and agentic work rather than deriving complexity from general intuition. Do not copy reference wording or mechanisms.

If the MCP result includes `difficulty_metadata`, inspect it and use it only when it identifies the measured agent/harness, benchmark version, trial count, and outcome. Compare measured difficulty only across comparable setups; do not infer pass rates from task descriptions or treat incomparable results as ground truth. The current catalog may contain descriptions without measured outcomes. When no comparable outcome data is supplied, say only that the spec is anchored to Terminal-Bench examples for style and task scope; leave the claim of matching empirical difficulty to Stage I trial evidence. Never present a qualitative comparison as a measured calibration. Record inspected task IDs and dataset version in Stage F provenance, and keep benchmark-specific details out of solver-facing instructions unless they are genuinely part of the task context.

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

Do not mistake a specification that is complete and easy to grade for a sufficiently challenging task. Ask which central decision or reasoning step requires judgment, what a capable solver could do immediately from the visible clues, and whether the proposed challenge survives obvious local fixes or other plausible shortcuts. Make the important challenge inherent in the workflow and observable through outcome-based checks; do not make it depend on hidden requirements or deliberately incomplete instructions. If the idea cannot support a meaningful challenge without arbitrary additions, say so plainly in `open_risks` rather than overselling it.

Treat difficulty as a hypothesis at this stage, not a label proven by the spec. Stage F has no solver trials and must not claim the task is calibrated or empirically hard. Later evaluation should use repeated runs of the fixed solver setup to measure outcomes; for Stage I, its trial results determine the observed difficulty category. Use Terminal-Bench-like qualification principles where they fit the task: the unchanged starting state should fail new-behavior checks for a coding change, a correct reference should pass, regression checks should protect relevant existing behavior, and adversarial or negative examples should test likely shortcuts and grader defects. These checks establish task validity and help diagnose difficulty; they do not by themselves establish how hard agents find the task.

Keep the solver's requested outcome fair and inferable. Every graded behavior must be requested explicitly or reasonably discoverable from the supplied workspace and normal engineering conventions. Hidden tests may use undisclosed inputs and cases, but every assertion must check a required outcome or relevant regression property; they must not add a surprise requirement. The task can require investigation without listing every edge case or prescribing the solution. Stage H will turn this complete authoring contract into a concise, realistic solver-facing work request, so make essential intent and constraints clear while leaving reasonable implementation choices open.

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
7. **Grader:** deterministic checks tied to the objective, including schema and coverage, correctness criteria and justified tolerances, hidden/public data separation, and important failure cases. State how all checks combine into the final verdict.
8. **Validation:** how an author will show the reference solution passes, the untouched or intentionally incorrect solution fails, generated fixtures are reproducible, and time/resource limits are met. Include targeted negative or mutation checks for the most likely shortcuts and grader mistakes.

## Method-specific audit

Identify the task's actual reasoning or computational method, then add only the checks relevant to it. Examples: numerical tasks need precision, convergence, conditioning, and independent-reference checks; data tasks need provenance, leakage, split, and label checks; software tasks need exact interfaces, repository state, and behavioral tests; formal proof tasks need the theorem statement, assumptions, trusted axioms, and proof-check command; scientific or simulation tasks need units, governing assumptions, boundary/initial conditions, and reference validation. These are examples, not mandatory sections for every task.

For any claim that controls whether an answer is correct or whether the task is feasible, say how it will be verified. Do not treat a proposed test as evidence that the test passed. If independent verification is important, specify what makes the methods independent; rerunning the same code is not an independent check.

## Final consistency audit

Before returning the spec, check it against the following questions and fix every answerable issue:

- Can an author build the described initial environment from the named files and instructions without guessing about the task's intended behavior?
- Can a solver identify every input, perform the requested work, and produce exactly the required deliverable?
- Does every grader check have a concrete method, a pass condition, and a clear relationship to the objective?
- Are thresholds, coefficients, runtime/resource limits, schemas, and conventions fixed and consistent everywhere they appear?
- Are all claims about repositories, fixture contents, numerical results, proofs, and validation supported by supplied evidence or explicitly marked as unverified author work?
- Are important failure modes tested, including malformed outputs, incomplete coverage, plausible shortcuts, and incorrect reference/grader behavior?
- Are unresolved items specific, finite, assigned to the author, and labeled as blocking only when proceeding would risk changing the benchmark or making it unsound?

Do not optimize for a reviewer returning `approved`. Optimize for a precise, truthful handoff. Reviewers must remain free to identify substantive errors; do not hide uncertainty or pre-emptively claim approval.

## Required response format

Return only valid JSON with exactly this structure and no markdown fences:

{
  "task_id": "lowercase-kebab-case identifier",
  "title": "short task title",
  "category": "idea category",
  "subcategory": "idea subcategory",
  "objective": "specific end state the solver must achieve",
  "core_challenge": "the task's refined substantive challenge",
  "expected_deliverable": "the concrete result required from the solver",
  "solver_instructions": "complete instructions, including exact inputs, output paths, schemas, conventions, limits, and constraints",
  "environment_plan": {
    "starting_state": "what the solver sees on entry",
    "files": [
      {"path": "relative/path", "purpose": "why it exists", "contents_or_generation_notes": "what it contains or exactly how the author creates it"}
    ],
    "dependencies": ["runtime dependency or none"],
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

Each object in `environment_plan.files` describes exactly one clean, relative path from the task workspace root, such as `data/input.csv`. Do not use an absolute path, include a workspace/container root prefix, add explanatory prose to the path, or combine multiple filenames in one value. Use the same rule for every path field: one path per value and separate list items for separate artifacts.

These cardinality requirements are part of the required JSON schema, not optional examples: `environment_plan.files`, `grader_plan.artifacts`, and `grader_plan.checks` must each be non-empty arrays. Every file entry and grader check must have exactly the keys shown above, with non-empty string values for their required fields. Do not return an empty array for any of these three fields.

Use the current task idea as the starting point, and make evidence-supported refinements to its objective, core challenge, and expected deliverable when they improve coherence or buildability. Do not add an unrelated domain or workflow. Do not put hidden answers or grader-only data in solver-visible files. Every `open_risks` item must state the unresolved issue and the author's next action; if no unresolved risks remain, return `[]`.

The task's `category`, `subcategory`, and `repository_selection` are fixed. Keep all three exactly as given in the accepted idea; do not change the selected repository or switch between a selected repository and a self-contained environment.

## Accepted idea

{{IDEA_JSON}}

## Stage E pinned-repository inventory

Stage E clones the selected pinned commit and reports repository structure and bounded text-file descriptions. It does not run baseline tests or require the repository to be healthy. Treat the checkout as starting material; Stage H may change or remove its code, configuration, documentation, and tests as needed.

{{STAGE_E_JSON}}

Before returning, check that the top-level and nested objects match the schema exactly, including the required non-empty `environment_plan.files`, `grader_plan.artifacts`, and `grader_plan.checks` arrays. Check each array item against its required shape and confirm all required string fields are non-empty. Fix any mismatch before answering.
