# D06 — Fill missing survey values by group median

Difficulty: medium · Suggested budget cap: 30k tokens (all-in)

## Task
`starter/survey.csv` (`id,region,score`); some scores are blank. Produce `output/filled.csv` with the
same columns and row order, blanks filled with the **median of the present scores in the same region**
(if a region had no present scores, use the overall median). Scores are numbers; write filled values
without unnecessary trailing zeros. Also `output/summary.json`:
`{"filled_count":..., "total_score":...}` (total after filling).

## Deliverables
- `output/filled.csv`
- `output/summary.json`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
