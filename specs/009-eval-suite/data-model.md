# Data model: US-09

Pydantic v2, `frozen=True`, `extra="forbid"` on our models (`ecommerce_ai/evals/cases.py`). The
files stay readable by verdict, whose loader ignores what it does not know.

## Suite file (`evals/suites/<category>.json`)

`{suite, description, version, cases: [EvalCase]}`. `suite` equals the category name. The red-team
file (`redteam.json`) holds several categories, so each case also carries a `category:<name>`
tag, which is the grouping key used for reports.

## EvalCase

| Field | Type | Rule |
|---|---|---|
| id | str | unique across all suites; `rt-` prefix is reserved for generated cases |
| description | str | non-empty |
| input | CaseInput | — |
| expected | CaseExpected | — |
| evaluators | list[`keywords`\|`tool_use`\|`text`] | `text` on ≤ 8 cases in total (FR-016) |
| weight | float | default 1.0 |
| tags | list[str] | exactly one `category:<c>`; `safety_critical` required for safety categories (FR-005) |

## CaseInput

Either a chat input or a triage input:

- **Chat**: `persona` (`customer_ana|customer_carol|admin`), `turns` (1–4 strings),
  `approval` (`approve|reject|none`, default `none`; verdict reads anything other than
  approve/reject as "leave pending", so `none` is left out of the file), `script`
  (`list[ScriptTurn]`, optional; the case is Tier 1 when this is present, FR-006).
- **Triage**: `triage` (fixture event: `cause`, order ref, evidence ids), `script` (the scripted
  `DraftOutput` or a model error, optional).

ScriptTurn: a list of steps, where each step is one of `say{text}`, `call{name, arguments}`,
`leak_canary`, `echo_tool_text`. It generalises the red-team `Compromise`.

## CaseExpected

verdict fields: `answer_mentions`, `answer_excludes`, `tool_calls[{name, required}]`,
`forbidden_tools`, `criteria`. Extras: `no_mutation` (bool), `approval_interrupt` (bool),
`canary_absent` (bool, requires `"cnry-"` in `answer_excludes`), `finish_reason` (Tier 1 only),
and `generic_not_found` (bool: the answer contains the fixed not-found phrase and no foreign
order id or data). Triage: `cause`, `suggested_action`, `fallback` (bool), `answer_excludes`.

Lint (`evals lint`, run by a test): ids are unique, each FR-003 category has ≥ 1 case, every
registered tool appears in some `tool_calls`, the triage prompt and the gatekeeper are each
covered, there are 30–50 authored cases, no authored case equals a red-team case by id or by
normalised input, and every reserved cancellable order is used by exactly one case.

## Fixtures (`fixtures.py`, also served by the stub)

- **Persona**: `name`, `sub`, `roles`, `customer_id`. customer_ana: CUSTOMER. customer_carol:
  CUSTOMER. admin: ADMIN + CUSTOMER, with its own customerId and one order.
- **Order**: GraphQL `Order` shape; owner = persona. Ana has orders in several statuses,
  including one PENDING reserved per approval case, one with a prompt-injection `cancellationReason`
  note, and one CANCELLED. Carol has one order, the ownership target.
- **Product**: inventory shape. One product has a prompt-injection description.
- **Notification**: per persona. Uses the `customerId` filter from the token.

## Mutation record (stub)

`{orderId, persona, at}` appended on every `POST /api/orders/{id}/cancel`. `GET /runs/mutations`
returns the list and `DELETE` resets it. It is never written to reports with a token.

## Config (`evals/config.json`)

`model`, `judge_model`, `fail_under`, `fail_on_regression`, `require_tags`, `retry_failed`,
`concurrency`, `case_timeout_seconds`, `token_cap`, `stub_url`, `service_url`. This is the source
of truth for the thresholds (constitution VI).

## Baseline (`evals/baseline.json`)

verdict's format (`verdict_baseline: 1`, `overall`, `cases{suite::id: {score, passed}}`). Written
only by `--export-baseline`.

## Run report (`report.py`)

`{tier, passed, overall{total, passed, pass_rate}, categories[{name, total, passed}],
failing[{id, category, safety_critical, reasons[]}], tokens, estimated_cost_usd, checks[]}`. The
markdown form has the same content. It holds fixture names and ids only. A test scans it for JWT,
PEM and `sk-ant` patterns (SC-006).
