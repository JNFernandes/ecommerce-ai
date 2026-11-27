# Evals (US-09)

## Tier 1 in CI

`ci.yml` job `eval-tier1` runs `uv run python -m ecommerce_ai.evals run --tier 1` on every pull
request and push to `main`, and writes the markdown report to the job summary.

**Required check (manual repo setting, FR-017):** add `Eval Tier 1` to the required status checks
of the `main` branch protection (Settings → Branches → `main` → Require status checks). The
workflow cannot set this itself.
