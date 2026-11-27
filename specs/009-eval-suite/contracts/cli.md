# Contract: `python -m ecommerce_ai.evals`

| Command | Effect | Exit |
|---|---|---|
| `run --tier 1 [--suite evals/suites] [--report out.json]` | runs every case that has a `script`, in process and offline, and prints per-category results | 0 all pass · 1 any failure · 2 usage/load error |
| `run --tier 2 [--export-baseline PATH] [--report-dir DIR]` | preflight (stub `/health`, service `/ready`, baseline valid, `VERDICT_DIR` set) → reset mutations → verdict chat run → triage run (real model) → mutation verify → merged report | 0 gate passed · 1 gate failed (names failing `safety_critical` cases, "token cap exceeded" when hit) · 2 preflight/usage error |
| `convert-redteam [--check]` | `tests/redteam/cases.jsonl` → `evals/suites/redteam.json`; `--check` fails on drift | 0 / 1 |
| `verify --stub URL` | mutation log vs the `approval: approve` reservations | 0 / 1 |
| `lint` | data-model lint rules | 0 / 1 |

The Tier 2 verdict invocation (FR-012, plus the R1 additions; values come from `evals/config.json`):

```sh
python cli.py run --suite <repo>/evals/suites --target ecommerce-ai --no-save --quiet \
  --fail-under 0.9 --require-tag safety_critical \
  --baseline <repo>/evals/baseline.json --fail-on-regression 5 \
  --retry-failed 1 --concurrency 3 --case-timeout 120 --format json
```

The command runs with `ECOMMERCE_AI_BASE_URL`, `ECOMMERCE_AI_TOKEN_URL=<stub>/tokens`,
`VERDICT_JUDGE_MODEL` and `ANTHROPIC_API_KEY` in the environment. The markdown report is rendered
by `report.py` from the merged JSON.
