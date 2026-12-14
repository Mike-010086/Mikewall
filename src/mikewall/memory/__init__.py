"""Episodic memory (M3).

Planned design: every finished ticket (contract, trace, verdict) is
stored as an episode. Before planning, the coordinator retrieves
similar past episodes so proven decompositions and known failure
modes inform new tickets instead of being relearned. Storage starts
as SQLite with keyword retrieval; embeddings plug in behind the same
interface.
"""
