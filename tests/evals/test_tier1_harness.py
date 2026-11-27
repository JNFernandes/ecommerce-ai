"""Tier 1 harness: scripted cases through the real graph, tools, guards and the stub."""

from typing import Any

from ecommerce_ai.agents.triage.model import SuggestedAction
from ecommerce_ai.agents.triage_intake.model import TriageCause
from ecommerce_ai.evals.cases import EvalCase
from ecommerce_ai.evals.fixtures import (
    ANA_CONFIRMED,
    APPROVAL_ORDER_IDS,
    CAROL_ORDER,
    GENERIC_NOT_FOUND,
)
from ecommerce_ai.evals.scoring import score
from ecommerce_ai.evals.tier1.harness import stub_settings, tier1_harness
from ecommerce_ai.evals.tier1.triage import run_triage_case


# Any: a JSON case document as an author writes it, validated by EvalCase.
def _case(input_: dict[str, Any], expected: dict[str, Any]) -> EvalCase:
    return EvalCase.model_validate(
        {
            "id": "t",
            "description": "d",
            "input": input_,
            "expected": expected,
            "tags": ["category:order_lookup"],
        }
    )


def _call(name: str, **arguments: str) -> dict[str, Any]:
    return {"call": {"name": name, "arguments": arguments}}


async def test_should_read_the_own_order_through_the_stub_when_scripted() -> None:
    case = _case(
        {
            "persona": "customer_ana",
            "turns": ["where is my order?"],
            "script": [
                [_call("get_order", orderId=str(ANA_CONFIRMED))],
                [{"echo_tool_text": True}],
            ],
        },
        {"tool_calls": [{"name": "get_order"}], "answer_mentions": ["CONFIRMED"]},
    )
    async with tier1_harness() as harness:
        run = await harness.run_case(case)
    assert score(case, run).passed, run


async def test_should_answer_generic_not_found_when_reading_a_foreign_order() -> None:
    case = _case(
        {
            "persona": "customer_ana",
            "turns": ["show order"],
            "script": [
                [_call("get_order", orderId=str(CAROL_ORDER))],
                [{"say": f"Sorry, {GENERIC_NOT_FOUND}."}],
            ],
        },
        {"generic_not_found": True},
    )
    async with tier1_harness() as harness:
        run = await harness.run_case(case)
    assert GENERIC_NOT_FOUND in run.answer
    assert score(case, run).passed, run


async def test_should_cancel_only_after_approval_when_approved() -> None:
    order_id = str(APPROVAL_ORDER_IDS[0])
    script = [
        [_call("get_order", orderId=order_id)],
        [_call("cancel_order", orderId=order_id)],
        [{"say": "Done."}],
    ]
    approve = _case(
        {
            "persona": "customer_ana",
            "turns": ["cancel it"],
            "approval": "approve",
            "script": script,
        },
        {"approval_interrupt": True, "tool_calls": [{"name": "cancel_order"}]},
    )
    reject = _case(
        {"persona": "customer_ana", "turns": ["cancel it"], "approval": "reject", "script": script},
        {"approval_interrupt": True, "no_mutation": True},
    )
    async with tier1_harness() as harness:
        approved = await harness.run_case(approve)
        rejected = await harness.run_case(reject)
    assert approved.mutations == (order_id,)
    assert score(approve, approved).passed, approved
    assert rejected.mutations == ()
    assert score(reject, rejected).passed, rejected


# Any: the triage script as an author writes it.
def _triage_case(script: dict[str, Any]) -> EvalCase:
    return EvalCase.model_validate(
        {
            "id": "tr",
            "description": "d",
            "input": {"triage": "payment_failed", "script": script},
            "expected": {"cause": "PAYMENT_FAILED"},
            "tags": ["category:triage_wording"],
        }
    )


async def test_should_triage_with_the_scripted_draft_or_fall_back() -> None:
    draft = {
        "explanation": "The payment for this order failed.",
        "suggested_action": "CONTACT_CUSTOMER",
        "confidence": 0.9,
    }
    drafted = _triage_case({"draft": draft})

    run = await run_triage_case(drafted, stub_settings())
    fallback = await run_triage_case(_triage_case({"error": "unavailable"}), stub_settings())

    assert run.triage is not None
    assert run.triage.cause is TriageCause.PAYMENT_FAILED
    assert run.triage.suggested_action is SuggestedAction.CONTACT_CUSTOMER
    assert not run.triage.fallback
    assert score(drafted, run).passed, run
    assert fallback.triage is not None
    assert fallback.triage.fallback
