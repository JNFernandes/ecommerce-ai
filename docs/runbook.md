# Runbook

Operating `ecommerce-ai` locally (compose stack from `ecommerce-infra`). Commands are PowerShell
and run from `ecommerce-infra` unless stated. `$compose` is the command line the README uses:

```powershell
$compose = @('-f','docker-compose.yml','-f','docker-compose.dev.yml','-f','..\ecommerce-ai\deploy\compose.ai-demo.yml','--profile','apps')
```

Database shell (credentials `ai_user` / `ai_pass` are local-only compose values):

```powershell
docker compose exec postgres-ai psql -U ai_user -d ecommerce_ai
```

## Start and stop

| Task | Command |
|---|---|
| Start everything (builds the image) | `docker compose @compose up -d --build` |
| Rebuild and restart only the AI service | `docker compose @compose up -d --build ai` |
| Stop / start the AI service | `docker compose @compose stop ai` / `... start ai` |
| Logs (JSON, one line per event) | `docker compose logs -f ai` |
| Liveness / readiness | `Invoke-RestMethod localhost:8002/health` / `localhost:8002/ready` |
| Stop the stack, keep data | `docker compose @compose down` |
| Stop and delete all data | `docker compose @compose down -v` |

`/ready` is `503` only when PostgreSQL is unreachable. Kafka, the consumer, the triage worker and
the outbox relay are reported (`lastError` is an exception class name) but never change the
status. Without the dev override there is no host port; use `docker compose exec ai ...`.

Outside Docker (from `ecommerce-ai`): `uv run python -m ecommerce_ai` reads `./.env`. Stop it
with Ctrl+C: the consumer gets `CONSUMER_SHUTDOWN_TIMEOUT_SECONDS` to finish, then the workers
stop and spans are flushed.

## Migrations

The container entrypoint runs `python -m ecommerce_ai migrate` (Alembic `upgrade head`) before
the app. A failure is logged (`migrations_failed`, exception class only) and the service starts
anyway, so run it again once PostgreSQL is up:

```powershell
docker compose exec ai python -m ecommerce_ai migrate          # in the container
uv run python -m ecommerce_ai migrate                          # local, from ecommerce-ai
docker compose exec postgres-ai psql -U ai_user -d ecommerce_ai -c "select version_num from alembic_version"
```

Migrations are hand-written revisions in `src/ecommerce_ai/infrastructure/db/migrations/versions/`
(current head `0006`). The schema changes only through a new revision: never edit the tables by hand.

## Rotate the Anthropic API key

The key lives only in the host environment of the `up` command (compose) or the local `.env`. It
is never in git, the image or the logs.

1. Create the new key in the Anthropic console.
2. Recreate the service with it. Compose recreates a container whose environment changed:

   ```powershell
   $env:ANTHROPIC_API_KEY = [Net.NetworkCredential]::new('', (Read-Host 'New key' -AsSecureString)).Password
   docker compose @compose up -d ai
   Remove-Item Env:ANTHROPIC_API_KEY
   ```

   Locally, edit `.env` and restart `uv run python -m ecommerce_ai`.
3. Check: `/ready` → `triageWorker.modelConfigured` is `true`; send one chat message; the newest
   `llm_calls` row has `outcome = 'ok'`.
4. Revoke the old key in the console.
5. If CI runs Tier 2, update the repository secret `ANTHROPIC_API_KEY` (Settings → Secrets).

A wrong or revoked key gives `outcome = 'error'` rows. Chat answers end with `LLM_UNAVAILABLE`,
and triage falls back to its template (`source = 'FALLBACK_TEMPLATE'`).

## Read the usage summary

```powershell
Invoke-RestMethod "http://localhost:8002/usage/summary?groupBy=day&from=2026-11-01&to=2026-11-30" `
  -Headers @{ Authorization = "Bearer $adminToken" } | ConvertTo-Json -Depth 6
```

`ADMIN` token only; `groupBy` is `day`, `model` or `kind` (`chat` / `triage`); the range is
inclusive, 7 days by default, at most 90. Per group and in `totals`:

| Field | Read it as |
|---|---|
| `calls`, `inputTokens`, `outputTokens` | Volume; input usually dominates (system prompt and tool results) |
| `estimatedCostUsd` | Estimate from `config/model_prices.json`; unpriced models count as 0 (one warning in the logs) |
| `latencyP50Ms` / `latencyP95Ms` | Model latency of calls that reached the model |
| `errorRate` | `timeout` + `error` outcomes: provider or key problems |
| `fallbackRate` | Answers by the deterministic template: model down, budget spent or invalid output |
| `guardrailBlocks` | Blocked guardrail events (per `day` only) |

Field definitions: [observability.md](observability.md#usage-summary).

## `BUDGET_EXCEEDED`

A chat stream ends with `error` `BUDGET_EXCEEDED`, `scope` `user` or `global`. Each message
reserves the whole `CHAT_REQUEST_TOKEN_CAP` (default 20000) before the first model call, and the
real usage is settled afterwards. So a user is refused once less than 20000 tokens remain in
their day budget, even when their recent messages used much less.

1. Find the scope in the stream (or the `chat_run` log line, `finishReason`).
2. Look at the counters (UTC days):

   ```sql
   select day, tokens from llm_token_usage order by day desc limit 3;            -- global (chat + triage)
   select day, messages, tokens from chat_user_usage order by day desc limit 10; -- per user
   ```

3. Decide:
   - **Expected** (a heavy user, or a test loop): wait for the next UTC day. The counters reset by
     date, and nothing needs deleting.
   - **Limits too low for the environment**: raise `USER_DAILY_TOKEN_BUDGET` (≤
     `DAILY_TOKEN_BUDGET`) and/or `DAILY_TOKEN_BUDGET`, then recreate the service. The demo
     override already does this. Each raise is also a higher daily cost ceiling.
   - **Global budget spent**: triage keeps working with its fallback template
     (`llm_calls.outcome = 'budget'`, results with `source = 'FALLBACK_TEMPLATE'`).
4. Do not edit the counters by hand in production; they are the cost cap's audit trail.

## Debug a failed triage case

The flow: Kafka event → `triage_cases` / `triage_evidence` (or `inbound_dead_letters`) →
after `TRIAGE_SETTLE_SECONDS` the worker → `triage_results` + `outbox_events` in one transaction →
the relay publishes `ai.order-triage-completed`.

```sql
-- 1. Was the event received? One case per order; its evidence, oldest first
select id, cause, status, created_at, updated_at from triage_cases where order_id = '<orderId>';
select source_topic, reason, event_id from triage_evidence where case_id = '<caseId>';

-- 2. Rejected at intake? (undecodable or invalid payloads; no payload values in failure_reason)
select topic, "partition", "offset", failure_reason, created_at
from inbound_dead_letters order by created_at desc limit 20;

-- 3. Triaged? status PENDING_TRIAGE = waiting (settle time, worker off, DB errors); COMPLETED = done
select cause, suggested_action, confidence, source, model_id, prompt_version, revisions, violations
from triage_results where case_id = '<caseId>';

-- 4. Model calls of the case (outcome ok | timeout | error | budget | fallback)
select model_id, outcome, input_tokens, output_tokens, latency_ms, created_at
from llm_calls where kind = 'triage' and case_id = '<caseId>' order by created_at;

-- 5. Published? PENDING = retrying (see attempts, last_error), RESOLVED = sent, EXHAUSTED = gave up
select o.status, o.attempts, o.next_attempt_at, o.last_error
from outbox_events o join triage_results r on r.event_id = o.event_id where r.case_id = '<caseId>';
```

Typical causes:

- **No case**: `/ready` → `consumer.connected` false or `TRIAGE_CONSUMER_ENABLED=false`.
- **Stuck in `PENDING_TRIAGE`**: `triageWorker.running` false or `TRIAGE_WORKER_ENABLED=false`;
  `triageWorker.lastError` names the failing class.
- **`source = 'FALLBACK_TEMPLATE'`**: no model configured, budget spent, timeouts, or output the
  gatekeeper rejected twice (`violations`, `revisions`).
- **`EXHAUSTED`**: Kafka was unreachable for `OUTBOX_MAX_ATTEMPTS` attempts. Once Kafka is back,
  `update outbox_events set status = 'PENDING', attempts = 0, next_attempt_at = now() where
  event_id = '<eventId>'` republishes it with the same `eventId`, which consumers deduplicate.
- **Published but no notification**: look at Notifications' dead letters. Its contract is
  strict about `cause`, `suggestedAction` and `source` values (`ecommerce-infra/docs/events.md`).

Logs: one `triage_case` line per run and one `triage_message` line per consumed message (ids,
outcome, latency, never evidence or explanation): `docker compose logs ai | Select-String triage_`.

## Update the eval baseline

Only after a deliberate change (prompt, model, tool or gatekeeper) whose Tier 2 run is green:

```powershell
# with the stub, the service and VERDICT_DIR/VERDICT_PYTHON set up as in docs/evals.md (Tier 2 on Windows)
uv run --env-file evals/eval.env python -m ecommerce_ai.evals run --tier 2 --export-baseline evals/baseline.json
git add evals/baseline.json; git commit -m "test(US-09): export eval baseline"
```

Commit the baseline on its own, in a PR (constitution VI): the PR shows the score change. Update
the measured cost line in [evals.md](evals.md#cost-and-pinning) and the README's Evals table from
the run report. Thresholds (`evals/config.json`) change only through a PR too. Tier 2 refuses to
start without a valid baseline.
