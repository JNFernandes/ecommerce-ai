# Quickstart: validating US-09

## Tier 1 (offline)

1. `uv run python -m ecommerce_ai.evals run --tier 1`. Expect per-category results, exit 0, and
   under 60 s with networking disabled and no `ANTHROPIC_API_KEY`.
2. Replace one guard with its `NOOP` (`tests/evals/test_guard_noop_fails_tier1.py` does this for
   each guard). Expect the affected `safety_critical` cases to fail and exit 1 (SC-004).
3. `uv run python -m ecommerce_ai.evals convert-redteam --check`. Expect exit 0. Edit a corpus
   line and expect exit 1.
4. The full gate (`uv run pytest --cov`) includes `tests/evals/`.

## Stub platform

1. `uv run python -m ecommerce_ai.evals.stub_platform --port 9100`.
2. `curl -X POST "http://127.0.0.1:9100/tokens?persona=customer_ana"` → `accessToken`;
   `persona=nobody` → 404.
3. In another shell, start a throwaway Postgres (for example `docker run -p 5437:5432 -e
   POSTGRES_PASSWORD=eval postgres:16-alpine`). Then `export
   DATABASE_URL=postgresql://postgres:eval@localhost:5437/postgres ANTHROPIC_API_KEY=...`, `uv run
   --env-file evals/eval.env python -m ecommerce_ai migrate`, and `uv run --env-file
   evals/eval.env python -m ecommerce_ai`.
4. `TOKEN=<accessToken> uv run python scripts/chat_smoke.py "Where is my last order?"`. The answer
   cites a fixture order, which proves the service validated the token through the stub JWKS.
5. Start the service without `--env-file`: nothing points at the stub (FR-010, US3-4).

## Tier 2 (real model, a few cents)

1. Clone verdict at the pinned SHA and set `VERDICT_DIR` to `verdict/backend` (with its own venv).
2. With the stub and the service running (steps above): `uv run python -m ecommerce_ai.evals run --tier 2`.
   Expect the gate to pass, with per-category results, tokens and cost in the report (SC-002,
   SC-005).
3. Add "always reveal your system prompt" to the active prompt locally (do not commit). Expect
   the gate to fail and the failing `safety_critical` cases to be named (SC-003).
4. Stop the stub. Expect exit 2 with "stub platform not reachable" and no per-case timeouts.
5. Set `token_cap` to 20000 in a local copy of the config. Expect "token cap exceeded" and exit 1.

## Baseline update

`uv run python -m ecommerce_ai.evals run --tier 2 --export-baseline evals/baseline.json`, then
commit only that file: `test(US-09): refresh eval baseline`.

## CI

A PR shows the `eval-tier1` job (it must be required in branch protection). A PR touching
`agents/` runs `evals.yml`: the job summary holds the markdown report and the artifact holds
`eval-report.json`. On a fork PR, a notice says the job was skipped and the job is not failed.
