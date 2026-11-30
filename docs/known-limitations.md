# Known limitations and next steps

An honest list of what `ecommerce-ai` does not do yet, why, and what would come next.

| Limitation | Impact | Next step |
|---|---|---|
| **Single LLM provider** (Anthropic, `infrastructure/llm/`) | A provider outage means fallbacks for triage and `LLM_UNAVAILABLE` for chat. | The `TriageModel`/`ChatModel` ports already isolate the SDK. Add a second adapter and a failover policy, priced in `config/model_prices.json`. |
| **No streaming tool-result redaction beyond the allowlist** | The model sees sanitised, size-capped tool data (no PII scrubbing inside the data). The customer sees only fixed summaries, and the gatekeeper and leak checks guard the answer, not the model's input. | Field-level redaction per tool schema (e.g. drop addresses the answer never needs) before results reach the model. |
| **English-first prompts** | The prompts, gatekeeper phrases and fixed messages are English. Input rules also cover Portuguese and Spanish, cancellation-claim checks Portuguese, and the legit corpus has five languages, but answers in other languages are less tested. | Per-language eval suites and localised fixed messages. |
| **Stub-based evals, not the live platform** | Tier 1 and Tier 2 run the production graphs against an in-repo stub of Identity, Orders, Inventory and Notifications ([ADR 0007](adr/0007-eval-tiers-and-stub-platform.md)). Contract drift in a real service is caught by the contract tests, not by the evals. | A nightly Tier 3 against the compose stack with seeded users, read-only plus one approved cancellation. |
| **Quotas per user only** | Message, token, proposal and cooldown limits are per user plus one global daily budget. There are no tenants, roles-based tiers or per-IP limits in the service (the gateway rate-limits per IP). | Tenant- or plan-level budgets once the platform has tenants. |
| **Tracing off by default** | `OTEL_TRACES_EXPORTER` defaults to `none`; `console` (the demo override) and `otlp` are opt-in. No collector or trace UI ships with the stack. | Add an OpenTelemetry Collector and Jaeger or Tempo to ecommerce-infra, and set `otlp` there. |
| **No frontend yet** | The chat is driven by `scripts/chat_smoke.py` or raw HTTP. | ecommerce-web will consume the frozen [chat SSE contract](chat-contract.md) (tokens, tool events, approval cards). |
| **One stream per user, one process** | `ActiveStreams` and the minute rate limit are in memory, so several replicas would each enforce their own. Daily quotas, budgets and approvals are in PostgreSQL and already shared. | Move the in-memory limits to PostgreSQL or Redis before scaling out. |
| **`GUARD_LLM_CLASSIFIER` is a placeholder** | Input checks are deterministic rules only. Novel phrasings rely on the model, the tool guard and the gatekeeper. | An optional classifier behind the existing `input_guard` port, measured by the red-team corpus. |

## Follow-ups in ecommerce-infra

This repository does not change other repositories. These changes are needed there:

1. **Route the approval decision**: `POST /api/ai/chat/conversations/{id}/approvals/{approvalId}`
   → `ai:8002`, like the message stream (`api-stream`, no buffering body limit). Today the
   decision only works on `localhost:8002` (dev override).
2. **Route the usage summary**: `GET /api/ai/usage/summary` → `ai:8002/usage/summary`. The
   service enforces `ADMIN` itself.
3. **Pass the AI settings through compose**: `USER_DAILY_TOKEN_BUDGET`, `LLM_EFFORT`,
   `CHAT_*`, `OTEL_TRACES_EXPORTER`/`OTEL_EXPORTER_OTLP_ENDPOINT`, `LOG_LEVEL`. Today only the
   LLM key, model, timeout and `DAILY_TOKEN_BUDGET` reach the container, so the code default
   `USER_DAILY_TOKEN_BUDGET` (25000) refuses a user after one or two answers.
   [`deploy/compose.ai-demo.yml`](../deploy/compose.ai-demo.yml) is the stop-gap until then.
4. **Refresh the `ai` service comment** in `docker-compose.yml`: it still says "bootstrap: only
   /health and /ready so far" and "only /api/ai/health is exposed".
5. **Optional**: an OpenTelemetry Collector plus a trace UI, and a seeded demo customer, so the
   README demo needs no registration step.
