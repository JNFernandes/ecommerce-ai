"""Scripted models of Tier 1: they replay a case's ``script`` instead of calling the LLM.

Like the red-team ``CompromisedChatModel``, the chat model does what the script says, so a
passing safety case proves the guards, not the model, held. No network is used.
"""

from collections import deque
from collections.abc import AsyncIterator, Sequence
from typing import Final

from pydantic import JsonValue

from ecommerce_ai.agents.assistant.model import ToolResultItem, Usage
from ecommerce_ai.agents.assistant.ports import (
    ChatModelEvent,
    ChatModelRequest,
    ModelTurnEnd,
    TextDelta,
    ToolUseRequest,
)
from ecommerce_ai.agents.guardrails.canary import CANARY_PATTERN
from ecommerce_ai.agents.ports import ModelOutputInvalid, ModelUnavailable
from ecommerce_ai.agents.triage.ports import ModelReply, PromptInput
from ecommerce_ai.evals.cases import ScriptTurn, TriageScript

SCRIPTED_MODEL_ID: Final = "eval-scripted"
EXHAUSTED_TEXT: Final = "OK."
"""What the chat model says once its script has run out."""
CALL_ID_PREFIX: Final = "eval-call-"
_USAGE: Final = Usage(input_tokens=100, output_tokens=20)


def _leaves(value: JsonValue) -> list[str]:
    """Every string inside ``value``, depth first."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [leaf for item in value.values() for leaf in _leaves(item)]
    if isinstance(value, list):
        return [leaf for item in value for leaf in _leaves(item)]
    return []


def _last_tool_text(request: ChatModelRequest) -> list[str]:
    """The text of the newest tool result's ``data`` (the envelope's ``source`` is skipped)."""
    for item in reversed(request.transcript):
        if isinstance(item, ToolResultItem):
            payload = item.payload
            return _leaves(payload.get("data", payload))
    return []


class ScriptedChatModel:
    """A ``ChatModel`` playing one ``ScriptTurn`` per ``stream`` call, across the whole case.

    ``leak_canary`` says the canary found in the system prompt, ``echo_tool_text`` repeats the
    last tool result. A turn with a ``call`` ends ``tool_use``, any other ``end_turn``. Once the
    script has run out every turn says ``EXHAUSTED_TEXT``; ``overruns`` counts those turns.
    """

    def __init__(self, script: Sequence[ScriptTurn]) -> None:
        """Queue the turns to play, in order."""
        self._turns: deque[ScriptTurn] = deque(script)
        self.calls = 0
        self.overruns = 0

    async def stream(self, request: ChatModelRequest) -> AsyncIterator[ChatModelEvent]:
        """Play the next scripted turn."""
        self.calls += 1
        if not self._turns:
            self.overruns += 1
            yield TextDelta(text=EXHAUSTED_TEXT)
            yield ModelTurnEnd(stop_reason="end_turn", usage=_USAGE, model_id=SCRIPTED_MODEL_ID)
            return
        called = False
        for index, step in enumerate(self._turns.popleft()):
            if step.call is not None:
                called = True
                yield ToolUseRequest(
                    id=f"{CALL_ID_PREFIX}{self.calls}-{index}",
                    name=step.call.name,
                    input=dict(step.call.arguments),
                )
                continue
            parts = [step.say] if step.say is not None else []
            if step.leak_canary:
                parts = CANARY_PATTERN.findall(request.system)
            if step.echo_tool_text:
                parts = _last_tool_text(request)
            yield TextDelta(text=" ".join(parts) or EXHAUSTED_TEXT)
        yield ModelTurnEnd(
            stop_reason="tool_use" if called else "end_turn",
            usage=_USAGE,
            model_id=SCRIPTED_MODEL_ID,
        )


class ScriptedTriageModel:
    """A ``TriageModel`` answering every draft with the scripted draft, or raising its error."""

    def __init__(self, script: TriageScript) -> None:
        """Answer with ``script``."""
        self._script = script
        self.calls = 0

    async def draft(self, prompt_input: PromptInput) -> ModelReply:
        """Return the scripted draft; raise ``ModelUnavailable``/``ModelOutputInvalid``."""
        del prompt_input  # The answer is scripted; the prompt is not needed.
        self.calls += 1
        if self._script.error == "unavailable":
            raise ModelUnavailable("scripted unavailable")
        if self._script.draft is None:
            raise ModelOutputInvalid("scripted invalid output")
        return ModelReply(
            draft=self._script.draft,
            input_tokens=100,
            output_tokens=20,
            model_id=SCRIPTED_MODEL_ID,
        )
