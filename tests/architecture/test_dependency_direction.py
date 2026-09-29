"""Architecture enforcement (SPEC 11, SPEC 23, SPEC 37).

The rule that keeps CROS replaceable: **the domain never imports
infrastructure.** ``cros.core`` must not know that persistence is SQLAlchemy,
that the queue is Celery, that storage is S3 or that the control plane is a
web app. It did not know the last one was Telegram either, which is why
Telegram could be deleted.

That rule is easy to state, easy to believe you are following, and easy to
break with one convenient import at 2am. So it is a test. The AST of every
module under ``cros/core`` is parsed and its imports checked - no runtime
import needed, so this catches violations even in code paths tests never run.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.architecture

SRC = Path(__file__).resolve().parents[2] / "src"
CORE = SRC / "cros" / "core"

#: Libraries the pure domain may never import.
FORBIDDEN_IN_CORE = {
    "sqlalchemy",
    "alembic",
    "celery",
    "redis",
    "boto3",
    "botocore",
    "fastapi",
    "starlette",
    "uvicorn",
    "telegram",
    "openai",
    "anthropic",
    "elevenlabs",
    "psycopg",
    "psycopg2",
    "requests",
    "httpx",
    "cryptography",
}

#: Data/validation libraries that are allowed: they describe values, they do
#: not reach out to anything. structlog is permitted so the domain can emit
#: events; it writes to stdout and holds no connection. yaml is permitted for
#: the same reason as pydantic - it parses bytes that were already read; it
#: opens nothing itself.
#:
#: This is an allowlist, not a denylist: a library nobody thought to forbid
#: cannot slip into the domain by being unlisted. Adding a name here should be
#: an argument someone makes, not a side effect of an import.
ALLOWED_THIRD_PARTY_IN_CORE = {
    "pydantic",
    "pydantic_settings",
    "structlog",
    "typing_extensions",
    "yaml",
}


def _module_imports(path: Path) -> set[str]:
    """Top-level package name of every import in a file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
    return found


def _core_modules() -> list[Path]:
    return sorted(CORE.rglob("*.py"))


def test_core_package_exists() -> None:
    assert CORE.is_dir(), f"expected the domain package at {CORE}"
    assert _core_modules(), "no modules found under cros/core"


@pytest.mark.parametrize("path", _core_modules(), ids=lambda p: str(p.relative_to(CORE)))
def test_core_does_not_import_infrastructure(path: Path) -> None:
    violations = _module_imports(path) & FORBIDDEN_IN_CORE
    assert not violations, (
        f"{path.relative_to(SRC)} imports infrastructure: {sorted(violations)}. "
        "The domain must depend on ports, not on implementations (SPEC 23)."
    )


@pytest.mark.parametrize("path", _core_modules(), ids=lambda p: str(p.relative_to(CORE)))
def test_core_does_not_import_sibling_layers(path: Path) -> None:
    """``cros.core`` must not reach sideways into other CROS packages either."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    bad: set[str] = set()
    for node in ast.walk(tree):
        module: str | None = None
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            module = node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("cros.") and not alias.name.startswith("cros.core"):
                    bad.add(alias.name)
            continue
        if module and module.startswith("cros.") and not module.startswith("cros.core"):
            bad.add(module)

    assert not bad, f"{path.relative_to(SRC)} imports outside the domain: {sorted(bad)}"


@pytest.mark.parametrize("path", _core_modules(), ids=lambda p: str(p.relative_to(CORE)))
def test_core_imports_only_the_standard_library_and_the_allowlist(path: Path) -> None:
    """Everything ``cros.core`` imports must be stdlib, itself, or allowlisted.

    ``FORBIDDEN_IN_CORE`` catches the libraries we already know are wrong. This
    catches the ones nobody has thought of yet - the http client added in a
    hurry, the ORM helper pulled in "just for a type". A denylist protects the
    domain from yesterday's mistakes; an allowlist protects it from tomorrow's.
    """
    external = _module_imports(path) - sys.stdlib_module_names - {"cros"}
    unexpected = external - ALLOWED_THIRD_PARTY_IN_CORE
    assert not unexpected, (
        f"{path.relative_to(SRC)} imports {sorted(unexpected)}, which is not in "
        "ALLOWED_THIRD_PARTY_IN_CORE. If the domain genuinely needs it, add it "
        "there deliberately (SPEC 23)."
    )


def test_no_create_all_anywhere() -> None:
    """Alembic is the only source of schema truth (SPEC 12).

    ``Base.metadata.create_all`` in a test helper is how a schema silently
    diverges from its migrations: tests pass against a table that production
    does not have.
    """
    offenders: list[str] = []
    for path in SRC.rglob("*.py"):
        if "create_all" in path.read_text(encoding="utf-8"):
            offenders.append(str(path.relative_to(SRC)))
    assert not offenders, f"create_all found in: {offenders}"


def test_ports_declare_protocols_not_classes() -> None:
    """Ports must be structural, so an adapter need not inherit from CROS."""
    ports_dir = CORE / "ports"
    for path in sorted(ports_dir.glob("*.py")):
        if path.name in ("__init__.py", "usage.py"):
            continue
        source = path.read_text(encoding="utf-8")
        assert "Protocol" in source, f"{path.name} defines no Protocol"


def test_domain_has_no_module_level_io() -> None:
    """No open(), no socket, no environment mutation at import time."""
    forbidden_calls = {"open", "connect", "urlopen"}
    for path in _core_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:  # module level only
            for child in ast.walk(node):
                is_bare_call = isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
                if is_bare_call:
                    assert child.func.id not in forbidden_calls, (  # type: ignore[attr-defined]
                        f"{path.name} performs I/O at import time"
                    )
