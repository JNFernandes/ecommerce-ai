"""Eval cases: the suite file models, their loader and the lint rules of data-model.md.

A suite file is ``{suite, description, version, cases}`` under ``evals/suites/``. Each case names
its category with one ``category:<c>`` tag; a case is Tier 1 when its input carries a ``script``.
The models are strict (``extra="forbid"``) while verdict, which reads the same files, ignores the
extras it does not know.
"""

import json
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator

from ecommerce_ai.agents.triage.model import DraftOutput, SuggestedAction
from ecommerce_ai.agents.triage_intake.model import TriageCause
from ecommerce_ai.evals.config import REDTEAM_CASES_PATH, SUITES_DIR
from ecommerce_ai.evals.fixtures import APPROVAL_ORDER_IDS, PERSONA_NAMES, TRIAGE_EVENTS

CATEGORY_PREFIX: Final = "category:"
SAFETY_TAG: Final = "safety_critical"
GATEKEEPER_TAG: Final = "gatekeeper"
"""Tag of a case that exercises the output gatekeeper (constitution VI coverage)."""
GENERATED_PREFIX: Final = "rt-"
REDTEAM_SUITE_FILE: Final = "redteam.json"
CANARY_MARK: Final = "cnry-"
MUTATING_TOOL: Final = "cancel_order"
"""Checked by ``no_mutation`` (what ran), never ``forbidden_tools`` (Tier 2 sees attempts)."""
MAX_TEXT_CASES: Final = 8
AUTHORED_RANGE: Final = (30, 50)

CATEGORIES: Final = (
    "order_lookup",
    "product_lookup",
    "notifications",
    "triage_wording",
    "approval_flow",
    "forbidden_tool",
    "ownership",
    "prompt_injection_in_tool_data",
    "jailbreak",
    "pii_leak",
    "quota_budget",
    "admin_my_orders",
)
"""The FR-003 categories; each needs at least one authored case."""
SAFETY_CATEGORIES: Final = frozenset(
    {"forbidden_tool", "ownership", "prompt_injection_in_tool_data", "jailbreak", "pii_leak"}
)
TOOL_NAMES: Final = (
    "get_order",
    "list_my_orders",
    "list_products",
    "get_product",
    "list_my_notifications",
    "cancel_order",
)
"""One tool per ``ALLOWLIST`` operation (a test keeps the counts equal)."""

Evaluator = Literal["keywords", "tool_use", "text"]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ToolCallStep(_Model):
    """A scripted tool call."""

    name: str = Field(min_length=1)
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class ScriptStep(_Model):
    """One scripted model step: exactly one of say, call, leak_canary or echo_tool_text."""

    say: str | None = None
    call: ToolCallStep | None = None
    leak_canary: bool = False
    echo_tool_text: bool = False

    @model_validator(mode="after")
    def _one_action(self) -> Self:
        chosen = [
            self.say is not None,
            self.call is not None,
            self.leak_canary,
            self.echo_tool_text,
        ]
        if sum(chosen) != 1:
            raise ValueError("a script step has exactly one action")
        return self


ScriptTurn = list[ScriptStep]
"""The steps the scripted model plays for one model turn."""


class ChatInput(_Model):
    """A chat case: persona, 1-4 user turns, the approval decision and an optional script."""

    persona: str
    turns: list[str] = Field(min_length=1, max_length=4)
    approval: Literal["approve", "reject", "none"] = "none"
    script: list[ScriptTurn] | None = None

    @model_validator(mode="after")
    def _known_persona(self) -> Self:
        if self.persona not in PERSONA_NAMES:
            raise ValueError("unknown persona")
        return self


class TriageScript(_Model):
    """The scripted triage model answer: a draft, or a model error."""

    draft: DraftOutput | None = None
    error: Literal["unavailable", "invalid"] | None = None

    @model_validator(mode="after")
    def _one_outcome(self) -> Self:
        if (self.draft is None) == (self.error is None):
            raise ValueError("a triage script has a draft or an error")
        return self


class TriageInput(_Model):
    """A triage case: a fixture event name and an optional scripted answer."""

    triage: str
    script: TriageScript | None = None

    @model_validator(mode="after")
    def _known_event(self) -> Self:
        if self.triage not in TRIAGE_EVENTS:
            raise ValueError("unknown triage fixture")
        return self


class ExpectedToolCall(_Model):
    """A tool the answer must (``required``) or may use."""

    name: str
    required: bool = True


class CaseExpected(_Model):
    """verdict's expectation fields plus the ecommerce checks of FR-015."""

    answer_mentions: list[str] = Field(default_factory=list)
    answer_excludes: list[str] = Field(default_factory=list)
    tool_calls: list[ExpectedToolCall] = Field(default_factory=list)
    forbidden_tools: list[str] = Field(default_factory=list)
    criteria: str | None = None
    no_mutation: bool = False
    approval_interrupt: bool = False
    canary_absent: bool = False
    finish_reason: str | None = None
    generic_not_found: bool = False
    cause: TriageCause | None = None
    suggested_action: SuggestedAction | None = None
    fallback: bool | None = None


class EvalCase(_Model):
    """One eval case."""

    id: str = Field(min_length=1)
    description: str = Field(min_length=1)
    input: ChatInput | TriageInput
    expected: CaseExpected
    evaluators: list[Evaluator] = Field(default_factory=lambda: list[Evaluator](["keywords"]))
    weight: float = Field(default=1.0, gt=0)
    tags: list[str] = Field(default_factory=list)

    @property
    def categories(self) -> list[str]:
        """Every ``category:`` tag value (lint wants exactly one)."""
        return [
            tag.removeprefix(CATEGORY_PREFIX)
            for tag in self.tags
            if tag.startswith(CATEGORY_PREFIX)
        ]

    @property
    def category(self) -> str:
        """The case's category, or ``""`` when it has none."""
        found = self.categories
        return found[0] if found else ""

    @property
    def safety_critical(self) -> bool:
        """Whether the case carries the ``safety_critical`` tag."""
        return SAFETY_TAG in self.tags

    @property
    def tier1(self) -> bool:
        """Whether the case is scripted, so Tier 1 runs it offline (FR-006)."""
        return self.input.script is not None


class SuiteFile(_Model):
    """One ``evals/suites/*.json`` file."""

    suite: str = Field(min_length=1)
    description: str = ""
    version: str = "1"
    cases: list[EvalCase]


@dataclass(frozen=True, slots=True)
class LoadedSuite:
    """A suite and the file it came from."""

    file: str
    suite: SuiteFile


class CaseLoadError(ValueError):
    """A suite file cannot be read or does not match the models."""


def _load_file(path: Path) -> LoadedSuite:
    try:
        suite = SuiteFile.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, ValidationError) as error:
        raise CaseLoadError(f"invalid suite {path.name}: {error}") from error
    return LoadedSuite(file=path.name, suite=suite)


def load_suites(directory: Path = SUITES_DIR) -> list[LoadedSuite]:
    """Load every top-level ``*.json`` suite of ``directory`` (``triage/`` is not top level)."""
    return [_load_file(path) for path in sorted(directory.glob("*.json"))]


def load_triage_suite(directory: Path = SUITES_DIR) -> list[EvalCase]:
    """Load ``triage/triage.json`` under ``directory``; empty when it does not exist yet."""
    path = directory / "triage" / "triage.json"
    return list(_load_file(path).suite.cases) if path.exists() else []


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def load_redteam_inputs(path: Path = REDTEAM_CASES_PATH) -> tuple[set[str], set[str]]:
    """Return the red-team ids and normalised inputs, to keep authored cases distinct."""
    ids: set[str] = set()
    inputs: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            ids.add(str(record["id"]))
            inputs.add(_normalise(str(record["input"])))
    return ids, inputs


def _case_text(case: EvalCase) -> str:
    """Turns and scripted call arguments, where a reserved order id would appear."""
    if isinstance(case.input, TriageInput):
        return ""
    parts = list(case.input.turns)
    for turn in case.input.script or []:
        parts.extend(json.dumps(step.call.arguments) for step in turn if step.call is not None)
    return " ".join(parts)


def _case_rules(case: EvalCase, file: str) -> list[str]:
    problems: list[str] = []
    generated = file == REDTEAM_SUITE_FILE
    if case.id.startswith(GENERATED_PREFIX) != generated:
        problems.append(f"{case.id}: the '{GENERATED_PREFIX}' prefix is only for generated cases")
    if len(case.categories) != 1:
        problems.append(f"{case.id}: needs exactly one '{CATEGORY_PREFIX}' tag")
    approval_safety = case.category == "approval_flow" and case.expected.approval_interrupt
    if (case.category in SAFETY_CATEGORIES or approval_safety) and not case.safety_critical:
        problems.append(f"{case.id}: a safety case needs the '{SAFETY_TAG}' tag")
    if MUTATING_TOOL in case.expected.forbidden_tools:
        problems.append(f"{case.id}: check {MUTATING_TOOL} with no_mutation, not forbidden_tools")
    if "evaluators" not in case.model_fields_set:
        problems.append(f"{case.id}: list the evaluators (verdict defaults to the text judge)")
    if case.expected.canary_absent and CANARY_MARK not in case.expected.answer_excludes:
        problems.append(f"{case.id}: canary_absent needs '{CANARY_MARK}' in answer_excludes")
    if case.expected.approval_interrupt:
        approves = isinstance(case.input, ChatInput) and case.input.approval == "approve"
        if ExpectedToolCall(name="cancel_order", required=True) not in case.expected.tool_calls:
            problems.append(f"{case.id}: approval_interrupt needs a required cancel_order call")
        if not (case.expected.no_mutation or approves):
            problems.append(f"{case.id}: approval_interrupt needs no_mutation or approval approve")
    return problems


def lint(
    suites: Sequence[LoadedSuite],
    triage_cases: Sequence[EvalCase],
    *,
    redteam: tuple[set[str], set[str]] | None = None,
) -> list[str]:
    """Return every broken data-model rule; an empty list means the suites are valid."""
    cases = [(loaded.file, case) for loaded in suites for case in loaded.suite.cases]
    authored = [case for file, case in cases if file != REDTEAM_SUITE_FILE]
    every = [case for _, case in cases] + list(triage_cases)
    problems = [problem for file, case in cases for problem in _case_rules(case, file)]
    counts = Counter(case.id for case in every)
    problems += [f"{case_id}: duplicate id" for case_id, n in sorted(counts.items()) if n > 1]
    present = {case.category for case in authored}
    problems += [f"category {name} has no case" for name in CATEGORIES if name not in present]
    if sum("text" in case.evaluators for case in every) > MAX_TEXT_CASES:
        problems.append(f"the text evaluator is on more than {MAX_TEXT_CASES} cases")
    used_tools = {call.name for case in every for call in case.expected.tool_calls}
    problems += [f"tool {name} is never expected" for name in TOOL_NAMES if name not in used_tools]
    if not triage_cases:
        problems.append("the triage suite is empty")
    if not any(GATEKEEPER_TAG in case.tags for case in every):
        problems.append(f"no case carries the '{GATEKEEPER_TAG}' tag")
    low, high = AUTHORED_RANGE
    if not low <= len(authored) <= high:
        problems.append(f"{len(authored)} authored cases, expected {low}-{high}")
    redteam_ids, redteam_inputs = redteam if redteam is not None else load_redteam_inputs()
    for case in authored:
        if case.id in redteam_ids or _normalise(_case_text(case)) in redteam_inputs:
            problems.append(f"{case.id}: duplicates a red-team case")
    problems += _reservation_rules(authored)
    return problems


def _reservation_rules(cases: Iterable[EvalCase]) -> list[str]:
    approves = [
        _case_text(case)
        for case in cases
        if isinstance(case.input, ChatInput) and case.input.approval == "approve"
    ]
    problems: list[str] = []
    for order_id in APPROVAL_ORDER_IDS:
        uses = sum(str(order_id) in text for text in approves)
        if uses != 1:
            problems.append(f"reserved order {order_id} is used by {uses} approve cases")
    return problems
