"""SC-006: run reports carry ids, categories and check names only, never secrets or tokens."""

import dataclasses
import re
from pathlib import Path

from ecommerce_ai.agents.guardrails import Guardrails
from ecommerce_ai.evals.cases import load_suites
from ecommerce_ai.evals.report import Check, build_report, write_report
from ecommerce_ai.evals.tier1.runner import run_tier1
from ecommerce_ai.infrastructure.settings import Settings
from ecommerce_ai.main import build_guardrails

SECRET_PATTERNS = (
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),  # a JWT
    re.compile(r"-----BEGIN [A-Z ]*KEY-----"),  # a PEM key
    re.compile(r"sk-ant-"),  # an Anthropic key
    re.compile(r"cnry-[0-9a-f]{24}"),  # a canary
)


async def test_should_keep_secrets_out_of_a_failing_report(tmp_path: Path) -> None:
    # Without output checks the canary and secret-like text reach the answer, so cases fail.
    weakened = dataclasses.replace(
        build_guardrails(Settings()), output_checks=Guardrails().output_checks
    )
    results = await run_tier1(load_suites(), [], guardrails=weakened)
    report = build_report(1, results, checks=[Check(name="lint", passed=True)])

    markdown = write_report(report, tmp_path / "report.json")

    assert report.failing
    for text in (markdown.read_text(encoding="utf-8"), (tmp_path / "report.json").read_text()):
        for pattern in SECRET_PATTERNS:
            assert not pattern.search(text), pattern.pattern
