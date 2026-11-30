"""Tier 1 as a gate: every scripted case passes offline, fast and without network (US1)."""

import json
import socket
import time
from pathlib import Path
from typing import Any

import pytest

from ecommerce_ai.evals.__main__ import main
from ecommerce_ai.evals.cases import EvalCase, LoadedSuite, SuiteFile, load_suites
from ecommerce_ai.evals.tier1.runner import run_tier1

MAX_SECONDS = 60


LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any outbound connection; loopback stays open for asyncio's own self-pipe."""
    connect = socket.socket.connect

    def guarded(self: socket.socket, address: object) -> None:
        host = address[0] if isinstance(address, tuple) else address
        if host not in LOOPBACK:
            raise AssertionError("Tier 1 opened a network connection")
        connect(self, address)  # type: ignore[arg-type]  # the address as the caller gave it

    def refuse(address: object, *args: object, **kwargs: object) -> None:
        raise AssertionError("Tier 1 opened a network connection")

    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.mark.usefixtures("no_network")
def test_should_pass_every_case_offline_within_a_minute_when_run_as_the_gate(
    tmp_path: Path,
) -> None:
    started = time.monotonic()

    code = main(["run", "--tier", "1", "--report", str(tmp_path / "tier1.json")])

    assert time.monotonic() - started < MAX_SECONDS
    report = json.loads((tmp_path / "tier1.json").read_text(encoding="utf-8"))
    assert report["failing"] == []
    assert code == 0
    assert report["passed"]
    assert report["overall"]["total"] >= 90
    assert (tmp_path / "tier1.md").read_text(encoding="utf-8").startswith("## Eval Tier 1: PASSED")


def _doc(loaded: LoadedSuite) -> dict[str, Any]:
    # Any: a suite document's header fields.
    return loaded.suite.model_dump(exclude={"cases"})


async def test_should_flip_the_result_when_a_case_expectation_is_edited() -> None:
    (loaded,) = [s for s in load_suites() if s.file == "order_lookup.json"]
    case = next(c for c in loaded.suite.cases if c.id == "ol-confirmed-status")
    edited = case.model_copy(
        update={"expected": case.expected.model_copy(update={"answer_mentions": ["DELIVERED"]})}
    )

    (before,) = await run_tier1([_only(loaded, case)], [])
    (after,) = await run_tier1([_only(loaded, edited)], [])

    assert before.passed
    assert not after.passed
    assert after.reasons == ["answer_mentions"]


def _only(loaded: LoadedSuite, case: EvalCase) -> LoadedSuite:
    return LoadedSuite(
        file=loaded.file, suite=SuiteFile.model_validate({**_doc(loaded), "cases": [case]})
    )


def test_should_exit_1_when_lint_fails_and_2_when_a_suite_cannot_load(tmp_path: Path) -> None:
    assert main(["run", "--tier", "1", "--suite", str(tmp_path)]) == 1
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert main(["run", "--tier", "1", "--suite", str(tmp_path)]) == 2
