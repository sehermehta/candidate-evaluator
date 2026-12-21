import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import app
from candidate_evaluator import lucio_visual, openai_scoring
from candidate_evaluator.extractor import candidate_input_issue
from candidate_evaluator.roles import get_role_profile, role_options
from candidate_evaluator.rubric_contract import rubric_input_issue
from candidate_evaluator.validation import apply_calculated_fields


ROLE = get_role_profile(lucio_visual.ROLE_KEY)
RUBRIC = Path(app._default_rubric_path(ROLE.key)).read_text(encoding="utf-8")


def load_candidate(**fields):
    profile = {"name": "Sample Designer", "public_identifier": "sample-designer", **fields}
    upload = SimpleNamespace(getvalue=lambda: json.dumps({"items": [profile]}).encode())
    candidates, rubric = app._load_inputs(upload, "", None, app._default_rubric_path(ROLE.key), ROLE.key)
    assert rubric == RUBRIC
    return candidates[0]


def test_builtin_role_and_bundled_rubric():
    assert role_options()[ROLE.label] == ROLE.key
    assert ROLE.model_grading_columns == list(lucio_visual.SCORES)
    assert rubric_input_issue(RUBRIC, ROLE) == ""
    assert rubric_input_issue(RUBRIC.replace("maximum total: 47", "maximum total: 48"), ROLE)
    assert rubric_input_issue(RUBRIC.replace("15, 10, 5, 0", "15, 10, 4, 0", 1), ROLE)
    assert rubric_input_issue("", ROLE)


def test_profile_evidence_includes_creative_signals_and_excludes_pedigree():
    candidate = load_candidate(
        headline="Motion Designer", summary="Designed pitch decks",
        skills=[{"name": "Midjourney"}, "Figma"],
        work_experience=[
            {"role": "Visual Designer", "company": "Employer", "description": "Edited reels",
             "skills": ["CapCut"]},
            {"role": "Visual Designer", "company": "Employer", "description": "Edited reels",
             "skills": ["CapCut"]},
        ],
        projects=[{"name": "Photography project"}],
        featured_items=[{"title": "Brand visuals", "description": "Presentation design"}],
        certifications=["Premiere Pro", {"name": "Animation course"}],
        education=[{"name": "University not used for scoring"}],
    )
    payload = openai_scoring._candidate_payload(candidate, ROLE)
    assert payload["Headline"] == "Motion Designer"
    assert payload["About"] == "Designed pitch decks"
    assert set(payload["Skills"]) == {"Midjourney", "Figma"}
    assert payload["Experience"] == [
        {"position_or_title": "Visual Designer", "description": "Edited reels", "experience_skills": ["CapCut"]},
    ]
    assert payload["Projects"][0]["name"] == "Photography project"
    assert payload["Featured"][0]["title"] == "Brand visuals"
    assert [item["title"] for item in payload["Certifications"]] == ["Premiere Pro", "Animation course"]
    assert "University" not in repr(payload) and "Employer" not in repr(payload)


def test_nested_featured_and_certification_only_profiles_are_eligible():
    candidate = load_candidate(specifics={"linkedin": {
        "featured": [{"title": "Reel and explainer editing"}],
        "licensesAndCertifications": [{"name": "Figma course"}],
    }})
    assert not candidate_input_issue(candidate, ROLE.key, ROLE.evidence_sources, skip_if_no_evidence=False)
    payload = openai_scoring._candidate_payload(candidate, ROLE)
    assert payload["Featured"][0]["title"] == "Reel and explainer editing"
    assert payload["Certifications"][0]["title"] == "Figma course"


@pytest.mark.parametrize("score", [None, "5", 5.0, True, 1, -1, 16])
def test_invalid_score_never_becomes_zero(score):
    grading = dict.fromkeys(lucio_visual.SCORES, 0)
    grading["C1"] = score
    with pytest.raises(ValueError, match="C1 must be a JSON integer"):
        apply_calculated_fields(grading, {}, ROLE)


@pytest.mark.parametrize("award_max", [False, True])
def test_total_is_calculated_locally_and_export_is_scores_only(award_max):
    candidate = load_candidate()
    scores = {key: max(tiers) if award_max else 0 for key, tiers in lucio_visual.SCORES.items()}
    row = apply_calculated_fields({**scores, ROLE.total_column: 999, "Score Rationale": "unused"}, candidate, ROLE)
    assert row[ROLE.total_column] == (47 if award_max else 0)
    csv_data = app._rows_to_csv_bytes([row], ROLE.output_columns).decode()
    assert csv_data.splitlines()[0] == "Candidate,Profile URL,C1,C2,C3,C4,C5,C6,Total (/47)"
    assert "unused" not in csv_data


@pytest.mark.parametrize("provider", ["openai", "deepseek"])
def test_provider_batch_and_score_only_schema(monkeypatch, provider):
    candidate = load_candidate(skills=["Figma"])
    scores = dict.fromkeys(lucio_visual.SCORES, 0)
    good = {**scores, "C4": 5}
    bad = {**scores, "C4": 4}
    body = json.dumps({"evaluations": [
        {"candidate_number": 1, "grading": good}, {"candidate_number": 2, "grading": bad},
    ]})
    client = Mock()
    monkeypatch.setattr(openai_scoring, "OpenAI", Mock(return_value=client))
    create = client.responses.create if provider == "deepseek" else client.chat.completions.create
    create.return_value = SimpleNamespace(
        output_text=body, choices=[SimpleNamespace(message=SimpleNamespace(content=body), finish_reason="stop")],
    )
    results = app._evaluate_candidate_batch_for_run("fake", "mock", RUBRIC, [candidate, candidate], ROLE, provider)["results"]
    assert [item["state"] for item in results] == ["completed", "failed"]
    assert results[0]["row"][ROLE.total_column] == 5
    assert "C4 must be a JSON integer" in results[1]["error"]
    request = create.call_args.kwargs
    schema = request["text"]["format"]["schema"] if provider == "deepseek" else request["response_format"]["json_schema"]["schema"]
    fields = schema["properties"]["evaluations"]["items"]["properties"]["grading"]["properties"]
    assert list(fields) == list(lucio_visual.SCORES)
    assert fields["C4"]["enum"] == [0, 3, 5]
