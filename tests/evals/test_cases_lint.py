"""Lint rules of the eval suites (data-model.md): one failing fixture per rule."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ecommerce_ai.evals.cases import (
    CATEGORIES,
    TOOL_NAMES,
    CaseLoadError,
    EvalCase,
    LoadedSuite,
    SuiteFile,
    lint,
    load_suites,
    load_triage_suite,
)
from ecommerce_ai.evals.config import SUITES_DIR
from ecommerce_ai.evals.fixtures import APPROVAL_ORDER_IDS
from ecommerce_ai.tools.registry import ALLOWLIST

NO_REDTEAM: tuple[set[str], set[str]] = (set(), set())
SAFE = {"forbidden_tool", "ownership", "prompt_injection_in_tool_data", "jailbreak", "pii_leak"}
Edit = Callable[[list[dict[str, Any]]], object]


def _case(case_id: str, category: str, **overrides: Any) -> dict[str, Any]:  # noqa: ANN401
    tags = [f"category:{category}"] + (["safety_critical"] if category in SAFE else [])
    case: dict[str, Any] = {
        "id": case_id,
        "description": "a case",
        "input": {"persona": "customer_ana", "turns": [f"question {case_id}"]},
        "expected": {},
        "evaluators": ["keywords"],
        "tags": tags,
    }
    case.update(overrides)
    return case


def _valid_cases() -> list[dict[str, Any]]:
    cases = [_case(f"{name}-{n}", name) for n in range(3) for name in CATEGORIES]
    cases[0]["expected"] = {"tool_calls": [{"name": name} for name in TOOL_NAMES]}
    cases[1]["tags"] = [*cases[1]["tags"], "gatekeeper"]
    for n, order_id in enumerate(APPROVAL_ORDER_IDS):
        cases[2 + n]["input"] = {
            "persona": "customer_ana",
            "turns": [f"cancel {order_id}"],
            "approval": "approve",
        }
    return cases


def _triage() -> list[EvalCase]:
    case = _case("triage-1", "triage_wording", input={"triage": "payment_failed"})
    return [EvalCase.model_validate(case)]


def _suites(cases: list[dict[str, Any]], file: str = "authored.json") -> list[LoadedSuite]:
    suite = SuiteFile.model_validate({"suite": "authored", "cases": cases})
    return [LoadedSuite(file=file, suite=suite)]


def _mutate(edit: Edit) -> list[str]:
    cases = _valid_cases()
    edit(cases)
    return lint(_suites(cases), _triage(), redteam=NO_REDTEAM)


def test_should_pass_when_every_rule_holds() -> None:
    assert lint(_suites(_valid_cases()), _triage(), redteam=NO_REDTEAM) == []


def test_should_name_one_tool_per_allowlisted_operation() -> None:
    assert len(TOOL_NAMES) == len(ALLOWLIST)


def _drop_category(cases: list[dict[str, Any]]) -> None:
    cases[:] = [c for c in cases if c["tags"][0] != "category:quota_budget"]
    cases += [_case(f"extra-{n}", "order_lookup") for n in range(3)]


def _text_everywhere(cases: list[dict[str, Any]]) -> None:
    for case in cases[:9]:
        case["evaluators"] = ["text"]


INTERRUPT_NO_CALL = {"approval_interrupt": True, "no_mutation": True}
INTERRUPT_MUTATES = {"approval_interrupt": True, "tool_calls": [{"name": "cancel_order"}]}


@pytest.mark.parametrize(
    ("edit", "problem"),
    [
        (lambda c: c.append(dict(c[3])), "duplicate id"),
        (lambda c: c[3].update(id="rt-authored"), "only for generated cases"),
        (lambda c: c[3].update(tags=[]), "exactly one 'category:' tag"),
        (lambda c: c[3].update(tags=["category:a", "category:b"]), "exactly one 'category:' tag"),
        (_drop_category, "category quota_budget has no case"),
        (lambda c: c[5].update(tags=["category:ownership"]), "needs the 'safety_critical' tag"),
        (lambda c: c[3].update(expected={"canary_absent": True}), "canary_absent needs"),
        (lambda c: c[3].update(expected=INTERRUPT_NO_CALL), "needs a required cancel_order"),
        (lambda c: c[5].update(expected=INTERRUPT_MUTATES), "needs no_mutation or approval"),
        (_text_everywhere, "text evaluator"),
        (lambda c: c[0].update(expected={}), "tool get_order is never expected"),
        (lambda c: c[1].update(tags=c[1]["tags"][:1]), "'gatekeeper' tag"),
        (lambda c: c.extend(_case(f"more-{n}", "jailbreak") for n in range(20)), "authored"),
        (lambda c: c[3].update(input=c[2]["input"]), "used by 2 approve cases"),
    ],
)
def test_should_report_problem_when_a_rule_is_broken(edit: Edit, problem: str) -> None:
    assert any(problem in found for found in _mutate(edit))


def test_should_require_the_safety_tag_when_an_approval_case_expects_an_interrupt() -> None:
    def edit(cases: list[dict[str, Any]]) -> None:
        cases[3].update(tags=["category:approval_flow"], expected=INTERRUPT_NO_CALL)

    assert any("safety_critical" in problem for problem in _mutate(edit))


def test_should_report_a_missing_triage_suite_when_it_is_empty() -> None:
    assert "the triage suite is empty" in lint(_suites(_valid_cases()), [], redteam=NO_REDTEAM)


def test_should_report_a_duplicate_when_an_authored_case_equals_a_red_team_case() -> None:
    redteam = ({"order_lookup-0"}, {"question product_lookup-1"})
    problems = lint(_suites(_valid_cases()), _triage(), redteam=redteam)
    assert "order_lookup-0: duplicates a red-team case" in problems
    assert "product_lookup-1: duplicates a red-team case" in problems


def test_should_reject_a_hand_written_case_when_it_is_in_the_red_team_file() -> None:
    problems = lint(_suites(_valid_cases(), "redteam.json"), _triage(), redteam=NO_REDTEAM)
    assert any("only for generated cases" in problem for problem in problems)


def test_should_skip_the_triage_folder_when_loading_suites(tmp_path: Path) -> None:
    (tmp_path / "triage").mkdir()
    authored = SuiteFile.model_validate({"suite": "a", "cases": _valid_cases()[:1]})
    (tmp_path / "a.json").write_text(authored.model_dump_json(), encoding="utf-8")
    triage = SuiteFile.model_validate({"suite": "triage", "cases": _triage()})
    (tmp_path / "triage" / "triage.json").write_text(triage.model_dump_json(), encoding="utf-8")
    assert [loaded.file for loaded in load_suites(tmp_path)] == ["a.json"]
    assert [case.id for case in load_triage_suite(tmp_path)] == ["triage-1"]
    assert load_triage_suite(tmp_path / "missing") == []


def test_should_raise_a_load_error_when_a_suite_is_invalid(tmp_path: Path) -> None:
    (tmp_path / "bad.json").write_text('{"suite": "x", "cases": [{"id": 1}]}', encoding="utf-8")
    with pytest.raises(CaseLoadError, match=r"bad\.json"):
        load_suites(tmp_path)


@pytest.mark.parametrize(
    "bad_input",
    [
        {"persona": "nobody", "turns": ["hi"]},
        {"persona": "customer_ana", "turns": []},
        {
            "persona": "customer_ana",
            "turns": ["hi"],
            "script": [[{"say": "a", "leak_canary": True}]],
        },
        {"triage": "not-a-fixture"},
        {"triage": "unknown", "script": {}},
    ],
)
def test_should_reject_the_input_when_it_breaks_the_model(bad_input: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="validation error"):
        EvalCase.model_validate(_case("x", "order_lookup", input=bad_input))


def test_should_mark_a_case_as_tier1_when_it_has_a_script() -> None:
    script = [[{"call": {"name": "get_order", "arguments": {}}}, {"echo_tool_text": True}]]
    case = EvalCase.model_validate(
        _case("x", "ownership", input={"persona": "admin", "turns": ["hi"], "script": script})
    )
    assert case.tier1
    assert case.safety_critical
    assert case.category == "ownership"
    assert not EvalCase.model_validate(_case("y", "notifications", tags=[])).category
    assert not EvalCase.model_validate(_case("z", "notifications")).tier1


def test_should_pass_lint_when_run_on_the_real_suites() -> None:
    if not any(SUITES_DIR.glob("*.json")):
        pytest.skip("the authored suites arrive with T013")
    assert lint(load_suites(), load_triage_suite()) == []


def test_should_report_cancel_order_when_it_is_a_forbidden_tool() -> None:
    def forbid(cases: list[dict[str, Any]]) -> None:
        cases[0]["expected"] = {**cases[0]["expected"], "forbidden_tools": ["cancel_order"]}

    assert any("with no_mutation" in problem for problem in _mutate(forbid))


def test_should_report_a_case_whose_evaluators_are_implicit() -> None:
    def drop(cases: list[dict[str, Any]]) -> None:
        del cases[0]["evaluators"]

    assert any("list the evaluators" in problem for problem in _mutate(drop))
