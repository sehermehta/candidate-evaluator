import csv
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from openpyxl import load_workbook

import app
from candidate_evaluator import openai_scoring, progress
from candidate_evaluator.cardboard import (
    AUDIT_COLUMN, CARDBOARD_SOCIAL_ROLE_KEY, CARDBOARD_SOCIAL_ROLE_LABEL,
    CARDBOARD_SOCIAL_RUBRIC, SOCIAL_CONTEXT_COLUMNS,
)
from candidate_evaluator.extractor import normalize_candidate
from candidate_evaluator.roles import get_role_profile, role_options
from candidate_evaluator.rubric_contract import rubric_input_issue
from candidate_evaluator.validation import apply_calculated_fields, coerce_fixed_row, validate_output_row


RUBRIC = CARDBOARD_SOCIAL_RUBRIC.read_text(encoding="utf-8")
ROLE = get_role_profile(CARDBOARD_SOCIAL_ROLE_KEY)


def profile(**fields):
    raw = {
        "firstName": "Example", "lastName": "Candidate", "linkedinUrl": "https://www.linkedin.com/in/example",
        "headline": "I wrote brand social posts", "about": "I ghostwrite for founders",
        **fields,
    }
    return normalize_candidate(raw, 0, preserve_cardboard_evidence=True)


def grades(criterion="C1", score=0, path="$.headline", quote="I wrote brand social posts"):
    row = {
        **dict.fromkeys(ROLE.category_scores, 0),
        **dict.fromkeys(SOCIAL_CONTEXT_COLUMNS, ""),
        "Missing or unclear": "",
        AUDIT_COLUMN: {},
    }
    for key, column in zip(ROLE.criterion_ids, ROLE.category_scores):
        value = score if key == criterion else 0
        row[column] = value
        row[AUDIT_COLUMN][key] = {
            "evidence_state": "Supported" if value else "No qualifying evidence",
            "role_or_project": "",
            "anchor_matched": str(value) if value else "",
            "reason": "Candidate described qualifying work." if value else "Specific work was not stated.",
            "sources": [{"source_path": path, "quote": quote}] if value else [],
        }
    return row


def test_role_registration_contract_and_exact_export():
    assert role_options()[CARDBOARD_SOCIAL_ROLE_LABEL] == ROLE.key
    assert app._default_rubric_path(ROLE.key) == str(CARDBOARD_SOCIAL_RUBRIC)
    assert ROLE.output_columns == [
        "Candidate", "Profile URL", "Current company", "Current title",
        "Brand social accounts (/10)", "Founder or leader voice (/10)", "Content ownership (/6)",
        "Launch and email writing (/6)", "Own audience (/4)", "Final Score (/36)",
        "Strongest evidence", "Missing or unclear",
    ]
    assert list(ROLE.allowed_scores.values()) == [
        {0, 2, 5, 7, 10}, {0, 2, 5, 7, 10}, {0, 2, 4, 6}, {0, 2, 4, 6}, {0, 2, 4},
    ]
    assert rubric_input_issue(RUBRIC + "\nClarify equivalent examples.\n", ROLE) == ""
    assert "must match" in rubric_input_issue(RUBRIC.replace("0, 2, 5, 7, 10", "0, 2, 5, 8, 10", 1), ROLE)
    assert "must match" in rubric_input_issue(RUBRIC.replace("**36**", "**37**"), ROLE)
    assert "missing" in rubric_input_issue("", ROLE)


def test_normal_upload_filters_permitted_fields_and_merges_duplicates():
    raw = {
        "public_identifier": "example", "name": "Example Candidate", "location": "Bengaluru",
        "skills": ["global-noise"], "projects": [{"description": "project-noise"}],
        "certifications": ["certificate-noise"], "education": ["education-noise"],
        "specifics": {"linkedin": {"headline": "Nested headline", "work_experience": [
            {"company": "Employer", "role": "Lead", "start": "2024-01", "description": "Wrote brand content",
             "skills": ["Email Marketing"], "company_description": "company-noise", "location": "role-location-noise"},
            {"company": "Employer", "role": "Lead", "start": "2024-01", "description": "Owned the calendar"},
            {"company": "Employer", "role": "Associate", "start": "2022-01", "end": "2023-12"},
        ]}},
    }
    upload = SimpleNamespace(getvalue=lambda: json.dumps({"items": [raw]}).encode())
    candidates, rubric = app._load_inputs(upload, "", None, app._default_rubric_path(ROLE.key), ROLE.key)
    assert rubric == RUBRIC
    payload = openai_scoring._candidate_payload(candidates[0], ROLE)
    assert payload["profile"] == {"$.location": "Bengaluru", "$.specifics.linkedin.headline": "Nested headline"}
    assert "projects" not in payload and "noise" not in repr(payload)
    roles = {entry["position_or_title"]: entry for entry in payload["experiences"]}
    assert set(roles) == {"Lead", "Associate"}
    assert len([x for x in roles["Lead"]["sources"] if x.endswith(".description")]) == 2
    assert "Email Marketing" in roles["Lead"]["sources"].values()


@pytest.mark.parametrize("invalid", [None, "", "10", True, 10.0, -1, 1, 3, 11])
def test_invalid_score_fails_instead_of_defaulting_to_zero(invalid):
    row = grades()
    row[next(iter(ROLE.category_scores))] = invalid
    with pytest.raises(ValueError, match="JSON integer"):
        apply_calculated_fields(row, profile(), ROLE)


@pytest.mark.parametrize(("path", "quote"), [
    ("$.headline", "fabricated claim"), ("$.location", "Bengaluru"),
    ("$.skills[0]", "Global skill"), ("$.projects[0].description", "A project"),
    ("$.experience[0].company_description", "Employer description"),
])
def test_positive_score_rejects_fabricated_or_context_only_quotes(path, quote):
    person = profile(location="Bengaluru", skills=["Global skill"], projects=[{"description": "A project"}],
                     experience=[{"role": "Writer", "company_description": "Employer description"}])
    with pytest.raises(ValueError, match="does not match"):
        apply_calculated_fields(grades(score=5, path=path, quote=quote), person, ROLE)


def test_zero_audit_and_positive_quotes_required_and_skill_tier_is_narrow():
    person = profile(experience=[{"role": "Writer", "skills": ["Email Marketing"]}])
    row = grades()
    del row[AUDIT_COLUMN]["C5"]
    with pytest.raises(ValueError, match="every criterion"):
        apply_calculated_fields(row, person, ROLE)
    row = grades(score=5)
    row[AUDIT_COLUMN]["C1"]["sources"] = []
    with pytest.raises(ValueError, match="original quote"):
        apply_calculated_fields(row, person, ROLE)
    row = grades()
    row[AUDIT_COLUMN]["C2"]["reason"] = ""
    with pytest.raises(ValueError, match="requires a reason"):
        apply_calculated_fields(row, person, ROLE)
    path = "$.experience[0].skills[0]"
    valid = apply_calculated_fields(grades("C4", 2, path, "Email Marketing"), person, ROLE)
    assert valid[ROLE.total_column] == 2
    for criterion, score in [("C1", 2), ("C4", 4)]:
        with pytest.raises(ValueError, match="beyond a role-linked skill"):
            apply_calculated_fields(grades(criterion, score, path, "Email Marketing"), person, ROLE)


@pytest.mark.parametrize(("experiences", "company", "title"), [
    ([{"company": "Old", "role": "Writer", "end": "2024-01"},
      {"company": "Current", "role": "Lead", "start": "2024-02", "end": "Present"}], "Current", "Lead"),
    ([{"company": "Recent", "role": "Lead", "end": "2024-06"},
      {"company": "Old", "role": "Writer", "end": "2023-01"}], "Recent", "Lead"),
    ([{"company": "Old", "role": "Writer", "start": "2020-01"},
      {"company": "Recent", "role": "Lead", "start": "2024-06"}], "Recent", "Lead"),
    ([], "", ""),
])
def test_current_employer_or_latest_and_explicit_zero_scores(experiences, company, title):
    row = coerce_fixed_row(apply_calculated_fields(grades(), profile(experience=experiences), ROLE), ROLE)
    assert validate_output_row(row, ROLE) == []
    assert (row["Current company"], row["Current title"], row[ROLE.total_column]) == (company, title, 0)


@pytest.mark.parametrize("provider", ["openai", "deepseek"])
def test_batch_uses_real_schema_and_rejects_bad_candidate(monkeypatch, provider):
    person = profile()
    good, bad = grades(score=10), grades()
    bad[next(iter(ROLE.category_scores))] = 11
    body = json.dumps({"evaluations": [
        {"candidate_number": 1, "grading": good}, {"candidate_number": 2, "grading": bad},
    ]})
    client = Mock()
    monkeypatch.setattr(openai_scoring, "OpenAI", Mock(return_value=client))
    create = client.responses.create if provider == "deepseek" else client.chat.completions.create
    create.return_value = SimpleNamespace(
        output_text=body, choices=[SimpleNamespace(message=SimpleNamespace(content=body), finish_reason="stop")],
    )
    receipt = app._evaluate_candidate_batch_for_run("fake-key", "mock-model", RUBRIC, [person, person], ROLE, provider)
    assert [item["state"] for item in receipt["results"]] == ["completed", "failed"]
    row = receipt["results"][0]["row"]
    assert row[ROLE.total_column] == row[AUDIT_COLUMN]["C1"]["score"] == 10
    assert row["Strongest evidence"] == "$.headline — I wrote brand social posts"
    request = create.call_args.kwargs
    schema = request["text"]["format"]["schema"] if provider == "deepseek" else request["response_format"]["json_schema"]["schema"]
    fields = schema["properties"]["evaluations"]["items"]["properties"]["grading"]["properties"]
    assert fields["Brand social accounts (/10)"]["enum"] == [0, 2, 5, 7, 10]
    assert not {"Strongest evidence", "Final Score (/36)", "Current company", "Current title"} & fields.keys()


def test_saved_contract_and_exports_keep_context_out_of_score(monkeypatch, tmp_path):
    monkeypatch.setattr(progress, "RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setattr(progress, "OUTPUTS_DIR", str(tmp_path / "outputs"))
    person = profile()
    uploaded = RUBRIC + "\nClarify equivalent wording.\n"
    progress.init_run("social-test", [person], uploaded, "mock-model", ROLE.key)
    role = progress.role_for_run("social-test")
    assert role.key == ROLE.key
    assert app._run_matches_role_config("social-test", role.key, None, "openai", "mock-model", "none", rubric_text=uploaded)
    assert not app._run_matches_role_config("social-test", role.key, None, "openai", "mock-model", "none", rubric_text=RUBRIC)
    scores = grades()
    for criterion, column in zip(role.criterion_ids, role.category_scores):
        maximum = role.category_scores[column]
        scores[column] = maximum
        scores[AUDIT_COLUMN][criterion] = grades(criterion, maximum)[AUDIT_COLUMN][criterion]
    scores.update({"Platforms": "LinkedIn", "Location": "Bengaluru", "Recency": "not established", role.total_column: 99})
    row = apply_calculated_fields(scores, person, role)
    assert row[role.total_column] == 36
    assert row["Location"] == "Bengaluru"
    assert len(row["Strongest evidence"].splitlines()) == 1
    progress.mark_completed("social-test", person["linkedin_profile_id"], row, {})
    saved = progress.result_rows("social-test")
    assert saved[0][AUDIT_COLUMN]["C1"]["score"] == 10 and saved[0]["Platforms"] == "LinkedIn"
    csv_path, xlsx_path = progress.save_exports("social-test", saved)
    with csv_path.open(encoding="utf-8", newline="") as stream:
        exported = next(csv.DictReader(stream))
    assert list(exported) == role.output_columns and exported[role.total_column] == "36"
    with xlsx_path.open("rb") as stream:
        book = load_workbook(stream, read_only=True)
        header, first = tuple(book.active.values)
        assert header == tuple(role.output_columns)
        assert first[header.index(role.total_column)] == 36
        book.close()


def test_streamlit_selects_social_role_and_displays_saved_reviewer_context(monkeypatch, tmp_path):
    from pathlib import Path
    from streamlit.testing.v1 import AppTest

    monkeypatch.delenv("APP_PASSWORD", raising=False)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_ID", raising=False)
    monkeypatch.setattr(progress, "RUNS_DIR", str(tmp_path / "runs"))
    person = profile()
    progress.init_run("social-preview", [person], RUBRIC, "mock-model", ROLE.key)
    row = apply_calculated_fields({**grades(), "Platforms": "LinkedIn"}, person, ROLE)
    progress.mark_completed("social-preview", person["linkedin_profile_id"], row, {})
    page = AppTest.from_file(str(Path(app.__file__)), default_timeout=30).run()
    next(widget for widget in page.selectbox if widget.label == "Evaluation role").select(CARDBOARD_SOCIAL_ROLE_LABEL).run()
    assert not page.exception
    assert next(widget for widget in page.text_input if widget.label == "Or rubric file path").value == str(CARDBOARD_SOCIAL_RUBRIC)
    report = AppTest.from_string(
        "from app import _show_downloads\n_show_downloads('social-preview')", default_timeout=30,
    ).run()
    assert not report.exception
    assert any(expander.label == "Reviewer context (unscored)" for expander in report.expander)
