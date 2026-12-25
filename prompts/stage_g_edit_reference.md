## Specification and edit reference

The current spec is supplied in full as input. Read it to choose edits.
Return only the review object described in your reviewer-specific response
format. Never include a complete spec or a revised_spec field.

### Spec field types

This is a reference for edit values. The strings below describe types.
When adding a file or check, return an object with all its required keys.
When replacing a single string field, return a string as value.

- task_id is a lowercase kebab-case string.
- category and subcategory are strings.
- solver_must_derive and solver_is_told are arrays of non-empty strings.
- title, objective, core_challenge, expected_deliverable,
  solver_instructions and reference_solution_plan are non-empty strings.
- dependency_graph is an object with nodes, edges, goal_id and depth_rationale.
  nodes is an array of objects with string id, result and evidence.
  edges is an array of objects with string from, to, necessity and shortcut_check.
  goal_id and depth_rationale are strings. Edge endpoints must exist.
- environment_plan is an object with starting_state (string), files (non-empty
  array of file objects), authoring and solver (each an object with a
  dependencies object containing python and os arrays, either of which may be empty), and network_access
  (boolean). Each file object has path, purpose and contents_or_generation_notes,
  all non-empty strings. File paths are relative and unique.
- grader_plan is an object with artifacts (non-empty array of strings),
  checks (non-empty array of check objects), and important_failure_cases
  (array of strings). Each check has name, method and pass_condition,
  all non-empty strings.
- validation_plan is an object with reference_solution_passes and
  untouched_environment_fails (non-empty strings), and environment_checks
  (array of strings).
- open_risks is an array of strings.
- history_plan is optional or null, otherwise an object with a commits array.
  Each commit has string fields subject and changes. Subjects are unique single
  lines. Add /history_plan when absent, replace it to revise or set it to null,
  or remove it when no authored history is needed. For upstream repositories
  list only new commits after the pinned revision.

### Edit object

Every edit has op, path and reason. reason is a non-empty string.
For add and replace include value with the type required at the target.
For remove omit value entirely. Apply edits in array order.

Use JSON Pointer paths relative to the spec. For non-file arrays use
zero-based indices, and use /- to append. Replace and remove require an
existing target. Escape ~ as ~0 and / as ~1 in pointer tokens.
Do not edit task_id, category, subcategory, solver_must_derive or solver_is_told.

For existing environment_plan.files entries, use match with the exact file
path. The pointer continues from the matched file object. Omit match when
appending a new file. Never use file indices. Matches are resolved after
previous edits, and must identify exactly one file.

Examples of individual edits

Replace a file description
{"op":"replace","path":"/environment_plan/files/contents_or_generation_notes","match":{"path":"README.md"},"value":"Document the input columns and units.","reason":"Clarify the input contract."}

Remove a file
{"op":"remove","path":"/environment_plan/files","match":{"path":"data/old.csv"},"reason":"The remaining input supplies the same records."}

Rename a file
{"op":"replace","path":"/environment_plan/files/path","match":{"path":"data/old.csv"},"value":"data/records.csv","reason":"Align the filename with the instructions."}

Add a file
{"op":"add","path":"/environment_plan/files/-","value":{"path":"data/schema.txt","purpose":"Describe input fields.","contents_or_generation_notes":"List field names and units."},"reason":"Provide the missing format information."}

Replace a text field
{"op":"replace","path":"/solver_instructions","value":"Read the supplied records and write the requested report.","reason":"Clarify the deliverable."}

Add a grader check
{"op":"add","path":"/grader_plan/checks/-","value":{"name":"Column count","method":"Count output columns.","pass_condition":"All rows have the required columns."},"reason":"Check the output contract."}

When renaming or removing a file, update affected instructions, graph evidence,
grader and validation plans as needed. Preserve all required spec fields.
The pipeline applies the edits and validates the complete stitched spec.
