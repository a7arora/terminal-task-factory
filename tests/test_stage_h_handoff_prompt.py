from pathlib import Path


def test_stage_h_prompt_specifies_path_preserving_submission_handoff():
    prompt = (Path(__file__).resolve().parents[1] / "prompts" / "stage_h_task_implementer.md").read_text()

    assert "relative to `deliverable/`" in prompt
    assert "preserving nested directories" in prompt
    assert "`/workspace/deliverable/work/src/verify.py`" in prompt
    assert "Never tell solvers to discover or submit host-specific paths" in prompt
    assert "maps existing absolute container paths under `/workspace/deliverable/`" in prompt
    assert "Package verification exercises this submission-to-grader path with the reference solution" in prompt
    assert "known harness limitation" not in prompt


def test_stage_h_prompt_keeps_candidate_code_away_from_private_grader_mount():
    prompt = (Path(__file__).resolve().parents[1] / "prompts" / "stage_h_task_implementer.md").read_text()

    assert "Do not run submitted or solver-controlled code inside that process or with `/grader` mounted." in prompt
