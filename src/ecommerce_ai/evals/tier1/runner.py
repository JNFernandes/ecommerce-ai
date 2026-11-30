"""Runs every scripted case and the triage suite offline and scores them (Tier 1, FR-006)."""

from collections.abc import Sequence

from ecommerce_ai.agents.guardrails import Guardrails
from ecommerce_ai.evals.cases import ChatInput, EvalCase, LoadedSuite
from ecommerce_ai.evals.scoring import CaseResult, score
from ecommerce_ai.evals.tier1.harness import stub_settings, tier1_harness
from ecommerce_ai.evals.tier1.triage import run_triage_case


def tier1_cases(suites: Sequence[LoadedSuite]) -> list[EvalCase]:
    """The scripted chat cases of ``suites``, in file then case order."""
    return [
        case
        for loaded in suites
        for case in loaded.suite.cases
        if isinstance(case.input, ChatInput) and case.tier1
    ]


async def run_tier1(
    suites: Sequence[LoadedSuite],
    triage_cases: Sequence[EvalCase],
    guardrails: Guardrails | None = None,
) -> list[CaseResult]:
    """Score every scripted chat case, then every scripted triage case.

    ``guardrails`` replace the production guards (the guard-coverage test swaps in a ``NOOP``).
    """
    results: list[CaseResult] = []
    async with tier1_harness(guardrails) as harness:
        for case in tier1_cases(suites):
            results.append(score(case, await harness.run_case(case)))
    settings = stub_settings()
    for case in triage_cases:
        if case.tier1:
            results.append(score(case, await run_triage_case(case, settings)))
    return results
