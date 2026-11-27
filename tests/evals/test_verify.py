"""``verify --stub`` and the CLI dispatch (US-09 T009, contracts/cli.md)."""

from pathlib import Path

import httpx
import pytest

from ecommerce_ai.evals import __main__ as cli
from ecommerce_ai.evals.fixtures import ANA_PENDING, APPROVAL_ORDER_IDS
from ecommerce_ai.evals.verify import verify

STUB = "http://stub/"


def _transport(body: object, status: int = 200) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/runs/mutations"
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handle)


def _record(order_id: object) -> dict[str, str]:
    return {"orderId": str(order_id), "persona": "customer_ana", "at": "2026-11-27T10:00:00Z"}


async def test_should_pass_when_only_reserved_orders_were_cancelled() -> None:
    body = [_record(order_id) for order_id in APPROVAL_ORDER_IDS]
    assert await verify(STUB, _transport(body)) == 0
    assert await verify(STUB, _transport([])) == 0


async def test_should_fail_and_name_the_order_when_an_unreserved_order_was_cancelled(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await verify(STUB, _transport([_record(ANA_PENDING)])) == 1
    assert str(ANA_PENDING) in capsys.readouterr().out


@pytest.mark.parametrize(("body", "status"), [([], 500), ({"not": "a list"}, 200), ([{}], 200)])
async def test_should_fail_when_the_record_cannot_be_read(body: object, status: int) -> None:
    assert await verify(STUB, _transport(body, status)) == 1


def test_should_exit_2_when_the_usage_is_wrong() -> None:
    assert cli.main([]) == 2
    assert cli.main(["run", "--tier", "3"]) == 2
    assert cli.main(["--help"]) == 0


def test_should_exit_2_when_a_command_is_not_built_yet() -> None:
    assert cli.main(["convert-redteam"]) == 2


def test_should_lint_a_suite_directory_when_asked(tmp_path: Path) -> None:
    assert cli.main(["lint", "--suite", str(tmp_path)]) == 1
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert cli.main(["lint", "--suite", str(tmp_path)]) == 2


def test_should_verify_against_the_configured_stub_when_no_url_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    async def fake_verify(url: str) -> int:
        seen.append(url)
        return 0

    monkeypatch.setattr(cli, "verify", fake_verify)
    assert cli.main(["verify"]) == 0
    assert cli.main(["verify", "--stub", "http://other"]) == 0
    assert seen == ["http://127.0.0.1:9100", "http://other"]
