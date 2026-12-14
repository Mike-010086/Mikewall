# C06 — Retry with backoff and deadline

Difficulty: medium · Suggested budget cap: 40k tokens (all-in)

## Task
Implement `output/retry.py`:
```python
def retry(fn, *, max_attempts=3, base_delay=0.1, max_delay=2.0,
          retryable=(Exception,), sleep=time.sleep, clock=time.monotonic, deadline=None):
    ...
```
Rules: call `fn()`; on a `retryable` exception, wait `min(max_delay, base_delay * 2**attempt_index)`
(attempt_index starting at 0 for the first failure) via `sleep`, then retry, up to `max_attempts` total calls.
Non-retryable exceptions propagate immediately. If `deadline` (absolute, on `clock`) would be exceeded by
sleeping, do not sleep and do not retry — re-raise the last exception. After the final attempt, re-raise.
`max_attempts < 1` raises `ValueError` without calling `fn`.

## Deliverables
- `output/retry.py`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
