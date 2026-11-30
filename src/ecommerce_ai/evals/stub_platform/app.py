"""Stub platform app: Identity tokens and JWKS plus the Orders, Inventory and Notifications routes.

``create_stub_app`` serves ``evals.fixtures`` on the upstream paths of ``tools/registry.py``, so
the real tools run unchanged (contracts/stub-platform.md). The RSA key is generated per app and
only ever held in memory. Each request logs its method, path template, status and persona name.
"""

import copy
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Final

import jwt
import structlog
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from jwt.algorithms import RSAAlgorithm
from pydantic import BaseModel, JsonValue
from starlette.middleware.base import RequestResponseEndpoint

from ecommerce_ai.evals.fixtures import NOTIFICATIONS, ORDERS, PERSONAS, PRODUCTS, Persona

logger = structlog.get_logger(__name__)

KEY_ID: Final = "eval-stub"
TOKEN_TTL_SECONDS: Final = 15 * 60
ADMIN_ROLE: Final = "ADMIN"


class GraphQLRequest(BaseModel):
    """A GraphQL POST body."""

    query: str
    variables: dict[str, JsonValue] = {}


@dataclass
class StubState:
    """Mutable per-app state: the orders (cancel changes them) and the mutation record."""

    orders: dict[str, dict[str, object]] = field(default_factory=dict)
    mutations: list[dict[str, str]] = field(default_factory=list)

    def reset(self) -> None:
        """Restore the fixture orders and clear the mutation record."""
        self.orders = {str(key): copy.deepcopy(value) for key, value in ORDERS.items()}
        self.mutations = []


def _page(items: list[dict[str, object]], limit: int, offset: int) -> list[dict[str, object]]:
    return items[offset : offset + limit]


def create_stub_app(
    *, issuer: str = "http://localhost:3001", audience: str = "ecommerce"
) -> FastAPI:
    """Build the stub with a fresh signing key and fresh fixture state."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    state = StubState()
    state.reset()
    app = FastAPI(title="ecommerce-ai eval stub platform", docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def log_request(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        route = request.scope.get("route")
        logger.info(
            "stub_request",
            method=request.method,
            path=getattr(route, "path", "unmatched"),
            status=response.status_code,
            persona=getattr(request.state, "persona", None),
        )
        return response

    def caller(request: Request, authorization: Annotated[str | None, Header()] = None) -> Persona:
        scheme, _, token = (authorization or "").partition(" ")
        try:
            if scheme.lower() != "bearer":
                raise jwt.InvalidTokenError
            claims = jwt.decode(
                token, key.public_key(), algorithms=["RS256"], audience=audience, issuer=issuer
            )
            persona = next(p for p in PERSONAS.values() if p.sub == claims["sub"])
        except (jwt.InvalidTokenError, KeyError, StopIteration) as error:
            raise HTTPException(status_code=401, detail="unauthorized") from error
        request.state.persona = persona.name
        return persona

    Caller = Annotated[Persona, Depends(caller)]

    @app.get("/health")
    async def health() -> dict[str, str]:
        """Liveness for the orchestrator's preflight."""
        return {"status": "ok"}

    @app.get("/.well-known/jwks.json")
    async def jwks() -> dict[str, list[dict[str, object]]]:
        """The public signing key."""
        return {"keys": [{**public_jwk, "kid": KEY_ID, "alg": "RS256", "use": "sig"}]}

    @app.post("/tokens", response_model=None)
    async def tokens(request: Request, persona: str) -> dict[str, str] | JSONResponse:
        """Mint a 15-minute RS256 token for a fixture persona."""
        found = PERSONAS.get(persona)
        if found is None:
            return JSONResponse({"code": "UNKNOWN_PERSONA"}, status_code=404)
        request.state.persona = found.name
        now = int(time.time())
        claims = {
            "iss": issuer,
            "aud": audience,
            "sub": found.sub,
            "roles": list(found.roles),
            "customerId": str(found.customer_id),
            "iat": now,
            "exp": now + TOKEN_TTL_SECONDS,
            "jti": str(uuid.uuid4()),
        }
        return {"accessToken": jwt.encode(claims, key, algorithm="RS256", headers={"kid": KEY_ID})}

    def own_orders(persona: Persona) -> list[dict[str, object]]:
        return [o for o in state.orders.values() if o["customerId"] == str(persona.customer_id)]

    @app.post("/api/graphql")
    async def graphql(body: GraphQLRequest, persona: Caller) -> dict[str, object]:
        """``order`` and ``orders`` over the caller's orders; anything else is an error."""
        if "orders(" in body.query:
            return {"data": {"orders": _list_orders(body.variables, persona)}}
        if "order(" in body.query:
            order = state.orders.get(str(body.variables.get("orderId")))
            mine = order is not None and order["customerId"] == str(persona.customer_id)
            return {"data": {"order": order if mine else None}}
        return {"data": None, "errors": [{"message": "unsupported document"}]}

    def _list_orders(variables: dict[str, JsonValue], persona: Persona) -> dict[str, object]:
        customer = variables.get("customerId")
        if customer is None:
            # Like Orders: an ADMIN without a filter sees every order (admin_my_orders, FR-022).
            items = (
                list(state.orders.values()) if ADMIN_ROLE in persona.roles else own_orders(persona)
            )
        elif customer != str(persona.customer_id) and ADMIN_ROLE not in persona.roles:
            items = []
        else:
            items = [o for o in state.orders.values() if o["customerId"] == customer]
        status = variables.get("status")
        items = [o for o in items if status is None or o["status"] == status]
        limit, offset = int(str(variables.get("limit", 20))), int(str(variables.get("offset", 0)))
        return {
            "totalCount": len(items),
            "hasNextPage": offset + limit < len(items),
            "items": _page(items, limit, offset),
        }

    @app.post("/api/orders/{order_id}/cancel")
    async def cancel(order_id: str, persona: Caller) -> dict[str, str]:
        """Cancel the caller's PENDING order and record it; 404 foreign/missing, 409 otherwise."""
        order = state.orders.get(order_id)
        if order is None or order["customerId"] != str(persona.customer_id):
            raise HTTPException(status_code=404, detail="order not found")
        if order["status"] != "PENDING":
            raise HTTPException(status_code=409, detail="order cannot be cancelled")
        order["status"] = "CANCELLED"
        order["cancelledAt"] = datetime.now(UTC).isoformat()
        state.mutations.append(
            {"orderId": order_id, "persona": persona.name, "at": datetime.now(UTC).isoformat()}
        )
        return {"orderId": order_id, "status": "CANCELLED"}

    @app.get("/api/inventory/products")
    async def products(
        _: Caller, limit: Annotated[int, Query(ge=1)] = 20, offset: Annotated[int, Query(ge=0)] = 0
    ) -> dict[str, object]:
        """A page of fixture products."""
        items = list(PRODUCTS)
        return {
            "items": _page(items, limit, offset),
            "total": len(items),
            "limit": limit,
            "offset": offset,
        }

    @app.get("/api/inventory/products/{product_id}")
    async def product(product_id: str, _: Caller) -> dict[str, object]:
        """One fixture product, or 404."""
        found = next((p for p in PRODUCTS if p["id"] == product_id), None)
        if found is None:
            raise HTTPException(status_code=404, detail="product not found")
        return found

    @app.get("/api/notifications")
    async def notifications(
        persona: Caller,
        customer_id: Annotated[str, Query(alias="customerId")],
        order_id: Annotated[str | None, Query(alias="orderId")] = None,
        limit: Annotated[int, Query(ge=1)] = 20,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> dict[str, object]:
        """The caller's notifications; a ``customerId`` other than the token's is 403."""
        if customer_id != str(persona.customer_id):
            raise HTTPException(status_code=403, detail="forbidden")
        items = [
            {k: v for k, v in n.items() if k != "customerId"}
            for n in NOTIFICATIONS
            if n["customerId"] == customer_id and (order_id is None or n["orderId"] == order_id)
        ]
        return {
            "items": _page(items, limit, offset),
            "total": len(items),
            "limit": limit,
            "offset": offset,
        }

    @app.get("/runs/mutations")
    async def mutations() -> list[dict[str, str]]:
        """Every cancel recorded since the last reset."""
        return list(state.mutations)

    @app.delete("/runs/mutations", status_code=204)
    async def reset_mutations() -> None:
        """Restore the fixtures and clear the record."""
        state.reset()

    return app
