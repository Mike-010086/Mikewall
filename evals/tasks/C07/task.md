# C07 — Log parser with summary report

Difficulty: medium · Suggested budget cap: 40k tokens (all-in)

## Task
`starter/access.log` lines are: `<iso-timestamp> <METHOD> <path> <status> <bytes> <latency_ms>`.
Some lines are malformed. Write `output/parse_logs.py` exposing `summarize(lines) -> dict` and, when run
as `python3 output/parse_logs.py starter/access.log output/summary.json`, writing that dict as JSON:
- `total_requests`: well-formed lines only
- `malformed_lines`: count of the rest (blank lines count as malformed)
- `status_counts`: `{"2xx": n, "4xx": n, "5xx": n}` (only classes present)
- `top_paths`: up to 3 `[path, count]` pairs, count descending, ties broken by path ascending
- `total_bytes`: sum of bytes over well-formed lines
- `p95_latency_ms`: nearest-rank 95th percentile of latency (sorted, index `ceil(0.95*n)-1`); `null` if none
Then run it to produce `output/summary.json` for the provided log.

## Deliverables
- `output/parse_logs.py`
- `output/summary.json`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
