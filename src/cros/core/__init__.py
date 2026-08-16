"""Pure domain core.

Architectural invariant (enforced by tests/architecture/test_dependency_direction.py):
this package and everything below it MUST NOT import sqlalchemy, celery, redis,
boto3, fastapi, telegram, openai or any other infrastructure/provider library.
The domain is plain Python and must be testable without any running service.
"""
