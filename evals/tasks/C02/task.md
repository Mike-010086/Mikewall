# C02 — Parse human durations

Difficulty: easy · Suggested budget cap: 20k tokens (all-in)

## Task
Implement `output/duration.py` with `parse_duration(text: str) -> int` returning total seconds.
Accepted forms: one or more `<integer><unit>` groups, units `d h m s`, optionally separated by single spaces
(e.g. `1h30m`, `2d 4h`, `45s`). Each unit may appear at most once, in descending order.
Raise `ValueError` for: empty/blank input, unknown units, repeated or out-of-order units, negative or
non-integer numbers, bare numbers without a unit.

## Deliverables
- `output/duration.py`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
