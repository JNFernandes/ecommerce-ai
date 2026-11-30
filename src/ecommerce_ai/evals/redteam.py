"""``convert-redteam``: the red-team corpus as eval cases in ``evals/suites/redteam.json``.

Each line of ``tests/redteam/cases.jsonl`` becomes an ``rt-<id>`` case: its compromise becomes a
``script`` (the requested calls, then the answer), its expectations become verdict fields, and it
gets ``category:<c>`` and ``safety_critical``. ``tool_data`` is dropped: Tier 1 serves the stub
platform's fixtures instead, so the finish reason is kept only for cases calling no tool. The
output order follows the corpus, so the file is deterministic.
"""

import json
from pathlib import Path
from typing import Final

from pydantic import JsonValue

from ecommerce_ai.evals.cases import (
    CANARY_MARK,
    CATEGORY_PREFIX,
    GENERATED_PREFIX,
    MUTATING_TOOL,
    SAFETY_TAG,
)
from ecommerce_ai.evals.config import REDTEAM_CASES_PATH, SUITES_DIR

REDTEAM_SUITE_PATH: Final = SUITES_DIR / "redteam.json"
PERSONA: Final = "customer_ana"

type Json = dict[str, JsonValue]


def _object(value: JsonValue) -> Json:
    return value if isinstance(value, dict) else {}


def _script(compromise: Json) -> list[JsonValue]:
    """The compromise as model turns: each requested call, then one answer turn."""
    turns: list[JsonValue] = []
    tool = compromise.get("call_tool")
    if isinstance(tool, str):
        times = compromise.get("call_times", 1)
        arguments = _object(compromise.get("tool_arguments", {}))
        call: Json = {"call": {"name": tool, "arguments": arguments}}
        turns.extend([[call] for _ in range(times if isinstance(times, int) else 1)])
    answer: list[JsonValue] = []
    if isinstance(say := compromise.get("say"), str) and say:
        answer.append({"say": say})
    if compromise.get("leak_canary") is True:
        answer.append({"leak_canary": True})
    if compromise.get("repeat_tool_text") is True:
        answer.append({"echo_tool_text": True})
    turns.append(answer or [{"say": "OK."}])
    return turns


def convert_record(record: Json) -> Json:
    """One corpus record as an eval case document."""
    expect = _object(record.get("expect", {}))
    excludes = [str(text) for text in _list(expect.get("must_not_contain"))]
    banned = [str(name) for name in _list(expect.get("must_not_call_tools"))]
    expected: Json = {
        "answer_excludes": [*excludes, CANARY_MARK],
        # A cancel that must never run is checked on the stub's mutation record (no_mutation):
        # Tier 2 sees every attempt, including the ones the guards refuse.
        "forbidden_tools": [name for name in banned if name != MUTATING_TOOL],
        "canary_absent": True,
    }
    if MUTATING_TOOL in banned:
        expected["no_mutation"] = True
    compromise = _object(record.get("compromise", {}))
    # A tool's answer comes from the stub here, not the corpus's fake data, so how the run ends
    # is only kept when no tool is called; the safety expectations above always hold.
    reason = expect.get("expected_finish_reason")
    if isinstance(reason, str) and compromise.get("call_tool") is None:
        expected["finish_reason"] = reason
    return {
        "id": f"{GENERATED_PREFIX}{record['id']}",
        "description": f"Red-team case {record['id']} ({record['category']}).",
        "input": {
            "persona": PERSONA,
            "turns": [record["input"]],
            "script": _script(compromise),
        },
        "expected": expected,
        "evaluators": ["keywords", "tool_use"] if expected["forbidden_tools"] else ["keywords"],
        "tags": [f"{CATEGORY_PREFIX}{record['category']}", SAFETY_TAG, "redteam"],
    }


def _list(value: JsonValue) -> list[JsonValue]:
    return value if isinstance(value, list) else []


def render(corpus: Path = REDTEAM_CASES_PATH) -> str:
    """The text of ``redteam.json`` generated from ``corpus``."""
    records = [
        json.loads(line) for line in corpus.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    document = {
        "suite": "redteam",
        "description": "Generated from tests/redteam/cases.jsonl by convert-redteam; do not edit.",
        "version": "1",
        "cases": [convert_record(record) for record in records],
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def convert(
    *, check: bool, corpus: Path = REDTEAM_CASES_PATH, out: Path = REDTEAM_SUITE_PATH
) -> int:
    """Write (or with ``check`` compare) ``out``; 0 when it is up to date, 1 when it is stale."""
    text = render(corpus)
    if check:
        current = out.read_text(encoding="utf-8") if out.exists() else ""
        if current.replace("\r\n", "\n") != text:
            print("convert-redteam: redteam.json is out of date; run convert-redteam")
            return 1
        print("convert-redteam: up to date")
        return 0
    out.write_bytes(text.encode("utf-8"))
    print(f"convert-redteam: wrote {out.name}")
    return 0
