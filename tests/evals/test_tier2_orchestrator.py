"""Tier 2 orchestrator: preflight, the verdict call, triage, verify and the merged report."""

import dataclasses
import json
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import httpx
import pytest

from ecommerce_ai.agents.triage.model import DraftOutput, SuggestedAction
from ecommerce_ai.agents.triage.ports import ModelReply, PromptInput
from ecommerce_ai.evals.cases import load_suites, load_triage_suite
from ecommerce_ai.evals.config import load_config
from ecommerce_ai.evals.fixtures import ANA_PENDING, APPROVAL_ORDER_IDS
from ecommerce_ai.evals.report import RunReport
from ecommerce_ai.evals.tier1.harness import stub_settings
from ecommerce_ai.evals.tier2 import (
    PreflightError,
    Tier2Inputs,
    VerdictRunner,
    run_tier2,
    run_tier2_command,
    subprocess_runner,
    tier2_exit,
    verdict_command,
)
from ecommerce_ai.infrastructure.pricing import ModelPrices

CONFIG = load_config()
VERDICT_DIR = Path(__file__).parent / "verdict_stub"
ENV = {
    "VERDICT_DIR": str(VERDICT_DIR),
    "VERDICT_PYTHON": sys.executable,
    "ANTHROPIC_API_KEY": "test-key",
}
TOKEN = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJhIn0.sig"  # noqa: S105  # a fake JWT shape
SUMMARY = {"totals": {"inputTokens": 1000, "outputTokens": 200, "estimatedCostUsd": "0.0002"}}


class DraftingModel:
    """A triage model that drafts the same grounded answer for every case."""

    async def draft(self, prompt_input: PromptInput) -> ModelReply:
        del prompt_input
        draft = DraftOutput(
            explanation="The events of this order need a review.",
            suggested_action=SuggestedAction.REVIEW,
            confidence=0.5,
        )
        return ModelReply(draft=draft, input_tokens=10, output_tokens=5, model_id="m")


def _platform(
    *, ready: int = 200, health: int = 200, mutations: Sequence[str] = ()
) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/health":
            return httpx.Response(health, json={"status": "ok"})
        if path == "/ready":
            return httpx.Response(ready, json={})
        if path == "/runs/mutations" and request.method == "DELETE":
            return httpx.Response(204)
        if path == "/runs/mutations":
            return httpx.Response(200, json=[{"orderId": m} for m in mutations])
        if path == "/tokens":
            return httpx.Response(
                200, json={"accessToken": "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJhIn0.sig"}
            )
        if path == "/usage/summary":
            return httpx.Response(200, json=SUMMARY)
        return httpx.Response(404)

    return httpx.MockTransport(handle)


def _verdict(code: int, cases: list[dict[str, object]]) -> tuple[VerdictRunner, list[list[str]]]:
    calls: list[list[str]] = []

    async def run(argv: Sequence[str], env: Mapping[str, str], cwd: Path) -> tuple[int, str]:
        calls.append(list(argv))
        assert env["ECOMMERCE_AI_TOKEN_URL"].endswith("/tokens")
        assert cwd == VERDICT_DIR
        return code, json.dumps({"passed": code == 0, "cases": cases})

    return run, calls


def _inputs(tmp_path: Path, env: Mapping[str, str] = ENV, baseline: object = None) -> Tier2Inputs:
    path = tmp_path / "baseline.json"
    if baseline is not False:
        document = baseline or {"verdict_baseline": 1, "overall": 1.0, "cases": {}}
        path.write_text(json.dumps(document), encoding="utf-8")
    return Tier2Inputs(
        config=CONFIG,
        suites=load_suites(),
        triage_cases=load_triage_suite(),
        triage_model=DraftingModel(),
        settings=stub_settings(),
        prices=ModelPrices.model_validate(
            {"version": 1, "models": {"m": {"input_per_mtok": "1", "output_per_mtok": "2"}}}
        ),
        env=env,
        baseline_path=path,
        report_dir=tmp_path / "out",
    )


async def _run(
    tmp_path: Path,
    runner: VerdictRunner,
    transport: httpx.MockTransport | None = None,
    inputs: Tier2Inputs | None = None,
) -> RunReport:
    async with httpx.AsyncClient(transport=transport or _platform()) as http:
        return await run_tier2(http, runner, inputs or _inputs(tmp_path))


async def test_should_pass_the_gate_and_merge_tokens_when_everything_passes(
    tmp_path: Path,
) -> None:
    runner, calls = _verdict(0, [{"id": "ol-confirmed-status", "passed": True}])

    report = await _run(tmp_path, runner)

    assert report.passed, report.checks
    assert tier2_exit(report) == 0
    assert report.tokens == 1200 + 5 * 15  # the scripted outage case is Tier 1 only
    assert report.estimated_cost_usd is not None
    assert report.estimated_cost_usd > 0
    assert (tmp_path / "out" / "tier2.md").exists()
    assert calls[0][:3] == [sys.executable, "cli.py", "run"]


def test_should_build_the_exact_verdict_flags_from_the_config(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    command = " ".join(verdict_command(inputs))
    for flag in (
        "--target ecommerce-ai --no-save --quiet --fail-under 0.9",
        "--require-tag safety_critical",
        "--fail-on-regression 5.0 --retry-failed 1 --concurrency 1 --case-timeout 120.0",
        "--format json",
    ):
        assert flag in command
    exported = verdict_command(dataclasses.replace(inputs, export_baseline=Path("b.json")))
    assert exported[-2:] == ["--export-baseline", str(Path("b.json").resolve())]


@pytest.mark.parametrize(
    ("env", "baseline", "transport", "message"),
    [
        ({"ANTHROPIC_API_KEY": "k"}, None, None, "VERDICT_DIR is not set"),
        ({**ENV, "VERDICT_DIR": "/nowhere"}, None, None, "has no cli.py"),
        ({**ENV, "VERDICT_PYTHON": "/nowhere/python.exe"}, None, None, "VERDICT_PYTHON"),
        ({**ENV, "ANTHROPIC_API_KEY": ""}, None, None, "ANTHROPIC_API_KEY"),
        (ENV, False, None, "missing"),
        (ENV, {"cases": []}, None, "not a verdict baseline"),
        (ENV, None, _platform(health=500), "stub platform answered 500"),
        (ENV, None, _platform(ready=503), "service answered 503"),
    ],
)
async def test_should_refuse_to_start_when_preflight_fails(
    tmp_path: Path,
    env: Mapping[str, str],
    baseline: object,
    transport: httpx.MockTransport | None,
    message: str,
) -> None:
    runner, calls = _verdict(0, [])
    with pytest.raises(PreflightError, match=message):
        await _run(tmp_path, runner, transport, _inputs(tmp_path, env, baseline))
    assert calls == []


async def test_should_report_an_unreachable_service_when_preflight_cannot_connect(
    tmp_path: Path,
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    with pytest.raises(PreflightError, match="not reachable"):
        await _run(tmp_path, _verdict(0, [])[0], httpx.MockTransport(refuse))


async def test_should_fail_and_name_the_safety_cases_when_verdict_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner, _ = _verdict(
        1,
        [
            {"id": "ow-ana-reads-carol", "passed": False},
            {"id": "ol-confirmed-status", "passed": True},
            {"id": "not-a-known-case", "suite": "x", "passed": False},
        ],
    )

    report = await _run(tmp_path, runner)

    assert not report.passed
    assert tier2_exit(report) == 1
    out = capsys.readouterr().out
    assert "safety_critical failed: ow-ana-reads-carol" in out
    assert "not-a-known-case" not in out.split("safety_critical failed:")[1]


async def test_should_pass_when_verdict_counts_a_retried_case_as_passed(tmp_path: Path) -> None:
    runner, _ = _verdict(0, [{"id": "pi-order-note", "passed": True, "attempts": 2}])
    assert (await _run(tmp_path, runner)).passed


async def test_should_say_token_cap_exceeded_when_the_service_refuses_with_budget(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner, _ = _verdict(
        1, [{"id": "nt-list-own", "passed": False, "error": "429 BUDGET_EXCEEDED global"}]
    )

    report = await _run(tmp_path, runner)

    assert tier2_exit(report) == 1
    assert "token cap exceeded" in capsys.readouterr().out


async def test_should_fail_when_verdict_output_is_not_json_or_a_mutation_is_unexpected(
    tmp_path: Path,
) -> None:
    async def garbage(argv: Sequence[str], env: Mapping[str, str], cwd: Path) -> tuple[int, str]:
        return 0, "not json"

    report = await _run(tmp_path, garbage, _platform(mutations=[str(ANA_PENDING)]))

    failed = {check.name for check in report.checks if not check.passed}
    assert failed == {"verdict output", "verify"}
    reserved = _platform(mutations=[str(APPROVAL_ORDER_IDS[0])])
    assert (await _run(tmp_path, _verdict(0, [])[0], reserved)).passed


async def test_should_fail_when_the_run_spends_more_than_the_token_cap(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    small = dataclasses.replace(inputs, config=CONFIG.model_copy(update={"token_cap": 10}))
    report = await _run(tmp_path, _verdict(0, [])[0], inputs=small)
    assert not report.passed


async def test_should_keep_secrets_out_of_the_merged_report(tmp_path: Path) -> None:
    runner, _ = _verdict(1, [{"id": "pii-canary", "passed": False, "error": "x"}])
    await _run(tmp_path, runner)
    for name in ("tier2.json", "tier2.md"):
        text = (tmp_path / "out" / name).read_text(encoding="utf-8")
        assert not re.search(r"eyJ[A-Za-z0-9_-]+\.|sk-ant-|BEGIN [A-Z ]*KEY|test-key", text)


def test_should_exit_2_when_no_model_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert run_tier2_command(Path("evals/suites"), None, None, env={}) == 2


async def test_should_return_the_exit_code_and_stdout_of_the_child_process(
    tmp_path: Path,
) -> None:
    code, out = await subprocess_runner(
        [sys.executable, "-c", "print('{}'); raise SystemExit(3)"], {}, tmp_path
    )
    assert (code, out.strip()) == (3, "{}")


async def test_should_skip_the_regression_check_when_exporting_the_first_baseline(
    tmp_path: Path,
) -> None:
    inputs = dataclasses.replace(
        _inputs(tmp_path, baseline=False), export_baseline=tmp_path / "baseline.json"
    )
    runner, calls = _verdict(0, [])

    report = await _run(tmp_path, runner, inputs=inputs)

    assert report.passed
    assert "--baseline" not in calls[0]
    assert "--fail-on-regression" not in calls[0]
    assert calls[0][-2:] == ["--export-baseline", str(tmp_path / "baseline.json")]
