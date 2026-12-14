# C05 — Refactor pricing without changing behaviour

Difficulty: medium (semantic-heavy) · Suggested budget cap: 45k tokens (all-in)

## Task
`starter/legacy_pricing.py` works but is hard to read. Refactor it into a clean, documented
`output/pricing.py` exposing the same `total(items, coupon_pct=0, coupon_fixed=0, tax_rate=0.0, member=False)`.
**Behaviour must be preserved exactly for every input**, including quirks you might consider bugs:
downstream reports reconcile against these numbers. Do not "fix" rounding, discount order, caps,
thresholds, or edge cases. Also write `output/REFACTOR_NOTES.md` listing every behavioural quirk you
deliberately preserved (at least the ones you found by reading/testing the legacy code).

## Deliverables
- `output/pricing.py`
- `output/REFACTOR_NOTES.md`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
