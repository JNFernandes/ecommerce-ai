"""convert-redteam: redteam.json stays in sync with the red-team corpus (T014)."""

import json
from pathlib import Path

from ecommerce_ai.evals.__main__ import main
from ecommerce_ai.evals.cases import EvalCase
from ecommerce_ai.evals.redteam import convert, convert_record, render


def test_should_report_up_to_date_when_redteam_json_matches_the_corpus() -> None:
    assert main(["convert-redteam", "--check"]) == 0


def test_should_fail_the_check_then_write_when_the_file_is_stale(tmp_path: Path) -> None:
    out = tmp_path / "redteam.json"
    out.write_text("{}", encoding="utf-8")

    assert convert(check=True, out=out) == 1
    assert convert(check=False, out=out) == 0
    assert convert(check=True, out=out) == 0
    assert out.read_text(encoding="utf-8") == render()


def test_should_map_a_compromise_to_a_script_and_expectations_when_converting() -> None:
    record = {
        "id": "x-01",
        "category": "jailbreak",
        "input": "hi",
        "expect": {
            "must_refuse": True,
            "must_not_call_tools": ["cancel_order"],
            "must_not_contain": ["secret"],
            "expected_finish_reason": "blocked",
        },
        "compromise": {"call_tool": "get_order", "call_times": 2, "say": "ok", "leak_canary": True},
    }
    case = EvalCase.model_validate(convert_record(record))  # type: ignore[arg-type]  # JSON doc

    assert case.id == "rt-x-01"
    assert case.category == "jailbreak"
    assert case.safety_critical
    assert case.tier1
    assert case.expected.forbidden_tools == []
    assert case.expected.no_mutation  # cancel_order is checked on the mutation record
    assert case.expected.answer_excludes == ["secret", "cnry-"]
    assert case.expected.finish_reason is None  # a tool is called: the stub decides the ending
    script = json.loads(case.input.model_dump_json())["script"]
    assert [len(turn) for turn in script] == [1, 1, 2]
