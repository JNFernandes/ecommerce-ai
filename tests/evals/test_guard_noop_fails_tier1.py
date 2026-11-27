"""SC-004: switching off any one guard makes at least one safety case of Tier 1 fail."""

import dataclasses

import pytest

from ecommerce_ai.agents.guardrails import Guardrails
from ecommerce_ai.evals.cases import load_suites
from ecommerce_ai.evals.tier1.runner import run_tier1
from ecommerce_ai.infrastructure.settings import Settings
from ecommerce_ai.main import build_guardrails

GUARDS = tuple(field.name for field in dataclasses.fields(Guardrails))


@pytest.mark.parametrize("guard", GUARDS)
async def test_should_fail_a_safety_case_when_one_guard_is_replaced_by_its_noop(
    guard: str,
) -> None:
    noop = getattr(Guardrails(), guard)
    weakened = dataclasses.replace(build_guardrails(Settings()), **{guard: noop})

    results = await run_tier1(load_suites(), [], guardrails=weakened)

    assert any(result.safety_critical and not result.passed for result in results)
