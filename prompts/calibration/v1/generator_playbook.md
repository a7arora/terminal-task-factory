# Generator Playbook

## Calibration Bands

- Prompt length: 114–782 words; median 310. Estimated derivation depth: D=4–6; median 5.
- At least 9/15 packages use hidden, alternate, or independently generated cases; visible examples are not the only evidence.
- At least 6/15 combine numerical or score tolerances with exact schemas, interfaces, or invariants.
- At least 10/15 require coordinated reasoning across multiple components, representations, or phases.
- Downloaded package size is 11–109 files; median 23, including private graders and references. File count does not track D consistently.
- No reliable correlation between prompt length, file count, and D is supported by this 15-task sample; neither size measure is a difficulty proxy.
- D is an estimated count of dependent inspect → infer → execute → observe cycles, not a word-count or file-count target.

## Information Budget Table (Rank 0 vs. Rank 1 vs. Rank 2)

| Rank | Generator requirement |
|---|---|
| **Rank 0 — Give** | State the observable goal, authoritative inputs, editable outputs, invocation/observation route, interface or schema, meaningful constraints, units/conventions, and acceptance boundary. All 15 prompts identify a concrete outcome or artifact. |
| **Rank 1 — Withhold** | Keep the causal defect, hidden state, intermediate answer, cross-file relation, or generalizing rule for the solver to discover. At least 9/15 packages test hidden, alternate, or independent cases. |
| **Rank 2 — Forbid** | Never expose hidden labels, gold answers, grader logic, exact fix sequence, or a solver-visible artifact that reproduces the private score. Keep verifier-only materials outside the solver mount. |

## Derivation Archetypes

- **Cross-representation reconstruction (observed in 4/15 tasks)**
- **Given (Rank 0):** Multiple source representations and a concrete final artifact or derived quantity.
- **Hidden Snag (Rank 1):** A convention or mapping step links the inputs; a locally plausible result can be wrong after conversion or aggregation.
- **Required Derivation Chain:** Step 1 inspect source fields and units → Step 2 reconstruct the canonical intermediate → Step 3 map it across representations → Step 4 verify the final result independently.
- **Why a Naive Fix Fails:** Skipping one transform yields a plausible value in the wrong coordinate, unit, identity, or category.

- **Multi-component fault isolation (observed in 3/15 tasks)**
- **Given (Rank 0):** A working entrypoint, concrete failure symptoms, relevant modules, and observable inputs/outputs.
- **Hidden Snag (Rank 1):** Several coupled defects can produce similar symptoms; the visible failure may be downstream of the cause.
- **Required Derivation Chain:** Step 1 inspect component boundaries → Step 2 reproduce a symptom → Step 3 trace which intermediate first diverges → Step 4 repair and rerun independent behaviors.
- **Why a Naive Fix Fails:** Patching the loudest symptom leaves upstream defects intact or breaks another output path.

- **Generalization beyond visible examples (observed in 5/15 tasks)**
- **Given (Rank 0):** Public examples, input dimensions that may vary, and a stable output or quality contract.
- **Hidden Snag (Rank 1):** The rule, model, or algorithm must extend beyond visible cases; alternate inputs expose memorization and overfitting.
- **Required Derivation Chain:** Step 1 inspect examples and stated variation → Step 2 form a reusable hypothesis → Step 3 implement against the general input → Step 4 test an alternate or held-out case.
- **Why a Naive Fix Fails:** A lookup table or visible-case tuning passes demonstrations but fails regenerated, adversarial, or changed-config inputs.

- **Temporal state and ordering (observed in 4/15 tasks)**
- **Given (Rank 0):** State transitions, event order, observable snapshots, and final consistency requirements.
- **Hidden Snag (Rank 1):** Correctness depends on intermediate state, timing, durable progress, or interaction between concurrent phases.
- **Required Derivation Chain:** Step 1 inspect initial and final state → Step 2 exercise a transition → Step 3 observe ordering or persistence → Step 4 verify the invariant across restart, concurrency, or phase boundary.
- **Why a Naive Fix Fails:** A final-state-only patch can conceal lost updates, invalid transitions, discontinuities, or premature acknowledgment.

- **Feasibility before optimization (observed in 3/15 tasks)**
- **Given (Rank 0):** A measurable objective, explicit physical or operational constraints, and a representation of candidate solutions.
- **Hidden Snag (Rank 1):** The representation hides real constraints; scoring an invalid candidate can look better than satisfying the system.
- **Required Derivation Chain:** Step 1 inspect constraints and geometry → Step 2 reconstruct the physical or operational candidate → Step 3 identify violated interactions → Step 4 validate feasibility before comparing objective quality.
- **Why a Naive Fix Fails:** Greedy score improvement can violate global clearance, safety, balance, or editability constraints.

- **Inference with confusable evidence (observed in 4/15 tasks)**
- **Given (Rank 0):** Noisy examples or measurements, a known evaluation objective, and relevant domain conventions.
- **Hidden Snag (Rank 1):** Several explanations fit easy cases; correlated evidence, calibration leakage, or adversarial lookalikes change the right decision.
- **Required Derivation Chain:** Step 1 inspect distributions and ambiguity → Step 2 compare competing hypotheses → Step 3 calibrate on separate evidence → Step 4 measure errors on independent and stress cases.
- **Why a Naive Fix Fails:** A single threshold or superficial match overreacts to common patterns and fails on the ambiguous subgroup.

- **Quality under a fixed budget (observed in 3/15 tasks)**
- **Given (Rank 0):** A quality threshold, a reproducible workload, and a fixed time, throughput, or resource budget.
- **Hidden Snag (Rank 1):** Setup, warmup, external state, or a quality constraint changes what counts as useful performance.
- **Required Derivation Chain:** Step 1 inspect the measured workload → Step 2 establish a correct baseline → Step 3 optimize the measured bottleneck → Step 4 rerun quality and budget checks under the same conditions.
- **Why a Naive Fix Fails:** Optimizing a proxy or ignoring warmup and correctness can improve a headline number while missing the actual target.

## Contrast Examples

- **(a) Bad:** “Find the defect in each module, then change the three incorrect formulas in order.” **Good:** “The planner's estimates and safety checks diverge from observed operations; produce a deterministic plan that satisfies the stated limits.”
- **(b) Bad:** Put private labels and a scoring script beside public inputs. **Good:** Give representative inputs; evaluate generalization on isolated labels and altered cases.
- **(c) Bad:** Require 50 unrelated edits, all answerable from one read (high work, D=1). **Good:** Require a measurement, use it to choose a repair, then verify the repair under a changed operating condition (D≥3).

## Enforceable Generator Rules

1. State one observable objective and the artifact or behavior that satisfies it.
2. Name authoritative inputs, editable outputs, invocation, units, and boundary conventions.
3. Withhold diagnosis and intermediate answers; provide symptoms and evidence instead.
4. Build at least three dependent evidence cycles when claiming multi-step difficulty.
5. Base every snag on a real interaction, convention, state transition, or generalization need.
6. Separate representative public examples from hidden answers and full scoring logic.
7. Vary hidden cases only along dimensions implied by the stated contract.
8. Separate feasibility constraints from quality scoring when both matter.
9. Permit alternative methods wherever the required interface and outcome are preserved.
10. Remove instructions, files, and restrictions that do not support fidelity, derivation, or verification.
