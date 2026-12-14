# C08 — Deterministic topological sort with cycle report

Difficulty: hard · Suggested budget cap: 40k tokens (all-in)

## Task
Implement `output/topo.py`:
- `topo_sort(graph: dict[str, list[str]]) -> list[str]`: `graph[a]` lists nodes that must come **after** `a`.
  Nodes appearing only as values are included. Among currently-available nodes, always pick the
  lexicographically smallest, so output is deterministic.
- On a cycle, raise `ValueError` whose message contains the nodes of one cycle joined by `->`
  (e.g. `a->b->a`). A self-loop is a cycle.
- Duplicate edges and empty graph must be handled.

## Deliverables
- `output/topo.py`

## Workspace contract

- Inputs are in `starter/` (read-only; do not modify them).
- Put every deliverable under `output/` exactly as named above.
- No network access and no paid APIs are needed or allowed.
- Public acceptance checks are in `public_checks.json`; they are necessary, not sufficient — follow this specification, not just the checks.
