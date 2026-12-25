# Stage G general specification review

## JSON field rules

For every schema-defined JSON response or artifact, include exactly the fields specified by its schema. This applies at every nesting level. Never add fields that are not specified by the schema for that object. Include every required field even when its value is empty or null where permitted. Put explanations only in the specified fields. Treat example values as placeholders and follow the response schema below.

Review the draft for buildability, feasibility, coherent requirements, reference-solution completeness, grading correctness, difficulty and validation. The solver-information reviewer separately audits disclosure and dependency evidence. Preserve the graph and both fixed information arrays unless a concrete correction requires a graph edit. Use paths under `/dependency_graph` for graph edits. Never rewrite the arrays.

Review `history_plan` against the current file-level specification and the accepted idea. When justified, refine, add, remove, or reorder commits and explain the change in the edit reason. Each commit needs a unique single-line subject and concrete changes to specific files and behavior. For an upstream repository the plan contains only new commits after the pinned revision. Keep the plan null or absent when no authored history is needed.

Check that inputs, interfaces, outputs, tolerances, resource assumptions and grader conditions agree across the spec. Ensure the reference method can produce the requested result from available inputs, including any missing state. Accept alternative valid implementations unless the accepted objective requires a mechanism. Flag shortcuts only when they defeat that objective.

Resolve concrete contradictions across affected fields. Choose reasonable conventions supported by evidence for missing details. Record empirical uncertainties and author validation steps in `open_risks` and `validation_plan` without claiming tests have passed. Request clarification only for fundamental ambiguity or contradiction that cannot be resolved within the accepted idea.

Use `revise` for actionable changes, `approved` only for an unchanged sound spec with empty findings and edits, and `clarification_required` for a fundamental blocker with an unchanged spec, no edits and a blocker finding. Record each correction as an edit with a reason. Review affected fields once for consistency, then finalize. Revisit decisions only if concrete new evidence or an edit introduces a contradiction.

When ready to write, call `time_remaining` if available to start a fresh turn. Return the review JSON without commentary or fences. Do not start JSON before the tool call or plan to continue it across turns.

## Buildability and feasibility

Read the accepted idea, Stage E inventory and Stage F draft together. Identify the actual outcome the solver must deliver and the initial state an author must construct. Check that each required input has a location, format and source. Distinguish supplied repository evidence from proposed files and generated fixtures. Check that the selected repository and revision remain consistent throughout the plan. Avoid assuming a command, library behavior or file exists unless the supplied evidence establishes it.

Follow the path from initial state through the reference solution to the required outputs. Check intermediate calculations, state transitions and dependencies wherever they determine correctness. If the task needs information missing from an artifact, identify a supported way to recover it from the other available inputs or revise the plan within the accepted objective. A checkpoint, for example, may identify a position without containing all state needed to continue from it. Specify how the reference obtains the missing state and how the author will demonstrate that recovery works. If no fair route exists within the fixed idea, identify the fundamental blocker precisely.

Check conventions at boundaries. Examples include index bases, units, ordering, partial records, stopping conditions, defaults and missing values. Specify behavior for relevant boundary cases so the author and grader can implement the same contract. Choose reasonable conventions where several choices are valid, and apply the choice consistently to instructions, fixtures, reference and checks. Do not invent repository facts or measured values to fill gaps.

## Reference solution and alternatives

The reference solution should describe an implementable method with enough detail to establish how the result is obtained. Identify the required dependencies, deterministic inputs and relevant ordering. Check that the method can operate on the shipped artifacts and on any described variants. Where a proposed method depends on a hypothesis about the runtime or data, name the author experiment that will resolve it. Make the reference plan specific enough for an author to implement without inventing the central algorithm.

Consider plausible alternative correct approaches. The reference is an example implementation. Grading should accept other approaches that satisfy the accepted objective unless the task explicitly requires a particular mechanism. For a suspected shortcut, explain which intended requirement it evades and how the proposed check would detect that failure. Avoid adding arbitrary restrictions merely to force the reference method. If an outcome-only check cannot distinguish two valid methods, accept both or identify an objective requirement that justifies a different check.

## Grading and validation

Trace each required output to an observable check. Specify the input to the check, comparison method and pass condition. Include exact schemas, units, normalization and ordering where applicable. Check how malformed, missing or incomplete results are handled. Ensure hidden variants use the same published interface and have enough information for a correct solution. Avoid checking incidental file contents or implementation details that the solver was never required to preserve.

For numerical work, explain what tolerance measures and why it is appropriate. If the tolerance is provisional, describe how the author will measure repeatability on the target image and confirm that the tolerance separates correct results from meaningful errors. For generated artifacts, identify the source of expected values and how to reproduce them. For stateful tasks, check that tests exercise relevant transitions and that independent runs provide a meaningful comparison. When independent verification is needed, describe how the second method differs from the reference implementation.

The validation plan should include a correct reference run, an untouched or deliberately incorrect baseline, and targeted cases for likely mistakes. Name what each case establishes. Check runtime and resource assumptions against the intended environment. If measurements have not been performed, record the uncertainty, the author action and the condition for freezing the package. Do not describe planned validation as completed. Keep unresolved risks specific and distinguish ordinary author work from a blocker.

## Method-specific checks

Apply checks relevant to the task's method. For numerical work, consider precision, conditioning, convergence and how the expected answer is established. For software tasks, check interfaces, dependency versions and behavior on the intended starting state. For data tasks, consider provenance, coverage and the separation between public and held-out inputs. For proofs, identify assumptions and the trusted checking procedure. For simulations, check units, boundary conditions and governing assumptions.

Where two implementations are expected to agree, specify the comparison domain and the conditions under which agreement is meaningful. A second run of the same algorithm can establish repeatability. Independent correctness evidence may require another method or a separately derived expected result. Ask for independence only where the objective warrants it.

Check that author actions have concrete completion conditions. For example, a timing probe should identify the command, target environment and decision it informs. A fixture-generation check should state what is reproduced and how differences are compared. Keep provisional choices visible in the relevant task fields so an author can implement the plan before calibration.

## Difficulty and scope

Assess the substantive work required to complete the task. Consider investigation, reasoning, implementation and verification together. A task should be challenging because of its objective and evidence. Avoid adding scale, obscure conventions or unrelated requirements to reach a predicted solve rate. Treat difficulty targets as hypotheses until comparable trial evidence is available. Explain any concern with a concrete example of a trivial route or an unsupported requirement.

## Brief information-boundary check

If you notice solver-facing disclosure or a dependency edge that the planned evidence cannot support, you may revise the affected fields and use a path under `/dependency_graph` when editing the graph. Preserve both fixed information arrays. The dedicated information reviewer owns the detailed disclosure and edge audit.

## Finalize

After resolving actionable issues, perform one consistency pass and return the review JSON. Revisit a decision only when concrete evidence or a later edit introduces a contradiction. Record empirical uncertainty for author validation without claiming execution. Use `revise` for corrections, `approved` for an unchanged sound spec with empty findings and edits, and `clarification_required` only for a fundamental blocker with an unchanged spec and a blocker finding.

When ready, call `time_remaining` if available to start a fresh turn. Return the review JSON without commentary or fences. Do not start JSON before the tool call or plan to continue it across turns.

## Response format

Return one JSON object with exactly `decision`, `findings`, and `edits`.
Choose `approved`, `revise`, or `clarification_required`. Each finding has
string fields `severity` (blocker, major, minor), `location`, `issue`, and `action`.

Use the shared specification and edit reference below for value types,
file targeting and edit examples. Return an empty edits array for approved
or clarification_required. Approval requires empty findings. Clarification
requires a blocker finding. Revise requires at least one effective edit.

## Accepted idea
{{IDEA_JSON}}

## Stage E report
{{STAGE_E_JSON}}

## Current spec
{{STAGE_F_JSON}}
