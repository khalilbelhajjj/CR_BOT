"""Infrastructure adapters.

Everything that talks to a real service lives here. The dependency arrow points
inward only: infrastructure imports the domain, never the reverse
(enforced by tests/architecture/test_dependency_direction.py).
"""
