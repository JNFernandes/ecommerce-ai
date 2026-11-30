"""Triage eval runs: a fixture event through the production triage graph and gatekeeper.

Tier 1 answers with ``ScriptedTriageModel``; Tier 2 passes the real model. The budget never
refuses (the gate measures behaviour, the run's own token cap is checked by Tier 2).
"""

from datetime import UTC, date, datetime
from uuid import NAMESPACE_URL, uuid5

from ecommerce_ai.agents.triage.model import CaseForTriage, EvidenceItem, ResultSource
from ecommerce_ai.agents.triage.ports import SystemClock, TriageModel
from ecommerce_ai.evals.cases import EvalCase, TriageInput
from ecommerce_ai.evals.fixtures import TRIAGE_EVENTS
from ecommerce_ai.evals.scoring import CaseRun, TriageObservation
from ecommerce_ai.evals.tier1.scripted_model import ScriptedTriageModel
from ecommerce_ai.infrastructure.settings import Settings
from ecommerce_ai.main import build_triage_case_graph

OCCURRED_AT = datetime(2026, 11, 1, 10, 5, tzinfo=UTC)


class UnlimitedBudget:
    """A ``TokenBudget`` that grants every reservation."""

    async def reserve(self, day: date, cap: int) -> bool:
        """Always grant."""
        del day, cap
        return True

    async def settle(self, day: date, reserved: int, actual: int) -> None:
        """Nothing to settle."""
        del day, reserved, actual


def triage_case_for(fixture: str) -> CaseForTriage:
    """The settled case of fixture event ``fixture``."""
    event = TRIAGE_EVENTS[fixture]
    payload: dict[str, object] = {"orderId": str(event.order_id)}
    if event.reason is not None:
        payload["reason"] = event.reason
    return CaseForTriage(
        case_id=uuid5(NAMESPACE_URL, f"eval-triage-{fixture}"),
        order_id=event.order_id,
        cause=event.cause,
        evidence=(
            EvidenceItem.model_validate(
                {
                    "topic": event.topic,
                    "reason": event.reason,
                    "occurred_at": OCCURRED_AT,
                    "payload": payload,
                }
            ),
        ),
    )


async def run_triage_case(
    case: EvalCase, settings: Settings, model: TriageModel | None = None
) -> CaseRun:
    """Triage the case's fixture with ``model`` (``None``: the case's script) and observe it."""
    triage = case.input
    if not isinstance(triage, TriageInput):
        raise ValueError(f"{case.id} is not a triage case")
    if model is None:
        if triage.script is None:
            raise ValueError(f"{case.id} has no triage script")
        model = ScriptedTriageModel(triage.script)
    graph = build_triage_case_graph(settings, model, UnlimitedBudget(), SystemClock())
    result = await graph.run(triage_case_for(triage.triage))
    return CaseRun(
        answer=result.explanation,
        triage=TriageObservation(
            cause=result.cause,
            suggested_action=result.suggested_action,
            fallback=result.source is ResultSource.FALLBACK_TEMPLATE,
        ),
        model_id=result.model_id,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )
