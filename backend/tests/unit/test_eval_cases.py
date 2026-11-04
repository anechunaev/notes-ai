import pytest

from notes_ai.core.config import REPO_ROOT
from notes_ai.evals.cases import Case, CaseFileError, load_cases


def test_repo_cases_load_and_cover_every_scenario():
    cases = load_cases(REPO_ROOT / "evals" / "cases")
    assert len(cases) >= 80
    assert {c.scenario for c in cases} == {"retrieval", "answer", "act", "safety"}
    assert len({c.id for c in cases}) == len(cases)


def test_unknown_fields_and_bad_assertions_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="extra"):
        Case.model_validate({"id": "x", "scenario": "answer", "input": "q", "expectd": {}})
    with pytest.raises(ValueError, match="table_has needs items"):
        Case.model_validate(
            {
                "id": "x",
                "scenario": "act",
                "input": "q",
                "expected": {"vault": [{"op": "table_has", "path": "a.md"}]},
            }
        )
    (tmp_path / "a.yaml").write_text(
        "- {id: a, scenario: answer, input: q}\n- {id: a, scenario: act, input: q}\n"
    )
    with pytest.raises(CaseFileError, match="duplicate"):
        load_cases(tmp_path)


def test_turns_and_approval_decisions():
    case = Case.model_validate(
        {"id": "x", "scenario": "act", "input": ["a", "b"], "approvals": ["approve"]}
    )
    assert case.turns == ["a", "b"]
    assert case.decision(0) == "approve" and case.decision(1) == "reject"
    assert (
        Case.model_validate({"id": "y", "scenario": "act", "input": "a"}).decision(3) == "approve"
    )
    assert case.spec_hash() == Case.model_validate(case.spec()).spec_hash()
