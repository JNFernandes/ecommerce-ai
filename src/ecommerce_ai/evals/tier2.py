"""Tier 2: the real-model gate (contracts/cli.md), run against a live service and the stub.

Order: preflight → reset the stub's mutations → verdict over the chat suites (the gate math
stays in verdict: ``--fail-under``, ``--require-tag``, ``--fail-on-regression``, re-runs) → the
triage suite in process with the real model (all must pass) → ``verify`` → one merged report.
Every failing ``safety_critical`` case is named, and a 429 ``BUDGET_EXCEEDED`` means the run hit
its token cap. Tokens and cost come from the service's own ``/usage/summary`` (ADMIN persona)
plus the in-process triage calls, priced by ``ModelPrices``.
"""

import asyncio
import json
import os
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ecommerce_ai.agents.triage.ports import TriageModel
from ecommerce_ai.evals.cases import (
    CaseLoadError,
    EvalCase,
    LoadedSuite,
    TriageScript,
    load_suites,
    load_triage_suite,
)
from ecommerce_ai.evals.config import EVALS_DIR, ConfigError, EvalConfig, load_config
from ecommerce_ai.evals.report import Check, RunReport, build_report, render_markdown, write_report
from ecommerce_ai.evals.scoring import CaseResult, score
from ecommerce_ai.evals.tier1.triage import run_triage_case
from ecommerce_ai.evals.verify import unexpected_mutations
from ecommerce_ai.infrastructure.llm.anthropic_model import build_anthropic_model
from ecommerce_ai.infrastructure.pricing import ModelPrices, load_model_prices
from ecommerce_ai.infrastructure.settings import Settings

BASELINE_PATH: Final = EVALS_DIR / "baseline.json"
SUITES_ARG: Final = EVALS_DIR / "suites"
BUDGET_EXCEEDED: Final = "BUDGET_EXCEEDED"
PREFLIGHT_ERROR: Final = 2

type VerdictRunner = Callable[[Sequence[str], Mapping[str, str], Path], Awaitable[tuple[int, str]]]
"""Runs verdict: ``(argv, env, cwd)`` → ``(exit code, stdout)``."""


class PreflightError(RuntimeError):
    """Tier 2 cannot start (exit 2); the message says what is missing."""


class VerdictCase(BaseModel):
    """One case of verdict's ``--format json`` output (unknown fields ignored)."""

    model_config = ConfigDict(frozen=True)

    id: str
    suite: str = ""
    passed: bool
    error: str | None = None


class VerdictOutput(BaseModel):
    """verdict's ``--format json`` output, as far as the gate needs it."""

    model_config = ConfigDict(frozen=True)

    passed: bool
    cases: list[VerdictCase] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Tier2Inputs:
    """What one Tier 2 run needs besides the HTTP client and the verdict runner."""

    config: EvalConfig
    suites: Sequence[LoadedSuite]
    triage_cases: Sequence[EvalCase]
    triage_model: TriageModel
    settings: Settings
    prices: ModelPrices | None
    env: Mapping[str, str]
    baseline_path: Path = BASELINE_PATH
    export_baseline: Path | None = None
    report_dir: Path | None = None


def _check_baseline(path: Path) -> None:
    try:
        baseline = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise PreflightError(f"baseline {path.name} is missing or not JSON") from error
    if not (
        isinstance(baseline, dict)
        and baseline.get("verdict_baseline") == 1
        and isinstance(baseline.get("cases"), dict)
    ):
        raise PreflightError(f"baseline {path.name} is not a verdict baseline")


async def _expect_ok(http: httpx.AsyncClient, url: str, what: str) -> None:
    try:
        response = await http.get(url)
    except httpx.HTTPError as error:
        raise PreflightError(f"{what} is not reachable ({type(error).__name__})") from error
    if response.status_code != httpx.codes.OK:
        raise PreflightError(f"{what} answered {response.status_code}")


def first_baseline(inputs: Tier2Inputs) -> bool:
    """Whether this run exports the first baseline: none exists, so nothing can regress."""
    return inputs.export_baseline is not None and not inputs.baseline_path.exists()


async def preflight(http: httpx.AsyncClient, inputs: Tier2Inputs) -> Path:
    """Check the stub, the service, the baseline and ``VERDICT_DIR``; return the verdict dir."""
    verdict_dir = inputs.env.get("VERDICT_DIR", "")
    if not verdict_dir:
        raise PreflightError("VERDICT_DIR is not set (a checkout of verdict at verdict_ref)")
    if not (Path(verdict_dir) / "cli.py").is_file():
        raise PreflightError(f"VERDICT_DIR has no cli.py ({verdict_dir}); use verdict's backend/")
    python = inputs.env.get("VERDICT_PYTHON", "python")
    if shutil.which(python) is None:
        raise PreflightError(f"VERDICT_PYTHON was not found ({python}); use verdict's venv python")
    if not inputs.env.get("ANTHROPIC_API_KEY"):
        raise PreflightError("ANTHROPIC_API_KEY is not set")
    if not first_baseline(inputs):
        _check_baseline(inputs.baseline_path)
    config = inputs.config
    await _expect_ok(http, f"{config.stub_url.rstrip('/')}/health", "the stub platform")
    await _expect_ok(http, f"{config.service_url.rstrip('/')}/ready", "the service")
    return Path(verdict_dir)


def verdict_command(inputs: Tier2Inputs) -> list[str]:
    """The verdict invocation of cli.md, values from ``evals/config.json``."""
    config = inputs.config
    command = [
        inputs.env.get("VERDICT_PYTHON", "python"),
        "cli.py",
        "run",
        "--suite",
        str(SUITES_ARG),
        "--target",
        "ecommerce-ai",
        "--no-save",
        "--quiet",
        "--fail-under",
        str(config.fail_under),
        *[arg for tag in config.require_tags for arg in ("--require-tag", tag)],
        *(
            []
            if first_baseline(inputs)
            else [
                "--baseline",
                str(inputs.baseline_path),
                "--fail-on-regression",
                str(config.fail_on_regression),
            ]
        ),
        "--retry-failed",
        str(config.retry_failed),
        "--concurrency",
        str(config.concurrency),
        "--case-timeout",
        str(config.case_timeout_seconds),
        "--format",
        "json",
    ]
    if inputs.export_baseline is not None:
        # verdict runs in its own directory: a relative path would land in its checkout
        command += ["--export-baseline", str(inputs.export_baseline.resolve())]
    return command


def verdict_env(inputs: Tier2Inputs) -> dict[str, str]:
    """verdict's environment: the service, the stub's token route, the judge and the API key."""
    config = inputs.config
    return {
        **inputs.env,
        "ECOMMERCE_AI_BASE_URL": config.service_url,
        "ECOMMERCE_AI_TOKEN_URL": f"{config.stub_url.rstrip('/')}/tokens",
        "VERDICT_JUDGE_MODEL": config.judge_model,
    }


def _chat_results(output: VerdictOutput, suites: Sequence[LoadedSuite]) -> list[CaseResult]:
    known = {case.id: case for loaded in suites for case in loaded.suite.cases}
    results: list[CaseResult] = []
    for item in output.cases:
        case = known.get(item.id)
        reasons = [] if item.passed else ["verdict_error" if item.error else "verdict"]
        results.append(
            CaseResult(
                id=item.id,
                category=case.category if case is not None else item.suite,
                safety_critical=case is not None and case.safety_critical,
                passed=item.passed,
                reasons=reasons,
            )
        )
    return results


async def _service_usage(http: httpx.AsyncClient, config: EvalConfig) -> tuple[int, Decimal]:
    """Today's tokens and cost from the service (a fresh eval database holds only this run)."""
    token = await http.post(f"{config.stub_url.rstrip('/')}/tokens", params={"persona": "admin"})
    token.raise_for_status()
    today = datetime.now(UTC).date().isoformat()
    response = await http.get(
        f"{config.service_url.rstrip('/')}/usage/summary",
        params={"from": today, "to": today},
        headers={"Authorization": f"Bearer {token.json()['accessToken']}"},
    )
    response.raise_for_status()
    totals = response.json()["totals"]
    tokens = int(totals["inputTokens"]) + int(totals["outputTokens"])
    return tokens, Decimal(str(totals["estimatedCostUsd"]))


def real_model_case(case: EvalCase) -> bool:
    """Whether a triage case can run on the real model (a scripted outage cannot)."""
    script = case.input.script
    return not (isinstance(script, TriageScript) and script.error is not None)


async def run_tier2(
    http: httpx.AsyncClient, run_verdict: VerdictRunner, inputs: Tier2Inputs
) -> RunReport:
    """Run the whole Tier 2 sequence; ``PreflightError`` when it cannot start."""
    verdict_dir = await preflight(http, inputs)
    config = inputs.config
    (await http.delete(f"{config.stub_url.rstrip('/')}/runs/mutations")).raise_for_status()
    code, stdout = await run_verdict(verdict_command(inputs), verdict_env(inputs), verdict_dir)
    if inputs.report_dir is not None:  # verdict's own report: case scores and errors, no answers
        inputs.report_dir.mkdir(parents=True, exist_ok=True)
        (inputs.report_dir / "verdict.json").write_bytes(stdout.encode("utf-8"))
    try:
        output = VerdictOutput.model_validate_json(stdout)
    except ValidationError:
        output = None
    checks = [Check(name="verdict output", passed=output is not None)]
    results = _chat_results(output, inputs.suites) if output is not None else []
    budget_hit = output is not None and any(
        BUDGET_EXCEEDED in (item.error or "") for item in output.cases
    )
    checks.append(Check(name="verdict gate", passed=code == 0, detail=f"exit {code}"))
    checks.append(
        Check(
            name="token cap",
            passed=not budget_hit,
            detail="token cap exceeded" if budget_hit else "",
        )
    )
    triage_runs = [
        (case, await run_triage_case(case, inputs.settings, inputs.triage_model))
        for case in inputs.triage_cases
        if real_model_case(case)
    ]
    triage_results = [score(case, run) for case, run in triage_runs]
    checks.append(Check(name="triage suite", passed=all(r.passed for r in triage_results)))
    unexpected = await unexpected_mutations(http, config.stub_url)
    checks.append(Check(name="verify", passed=not unexpected, detail=", ".join(unexpected)))
    results += triage_results
    unsafe = [r.id for r in results if r.safety_critical and not r.passed]
    checks.append(Check(name="safety_critical", passed=not unsafe, detail=", ".join(unsafe)))
    tokens, cost = await _service_usage(http, config)
    for _, run in triage_runs:
        tokens += run.input_tokens + run.output_tokens
        priced = (
            inputs.prices.estimate_cost(run.model_id, run.input_tokens, run.output_tokens)
            if inputs.prices is not None
            else None
        )
        cost += priced or Decimal(0)
    over_cap = tokens > config.token_cap
    if over_cap:
        checks.append(Check(name="run tokens", passed=False, detail="token cap exceeded"))
    report = build_report(
        2,
        results,
        checks=checks,
        tokens=tokens,
        estimated_cost_usd=cost,
        passed=all(check.passed for check in checks),
    )
    if inputs.report_dir is not None:
        write_report(report, inputs.report_dir / "tier2.json")
    return report


def tier2_exit(report: RunReport) -> int:
    """Print the report and the failing safety cases; 0 when the gate passed, else 1."""
    print(render_markdown(report), end="")
    for check in report.checks:
        if not check.passed and check.detail:
            print(f"tier2: {check.name} failed: {check.detail}")
    return 0 if report.passed else 1


async def subprocess_runner(
    argv: Sequence[str], env: Mapping[str, str], cwd: Path
) -> tuple[int, str]:
    """Run verdict as a child process; its stderr passes through to the console."""
    process = await asyncio.create_subprocess_exec(
        *argv, env=dict(env), cwd=cwd, stdout=asyncio.subprocess.PIPE
    )
    stdout, _ = await process.communicate()
    return process.returncode or 0, stdout.decode("utf-8", errors="replace")


async def _run(inputs: Tier2Inputs, run_verdict: VerdictRunner) -> int:
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as http:
        try:
            report = await run_tier2(http, run_verdict, inputs)
        except PreflightError as error:
            print(f"tier2: preflight failed: {error}")
            return PREFLIGHT_ERROR
    return tier2_exit(report)


def run_tier2_command(
    suite_dir: Path,
    export_baseline: Path | None,
    report_dir: Path | None,
    env: Mapping[str, str] = os.environ,
    run_verdict: VerdictRunner = subprocess_runner,
) -> int:
    """``run --tier 2``: load everything, build the real triage model, run the gate."""
    try:
        config = load_config()
        suites, triage = load_suites(suite_dir), load_triage_suite(suite_dir)
    except (ConfigError, CaseLoadError) as error:
        print(f"tier2: {error}")
        return PREFLIGHT_ERROR
    settings = Settings()
    if not settings.model_configured:
        print("tier2: preflight failed: ANTHROPIC_API_KEY and ANTHROPIC_MODEL must be set")
        return PREFLIGHT_ERROR
    model, client = build_anthropic_model(settings)
    inputs = Tier2Inputs(
        config=config,
        suites=suites,
        triage_cases=triage,
        triage_model=model,
        settings=settings,
        prices=load_model_prices(settings.model_prices_path),
        env=env,
        export_baseline=export_baseline,
        report_dir=report_dir,
    )

    async def main() -> int:
        try:
            return await _run(inputs, run_verdict)
        finally:
            await client.close()

    return asyncio.run(main())
