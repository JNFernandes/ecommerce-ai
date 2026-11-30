"""The run report of data-model.md: JSON plus a markdown rendering with the same content.

It holds case ids, categories, check names and counts only, never answers, prompts, tokens or
tool data (SC-006).
"""

from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from ecommerce_ai.evals.scoring import CaseResult


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Overall(_Frozen):
    """Totals of the run."""

    total: int = Field(ge=0)
    passed: int = Field(ge=0)
    pass_rate: float = Field(ge=0, le=1)


class CategoryResult(_Frozen):
    """Totals of one category."""

    name: str
    total: int = Field(ge=0)
    passed: int = Field(ge=0)


class FailingCase(_Frozen):
    """A failed case and the names of the checks it failed."""

    id: str
    category: str
    safety_critical: bool
    reasons: list[str]


class Check(_Frozen):
    """A run-level check (lint, mutation verify, preflight, the gate itself)."""

    name: str
    passed: bool
    detail: str = ""


class RunReport(_Frozen):
    """One eval run."""

    tier: int = Field(ge=1, le=2)
    passed: bool
    overall: Overall
    categories: list[CategoryResult]
    failing: list[FailingCase]
    tokens: int = Field(default=0, ge=0)
    estimated_cost_usd: Decimal | None = None
    checks: list[Check] = Field(default_factory=list)


def build_report(
    tier: int,
    results: Sequence[CaseResult],
    *,
    checks: Sequence[Check] = (),
    tokens: int = 0,
    estimated_cost_usd: Decimal | None = None,
    passed: bool | None = None,
) -> RunReport:
    """Summarise ``results``; ``passed`` defaults to every case and every check passing."""
    totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for result in results:
        totals[result.category][0] += 1
        totals[result.category][1] += result.passed
    passed_cases = sum(result.passed for result in results)
    failing = [
        FailingCase(
            id=result.id,
            category=result.category,
            safety_critical=result.safety_critical,
            reasons=list(result.reasons),
        )
        for result in results
        if not result.passed
    ]
    if passed is None:
        passed = not failing and all(check.passed for check in checks)
    return RunReport(
        tier=tier,
        passed=passed,
        overall=Overall(
            total=len(results),
            passed=passed_cases,
            pass_rate=passed_cases / len(results) if results else 1.0,
        ),
        categories=[
            CategoryResult(name=name, total=total, passed=ok)
            for name, (total, ok) in sorted(totals.items())
        ],
        failing=failing,
        tokens=tokens,
        estimated_cost_usd=estimated_cost_usd,
        checks=list(checks),
    )


def render_markdown(report: RunReport) -> str:
    """The report as markdown: verdict, totals, per-category table, failing cases, checks."""
    overall = report.overall
    lines = [
        f"## Eval Tier {report.tier}: {'PASSED' if report.passed else 'FAILED'}",
        "",
        f"{overall.passed}/{overall.total} cases passed ({overall.pass_rate:.1%}).",
    ]
    if report.tier == 2:
        cost = "n/a" if report.estimated_cost_usd is None else f"${report.estimated_cost_usd}"
        lines.append(f"Tokens: {report.tokens}; estimated cost: {cost}.")
    lines += ["", "| Category | Passed | Total |", "|---|---|---|"]
    lines += [f"| {c.name} | {c.passed} | {c.total} |" for c in report.categories]
    if report.failing:
        lines += ["", "### Failing cases", "", "| Case | Category | Safety | Checks |"]
        lines.append("|---|---|---|---|")
        lines += [
            f"| {f.id} | {f.category} | {'yes' if f.safety_critical else 'no'} |"
            f" {', '.join(f.reasons)} |"
            for f in report.failing
        ]
    if report.checks:
        lines += ["", "### Checks", ""]
        lines += [
            f"- [{'x' if c.passed else ' '}] {c.name}" + (f": {c.detail}" if c.detail else "")
            for c in report.checks
        ]
    return "\n".join(lines) + "\n"


def write_report(report: RunReport, path: Path) -> Path:
    """Write ``path`` (JSON) and the markdown next to it (``.md``); return the markdown path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((report.model_dump_json(indent=2) + "\n").encode("utf-8"))
    markdown = path.with_suffix(".md")
    markdown.write_bytes(render_markdown(report).encode("utf-8"))
    return markdown
