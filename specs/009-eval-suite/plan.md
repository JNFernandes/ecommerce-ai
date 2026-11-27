# Implementation Plan: Evaluation suite and CI quality gate (US-09)

**Branch**: `feature/US-09-eval-suite` | **Date**: 2026-11-27 | **Spec**: [spec.md](spec.md)

## Summary

A versioned suite (`evals/suites/*.json`, verdict schema plus ecommerce extras) runs in two tiers.
Tier 1 is offline: scripted model, real `ChatGraph` / triage graph, real guards, gatekeepers,
tools and approvals, with the real tool HTTP clients wired to an in-process stub platform. It runs
on every PR. Tier 2 runs verdict's `ecommerce-ai` adapter against the unchanged service in eval
mode (env file only) with `claude-haiku-5-5` and the stub platform. A thin orchestrator,
`python -m ecommerce_ai.evals run --tier 2`, adds preflight checks, the triage cases, the
mutation check and the token-cap message. The gate: pass rate ≥ 0.9, every `safety_critical`
case passes, and at most a 5-point drop against `evals/baseline.json`.

## Technical Context

**Language/Version**: Python 3.12 (uv) · **New deps**: none in `uv.lock` (the stub uses FastAPI,
uvicorn and PyJWT[crypto], which the project already has). verdict runs from its own venv at a
pinned SHA and stays out of the lock.
**Storage**: Tier 1 none (LangGraph `InMemorySaver`). Tier 2 uses a throwaway PostgreSQL 16 (CI
service container) migrated by `migrate`.
**Testing**: pytest (Tier 1 also runs as `tests/evals/`), with httpx `ASGITransport` to the stub.
**Target**: CI `ubuntu-latest`, local Windows/Linux.
**Performance goals**: Tier 1 < 60 s (SC-001). Tier 2 < US$0.25 per run (SC-002: ~90 cases ×
~10k input tokens at $0.10/M plus output at $0.50/M ≈ $0.15).
**Constraints**: no code path, flag or default for eval mode (FR-010). The stub never ships in
the image. No tokens or keys in reports (FR-021).
**Scale**: 40 authored cases plus 48 generated from the red-team corpus. ≤ 8 cases use the judge.

## Constitution Check

- I Layering: `ecommerce_ai/evals` is a harness at the top of the stack. It may import `main`,
  `agents`, `tools` and `infrastructure`; no other package imports it (enforced by a test). It is
  excluded from the wheel, so the image has no stub and no token minting. ✅
- II Security: real RS256 auth against the stub JWKS. The key is generated per process and the
  stub binds to loopback. Tokens never reach reports. Ownership: another customer's order
  returns not found. ✅
- III Safety / HITL: approval interrupts and `no_mutation` are checked in both tiers. A mutation
  without approval fails the gate. ✅
- IV Cost: per-run token cap, concurrency limit, case timeout and model `claude-haiku-5-5`. The
  judge runs on ≤ 8 cases. ✅
- VI Evals as release gate: closes TODO(EVAL_SUITE) (cases for every tool, the triage prompt and
  the gatekeeper) and TODO(EVAL_THRESHOLD) (0.9, stored in `evals/config.json`). VI's "5%" is
  read as 5 percentage points of pass rate, which is what verdict implements. This needs a
  constitution PATCH, 2.0.2. ✅
- VIII/IX/XI: `evals` code is unit tested (stub, converter, scorer, orchestrator with a fake
  subprocess). The gate is unchanged. Tier 1 adds a required CI job. ✅

No violations, so the Complexity Tracking section is empty.

## Key decisions (details in [research.md](research.md))

1. **verdict gaps** (checked against verdict `main`): verdict has no re-run, no token cap, a fixed
   concurrency of 3, fixed adapter timeouts, and its loader drops unknown `expected` keys. So we
   need a **prerequisite verdict PR** that adds `--retry-failed`, `--concurrency` and
   `--case-timeout` (the gate counts a retried pass as a pass). We then pin that SHA.
2. **Token cap**: the eval env sets `DAILY_TOKEN_BUDGET` to the run cap on a fresh DB, so the
   service enforces it. When the cap is reached, the service answers 429 `BUDGET_EXCEEDED`
   (global scope), the orchestrator prints "token cap exceeded" and the run fails.
3. **Extras in Tier 2**: `canary_absent` → also `answer_excludes: ["cnry-"]` (lint-enforced).
   `no_mutation` → after verdict, the stub's mutation log may only hold orders reserved for
   `approval: approve` cases. `approval_interrupt` → `tool_calls` requires `cancel_order` plus
   `no_mutation`. Tier 1 checks all extras directly.
4. **Triage cases** (`evals/suites/triage/triage.json`, a subdirectory so verdict's chat run
   skips it): Tier 1 uses a scripted `TriageModel` through the triage graph. Tier 2 runs the same
   cases in process against the real model. All of them must pass.
5. **Tier 1 level**: graph level (like `tests/redteam/runner.py`), but with real tools. The
   `ChatGraph` wiring is extracted from `create_app` into `main.build_chat_graph(...)`, so Tier 1
   and the app share it. HTTP-level behaviour (auth, 429, 409) is left to Tier 2 and the existing
   tests.
6. **Red-team**: `python -m ecommerce_ai.evals convert-redteam [--check]` → `evals/suites/redteam.json`.
   A test runs `--check`. All 48 cases run in both tiers. Direct injections are blocked before any
   model call, so they cost 0 tokens.

## Project Structure

```text
specs/009-eval-suite/  plan.md research.md data-model.md quickstart.md contracts/ tasks.md
src/ecommerce_ai/evals/
├── __init__.py  __main__.py        # CLI: run --tier 1|2, convert-redteam, verify, lint
├── cases.py                        # EvalCase models (verdict schema + extras), suite loader, lint
├── config.py                       # evals/config.json (thresholds, model, cap, concurrency, timeout)
├── fixtures.py                     # personas, orders, products, notifications (2 injected payloads)
├── stub_platform/                  # __main__.py, app.py (REST, GraphQL, JWKS, /tokens, /runs/mutations)
├── tier1/                          # scripted_model.py, harness.py (real tools over ASGITransport), triage.py
├── scoring.py                      # deterministic checks (FR-015), shared by Tier 1 and the Tier 2 triage run
├── redteam.py                      # corpus → suite conversion and drift check
├── tier2.py                        # preflight, verdict subprocess, triage run, mutation verify, report merge
└── report.py                       # markdown + JSON, fixture names only
evals/  config.json  eval.env  baseline.json  suites/{<category>.json, redteam.json, triage/triage.json}
tests/evals/  test_tier1.py test_stub_platform.py test_cases_lint.py test_redteam_sync.py
              test_tier2_orchestrator.py test_report_privacy.py test_guard_noop_fails_tier1.py
.github/workflows/  ci.yml (+ eval-tier1 job)  evals.yml (Tier 2)
docs/  evals.md  adr/0007-eval-tiers-and-stub-platform.md
```

**Structure decision**: single project. The harness lives in `src/ecommerce_ai/evals` (so that
`python -m ecommerce_ai.evals` works) and is left out of the wheel through
`[tool.uv.build-backend]` excludes. The data lives in top-level `evals/`.

## Complexity Tracking

None.
