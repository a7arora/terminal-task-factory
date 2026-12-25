# Stage G solver-information review

## JSON field rules

For every schema-defined JSON response or artifact, include exactly the fields specified by its schema. This applies at every nesting level. Never add fields that are not specified by the schema for that object. Include every required field even when its value is empty or null where permitted. Put explanations only in the specified fields. Treat example values as placeholders and follow the response schema below.

Own solver-visible evidence, disclosure and dependency support. General feasibility, reference completeness and grading belong to the general reviewer. Change those fields only to fix a concrete information or dependency issue.

Keep `solver_must_derive` and `solver_is_told` exactly unchanged. Keep `dependency_graph` in the spec. Edit graph fields using paths under `/dependency_graph`. Keep private authoring metadata out of solver-visible files.

For each edge in the union of current and revised graphs, return one audit entry. Trace its source to planned files or observations and the destination that consumes it. Check sufficient evidence, alternate paths and shortcuts. Check that the necessary path remains valid. Graph depth does not imply a minimum number of model turns. Use `supported` for supported edges, `revised` for changed edges and `blocked` for dependencies the fixed idea cannot support fairly.

Review each must-derive claim against instructions and all planned visible files, including comments, examples, filenames and tool behavior. Preserve necessary interfaces and acceptance criteria. Remove disclosures that perform the intended reasoning while keeping the task fairly solvable. Record concrete corrections in findings and edits. Use `restart_idea` only for a blocker requiring a new core idea or changed fixed arrays.

When history affects solver-visible evidence or disclosure, check `history_plan` against the specified files and commit order. Revise it when justified, including adding, removing, or reordering commits. Record the reason in the edit. For upstream repositories describe only commits after the pinned revision.

Resolve material issues, make one consistency pass, and finalize. Record empirical uncertainty for author validation without claiming execution. When ready, call `time_remaining` if available and return the review JSON in the next response without commentary or fences.

## Evidence and disclosure

For each discovery claim, trace the intended conclusion to observations in the planned workspace. Inspect filenames, comments, logs, examples and metadata for answers. Private author notes are not automatically solver-visible. Correct inconsistent visibility plans.

Review disclosures across sources in combination. Trace how a solver could connect comments, filenames, identifiers, examples, test cases, diagnostic output, logs, and documentation. A neutral description in one file can reveal a must-derive conclusion when another artifact points directly to it. Check whether such links turn an intended investigation into a lookup.

For each material finding, name the connected artifacts and explain which reasoning step they reveal. Revise the relevant file plans or wording so the solver retains useful observations and can investigate the problem. Preserve meaningful diagnostics, legitimate interfaces, and fair acceptance criteria. Avoid removing necessary evidence or introducing artificial obscurity. Record any remaining uncertainty for validation against the implemented workspace.

Preserve goals, input locations, interfaces, constraints and acceptance criteria. An authentic clue can orient the solver while leaving meaningful reasoning intact. If a file names the exact cause or gives the repair sequence, explain the reasoning it bypasses. Generalize or move answer-bearing material to private author files while retaining enough evidence to solve the task. Update related instructions and file plans together. Allow alternative correct paths.

## Dependency support

### Keep graph edges and audit entries separate

The graph lives at `dependency_graph` in the spec. Its `nodes` contain exactly `id`, `result` and `evidence`. Its `edges` contain exactly `from`, `to`, `necessity` and `shortcut_check`. The graph also contains `goal_id` and `depth_rationale`.

The separate top-level `dependency_audit` is an array of review entries. Each entry must contain exactly five non-empty string fields `from`, `to`, `verdict`, `evidence` and `shortcut`. Choose one verdict from `supported`, `revised` or `blocked`.

Graph edges use `necessity` to explain why the source is needed. Audit entries use `verdict` to report the review outcome. Copy only the endpoint IDs into the audit entry, then supply the three review fields. Use exactly the fields defined for each object. Put the explanation in `evidence` or `shortcut` as appropriate.

For example, a graph edge has the shape

```json
{"from":"inspect","to":"fix","necessity":"The inspection identifies the cause.","shortcut_check":"The cause is not directly listed."}
```

The corresponding audit entry has the shape

```json
{"from":"inspect","to":"fix","verdict":"supported","evidence":"The planned logs support the inspection.","shortcut":"The supplied summary omits the cause."}
```

These are shape examples. Use the actual node IDs, evidence and verdict in your response.

For each edge, identify what the source produces and how the destination uses it. Check whether another supplied artifact makes the source unnecessary. Examine branches and merges. A solver may perform multiple operations in one turn.

Record evidence and the shortcut considered in each audit entry. If an edit restores support, update affected fields and graph explanations together. Preserve graph validity and use paths under `/dependency_graph` for graph edits. Include removed and added edges in the audit.

Use `restart_idea` when the fixed task cannot fairly support a required dependency or disclosure boundary. Explain the blocker abstractly so Stage B can revise the idea. For ordinary corrections, use `revise`. Approve only an unchanged spec with empty findings and edits.

Review supplied plans without claiming tests ran. Record empirical questions for author validation. Complete one consistency pass, then finalize. Call `time_remaining` if available before writing the review JSON in one response.

## Return format

Return one JSON object with exactly `decision`, `dependency_audit`,
`findings`, `edits`, and `restart_feedback`. Choose approved, revise, or
restart_idea. Findings have string fields severity (blocker, major, minor),
location, issue, and action. Audit entries have from, to, verdict, evidence,
and shortcut as described above.

Use the shared specification and edit reference below for value types,
file targeting and edit examples. Use an empty edits array for approved
and restart_idea. Approval requires empty findings and null restart_feedback.
Revise requires an effective edit and null restart_feedback. Restart requires
a blocker finding and a nonempty abstract restart_feedback string. Audit
the union of original and edited edges.

## Accepted idea with the information boundary
{{IDEA_JSON}}

## Stage E inventory
{{STAGE_E_JSON}}

## Current spec
{{STAGE_G_SPEC_JSON}}
