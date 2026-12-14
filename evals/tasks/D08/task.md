# D08 — Cohort retention matrix

Difficulty: hard · Suggested budget cap: 40k tokens (all-in)

## Task
`starter/signups.csv` (`user_id,cohort_month`) and `starter/activity.csv` (`user_id,active_month`),
months as `YYYY-MM`. Produce `output/retention.csv` columns `cohort_month,cohort_size,m0,m1,m2`:
for each cohort month (sorted), `mk` is the fraction of the cohort active in month `cohort_month + k`,
rounded to 4 decimals; leave `mk` empty if that month is after the latest month present in either file.
Activity from users with no signup row is ignored; duplicate activity rows count once.
Also `output/summary.json`: `{"cohorts":..., "users":...}` (users = distinct signup users).

## Deliverables
- `output/retention.csv`
- `output/summary.json`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
