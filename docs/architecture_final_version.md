# AI service architecture

The AI service answers through tools that act with the caller's own token. Every change passes a gate: a user approval at runtime, and an eval gate before release.

```mermaid
flowchart TB
  web["Web app<br/>chat over SSE through the gateway"]
  mcpc["MCP client<br/>calls /mcp directly, not through the gateway"]
  kafka["Kafka events<br/>order cancelled, payment failed, stock rejected"]

  subgraph svc["AI service: FastAPI, LangGraph, FastMCP, PostgreSQL"]
    chat["Chat assistant<br/>the model picks a tool or writes the answer"]
    mcps["MCP server<br/>the platform's tools for any MCP client"]
    triage["Triage worker<br/>explains a failed order with one of four causes"]
    subgraph tools["Tools act with the caller's own token"]
      read["Read tools<br/>read-only by default, over the platform APIs"]
      gate["Approval gate<br/>a change, such as cancelling an order, waits for approval"]
    end
    result["Triage result<br/>ai.order-triage-completed: cause and explanation"]
  end

  platform["Platform APIs<br/>Orders, Inventory, through the gateway"]
  otel["OpenTelemetry<br/>allowlisted traces, usage summary for admins"]
  notif["Notifications<br/>stores the explanation for the customer"]

  web --> chat
  mcpc --> mcps
  kafka --> triage
  chat --> tools
  mcps --> tools
  triage --> result
  tools --> platform
  svc --> otel
  result --> notif

  classDef gateNode stroke-width:3px
  class gate gateNode
```

## How it works

Three things start work in the AI service: a chat message from the web app, a call from an MCP client, and a failed-order event on Kafka. The chat assistant and the MCP server reach the platform only through the tools, which act with the caller's own token and are read-only by default. A change such as cancelling an order stops at the approval gate until the user approves that exact action. The triage worker publishes its explanation to Kafka for Notifications, and the service sends traces without message text.

## Evals

Before any change ships, the eval suite runs the same service against a stub platform instead of the real APIs.

```mermaid
flowchart LR
  stub["Stub platform<br/>fixed data and test signing keys"] --> t1["Tier 1<br/>deterministic, every pull request"]
  t1 --> t2["Tier 2<br/>real model, run through verdict"]
  t2 --> gate["Gate<br/>90% pass rate, no safety failure,<br/>drop within 5 points"]
```

The gate blocks a change below 90% pass rate, on any safety failure, or on a drop of more than 5 points. See ADR 0007 in the verdict repository for the decision behind it.

## Events

| Topic | Produced by | Consumed by | Content |
|---|---|---|---|
| `orders.order-cancelled` | Orders | AI triage worker | Order id, customer id, optional reason |
| `payments.payment-failed` | Payments | AI triage worker | Payment id and the order id to use |
| `inventory.stock-rejected` | Inventory | AI triage worker | Reservation id and the order id to use |
| `ai.order-triage-completed` | AI | Notifications | Order id, cause, explanation, suggested action, confidence, prompt version, model id |

The triage cause is one of PAYMENT_FAILED, STOCK_REJECTED, CANCELLED_BY_USER or UNKNOWN. The platform's `events.md` is the source of truth for every topic and payload.

The whole platform is described in the `ecommerce-infra` repository: `docs/architecture.md`.
