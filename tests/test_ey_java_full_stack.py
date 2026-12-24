import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import app
from candidate_evaluator import openai_scoring
from candidate_evaluator.dates import prepare_experience_dates
from candidate_evaluator.roles import EY_JAVA_MONTHS, EY_JAVA_ROLE_KEY, get_role_profile, prepare_output_rows, role_options
from candidate_evaluator.rubric_contract import rubric_input_issue
from candidate_evaluator.validation import apply_calculated_fields, coerce_fixed_row, validate_output_row


ROLE = get_role_profile(EY_JAVA_ROLE_KEY)
RUBRIC = Path(app._default_rubric_path(ROLE.key)).read_text(encoding="utf-8")


def grade(maximum=True):
    return {
        **{name: cap if maximum else 0 for name, cap in ROLE.component_score_maxima.items()},
        EY_JAVA_MONTHS: 60 if maximum else 0,
        "Spring Boot Stated": "Yes" if maximum else "No",
        "Banking Experience": "No",
        "Date Warning": "No",
        "Score Reason": "Spring Boot is stated. Kafka work is unclear.",
        "Candidate": "Example",
        "Profile URL": "https://www.linkedin.com/in/example",
        "Rank Number": "",
    }


def test_rubric_registration_and_schema():
    assert role_options()[ROLE.label] == ROLE.key
    assert not rubric_input_issue(RUBRIC, ROLE)
    assert rubric_input_issue(RUBRIC.replace("| x4 | 40 |", "| x3 | 30 |"), ROLE)
    assert len(ROLE.output_columns) == 15
    assert len(ROLE.component_score_maxima) == 15
    fields = openai_scoring._grading_properties(ROLE, ROLE.model_grading_columns)
    assert fields[EY_JAVA_MONTHS] == {"type": "integer", "minimum": 0}
    assert ROLE.total_column not in fields and "Rank Number" not in fields


def test_upload_filters_evidence_and_preserves_dates():
    job = {"title": "Java Intern", "companyName": "Example Bank", "employmentType": "Internship",
           "startDate": "2021", "endDate": "2023", "technologies": ["Kafka"],
           "description": "Built Spring Boot services"}
    raw = [{"name": "Example", "public_identifier": "example", "skills": ["React"],
            "experience": [job, job], "projects": [{"name": "RAG app"}], "location": "Bengaluru"}]
    upload = SimpleNamespace(getvalue=lambda: json.dumps(raw).encode())
    candidates, _ = app._load_inputs(upload, "", None, app._default_rubric_path(ROLE.key), ROLE.key)
    payload = openai_scoring._candidate_payload(candidates[0], ROLE)
    assert set(payload) == {"Skills", "Projects", "experiences"}
    assert len(payload["experiences"]) == 1
    experience = payload["experiences"][0]
    assert experience["experience_skills"] == ["Kafka"]
    assert experience["employment_type"] == "Internship"
    assert experience["company_name"] == "Example Bank"
    assert experience["calculated_dates"]["duration_months"] == 20
    dates = prepare_experience_dates([{"start_date": "2021", "end_date": "2023"}],
                                     date(2024, 6, 1), year_only_end_month=6)[0]["calculated_dates"]
    assert dates["months_since_end"] == 12


@pytest.mark.parametrize("value", [None, "60", 60.0, True, -1])
def test_invalid_java_months_fail(value):
    with pytest.raises(ValueError, match="nonnegative JSON integer"):
        apply_calculated_fields({**grade(), EY_JAVA_MONTHS: value}, {}, ROLE)


@pytest.mark.parametrize("maximum, total", [(False, 0), (True, 100)])
def test_python_calculates_and_exports_score(maximum, total):
    values = {**grade(maximum), "Score Reason": "word " * 60}
    candidate = {"experiences": [{"start_date": "2024-01", "end_date": "2020-01"}]}
    row = coerce_fixed_row(apply_calculated_fields(values, candidate, ROLE), ROLE)
    assert validate_output_row(row, ROLE) == []
    assert row["Date Warning"] == "Yes"
    assert len(row["Score Reason"].split()) <= 40
    assert row[ROLE.total_column] == total
    exported = prepare_output_rows([row], ROLE)[0]
    assert list(exported) == ROLE.output_columns
    assert EY_JAVA_MONTHS not in exported and not set(ROLE.component_score_maxima).intersection(exported)


def test_ranking_uses_banking_then_months_after_capability_scores():
    base = apply_calculated_fields(grade(), {}, ROLE)
    rows = [
        {**base, "Candidate": "A", EY_JAVA_MONTHS: 90},
        {**base, "Candidate": "B", "Banking Experience": "Yes", EY_JAVA_MONTHS: 10},
        {**base, "Candidate": "C", "Banking Experience": "Yes", EY_JAVA_MONTHS: 20},
    ]
    assert [row["Candidate"] for row in prepare_output_rows(rows, ROLE)] == ["C", "B", "A"]


@pytest.mark.parametrize("provider", ["openai", "deepseek"])
def test_provider_batch_validates_raw_components(monkeypatch, provider):
    good = {key: value for key, value in grade().items() if key in ROLE.model_grading_columns}
    bad = {**good, next(iter(ROLE.component_score_maxima)): 5}
    body = json.dumps({"evaluations": [
        {"candidate_number": 1, "grading": good}, {"candidate_number": 2, "grading": bad},
    ]})
    client = Mock()
    monkeypatch.setattr(openai_scoring, "OpenAI", Mock(return_value=client))
    create = client.responses.create if provider == "deepseek" else client.chat.completions.create
    create.return_value = SimpleNamespace(
        output_text=body, choices=[SimpleNamespace(message=SimpleNamespace(content=body), finish_reason="stop")],
    )
    p = {"candidate_name": "Example", "linkedin_url": "https://www.linkedin.com/in/example", "source_row": {}}
    results = app._evaluate_candidate_batch_for_run("fake", "mock", RUBRIC, [p, p], ROLE, provider)["results"]
    assert [row["state"] for row in results] == ["completed", "failed"]
    assert results[0]["row"][ROLE.total_column] == 100


def test_default_selector_loads_the_ey_rubric(monkeypatch, tmp_path):
    from streamlit.testing.v1 import AppTest

    monkeypatch.delenv("APP_PASSWORD", raising=False)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    page = AppTest.from_file(app.__file__, default_timeout=25).run()
    selector = next(widget for widget in page.selectbox if widget.label == "Evaluation role")
    selector.select(ROLE.label).run()
    assert not page.exception
    assert next(widget for widget in page.text_input if widget.label == "Or rubric file path").value == app._default_rubric_path(ROLE.key)
