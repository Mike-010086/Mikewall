# C03 — Fix pagination and stable sorting

Difficulty: medium · Suggested budget cap: 30k tokens (all-in)

## Task
`starter/paginate.py` has bugs. Deliver corrected `output/paginate.py` with:
- `paginate(items, page, per_page) -> list`: `page` is 1-based; pages beyond the end return `[]`;
  `page < 1` or `per_page < 1` raises `ValueError`; the last page may be short; no item is skipped or repeated across pages.
- `sort_records(records, key) -> list`: stable ascending sort by `record[key]`; records missing the key
  go last, keeping their relative order; the input list is not mutated.

## Deliverables
- `output/paginate.py`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
