# Architecture

`ecommerce-ai` is one Python service (FastAPI, LangGraph) beside the ecommerce platform. It never
owns platform data: it reads and changes orders only through the gateway, with the caller's own
token ([ADR 0001](adr/0001-token-passthrough.md)), and only after the customer approved the exact
call when the call changes something ([ADR 0002](adr/0002-human-in-the-loop-for-mutating-tools.md)).

```mermaid
flowchart LR
    client["Client (curl, scripts/chat_smoke.py, later ecommerce-web)"]
    gw["Gateway (Traefik) :8090<br/>/api/..."]

    subgraph platform["Platform services"]
        identity["Identity<br/>login, RS256 JWT, JWKS"]
        orders["Orders<br/>GraphQL reads, cancel"]
        inventory["Inventory<br/>products"]
        notifications["Notifications<br/>customer notifications"]
        payments["Payments"]
    end

    subgraph ai["ecommerce-ai :8002"]
        chat["Chat API /chat<br/>SSE stream, approvals"]
        assistant["Assistant graph (LangGraph)<br/>guardrails, gatekeeper, approval interrupt"]
        mcp["MCP server /mcp<br/>internal only, 5 read-only tools"]
        invoker["Tool invoker<br/>allowlist, validation, timeout"]
        consumer["Triage consumer"]
        triage["Triage graph (LangGraph)<br/>fallback template, token budget"]
        relay["Outbox relay"]
        usage["/usage/summary (ADMIN)"]
    end

    kafka[("Kafka")]
    pg[("PostgreSQL 16<br/>postgres-ai :5436")]
    llm["LLM provider<br/>Anthropic API"]
    otel["OpenTelemetry exporter<br/>none / console / OTLP"]

    client -->|"Bearer JWT"| gw
    gw -->|"/api/identity/auth/..."| identity
    gw -->|"/api/ai/health, /api/ai/chat/..."| chat
    chat --> assistant --> invoker
    mcp -. "internal clients (http://ai:8002/mcp)" .-> invoker
    invoker -->|"caller's JWT"| gw
    gw --> orders & inventory & notifications
    ai -->|"JWKS (verify tokens locally)"| identity

    payments -->|"payments.payment-failed"| kafka
    inventory -->|"inventory.stock-rejected"| kafka
    orders -->|"orders.order-cancelled"| kafka
    kafka --> consumer --> triage --> relay
    relay -->|"ai.order-triage-completed"| kafka
    kafka -->|"ai.order-triage-completed"| notifications

    assistant & triage -->|"messages API"| llm
    chat & consumer & triage & relay & usage --> pg
    ai -.->|"spans (allowlisted attributes)"| otel
```

## Flows

- **Chat** (`/chat`, US-05 to US-07): the customer's message passes the input guard, the model
  answers in a loop with the read-only tools (results wrapped as untrusted data), every segment
  passes the gatekeeper before it is streamed, and `cancel_order` pauses the graph for the
  customer's decision on the exact call. Contract: [chat-contract.md](chat-contract.md).
- **MCP** (`/mcp`, US-01/US-02): the same tool invoker for MCP clients, read-only tools only. Not
  routed by the gateway; reachable inside the compose network at `http://ai:8002/mcp`.
- **Triage** (US-03/US-04): failed-order events are grouped by order into one case; after a quiet
  period the triage graph explains it (or the deterministic template does), and the result and
  its event are written in one transaction and published by the outbox relay. The event is
  advisory: Notifications shows it to the customer, nobody acts on it.
- **Observability** (US-08): one `llm_calls` row per model call, spans through a scrubbing
  exporter, and the ADMIN usage summary. Guide: [observability.md](observability.md).

## Storage

One PostgreSQL database (`ecommerce_ai`), schema only through the packaged Alembic migrations
(`python -m ecommerce_ai migrate`, also run by the container entrypoint): triage cases, evidence,
results, outbox and dead letters; chat conversations, messages, LangGraph checkpoints, approvals
and the append-only action audit; guardrail events, per-user usage, daily token usage and
`llm_calls`. No table stores tokens, prompts or (outside the conversation itself) message text.

## Layers

`api → agents → tools → infrastructure`, and `messaging → agents`; `telemetry` is cross-cutting.
Agents hold the decisions and reach the outside world only through tools or ports, so the eval
harness ([evals.md](evals.md)) runs the production graphs against a stub platform.
