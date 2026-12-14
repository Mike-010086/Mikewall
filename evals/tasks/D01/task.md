# D01 — Clean a messy sales extract

Difficulty: easy · Suggested budget cap: 25k tokens (all-in)

## Task
Clean `starter/sales_raw.csv` (columns `id,name,amount,date`) into `output/clean.csv` with the same columns:
- trim whitespace; lowercase `name`
- drop exact duplicate rows (after trimming/lowercasing)
- drop rows with empty name, non-numeric amount, negative amount, or a date that is not a valid `YYYY-MM-DD`
- keep original row order; amounts formatted with two decimals
Also write `output/summary.json`: `{"rows_in": ..., "rows_out": ..., "total_amount": ...}` (total of kept rows).

## Deliverables
- `output/clean.csv`
- `output/summary.json`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
