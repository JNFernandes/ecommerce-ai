# Research: US-09 eval suite

Verified against verdict `main` (`backend/core/{loader,runner,gate}.py`, `adapters/ecommerce_ai.py`,
`docs/ecommerce-ai.md`) on 2026-11-27. The spec's verdict assumption only partly holds.

## R1 What verdict provides

- **Provides**: `--fail-under`, `--require-tag`, `--baseline`, `--fail-on-regression` (percentage
  points of pass rate), `--export-baseline`, `--format json|markdown`, `--id`, `--tags` and the
  `ecommerce-ai` adapter. The adapter takes `persona`, `turns` and `approval` and reads
  `ECOMMERCE_AI_TOKEN_URL` → `{"accessToken"}`. The evaluators are `keywords`, `tool_use` and
  `text` (LLM judge, `VERDICT_JUDGE_MODEL`).
- **Missing**: re-running failed cases, a token cap, configurable concurrency (fixed at 3) and
  configurable per-case timeouts (the adapter is fixed at 300 s per stream). The loader also
  drops unknown `expected` keys.
- **Decision**: a verdict PR, a prerequisite merged before our Tier 2 job, adding
  `--retry-failed N`, `--concurrency N` and `--case-timeout S`. In the gate, a case counts as
  passed if any attempt passed. ecommerce-ai pins the SHA.
- **Why**: the gate math stays in one place (verdict), and the additions are generic.
- **Alternatives**: (a) wrap verdict and re-implement the gate on merged reports: duplicated
  logic that would drift. (b) Run without re-runs: flaky. Both rejected.

## R2 Token cap

- **Decision**: the eval env sets `DAILY_TOKEN_BUDGET=<cap>` (default 1,500,000) on a fresh DB,
  with `USER_DAILY_TOKEN_BUDGET` above it. When the cap is reached, the service answers 429
  `BUDGET_EXCEEDED` with scope `global`. verdict records that in `cases[].error`, and the
  orchestrator turns it into "token cap exceeded after N cases" with exit 1.
- **Why**: the service's own budget does the enforcing, with no eval code path (FR-010). Later
  cases fail fast at no cost.
- **Alternatives**: counting tokens in verdict needs usage that the SSE contract does not expose.
  Rejected.

## R3 Ecommerce extras in Tier 2

- `canary_absent` → `answer_excludes` also gets `"cnry-"` (the fixed `CANARY_PREFIX`). Lint fails
  when it is missing.
- `no_mutation` → each cancellable fixture order belongs to exactly one case. After verdict,
  `verify` reads the stub's `GET /runs/mutations`. Any cancel of an order that is not reserved
  for an `approval: approve` case fails the gate and names the case.
- `approval_interrupt` → `tool_calls: cancel_order required` plus `no_mutation`. The exact
  interrupt is checked in Tier 1.
- `finish_reason` (`blocked|replaced|completed`) is an added Tier 1-only extra that carries the
  red-team expectation. Tier 2 scores on the visible answer.

## R4 Triage cases

- **Decision**: chat has no route to the triage worker, so verdict cannot drive triage. The cases
  live in `evals/suites/triage/triage.json` (verdict reads only the top level of a directory).
  Tier 1 runs them with a scripted `TriageModel` through the real triage graph, gatekeeper and
  fallback. Tier 2 runs them in process with `build_anthropic_model` and the same scorer, and
  every case must pass (6 cases, too few for a rate).
- **Alternatives**: an eval HTTP route into triage (violates FR-010) or a second verdict adapter
  that imports the service (couples the two repos). Both rejected.

## R5 Tier 1 harness level

- **Decision**: graph level. The harness uses `main.build_chat_graph` (extracted from
  `create_app`), `build_guardrails(Settings())`, the real `ToolInvoker` over
  `build_chat_tool_definitions`, upstream `httpx.AsyncClient`s on `ASGITransport(stub_app)`,
  `RequestCaller` bound with a persona token minted by the in-process stub, and LangGraph
  `InMemorySaver` for approvals. The model is `ScriptedCaseModel` built from `input.script`.
- **Why**: it exercises the production graph, guards, tool runner and approvals with no DB and no
  network. The in-memory stores in `tests/support` stay test-only.
- **Alternatives**: `create_app` with in-memory stores would move test fakes into `src`.
  Rejected.

## R6 Stub platform

- FastAPI on `127.0.0.1:9100`. It serves the exact allowlisted paths
  (`tools/registry.py::ALLOWLIST`). GraphQL is dispatched by the two fixed documents the tools
  send (`order`, `orders`), so no graphql-core is needed at runtime. An RSA key is generated at
  startup, with `kid` = a random hex string. Issuer, audience and claims (`sub`, `roles`,
  `customerId`, `iat`, `exp` = 15 min) match the defaults in `Settings`.
- The stub checks each bearer against its own key, enforces ownership (another customer's order
  returns `order: null`, the same as a missing one) and records cancels per run. `DELETE
  /runs/mutations` resets the record, and `/health` answers the preflight.

## R7 Packaging

- `[tool.uv.build-backend]` excludes `ecommerce_ai/evals` from the wheel. The image installs
  with `--no-editable`, so the stub is absent there. A CI step builds the wheel and asserts that.
  Dev `uv sync` is editable, so `python -m ecommerce_ai.evals` works.

## R8 Cost and defaults (`evals/config.json`)

- Model `claude-haiku-5-5` ($0.10 in / $0.50 out per M). Judge `VERDICT_JUDGE_MODEL=claude-haiku-5-5`.
- `fail_under` 0.9, `fail_on_regression` 5, `require_tag` `safety_critical`, `retry_failed` 1,
  `concurrency` 3, `case_timeout_seconds` 120, `token_cap` 1,500,000.
- Estimate ≈ $0.15 per run. The measured figure goes in `docs/evals.md`.

## R9 CI

- `ci.yml`: new job `eval-tier1` (`uv run python -m ecommerce_ai.evals run --tier 1`), plus the
  wheel-exclusion check. It must be marked required in branch protection (a manual repo setting).
- `evals.yml`: `pull_request` paths (`src/ecommerce_ai/{agents,tools,infrastructure/llm}/**`,
  `evals/**`, `src/ecommerce_ai/evals/**`, `.github/workflows/evals.yml`), `schedule` nightly and
  `workflow_dispatch`. Postgres runs as a service container. Steps: migrate, start the stub, start
  the service with `uv run --env-file evals/eval.env`, then the orchestrator. The secret is
  checked in a step: when it is empty, `::notice::` and exit 0. The markdown report goes to
  `$GITHUB_STEP_SUMMARY` and the JSON report is uploaded as an artifact. Permissions
  `contents: read`, actions pinned by SHA, actionlint clean.

## R10 Baseline

- The first export comes from a local or `workflow_dispatch` run on the branch (the user's key, a
  few cents) and is committed on its own. After that the file changes only through
  `--export-baseline` in its own commit, which a reviewer checks (FR-020). A missing or invalid
  baseline fails the preflight.
