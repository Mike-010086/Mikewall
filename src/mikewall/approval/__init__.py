"""Human approval gate (M3).

Planned design: tools carry a permission tier — read-only,
side-effecting, dangerous/outward (spending money, sending messages,
publishing, deleting). The first two tiers run freely within a
ticket's scope; the third pauses the worker and asks a human, with
the exact action and its parameters shown for a yes/no decision.
Autonomy is the default; irreversibility is what gets gated.
"""
