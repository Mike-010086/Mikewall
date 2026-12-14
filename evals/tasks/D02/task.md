# D02 — Enrich orders with customer region

Difficulty: medium (semantic-heavy) · Suggested budget cap: 35k tokens (all-in)

## Task
`starter/orders.csv` (`order_id,customer_ref,amount`) and `starter/customers.csv`
(`customer_id,region,updated_at`) describe the same customers, but the extracts were produced by
different systems and do not join cleanly as-is. Produce:
- `output/enriched_orders.csv` columns `order_id,customer_id,region,amount`: one row per order, in
  input order; `customer_id` in the canonical form used by `customers.csv` for matched orders
  (for unmatched orders, the reference as given, uppercased); `region` uppercased.
  Every order must appear exactly once — orders whose customer is unknown are kept, with region `UNKNOWN`.
  If a customer appears more than once in `customers.csv`, the most recent record wins.
- `output/summary.json`: `{"row_count":..., "matched":..., "unmatched":..., "total_amount":...,
  "by_region": {"<REGION>": total_amount, ...}}`

## Deliverables
- `output/enriched_orders.csv`
- `output/summary.json`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
