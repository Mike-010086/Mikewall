"""Observability (M3).

Planned design: structured trace events for every ticket transition,
tool call, and model completion, plus per-ticket token/cost
accounting. M1 already records the raw material (ticket history,
worker step trace, token usage); this package turns it into
queryable logs and a dashboard feed.
"""
