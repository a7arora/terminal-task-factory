from scripts import replay_stage_g as replay
from stages import stage_g


def test_replay_uses_saved_spec_and_stops_on_restart(tmp_path, monkeypatch):
    source = tmp_path / "generated_tasks" / "ML_Training"
    for relative, value in {
        "Stage D/accepted-idea.json": {"category": "ML"},
        "Stage E/preflight.json": {},
        "Stage F/task-spec.json": {"revision": 0},
        "run.json": {"calibration_version": "v1"},
    }.items():
        replay.write_json(source / relative, value)
    monkeypatch.setattr(replay, "ROOT", tmp_path)
    seen = []

    def general(client, idea, preflight, spec, *args, **kwargs):
        seen.append(spec["revision"])
        return {"revision": 1}, {"decision": "approved"}, {}, []

    def information(client, idea, preflight, spec, *args, **kwargs):
        seen.append(spec["revision"])
        return spec, {"decision": "restart_idea"}, {"json_repair_agent": {}}, []

    monkeypatch.setattr(stage_g, "review_and_revise_spec", general)
    monkeypatch.setattr(stage_g, "review_solver_information", information)
    result = replay.replay("ML_Training", tmp_path / "results")
    assert seen == [0, 1]
    assert result["status"] == "review_blocked"
    assert (tmp_path / "results" / "review-rounds.json").exists()
    assert replay.read_json(source / "Stage F/task-spec.json") == {"revision": 0}
