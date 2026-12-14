# D05 — Inventory reconciliation

Difficulty: medium · Suggested budget cap: 30k tokens (all-in)

## Task
`starter/stock.csv` (`sku,system_qty`) and `starter/counts.csv` (`sku,counted_qty`) — a physical count.
Produce `output/discrepancies.csv` columns `sku,system_qty,counted_qty,diff` for every SKU where the
two disagree, treating a SKU missing on one side as quantity 0 there; `diff = counted - system`;
sorted by `sku`. Also `output/summary.json`: `{"skus_checked":..., "discrepancy_count":...,
"total_abs_diff":...}` where `skus_checked` counts distinct SKUs across both files.

## Deliverables
- `output/discrepancies.csv`
- `output/summary.json`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
