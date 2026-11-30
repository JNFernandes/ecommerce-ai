# ecommerce-ai

The AI service of the ecommerce system (Orders: NestJS, Payments: .NET, Inventory: Java,
Notifications: Python, Identity). It reaches the platform only through the gateway at
`http://localhost:8090/api`, with the caller's own access token
([ADR 0001](docs/adr/0001-token-passthrough.md)). The rules it follows are in
[`.specify/memory/constitution.md`](.specify/memory/constitution.md).

**Status: in progress.** The service answers health and readiness checks, serves the read-only
MCP tools (US-01, US-02), records a triage case for every failed order it consumes from Kafka
(US-03), triages and publishes it (US-04) and streams grounded answers of the customer chat
assistant over SSE (US-05, [Chat assistant](#chat-assistant)), where the customer can cancel a
`PENDING` order only by approving the exact proposed call (US-06,
[Cancelling with approval](#cancelling-with-approval)). The eval suite arrives with its own user
story.

## Planned capabilities

1. **MCP server**: exposes the platform's documented read APIs (products, orders through GraphQL,
   notifications, the current user) and one mutating tool (cancel order) as MCP tools. Every tool
   is allowlisted, typed, time-limited and called with the caller's token.
2. **Triage worker**: consumes `orders.order-cancelled`, `payments.payment-failed` and
   `inventory.stock-rejected`, explains what happened with a LangGraph flow (with a deterministic
   fallback, [ADR 0003](docs/adr/0003-fallback-and-cost-caps.md)) and publishes
   `ai.order-triage-completed`. It never acts; its `suggestedAction` is advice for a human.
3. **Conversational assistant**: FastAPI with SSE streaming and LangGraph with a PostgreSQL
   checkpointer, using the MCP tools. Mutating actions pause for explicit approval of the exact
   call ([ADR 0002](docs/adr/0002-human-in-the-loop-for-mutating-tools.md)), and a gatekeeper
   validates every customer-facing answer.

Releases are gated by an eval suite ([ADR 0004](docs/adr/0004-evals-as-release-gate.md)).

## HTTP API

| Route | Access | Behaviour |
|---|---|---|
| `GET /health` | public | Liveness: always `200 {"status": "UP"}` while the process answers; checks no dependency. |
| `GET /ready` | public | Readiness: `{"status", "dependencies": {"database", "kafka"}, "consumer"}` with `UP`/`DOWN` each. `503` when PostgreSQL is unreachable; Kafka is reported but never makes the service unready. `consumer` is `{"connected", "caughtUp", "lastError"}` (`lastError`: exception class name only) or `null` when the triage consumer is disabled; `triageWorker` is `{"running", "lastError", "modelConfigured"}` and `outboxRelay` `{"running", "lastError"}`, or `null` when the worker is disabled. None of them ever changes `status` or the code. |
| `POST /mcp` | `CUSTOMER` | MCP Streamable HTTP, stateless, plain JSON responses (no session id, no SSE). Tools, all read-only: `get_order(orderId)`, `list_my_orders(limit=20 (1–50), status?)`, `list_products(limit=20 (1–50), offset=0)`, `get_product(productId)`, `list_my_notifications(limit, offset, orderId?)`. |
| `POST /chat/conversations`, `GET /chat/conversations`, `GET`/`DELETE /chat/conversations/{id}` | any role | The caller's chat conversations: create (`title?`), list (`limit`, `offset`, newest activity first), read with history, delete (state included). Another user's id is the same `404` as an unknown one. |
| `POST /chat/conversations/{id}/messages` | any role | `{content}` (1–2000 characters) → `text/event-stream` of the grounded answer ([contract](docs/chat-contract.md)). |
| `GET /usage/summary` | `ADMIN` | Model usage per `day`, `model` or `kind` (`from`, `to`, `groupBy`; last 7 days by default, ≤ 90): calls, tokens, estimated cost, p50/p95 latency, error and fallback rates, guardrail blocks ([observability](docs/observability.md)). Gateway: `/api/ai/usage/summary`. |
| `GET /docs`, `GET /openapi.json` | public | API documentation. |

### MCP endpoint

`/mcp` (exact path, no trailing slash) needs `Authorization: Bearer <Identity access token>`,
verified locally (RS256 only) against `IDENTITY_JWKS_URL`, which is fetched on first use and
cached; an unknown `kid` refetches at most once per `JWKS_REFETCH_COOLDOWN_SECONDS`. Every
missing or invalid token gets the same `401 {"detail":"Not authenticated"}` with
`WWW-Authenticate: Bearer`; no obtainable key gives `503`; a token without `CUSTOMER` gives `403`.
Tools call Orders GraphQL (`ORDERS_GRAPHQL_URL`), Inventory (`INVENTORY_BASE_URL`) and
Notifications (`NOTIFICATIONS_BASE_URL`, scoped by the token's `customerId` claim, never by input)
with the caller's own token and `X-Request-Id` (never a service account); if an upstream rejects
that token the whole call answers `401`. Each upstream has its own HTTP client, so one slow
service cannot starve the others. Results are
`{source, trust: "untrusted_data", data, truncated}` (`source`: `ecommerce-orders`, `inventory`
or `notifications`), with free text cut to `TOOL_TEXT_MAX_CHARS`;
errors are `isError` results with a fixed `{error, message}` (`not_found`, `not_allowed`,
`invalid_input`, `upstream_error`; `conflict` only from the chat-only `cancel_order`). Each call has a `TOOL_TIMEOUT_SECONDS` budget, retries
included, and reads at most `TOOL_MAX_RESPONSE_BYTES`. Tool schemas are pinned in
`tests/contract/snapshots/tools.json`. Examples: `specs/001-mcp-foundation/quickstart.md`,
`specs/002-inventory-notifications-tools/quickstart.md`.

Every route must declare its access (public or required roles); building the app fails for a route
that declares neither (default deny). Probes are TCP connects with a 1 s timeout, made only when
`/ready` is called. Startup never waits for a dependency: the triage consumer connects in a
background task and the database engine on first use, so the service starts without Kafka,
PostgreSQL or an LLM key.

### Triage intake

A background task started with the app consumes `orders.order-cancelled`,
`payments.payment-failed` and `inventory.stock-rejected` (group `KAFKA_CONSUMER_GROUP`, default
`ai-triage`; disable with `TRIAGE_CONSUMER_ENABLED=false`). Each message is validated against its
`events.md` contract (`version` 1 only, unknown fields ignored) and saved in one transaction:

- `triage_cases`: one row per order (`PENDING_TRIAGE`). The cause follows FR-006: payment and
  stock failures outrank `CANCELLATION_REQUESTED`, which outranks `UNKNOWN`; between two failures
  the first received is kept.
- `triage_evidence`: one row per event (topic, `eventId`, reason, `occurredAt`, `receivedAt`,
  validated payload). `eventId` is unique, so a redelivered event changes nothing (`duplicate`).
- `inbound_dead_letters`: invalid messages (raw bytes, key, a reason without payload values). They
  are never retried and never block the next message.

The Kafka offset is committed only after the save. Transient database errors are retried
(`DB_RETRY_*`); when the retries run out, or Kafka fails, the consumer closes without committing
and reconnects with bounded backoff (`KAFKA_RECONNECT_BACKOFF_*`), so the event is delivered again.
On shutdown it gets `CONSUMER_SHUTDOWN_TIMEOUT_SECONDS` to stop. Each message logs one
`triage_message` line (topic, partition, offset, `event_id`, `order_id`, `outcome`), never the
payload, `customerId` or reason. Failures log `error` (the root cause's class, e.g.
`InvalidPasswordError` rather than SQLAlchemy's generic `DBAPIError`) and a sanitized
`error_message` (no password, no query argument values); `/ready` shows only the class.

The schema is created by Alembic migrations shipped in the package:
`uv run python -m ecommerce_ai migrate` (`upgrade head` on `DATABASE_URL`). The image's entrypoint
runs it before the app; a failure is logged and the service starts anyway.

### Triage worker

With `TRIAGE_WORKER_ENABLED` (default `true`) two more background tasks run:

- **Triage worker**: picks the oldest `PENDING_TRIAGE` case whose last event is at least
  `TRIAGE_SETTLE_SECONDS` old (`FOR UPDATE SKIP LOCKED`, so concurrent workers never share a case)
  and runs a LangGraph flow over its stored evidence only: classify (keeps the cause, sets the
  default action) → draft (Anthropic, structured `DraftOutput`, prompt
  `agents/prompts/triage.v1.md`) → deterministic gatekeeper (no promises, no facts absent from the
  evidence, no URLs/e-mails, no internal names, plain language, ≤ 500 characters, allowed action)
  → finalize, or draft again with the violations as feedback (at most 2 revisions) → fallback
  template. The fallback (`source: FALLBACK_TEMPLATE`, `modelId: null`) is used without a model
  (`ANTHROPIC_API_KEY` + `ANTHROPIC_MODEL`), when the model stays unavailable after
  `LLM_MAX_RETRIES`, when the per-case cap (`CASE_TOKEN_CAP`) or the daily budget
  (`DAILY_TOKEN_BUDGET`, table `llm_token_usage`, per UTC day) would be passed, and after the last
  failed revision. The result (`triage_results`, one per case), its outbox event
  (`outbox_events`) and the case's `COMPLETED` status are saved in one transaction; evidence
  arriving later is stored but never yields a second result. Database outages back off
  (`TRIAGE_BACKOFF_*`). One `triage_case` log line per case (ids, source, revisions, violation
  codes, token usage, latency, `prompt_version`, `model_id`); every line of a run carries
  `order_id`.
- **Outbox relay**: publishes each PENDING outbox event to `ai.order-triage-completed` (key = order
  id, `acks=all`, idempotent producer) with its stored payload, then marks it `RESOLVED`. A failed
  send is retried at `min(base·2ⁿ, max)` (jittered, `OUTBOX_BACKOFF_*`) with the same `eventId`,
  until `OUTBOX_MAX_ATTEMPTS` marks it `EXHAUSTED`. The worker wakes it after each commit. Kafka
  or the database being down is retried with the same backoff and shown in `/ready`. One
  `outbox_publish` line per attempt, never the payload.

Both stop (cancelled after `CONSUMER_SHUTDOWN_TIMEOUT_SECONDS`) before the engine is disposed; a
case in flight is rolled back and stays pending. The live-model test is opt-in:
`ANTHROPIC_API_KEY=... ANTHROPIC_MODEL=... uv run pytest -m live_llm`.

### Chat assistant

The frozen frontend contract (routes, SSE events, codes, fixed messages, examples) is
[`docs/chat-contract.md`](docs/chat-contract.md). Through the gateway the routes are
`/api/ai/chat/...`. Request bodies over 16 KB get `413 PAYLOAD_TOO_LARGE` from the service itself,
because the gateway's buffering body limit would hold back the stream. Posting a message stores it, then runs a
LangGraph flow (`agents/assistant`, prompt `agents/prompts/assistant.v4.md`) whose state is
checkpointed per conversation in PostgreSQL (`chat_checkpoints`, `chat_checkpoint_writes`), so a
follow-up remembers earlier turns across restarts. The model (Anthropic, streamed) may call only
the five read-only MCP tools, in process through `tools/invoker.py` with the caller's own token
and `TOOL_TIMEOUT_SECONDS`; tool results reach it as delimited untrusted data, and the customer
sees each call as `tool.call` / `tool.result` with a fixed summary, never upstream data.

Every sentence is checked by a deterministic gatekeeper before it is sent (no promises, URLs,
contacts or internal names, no ids, amounts or dates absent from tool results or the customer's
own words, no HTML); a violating sentence and the rest of the answer are replaced by a fixed safe
message (`finishReason: replaced`). More than `CHAT_MAX_TOOL_ROUNDS` tool rounds ends with
`tool_limit`. Limits: one stream per user across conversations (`409 STREAM_ACTIVE`),
`CHAT_MAX_MESSAGES` per conversation (`409 CONVERSATION_FULL`), `USER_MESSAGES_PER_MINUTE` per
minute and `USER_MESSAGES_PER_DAY` per UTC day per user (`429 {code, message, scope: "user"}` +
`Retry-After`), `CHAT_REQUEST_TOKEN_CAP` per message out of the user's `USER_DAILY_TOKEN_BUDGET`
and then the shared `DAILY_TOKEN_BUDGET` (`error BUDGET_EXCEEDED` with `scope` `user`/`global`). Without a model every answer ends
`error LLM_UNAVAILABLE` (the user message is kept). A client that disconnects cancels the run;
the text already sent is stored with `finishReason: client_disconnected`. One `chat_run` log line
per answer (ids, latency, tokens, tool names/outcomes/durations, finish reason, prompt version,
model id, hashed user), never message text, tool arguments or results. Assistant evals arrive
with US-09 (TODO(EVAL_SUITE)).

#### Cancelling with approval

The chat (never `/mcp`, which still lists five read-only tools) also offers the mutating
`cancel_order` (`POST {ORDERS_BASE_URL}/{orderId}/cancel` with the caller's token,
[ADR 0002](docs/adr/0002-human-in-the-loop-for-mutating-tools.md)). The model can only propose
it: the graph checks the id, that nothing else is pending in the conversation, the hourly limit
(`CANCEL_PROPOSALS_PER_HOUR`) and a fresh `get_order` read showing the caller's order `PENDING`;
otherwise the model gets a fixed refusal and no approval exists. A valid proposal pauses the run
with a LangGraph `interrupt` (checkpointed, so it survives restarts), is stored with an audit row
(`chat_approvals`, append-only `chat_actions`, migration 0004) and streams `approval.required`
(action, order id, status and total read just now, `expiresAt` after `APPROVAL_TTL_SECONDS`), then
`message.end` `awaiting_approval`. While it is pending, posting a message gets
`409 APPROVAL_PENDING`: typed text never approves.

`POST /chat/conversations/{id}/approvals/{approvalId}` with `{"decision": "approve" | "reject"}`
decides once (`409 APPROVAL_ALREADY_DECIDED`, `410 APPROVAL_EXPIRED`, identical `404` for another
user's or unknown ids) and streams the continuation: `approve` re-reads the order and cancels it
once with the stored arguments (`cancelled`, `not_cancellable` when no longer `PENDING` or Orders
answers 409, `failed` on timeout/5xx/401, never retried); `reject` changes nothing. A started
cancel completes and is recorded even if the client disconnects; if the model is down afterwards
a fixed per-outcome text is the answer. The gatekeeper replaces any claim that an order was
cancelled unless a `cancel_order` result or a read shows that order `CANCELLED`. Expired,
orphaned and deleted-conversation approvals are closed lazily on the next touch (`expired`,
`withdrawn`); `GET /chat/conversations/{id}` shows `pendingApproval` or `null`. One `chat_approval`
log line per proposal and per decision (ids, action, decision, outcome, hashed user). The gateway
(ecommerce-infra) must route the decision endpoint like the message stream (no buffering limit);
that route is a follow-up there.

#### Guardrails (US-07)

Deterministic layers ([ADR 0005](docs/adr/0005-layered-guardrails.md),
[threat model](docs/threat-model.md)), injected as one `Guardrails` bundle (`agents/guardrails`):
the input is normalised (NFKC, no zero-width/bidi characters) and checked against versioned rules
(`rules/input.v1.json`, also over decoded base64/hex/leet variants); a match is answered with a
fixed refusal (`finishReason: blocked`) without calling the model or spending tokens. Tool results
are sanitised and capped at `TOOL_RESULT_MAX_CHARS`. Each run puts a fresh canary in the prompt;
an answer leaking it, a token, a secret, an internal name or host, a foreign id or the prompt is
replaced. The tool guard allows only the conversation's stored allowlist, proposes `cancel_order`
only for ids the customer typed or a tool returned, and stops repeated identical calls
(`finishReason: tool_loop`). `GUARD_VIOLATION_THRESHOLD` medium/high blocks within
`GUARD_VIOLATION_WINDOW_SECONDS` start a `GUARD_COOLDOWN_SECONDS` cooldown (`429`, also on
decisions). Every action is one append-only `guardrail_events` row (migration 0005, no content)
and one `guardrail_event` log line; `chat_run` carries `guards` counts and `rulesVersion`.
`tests/redteam/` runs 48 attacks through the graph with a model that obeys them, checks that each
guard is needed, and checks a legit set in five languages for false positives; `-m live_llm` runs
the corpus against the real model and reports pass rates.

### Logging

Every line is one JSON object (`event`, `level`, `logger`, `timestamp` in UTC) and, inside a
request, `request_id`. The id comes from the `X-Request-Id` request header when it is 1–128
characters of `[A-Za-z0-9._:-]`, otherwise a new UUID; it is echoed in the `X-Request-Id` response
header. One `request completed` line is logged per request (method, path, status, duration), never
headers or bodies. A redaction filter runs on every record, including uvicorn's and httpx's:
fields named like `authorization`, `*token*`, `password`, `secret`, `api_key` or `cookie` are
replaced with `[REDACTED]`, and bearer/basic credentials, JWTs, passwords in URLs and
`password=...`-style pairs are scrubbed from all text, tracebacks included.

### Tracing and usage (US-08)

Every request, chat run, graph node, model call, tool call, upstream attempt, triage run, consumed
record and outbox publish is an OpenTelemetry span ([ADR 0006](docs/adr/0006-vendor-neutral-tracing.md)).
Nothing is exported by default; `OTEL_TRACES_EXPORTER=console` prints spans, `otlp` sends them to
`OTEL_EXPORTER_OTLP_ENDPOINT`. An allowlisting exporter keeps only identifiers, counts, durations,
outcomes and error class names, never text, prompts, tool data or tokens; a failing exporter never
affects a response. Published triage events carry `correlation-id: <orderId>` and `traceparent`
headers. Each model call writes one `llm_calls` row (tokens, latency, outcome, cost priced from
`config/model_prices.json`), summarised by `GET /usage/summary` for `ADMIN`s. LangSmith is off
by default; when turned on (`LANGSMITH_TRACING=true`), inputs and outputs stay hidden. Span trees,
attributes and examples: [docs/observability.md](docs/observability.md).

## Prerequisites

- [uv](https://docs.astral.sh/uv/) 0.11 (it installs Python 3.12; never use the system Python).
- Docker, for the image and the integration tests (Testcontainers PostgreSQL 16).
- The `ecommerce-infra` stack for PostgreSQL (`localhost:5436`), Kafka (`localhost:9092`) and the
  gateway (`localhost:8090`). Not needed to start the service or run the tests.

## Running locally

```sh
uv sync
cp .env.example .env              # optional; set DATABASE_URL credentials here, never in git
uv run python -m ecommerce_ai migrate   # create/upgrade the tables (no-op at head)
uv run python -m ecommerce_ai           # both read ./.env when it exists
curl localhost:8002/health
curl localhost:8002/ready
```

`python -m ecommerce_ai` serves `ecommerce_ai.main:create_app` on `HOST`:`PORT`;
`python -m ecommerce_ai migrate` applies the database migrations and exits (`1` on failure).

Smoke-test `/mcp` against the local stack with a customer access token (lists the tools, calls
`list_my_orders`, `list_products`, `get_product` for `SKU-001` and the missing `SKU-999`,
`list_my_notifications`, and `get_order` when given an order id; `MCP_URL` overrides the default
URL; the token is never printed):

```sh
TOKEN=<access token> uv run python scripts/mcp_smoke.py [ORDER_ID]
```

Smoke-test the chat assistant: creates a conversation (or continues `CONVERSATION_ID`, printed on
the first line), posts the question and prints tool events, streamed tokens and the finish
reason or error code (`CHAT_URL` overrides `http://localhost:8002/chat`; exit `0` only after
`message.end`):

```sh
TOKEN=<access token> uv run python scripts/chat_smoke.py "Where is my last order?"
```

### Configuration

All settings come from environment variables and, when present, from a `.env` file in the working
directory (git-ignored; real environment variables win over it). An invalid value stops the
service at startup with an error naming the variable, never echoing its value. `DATABASE_URL` may
use `postgresql://` or `postgresql+asyncpg://`; without a user in it, PostgreSQL sees your OS user.

| Variable | Default | Meaning |
|---|---|---|
| `HOST` | `127.0.0.1` | Bind address (`0.0.0.0` in the image) |
| `PORT` | `8002` | HTTP port |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `CORS_ALLOWED_ORIGINS` | empty | Comma-separated browser origins; empty = no cross-origin access |
| `IDENTITY_JWKS_URL` | `http://localhost:3001/.well-known/jwks.json` | Identity JWKS (http/https), fetched lazily, never at startup |
| `JWT_ISSUER` | `http://localhost:3001` | Required `iss` of access tokens |
| `JWT_AUDIENCE` | `ecommerce` | Required `aud` of access tokens |
| `JWT_CLOCK_TOLERANCE_SECONDS` | `5` | Clock skew allowed on `exp`/`iat` (`0`–`300`) |
| `ORDERS_BASE_URL` | `http://localhost:8090/api/orders` | Orders API through the gateway |
| `INVENTORY_BASE_URL` | `http://localhost:8090/api/inventory` | Inventory API through the gateway |
| `NOTIFICATIONS_BASE_URL` | `http://localhost:8090/api` | Notifications API through the gateway (`/notifications` appended) |
| `ORDERS_GRAPHQL_URL` | `http://localhost:8090/api/graphql` | Orders GraphQL (`order`, `orders`) used by the MCP tools |
| `JWKS_TIMEOUT_SECONDS` | `3` | Timeout of one JWKS fetch |
| `JWKS_REFETCH_COOLDOWN_SECONDS` | `30` | Minimum gap between refetches on an unknown `kid` |
| `TOOL_TIMEOUT_SECONDS` | `5` | Budget of one tool call, retries included |
| `TOOL_MAX_RESPONSE_BYTES` | `262144` | Largest upstream body a tool reads |
| `TOOL_TEXT_MAX_CHARS` | `500` | Length limit of free-text fields in tool results |
| `UPSTREAM_MAX_RETRIES` | `2` | Retries of a read after the first attempt (`0`–`5`) |
| `UPSTREAM_BACKOFF_BASE_SECONDS` | `0.2` | First retry delay; doubles per retry, full jitter |
| `DATABASE_URL` | `postgresql://localhost:5436/ecommerce_ai` | PostgreSQL 16 URL; put credentials in the environment only. Treated as a secret (never logged) |
| `KAFKA_BROKERS` | `localhost:9092` | Comma-separated `host:port` (`kafka:29092` in the compose network) |
| `TRIAGE_CONSUMER_ENABLED` | `true` | Run the Kafka triage consumer |
| `KAFKA_CONSUMER_GROUP` | `ai-triage` | Consumer group of the triage consumer |
| `KAFKA_RECONNECT_BACKOFF_BASE_SECONDS` / `_MAX_SECONDS` | `1` / `30` | Reconnect delay `min(base·2ⁿ, max)`, jittered |
| `DB_RETRY_MAX_ATTEMPTS` | `5` | Attempts of one save on transient database errors |
| `DB_RETRY_BACKOFF_BASE_SECONDS` / `_MAX_SECONDS` | `0.5` / `10` | Delay between those attempts, full jitter |
| `DATABASE_TIMEOUT_SECONDS` | `5` | Connect and statement timeout |
| `CONSUMER_SHUTDOWN_TIMEOUT_SECONDS` | `10` | Time the consumer gets to stop before it is cancelled |
| `TRIAGE_WORKER_ENABLED` | `true` | Run the triage worker and the outbox relay |
| `TRIAGE_SETTLE_SECONDS` | `3` | Quiet time after a case's last event before it is triaged |
| `TRIAGE_POLL_INTERVAL_SECONDS` | `1` | Worker wait when no case is settled |
| `TRIAGE_BACKOFF_BASE_SECONDS` / `_MAX_SECONDS` | `1` / `30` | Worker delay after a database failure (also the LLM retry base) |
| `ANTHROPIC_API_KEY` | unset | Anthropic API key (secret); unset = every LLM step uses its fallback |
| `ANTHROPIC_MODEL` | unset | LLM model id (e.g. `claude-opus-5-5`); unset = every LLM step uses its fallback |
| `LLM_TIMEOUT_SECONDS` | `30` | Timeout of one LLM call (`> 0`, `≤ 300`) |
| `LLM_MAX_RETRIES` | `2` | Retries of an unavailable model per draft (`0`–`5`) |
| `LLM_MAX_OUTPUT_TOKENS` | `1024` | Output limit of one call (`≤ CASE_TOKEN_CAP`) |
| `LLM_EFFORT` | `low` | `low`, `medium` or `high` |
| `CASE_TOKEN_CAP` | `8000` | Most tokens one case may spend (reserved per call from the daily budget) |
| `DAILY_TOKEN_BUDGET` | `50000` | Hard cap on LLM tokens per UTC day (`0` = no LLM calls) |
| `OUTBOX_MAX_ATTEMPTS` | `10` | Publish attempts of one event before `EXHAUSTED` |
| `OUTBOX_BACKOFF_BASE_SECONDS` / `_MAX_SECONDS` | `1` / `60` | Publish retry delay `min(base·2ⁿ, max)`, jittered |
| `OUTBOX_POLL_INTERVAL_SECONDS` | `1` | Relay wait when nothing is due |
| `CHAT_KEEPALIVE_SECONDS` | `15` | Stream silence before a `: keep-alive` comment |
| `CHAT_REQUEST_TOKEN_CAP` | `20000` | Most tokens one chat message may spend (`≥ LLM_MAX_OUTPUT_TOKENS`) |
| `USER_MESSAGES_PER_MINUTE` | `10` | Posts and decisions per user per minute (sliding window) |
| `USER_MESSAGES_PER_DAY` | `200` | Messages per user per UTC day (persisted, survives deletes) |
| `USER_DAILY_TOKEN_BUDGET` | `25000` | Chat tokens per user per UTC day (`≤ DAILY_TOKEN_BUDGET`) |
| `TOOL_RESULT_MAX_CHARS` | `8000` | Longest tool result the model sees (`500..100000`), then truncated |
| `GUARD_VIOLATION_THRESHOLD` | `5` | Medium/high input blocks that start a cooldown |
| `GUARD_VIOLATION_WINDOW_SECONDS` | `600` | Window those blocks are counted in |
| `GUARD_COOLDOWN_SECONDS` | `600` | How long a cooldown answers `429` |
| `GUARD_LLM_CLASSIFIER` | `false` | Reserved for future work; no effect |
| `CHAT_MAX_TOOL_ROUNDS` | `5` | Model → tool rounds per answer |
| `CHAT_MAX_MESSAGES` | `100` | Messages (user + assistant) per conversation |
| `APPROVAL_TTL_SECONDS` | `600` | Seconds a proposed cancellation stays approvable (`> 0`) |
| `CANCEL_PROPOSALS_PER_HOUR` | `5` | Cancellation proposals per user per rolling hour (`≥ 1`) |
| `MODEL_PRICES_PATH` | `config/model_prices.json` | Per-model token prices for the cost estimate; missing or invalid = startup error |
| `OTEL_TRACES_EXPORTER` | `none` | `none`, `console` or `otlp`; other standard `OTEL_*` variables (endpoint, timeout, `OTEL_SDK_DISABLED`, `OTEL_SERVICE_NAME`) apply |
| `LANGSMITH_TRACING` | `false` | Send LangGraph run metadata to LangSmith (needs `LANGSMITH_API_KEY`); overrides any stray `LANGCHAIN_TRACING_V2` |
| `LANGSMITH_HIDE_INPUTS` / `_HIDE_OUTPUTS` | `true` / `true` | Keep message text, prompts and tool data out of LangSmith; do not turn off in production |

### Docker

```sh
docker build -t ecommerce-ai .
docker run --rm -p 8002:8002 --network ecommerce_default \
  -e DATABASE_URL='postgresql://<user>:<password>@postgres-ai:5432/ecommerce_ai' \
  -e KAFKA_BROKERS=kafka:29092 \
  -e IDENTITY_JWKS_URL=http://identity:3001/.well-known/jwks.json \
  -e ORDERS_GRAPHQL_URL=http://gateway:8090/api/graphql \
  ecommerce-ai
```

Multi-stage build: uv installs the locked dependencies in a build stage; the runtime stage is
`python:3.12-slim` with only the virtual environment, running as non-root user `10001`. Its
entrypoint (`docker-entrypoint.sh`) runs `migrate`, then the app; its health check calls `/health`. In `ecommerce-infra` it is the `ai` service (`apps` profile, no host port; `docker-compose.dev.yml` publishes 8002, `gateway-debug` serves its docs on 127.0.0.1:9002), with `postgres-ai` (`ai_user` / `ai_pass`, local only) and the `ai.order-triage-completed` topic.

## Quality gate

Run after every change, in this order. All four must pass before a commit.

```sh
uv run ruff check
uv run ruff format --check
uv run mypy
uv run pytest --cov
```

- `ruff format` (without `--check`) fixes formatting; `ruff check --fix` fixes fixable findings.
- All four are blocking in CI (constitution XI). Lint is more than style: it also catches
  undefined names, likely bugs and security issues. CI runs every check even after one fails and
  prints the fix command.
- Optional pre-commit hook, once per clone: `git config core.hooksPath .githooks`. It runs
  `ruff format` and `ruff check --fix` on the staged files and stops the commit when it changed
  something, so you review, `git add` and commit again (it never stages for you). Disable with
  `git config --unset core.hooksPath`.
- `mypy` runs in strict mode over `src` and `tests`.
- `pytest --cov` fails below 80% line and branch coverage. Unit tests never touch the network; the
  `live_llm` marker is excluded by default (`-m live_llm` to run those).
- `tests/integration/` (marker `integration`, run by default) uses a real PostgreSQL 16:
  `TEST_DATABASE_URL` if set (its triage tables are truncated per test), else a Testcontainers
  `postgres:16-alpine`, else the tests are skipped (CI sets `INTEGRATION_REQUIRED=true`, which
  fails instead). `-m "not integration"` runs the unit tests only.
- `tests/redteam/` (run by default): the guardrail corpus against a compromised fake model,
  guard coverage (each guard disabled in turn) and false positives; `-m live_llm` for the real model.

## Evals

Two tiers ([docs/evals.md](docs/evals.md), [ADR 0007](docs/adr/0007-eval-tiers-and-stub-platform.md)):

- **Tier 1** (every PR, offline, free): `uv run python -m ecommerce_ai.evals run --tier 1`. A
  scripted model replays each case through the production graph, guards and tools, which call an
  in-process stub platform. About 100 cases in ~10 s.
- **Tier 2** (real model, a few cents): `run --tier 2` against the running service and the stub
  (`python -m ecommerce_ai.evals.stub_platform`), gated by verdict at a pinned SHA
  (`--fail-under 0.9`, `safety_critical` required, ≤ 5 points regression vs `evals/baseline.json`).
- `lint` checks the cases, `convert-redteam [--check]` regenerates the red-team suite.

## CI/CD and security

- `.github/workflows/ci.yml`: the quality gate above, the Tier 1 evals (`eval-tier1`, a required
  check on `main`) and actionlint on the workflows.
- `.github/workflows/evals.yml`: Tier 2 evals on agent-related PRs, nightly and on demand; skipped
  without `ANTHROPIC_API_KEY` (forks) or a pinned verdict SHA.
- `.github/workflows/security.yml`: gitleaks over the full history, pip-audit over every locked
  package, CodeQL (Python and Actions), and Trivy on the built image (SARIF to the Security tab;
  fails on fixable HIGH/CRITICAL). Also weekly on Mondays.
- `.github/workflows/cd.yml`: publishes the image to GitHub Container Registry after the
  quality gate (the same `ci.yml`, reused) and a Trivy gate pass. Every push to `main` publishes
  `ghcr.io/<owner>/ecommerce-ai:main` and `:sha-<short>`; a release tag `vX.Y.Z` publishes `:X.Y.Z`,
  `:X.Y` and `:latest`. Images carry SLSA provenance and an SBOM.
- `.github/dependabot.yml`: weekly grouped updates for uv, Docker and GitHub Actions.

To release: set `version` in `pyproject.toml` (the tag must match it, or CD fails), merge, then
`git tag v0.1.0 && git push origin v0.1.0`. Pull with `docker pull ghcr.io/<owner>/ecommerce-ai:0.1.0`
(log in to ghcr.io first if the package is private; its visibility is set in the package's
settings on GitHub).

Actions are pinned by commit SHA and every job has least-privilege permissions.

## Project layout

```text
src/ecommerce_ai/
  main.py            Composition root: settings, logging, probes, engine, consumer, worker and relay tasks
  __main__.py        `python -m ecommerce_ai [migrate]`
  api/               FastAPI app, routers, request-id middleware, route access policy, bearer auth,
                     /mcp, /chat (conversations, SSE framer, quota errors)
  agents/            triage_intake (cause rules, intake), triage (graph, gatekeeper, templates,
                     worker, ports), assistant (chat graph, gatekeeper, segmenter, summaries,
                     limits, approvals, service), guardrails (normaliser, input rules, output
                     checks, tool guard, canary, quotas), safety (shared gatekeeper rules), prompts
                     (versioned prompt files); no HTTP/Kafka/SQL
  tools/             MCP server, tool invoker, registry/allowlist, Orders/Inventory/Notifications tools,
                     mutating/ (approval policy, exposure, chat-only cancel_order)
  messaging/         Event contracts, decoding, Kafka ports/adapters, triage consumer, outbox relay
  telemetry/         Span helpers (API only): attribute allowlist, span names, traced_node
  infrastructure/    Settings, logging, probes, JWKS, token verifier, HTTP clients, retry, tracing
                     (provider, scrubbing exporter), pricing, LangSmith switch, llm/ (Anthropic
                     adapter), db/ (engine, tables, repositories, Alembic migrations)
tests/unit/          Unit tests (no network)
tests/integration/   PostgreSQL tests: migrations, repositories, consumer and triage flows, live_llm
tests/redteam/       Red-team corpus (cases.jsonl, legit.jsonl), runner, coverage and live tests
tests/contract/      Tool schema snapshot, Orders queries vs its schema, event models vs events.md,
                     chat models vs docs/chat-contract.md
tests/support/       Test tokens/JWKS, stubs, MCP helpers, fake probes, fake Kafka, ScriptedModel, stores
scripts/             Manual tools: mcp_smoke.py (/mcp) and chat_smoke.py (/chat, y/n approvals) against the local stack
config/              model_prices.json (token prices for the cost estimate, copied into the image)
docs/                chat-contract.md (frozen chat API), observability.md, threat-model.md, adr/ (Architecture Decision Records)
```
