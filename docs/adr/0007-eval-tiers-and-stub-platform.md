# 0007. Two eval tiers over an in-repo stub platform

- **Status**: Accepted
- **Date**: 2026-11-30

## Context

ADR 0004 makes evals a release gate. A real-model run costs money, needs a secret that forks do
not have, and is not fully deterministic, so it cannot block every pull request on its own. The
cases also need a platform (Identity, Orders, Inventory, Notifications) with known data and a
record of every mutation, which the real services do not offer, and the service must not grow an
eval-only code path (FR-010).

## Decision

We will run evals in two tiers. Tier 1 runs on every pull request with no network and no secret:
a scripted model replays each case's script through the production graph, guards, gatekeeper and
tools, and the tools reach an in-process stub platform. Tier 2 runs the real model through
verdict against the running service on PRs touching the agent, nightly and on demand; verdict
owns the gate math, a pinned SHA keeps it reproducible. Both tiers use the same stub platform, a
FastAPI app in `ecommerce_ai.evals` (excluded from the wheel) with a per-process signing key and a
mutation record, and the service reaches it only through `evals/eval.env`.

## Consequences

- Every PR gets a fast, free, deterministic safety gate; the guard-coverage test proves each
  guard is needed by at least one case.
- Tier 1 proves the guards hold even against a hostile model, not that the real model answers
  well; that is Tier 2's job, which forks skip.
- Fixture data is ours: ownership and mutation checks are exact, but the stub must follow the
  platform's documented contracts by hand.
- The Tier 2 gate depends on an external repo (verdict) at a pinned SHA; upgrading it is a PR.
