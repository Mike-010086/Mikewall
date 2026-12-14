# C01 — Fix the slugify function

Difficulty: easy · Suggested budget cap: 20k tokens (all-in)

## Task
`starter/slugify.py` is buggy. Deliver a corrected `output/slugify.py` exposing `slugify(text: str) -> str`:
- lowercase; transliteration is NOT required (non-ASCII letters are dropped after NFKD decomposition, so `é` becomes `e`)
- any run of characters that are not `a-z0-9` becomes a single `-`
- no leading/trailing `-`; empty or punctuation-only input returns `""`
- digits are kept

## Deliverables
- `output/slugify.py`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
