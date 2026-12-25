"""Structural contracts for stage agent JSON responses."""
from infra.json_validation import Schema

S = Schema("string")
T = Schema("string", nonempty=True)
B = Schema("boolean")
I = Schema("integer")
ANY = Schema()


def obj(**fields):
    return Schema("object", fields=fields)


def arr(items=ANY, *, nonempty=False):
    return Schema("array", items=items, nonempty=nonempty)


def choice(*values):
    return Schema("string", choices=frozenset(values))


EVIDENCE = obj(source=T, reference=T, quote_or_value=T)
GRAPH = obj(nodes=arr(obj(id=T, result=T, evidence=T)),
            edges=arr(obj(**{"from": T, "to": T, "necessity": T, "shortcut_check": T})),
            goal_id=T, depth_rationale=T)
AUDIT = arr(obj(**{"from": T, "to": T, "verdict": T, "evidence": T, "shortcut": T}))
REPO = Schema("object", nullable=True, fields={
    "url": T, "owner_and_name": T, "pinned_commit_sha": T, "search_queries": arr(T, nonempty=True),
    "inspected_evidence": arr(T, nonempty=True), "fit_rationale": T,
})
IDEA = obj(category=T, subcategory=T, title=T, scenario=T, objective=T, core_challenge=T,
           environment_sketch=T, expected_deliverable=T, verification_approach=T,
           difficulty_rationale=T, feasibility_rationale=T, repository_selection=REPO,
           risks=arr(S), solver_must_derive=arr(T, nonempty=True),
           solver_is_told=arr(T, nonempty=True), dependency_graph=GRAPH)
HISTORY_PLAN = Schema("object", nullable=True, fields={
    "commits": arr(obj(subject=T, changes=T), nonempty=True),
})
IDEA = Schema("object", fields=IDEA.fields, optional_fields={"history_plan": HISTORY_PLAN})
B_RESPONSE = obj(idea=IDEA, repository_decision_rationale=T)
EDIT = Schema("object", fields={"op": choice("add", "replace", "remove"), "path": T, "reason": T},
              optional_fields={"value": ANY, "match": obj(path=T)})
C_RESPONSE = obj(decision=choice("continue", "edit", "restart"), reasoning=arr(S),
                 edits=arr(obj(field=T, value=ANY, reason=T)), unresolved_risks=arr(S), dependency_audit=AUDIT,
                 restart_feedback=Schema("string", nullable=True))
D_RESPONSE = obj(decision=choice("accept", "retry"), confidence=Schema("number"),
                 matched_references=arr(obj(task_id=T, shared_core=T, distinction_or_overlap=T)),
                 revision_feedback=S, rationale=T)
PYTHON_DEPENDENCY = obj(package=T, version=T, executables=arr(T), imports=arr(T))
OS_DEPENDENCY = obj(package=T, version=S, executables=arr(T))
DEPENDENCIES = obj(python=arr(PYTHON_DEPENDENCY), os=arr(OS_DEPENDENCY))
SPEC = obj(category=T, subcategory=T, task_id=T, title=T, objective=T, core_challenge=T,
           expected_deliverable=T, solver_instructions=T, reference_solution_plan=T,
           open_risks=arr(S), solver_must_derive=arr(T, nonempty=True),
           solver_is_told=arr(T, nonempty=True), dependency_graph=GRAPH,
           environment_plan=obj(authoring=obj(dependencies=DEPENDENCIES),
                                solver=obj(dependencies=DEPENDENCIES), files=arr(obj(path=T, purpose=T,
               contents_or_generation_notes=T), nonempty=True), network_access=B, starting_state=T),
           grader_plan=obj(artifacts=arr(T, nonempty=True), checks=arr(obj(name=T, method=T,
               pass_condition=T), nonempty=True), important_failure_cases=arr(S)),
           validation_plan=obj(environment_checks=arr(S), reference_solution_passes=T,
               untouched_environment_fails=T))
SPEC = Schema("object", fields=SPEC.fields, optional_fields={"history_plan": HISTORY_PLAN})
FINDING = obj(severity=choice("blocker", "major", "minor"), location=T, issue=T, action=T)
G_RESPONSE = obj(decision=choice("approved", "revise", "clarification_required"),
                 findings=arr(FINDING), edits=arr(EDIT))
G_INFO = obj(decision=choice("approved", "revise", "restart_idea"), findings=arr(FINDING),
             edits=arr(EDIT), restart_feedback=Schema("string", nullable=True), dependency_audit=AUDIT)
H_RESPONSE = obj(decision=choice("ready", "blocked"), summary=T,
                 blocking_questions=arr(T), implementation_notes=arr(T))
H_PACKAGE = obj(**H_RESPONSE.fields, files=arr(obj(role=choice("solver_visible", "solutions", "grader", "authoring"),
                path=T, purpose=T, content=T)))
OBJECTIVES = arr(obj(trial_index=I, status=choice("solved", "not_solved", "indeterminate"),
                     evidence=arr(EVIDENCE, nonempty=True)), nonempty=True)
CALIBRATION = obj(summary=T, checks=arr(obj(check_id=T, tier=choice("tier1_hard_fail", "tier2_refine"),
                  passed=B, evidence=T, target_artifact=choice("instruction", "workspace", "tests", "trajectory", "manifest")), nonempty=True))
I_RESPONSE = obj(verifiable=B, grading_issues=B, task_issues=B, summary=T,
                 verifiability_findings=arr(obj(finding_id=T, category=choice("Task", "Rubric", "Workspace", "Grader"),
                     rubric_item_index=Schema("integer", nullable=True), summary=T, evidence=arr(EVIDENCE, nonempty=True))),
                 difficulty_findings=arr(obj(summary=T, evidence=arr(EVIDENCE, nonempty=True)), nonempty=True),
                 revision_brief=S, calibration_report=CALIBRATION,
                 next_action=choice("revise_current", "new_idea"), new_idea_brief=S,
                 objective_assessments=OBJECTIVES, difficulty_findings_summary=T)
I_REPAIR = Schema("object", fields={"status": choice("updated", "accepted", "discarded"),
                  "stop_reason": ANY, "files_changed": arr(), "changes_made": ANY,
                  "unresolved": arr(), "needs_fresh_solver_trials": B, "repair_log_path": ANY,
                  "lineage_updated": ANY, "notes_for_next_round": ANY}, allow_extra=True)
J_RESPONSE = obj(lessons=arr(T, nonempty=True))
