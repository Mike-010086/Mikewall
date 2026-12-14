# D07 — Categorize support tickets by keyword rules

Difficulty: easy · Suggested budget cap: 25k tokens (all-in)

## Task
Categorize `starter/tickets.csv` (`id,text`) into `output/categorized.csv` (`id,category`), same order.
Keyword rules (case-insensitive substring), applied in this priority order — first match wins:
1. `billing`: contains `charge`, `charged`, `refund`, or `invoice`
2. `bug`: contains `crash`, `error`, or `broken`
3. `account`: contains `password`, `login`, or `sign in`
4. `feature`: contains `add`, `feature`, or `request` — note: only if no rule above matched
5. otherwise `other`
Also `output/summary.json`: counts per category, e.g. `{"billing": n, ...}` (only categories present).

## Deliverables
- `output/categorized.csv`
- `output/summary.json`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
