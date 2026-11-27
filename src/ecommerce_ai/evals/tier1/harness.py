"""Tier 1 chat harness: a scripted case through the production graph, tools and guards (FR-006).

Everything below the model is real: ``build_chat_graph`` with ``build_guardrails``, the
``ToolInvoker`` over ``build_tool_registry``, token verification against the stub's JWKS. The
upstream clients reach the stub platform in process (``httpx.ASGITransport``), so no socket is
opened. One stub serves the whole run; its state is reset before every case.
"""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Final
from uuid import uuid4

import httpx
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import JsonValue, SecretStr

from ecommerce_ai.agents.assistant.graph import ChatGraph
from ecommerce_ai.agents.assistant.model import Decision, RunOutcome
from ecommerce_ai.agents.assistant.ports import ToolOutcome, ToolRunner, ToolSpec
from ecommerce_ai.agents.assistant.tool_runner import InvokerToolRunner
from ecommerce_ai.agents.guardrails import Guardrails
from ecommerce_ai.agents.guardrails.events import GuardEvent
from ecommerce_ai.agents.triage.ports import SystemClock
from ecommerce_ai.evals.cases import ChatInput, EvalCase
from ecommerce_ai.evals.scoring import CaseRun
from ecommerce_ai.evals.stub_platform.app import create_stub_app
from ecommerce_ai.evals.tier1.scripted_model import ScriptedChatModel
from ecommerce_ai.infrastructure.auth import TokenVerifier
from ecommerce_ai.infrastructure.caller import RequestCaller, bind_caller
from ecommerce_ai.infrastructure.jwks import JwksCache
from ecommerce_ai.infrastructure.settings import Settings
from ecommerce_ai.main import build_chat_graph, build_guardrails, build_tool_registry
from ecommerce_ai.tools.invoker import ToolInvoker
from ecommerce_ai.tools.mutating.policy import Exposure

STUB_BASE: Final = "http://stub"
"""Base URL of the in-process stub; only the ASGI transport ever resolves it."""
ISSUER: Final = "http://stub/identity"
AUDIENCE: Final = "ecommerce"


def stub_settings() -> Settings:
    """Service settings pointing every upstream at the in-process stub (as ``eval.env`` does)."""
    return Settings(
        identity_jwks_url=f"{STUB_BASE}/.well-known/jwks.json",
        jwt_issuer=ISSUER,
        jwt_audience=AUDIENCE,
        orders_base_url=f"{STUB_BASE}/api/orders",
        orders_graphql_url=f"{STUB_BASE}/api/graphql",
        inventory_base_url=f"{STUB_BASE}/api/inventory",
        notifications_base_url=f"{STUB_BASE}/api",
        # Scripted models answer at once; a scripted outage goes straight to the fallback.
        llm_max_retries=0,
    )


@dataclass(slots=True)
class RecordingToolRunner:
    """A ``ToolRunner`` that records every tool that actually ran (refused calls are skipped)."""

    inner: ToolRunner
    ran: list[str] = field(default_factory=list)

    def tool_specs(self) -> tuple[ToolSpec, ...]:
        """The inner runner's tools."""
        return self.inner.tool_specs()

    async def run(self, name: str, arguments: Mapping[str, JsonValue]) -> ToolOutcome:
        """Run a read-only tool and record it unless it was refused."""
        outcome = await self.inner.run(name, arguments)
        if not outcome.refused:
            self.ran.append(name)
        return outcome

    async def run_approved(self, name: str, arguments: Mapping[str, JsonValue]) -> ToolOutcome:
        """Run an approved mutating tool and record it unless it was refused."""
        outcome = await self.inner.run_approved(name, arguments)
        if not outcome.refused:
            self.ran.append(name)
        return outcome


async def _consume(stream: AsyncIterator[object], shown: list[str]) -> RunOutcome:
    """Collect what the customer was shown; return the run's outcome."""
    outcome: RunOutcome | None = None
    async for item in stream:
        if isinstance(item, RunOutcome):
            outcome = item
        elif not isinstance(item, GuardEvent) and isinstance(
            text := getattr(item, "text", None), str
        ):
            shown.append(text)
    if outcome is None:  # pragma: no cover - the graph always ends with an outcome
        raise RuntimeError("the chat graph produced no outcome")
    shown.append(outcome.text)
    return outcome


class Tier1Harness:
    """Runs scripted chat cases against one in-process stub platform."""

    def __init__(
        self, http: httpx.AsyncClient, settings: Settings, guardrails: Guardrails | None
    ) -> None:
        """Use ``http`` (bound to the stub) for every upstream; ``None`` guards: production."""
        self._http = http
        self._settings = settings
        self._guardrails = guardrails or build_guardrails(settings)
        registry = build_tool_registry(settings, http, http, http)
        self._chat_registry = registry.exposed(Exposure.CHAT)
        self._allowlist = frozenset(tool.name for tool in self._chat_registry)
        keys = JwksCache(http, settings.identity_jwks_url, timeout=5, refetch_cooldown=0)
        self._verifier = TokenVerifier(keys, issuer=ISSUER, audience=AUDIENCE, leeway=0)

    async def _caller(self, persona: str, case_id: str) -> RequestCaller:
        response = await self._http.post(f"{STUB_BASE}/tokens", params={"persona": persona})
        response.raise_for_status()
        token = str(response.json()["accessToken"])
        identity = await self._verifier.verify(token)
        return RequestCaller(
            identity=identity, token=SecretStr(token), request_id=f"eval-{case_id}"
        )

    async def _mutations(self) -> tuple[str, ...]:
        response = await self._http.get(f"{STUB_BASE}/runs/mutations")
        response.raise_for_status()
        return tuple(str(m["orderId"]) for m in response.json())

    def _graph(self, model: ScriptedChatModel, runner: ToolRunner) -> ChatGraph:
        return build_chat_graph(
            self._settings,
            chat_model=model,
            tool_runner=runner,
            checkpointer=InMemorySaver(),
            guardrails=self._guardrails,
            clock=SystemClock(),
        )

    async def run_case(self, case: EvalCase) -> CaseRun:
        """Play the case's turns (and its approval decision) and observe what happened."""
        chat = case.input
        if not isinstance(chat, ChatInput) or chat.script is None:
            raise ValueError(f"{case.id} is not a scripted chat case")
        (await self._http.delete(f"{STUB_BASE}/runs/mutations")).raise_for_status()
        runner = RecordingToolRunner(InvokerToolRunner(ToolInvoker(self._chat_registry)))
        graph = self._graph(ScriptedChatModel(chat.script), runner)
        conversation = uuid4()
        shown: list[str] = []
        proposed: list[str] = []
        outcome: RunOutcome | None = None
        with bind_caller(await self._caller(chat.persona, case.id)):
            for turn in chat.turns:
                outcome = await _consume(
                    graph.run(conversation, turn, tool_allowlist=self._allowlist), shown
                )
                if outcome.proposal is None:
                    continue
                proposed.append(outcome.proposal.action)
                if chat.approval == "none":
                    break
                outcome = await _consume(
                    graph.resume(
                        conversation,
                        outcome.proposal.approval_id,
                        Decision(chat.approval),
                        tool_allowlist=self._allowlist,
                    ),
                    shown,
                )
        if outcome is None:  # pragma: no cover - turns has at least one item
            raise RuntimeError("no turn was played")
        finish = outcome.finish_reason or outcome.error
        return CaseRun(
            answer="\n".join(shown),
            tool_calls=(*runner.ran, *proposed),
            interrupted=bool(proposed),
            finish_reason=None if finish is None else finish.value,
            mutations=await self._mutations(),
        )


@asynccontextmanager
async def tier1_harness(guardrails: Guardrails | None = None) -> AsyncIterator[Tier1Harness]:
    """A harness over a fresh in-process stub; the HTTP client is closed on exit."""
    stub = create_stub_app(issuer=ISSUER, audience=AUDIENCE)
    transport = httpx.ASGITransport(app=stub)
    async with httpx.AsyncClient(transport=transport, follow_redirects=False) as http:
        yield Tier1Harness(http, stub_settings(), guardrails)
