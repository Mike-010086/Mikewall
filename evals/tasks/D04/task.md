# D04 — Daily active events in local time

Difficulty: medium (semantic-heavy) · Suggested budget cap: 35k tokens (all-in)

## Task
`starter/events.csv` (`event_id,timestamp,type`) comes from clients in several timezones; timestamps
carry UTC offsets. The product team (based in Shanghai) wants daily event counts **in Asia/Shanghai
local time**. The same event may be delivered more than once. Produce `output/daily_counts.json`:
`{"days": {"YYYY-MM-DD": count, ...}, "total_unique": ...}`.
Decide from the field meanings how duplicates and timezones must be handled; document your rule in
`output/NOTES.md` in one or two sentences.

## Deliverables
- `output/daily_counts.json`
- `output/NOTES.md`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
