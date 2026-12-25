from stages.stage_j._experience_card_agent import contains_experience_card_data


def test_stage_j_blocks_embedded_card_results():
    assert contains_experience_card_data(
        '{"card_id":"exp-0123456789abcdef0123","lessons":["A lesson."]}'
    )
    assert contains_experience_card_data(
        r'{\"card_id\":\"exp-0123456789abcdef0123\",\"task_quality_analysis\":\"Analysis\"}'
    )


def test_stage_j_allows_normal_run_reports():
    assert not contains_experience_card_data('{"round": 2, "verifiable": true}')


def test_stage_j_blocks_lesson_only_retrieval_results():
    assert contains_experience_card_data('{"lessons": ["A previous lesson."]}')
    assert contains_experience_card_data(r'{\"lessons\": [\"A previous lesson.\"]}')
