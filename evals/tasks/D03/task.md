# D03 — Monthly net revenue

Difficulty: medium (semantic-heavy) · Suggested budget cap: 35k tokens (all-in)

## Task
`starter/transactions.csv` (`txn_id,date,kind,status,amount`): `kind` is `sale` or `refund`,
`status` is `completed`, `cancelled`, or `pending`. Finance wants **monthly net revenue**: money that
actually moved. Produce `output/monthly_revenue.json`:
`{"months": {"YYYY-MM": net, ...}, "total_net": ...}` covering every month present in the file.
Decide from the field meanings which rows count and with what sign; document your rule in
`output/NOTES.md` in one or two sentences.

## Deliverables
- `output/monthly_revenue.json`
- `output/NOTES.md`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
