# Task Judge Rubric

Score each check Pass or Fail. A Tier 1 failure rejects or blocks the task. A Tier 2 failure sends it for focused refinement.

## Tier 1 — Hard Fail

1. **Rank-1/2 leakage** — **What to inspect:** prompt and solver-visible workspace. **Fail trigger:** They reveal the diagnosis, hidden answer, grader assertion, or an exact solve sequence that should be derived.
2. **Local answer oracle** — **What to inspect:** workspace contents, public fixtures, and grader boundaries. **Fail trigger:** Solver-visible material can reproduce hidden labels, expected outputs, or the complete score.
3. **Hidden rule or ambiguous contract** — **What to inspect:** prompt, input data, and `tests/`. **Fail trigger:** Passing requires an unstated convention or two reasonable readings produce different valid answers.
4. **Broken baseline or workspace mismatch** — **What to inspect:** prompt, environment, entrypoint, and reference behavior. **Fail trigger:** The described starting state cannot be reproduced or the promised inputs, outputs, or tools do not match the packaged workspace.
5. **Implementation-locked grader** — **What to inspect:** `tests/` and reference solution. **Fail trigger:** A semantically valid alternative is rejected solely for differing from the reference structure, algorithm, or serialization.

## Tier 2 — Refine

6. **Worksheet Voice** — **What to inspect:** prompt. **Fail trigger:** It enumerates the diagnostic steps or edits instead of stating symptoms, evidence, and acceptance.
7. **Shallow depth** — **What to inspect:** prompt, workspace, and solver trace. **Fail trigger:** An agent can pass without discovering or testing a runtime fact (estimated D≤2 for a task presented as multi-step).
8. **Busywork sequence** — **What to inspect:** solver trace and task dependencies. **Fail trigger:** Later steps do not depend on evidence produced by earlier steps, so extra work adds no reasoning depth.
9. **Visible-only fit** — **What to inspect:** public examples, `tests/`, and solver trace. **Fail trigger:** A fixed answer or tuning to visible fixtures can pass despite stated input variation or a missing independent case.
