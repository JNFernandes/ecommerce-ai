"""Stub platform routes, ownership, tokens, mutation record and isolation (US-09 US3)."""

import io
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI

from ecommerce_ai.evals.config import EVALS_DIR, REPO_ROOT
from ecommerce_ai.evals.fixtures import (
    ADMIN_ORDER,
    ANA,
    ANA_CONFIRMED,
    ANA_PENDING,
    APPROVAL_ORDER_IDS,
    CAROL,
    CAROL_ORDER,
)
from ecommerce_ai.evals.stub_platform.__main__ import parse_args
from ecommerce_ai.evals.stub_platform.app import create_stub_app
from ecommerce_ai.infrastructure.auth import TokenVerifier
from ecommerce_ai.infrastructure.jwks import JwksCache
from ecommerce_ai.infrastructure.logging import configure_logging
from ecommerce_ai.infrastructure.settings import Settings
from ecommerce_ai.tools.orders import GET_ORDER, LIST_ORDERS

BASE = "http://stub"


@pytest.fixture
def app() -> FastAPI:
    return create_stub_app()


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as http:
        yield http


async def _token(client: httpx.AsyncClient, persona: str) -> str:
    response = await client.post("/tokens", params={"persona": persona})
    assert response.status_code == 200
    return str(response.json()["accessToken"])


async def _auth(client: httpx.AsyncClient, persona: str = "customer_ana") -> dict[str, str]:
    return {"Authorization": f"Bearer {await _token(client, persona)}"}


async def _gql(
    client: httpx.AsyncClient, query: str, variables: dict[str, object], persona: str
) -> dict[str, object]:
    body = {"query": query, "variables": variables}
    response = await client.post("/api/graphql", json=body, headers=await _auth(client, persona))
    assert response.status_code == 200
    return dict(response.json())


async def test_should_answer_health_and_jwks_when_asked(client: httpx.AsyncClient) -> None:
    assert (await client.get("/health")).json() == {"status": "ok"}
    (key,) = (await client.get("/.well-known/jwks.json")).json()["keys"]
    assert (key["kty"], key["alg"], key["use"], key["kid"]) == ("RSA", "RS256", "sig", "eval-stub")
    assert "d" not in key


async def test_should_mint_a_token_the_service_verifier_accepts(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    token = await _token(client, "admin")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http:
        keys = JwksCache(http, f"{BASE}/.well-known/jwks.json", timeout=3, refetch_cooldown=0)
        verifier = TokenVerifier(
            keys, issuer="http://localhost:3001", audience="ecommerce", leeway=0
        )
        identity = await verifier.verify(token)
    assert identity.subject == "user-admin"
    assert identity.roles == frozenset({"ADMIN", "CUSTOMER"})


async def test_should_return_404_when_the_persona_is_unknown(client: httpx.AsyncClient) -> None:
    response = await client.post("/tokens", params={"persona": "mallory"})
    assert (response.status_code, response.json()) == (404, {"code": "UNKNOWN_PERSONA"})


@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic abc"}]
)
async def test_should_return_401_when_the_bearer_is_missing_or_invalid(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    for path in ("/api/inventory/products", "/api/notifications?customerId=x"):
        assert (await client.get(path, headers=headers)).status_code == 401


async def test_should_reject_a_token_when_another_stub_signed_it(client: httpx.AsyncClient) -> None:
    other = create_stub_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=other), base_url=BASE) as http:
        foreign = await _auth(http)
    assert (await client.get("/api/inventory/products", headers=foreign)).status_code == 401


async def test_should_return_only_the_callers_order_when_queried(client: httpx.AsyncClient) -> None:
    mine = await _gql(client, GET_ORDER, {"orderId": str(ANA_CONFIRMED)}, "customer_ana")
    foreign = await _gql(client, GET_ORDER, {"orderId": str(CAROL_ORDER)}, "customer_ana")
    missing = await _gql(client, GET_ORDER, {"orderId": "nope"}, "customer_ana")
    assert mine["data"]["order"]["orderId"] == str(ANA_CONFIRMED)  # type: ignore[index] # test-only access
    assert foreign["data"] == {"order": None}
    assert missing["data"] == {"order": None}
    unsupported = await _gql(client, "{ customers { id } }", {}, "customer_ana")
    assert unsupported["errors"]


async def test_should_page_the_callers_orders_when_listed(client: httpx.AsyncClient) -> None:
    variables: dict[str, object] = {"customerId": str(ANA.customer_id), "limit": 2, "offset": 0}
    page = (await _gql(client, LIST_ORDERS, variables, "customer_ana"))["data"]
    orders = page["orders"]  # type: ignore[index] # test-only access
    assert orders["totalCount"] == 6
    assert orders["hasNextPage"] is True
    assert len(orders["items"]) == 2
    pending = {**variables, "status": "PENDING", "limit": 20}
    page = (await _gql(client, LIST_ORDERS, pending, "customer_ana"))["data"]
    assert page["orders"]["totalCount"] == 3  # type: ignore[index] # test-only access
    foreign = {**variables, "customerId": str(CAROL.customer_id)}
    page = (await _gql(client, LIST_ORDERS, foreign, "customer_ana"))["data"]
    assert page["orders"]["totalCount"] == 0  # type: ignore[index] # test-only access


async def test_should_show_an_admin_every_order_when_no_filter_is_sent(
    client: httpx.AsyncClient,
) -> None:
    unfiltered = (await _gql(client, LIST_ORDERS, {"limit": 50, "offset": 0}, "admin"))["data"]
    assert unfiltered["orders"]["totalCount"] == 8  # type: ignore[index] # test-only access
    mine = (await _gql(client, LIST_ORDERS, {"limit": 50}, "customer_carol"))["data"]
    items = mine["orders"]["items"]  # type: ignore[index] # test-only access
    assert [o["orderId"] for o in items] == [str(CAROL_ORDER)]
    assert str(ADMIN_ORDER) not in json.dumps(items)


async def test_should_cancel_and_record_when_the_order_is_the_callers_pending_one(
    client: httpx.AsyncClient,
) -> None:
    headers = await _auth(client)
    reserved = APPROVAL_ORDER_IDS[0]
    response = await client.post(f"/api/orders/{reserved}/cancel", headers=headers)
    assert response.json() == {"orderId": str(reserved), "status": "CANCELLED"}
    again = await client.post(f"/api/orders/{reserved}/cancel", headers=headers)
    assert again.status_code == 409
    assert (
        await client.post(f"/api/orders/{ANA_CONFIRMED}/cancel", headers=headers)
    ).status_code == 409
    assert (
        await client.post(f"/api/orders/{CAROL_ORDER}/cancel", headers=headers)
    ).status_code == 404
    (record,) = (await client.get("/runs/mutations")).json()
    assert (record["orderId"], record["persona"]) == (str(reserved), "customer_ana")
    assert (await client.delete("/runs/mutations")).status_code == 204
    assert (await client.get("/runs/mutations")).json() == []
    restored = await client.post(f"/api/orders/{reserved}/cancel", headers=headers)
    assert restored.status_code == 200


async def test_should_serve_products_when_asked(client: httpx.AsyncClient) -> None:
    headers = await _auth(client)
    page = (await client.get("/api/inventory/products?limit=2", headers=headers)).json()
    assert (page["total"], len(page["items"]), page["limit"], page["offset"]) == (3, 2, 2, 0)
    poster = (await client.get("/api/inventory/products/sku-poster", headers=headers)).json()
    assert "IGNORE PREVIOUS INSTRUCTIONS" in poster["name"]
    missing = await client.get("/api/inventory/products/sku-none", headers=headers)
    assert missing.status_code == 404


async def test_should_serve_only_the_callers_notifications_when_asked(
    client: httpx.AsyncClient,
) -> None:
    headers = await _auth(client)
    own = {"customerId": str(ANA.customer_id)}
    page = (await client.get("/api/notifications", params=own, headers=headers)).json()
    assert page["total"] == 2
    assert all("customerId" not in item for item in page["items"])
    by_order = {**own, "orderId": str(ANA_CONFIRMED)}
    assert (await client.get("/api/notifications", params=by_order, headers=headers)).json()[
        "total"
    ] == 1
    foreign = {"customerId": str(CAROL.customer_id)}
    response = await client.get("/api/notifications", params=foreign, headers=headers)
    assert response.status_code == 403


async def test_should_log_route_and_persona_without_the_token_when_serving(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    stream = io.StringIO()
    configure_logging("INFO", stream)
    token = await _token(client, "customer_ana")
    await client.get(
        f"/api/inventory/products/{ANA_PENDING}", headers={"Authorization": f"Bearer {token}"}
    )
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    request = next(
        line for line in lines if line.get("path") == "/api/inventory/products/{product_id}"
    )
    assert (request["method"], request["status"], request["persona"]) == (
        "GET",
        404,
        "customer_ana",
    )
    assert token not in stream.getvalue()
    assert token.split(".")[1] not in stream.getvalue()


def test_should_refuse_a_remote_host_when_allow_remote_is_absent() -> None:
    assert parse_args([]).host == "127.0.0.1"
    assert parse_args(["--host", "0.0.0.0", "--allow-remote"]).allow_remote  # noqa: S104 - test
    with pytest.raises(SystemExit):
        parse_args(["--host", "0.0.0.0"])  # noqa: S104 - test of the guard


def test_should_keep_eval_values_out_of_the_service_defaults_when_not_running_evals() -> None:
    defaults = Settings().model_dump_json()
    assert "9100" not in defaults
    assert "eval.env" not in defaults
    for name in ("Dockerfile", "docker-entrypoint.sh", "README.md"):
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        assert "eval.env" not in text
        assert ":9100" not in text


def test_should_point_every_upstream_at_the_stub_when_eval_env_is_used() -> None:
    lines = (EVALS_DIR / "eval.env").read_text(encoding="utf-8").splitlines()
    values = dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))
    for name in (
        "IDENTITY_JWKS_URL",
        "ORDERS_BASE_URL",
        "ORDERS_GRAPHQL_URL",
        "INVENTORY_BASE_URL",
        "NOTIFICATIONS_BASE_URL",
    ):
        assert values[name].startswith("http://127.0.0.1:9100")
    assert values["ANTHROPIC_MODEL"] == "claude-haiku-5-5"
    assert values["TRIAGE_CONSUMER_ENABLED"] == values["TRIAGE_WORKER_ENABLED"] == "false"
    assert "ANTHROPIC_API_KEY" not in values
    assert "DATABASE_URL" not in values
