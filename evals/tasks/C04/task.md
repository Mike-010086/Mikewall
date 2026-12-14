# C04 — LRU cache with TTL

Difficulty: hard · Suggested budget cap: 45k tokens (all-in)

## Task
Implement `output/cache.py`:
```python
class LRUCache:
    def __init__(self, capacity: int, ttl_seconds: float, clock=time.monotonic): ...
    def get(self, key): ...        # value or None; expired counts as missing
    def put(self, key, value): ... # insert/update; evict least-recently-used beyond capacity
    def __len__(self): ...         # live (unexpired) entries only
```
Rules: `capacity < 1` raises `ValueError`. `get` refreshes recency. Updating an existing key refreshes
recency and resets its TTL. An entry expires when `clock() - stored_at >= ttl_seconds`. Expired entries
must not count toward capacity when evicting. Use only the standard library.

## Deliverables
- `output/cache.py`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
