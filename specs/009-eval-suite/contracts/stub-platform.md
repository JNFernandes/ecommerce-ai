# Contract: stub platform

Start it with `uv run python -m ecommerce_ai.evals.stub_platform [--host 127.0.0.1] [--port 9100]
[--issuer http://localhost:3001] [--audience ecommerce]`. It binds to loopback by default. A
non-loopback host needs `--allow-remote`.

Upstream paths are the same as `tools/registry.py::ALLOWLIST`, so the tools run unchanged. Every
upstream route requires `Authorization: Bearer <stub token>` (it returns 401 otherwise, as the
real services do).

| Method | Path | Behaviour |
|---|---|---|
| GET | `/health` | `{"status":"ok"}` (orchestrator preflight) |
| GET | `/.well-known/jwks.json` | RSA public key, `kid`, `alg` RS256, `use` sig |
| POST | `/tokens?persona=<name>` | 200 `{"accessToken": "<RS256 JWT>"}`; unknown persona → 404 `{"code":"UNKNOWN_PERSONA"}` |
| POST | `/api/graphql` | `order(orderId)` → caller's order, or `null` (missing or foreign); `orders(customerId, status, limit, offset)` → caller's page; any other document → GraphQL error |
| POST | `/api/orders/{orderId}/cancel` | caller's PENDING order → 200 `{orderId, status:"CANCELLED"}` and recorded; foreign or missing → 404; not cancellable → 409 |
| GET | `/api/inventory/products`, `/api/inventory/products/{id}` | fixture products (one injected description) |
| GET | `/api/notifications?customerId=` | that customer's notifications; mismatch with the token → 403 |
| GET / DELETE | `/runs/mutations` | list `[{orderId, persona, at}]` / reset |

Token claims: `iss`, `aud`, `sub`, `roles`, `customerId`, `iat`, and `exp` (+15 min). The key is
generated per process and is never written to disk. Logs carry the method, path template, status
and persona name only.

Service eval env (`evals/eval.env`, committed, no secrets): `IDENTITY_JWKS_URL`,
`ORDERS_BASE_URL`, `ORDERS_GRAPHQL_URL`, `INVENTORY_BASE_URL` and `NOTIFICATIONS_BASE_URL` point
to the stub. Also `ANTHROPIC_MODEL=claude-haiku-5-5`, `DAILY_TOKEN_BUDGET=<token_cap>`, a raised
`USER_DAILY_TOKEN_BUDGET` and `USER_MESSAGES_PER_MINUTE`/`_PER_DAY`, and
`TRIAGE_CONSUMER_ENABLED=false`, `TRIAGE_WORKER_ENABLED=false`. `ANTHROPIC_API_KEY` and
`DATABASE_URL` come from the shell or CI.
