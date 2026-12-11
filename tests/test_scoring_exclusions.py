"""API failures are excluded; incorrect completed answers stay in scoring."""

from __future__ import annotations

import pytest

from docatlas.scoring.score_mmlongbench_hybrid import generate_report, run_rule_scoring


@pytest.mark.parametrize(
    "api_error", ["BadRequestError: content_filter", "APITimeoutError: timeout"]
)
def test_api_errors_are_excluded_but_wrong_answers_and_abstentions_are_scored(api_error):
    records = [
        {"question": "What is the balance?", "answer": "42", "answer_type": "Int", "pred": pred}
        for pred in ["42", "41", "Not answerable", ""]
    ]
    records[-1]["error"] = api_error

    scored = run_rule_scoring(records)
    report = generate_report(scored)

    assert scored is records
    assert [record["score"] for record in records[:3]] == [1.0, 0.0, 0.0]
    assert "score" not in records[-1]
    assert "Total samples  : 4  |  Scored: 3  |  Errors excluded: 1" in report
    assert "Overall Accuracy : 0.3333  |  Scored questions: 3" in report
