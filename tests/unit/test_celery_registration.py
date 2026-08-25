"""Every task a worker is sent must be a task the worker knows.

The bug this file exists for was invisible from inside the suite and fatal
outside it. Celery's ``autodiscover_tasks`` takes **one module name per call**,
and only two were named - so nine of the twenty tasks were never registered on
the containerised worker. Two of them mattered a great deal:

``cros.critical.advance_campaign``
    what every Telegram button that re-enters the pipeline enqueues. Pressing
    "Re-run gates" published a message the worker answered with "received
    unregistered task" and discarded. The card said "queued for the worker";
    nothing ran, ever.
``cros.critical.prepare_publication``
    how an approved clip becomes a package for a human.

Nothing caught it because the suite calls the functions directly - which is the
right way to test what they do, and no test of what they do can notice that the
*broker* cannot find them. So this file tests the wiring instead: it walks the
source for ``@celery_app.task`` and asserts the app registers every one.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

from cros.infrastructure.workers.celery_app import TASK_MODULES, celery_app

pytestmark = pytest.mark.unit

_SRC = pathlib.Path(__file__).resolve().parents[2] / "src"
_WORKERS = _SRC / "cros" / "infrastructure" / "workers"


def _declared() -> dict[str, str]:
    """Task name -> module, read from the source rather than from imports.

    Parsed rather than imported so that a module missing from ``TASK_MODULES``
    is still seen: importing only what the app imports would make the test
    agree with the bug.
    """
    found: dict[str, str] = {}
    for path in sorted(_WORKERS.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            for decorator in node.decorator_list:
                name = _task_name(decorator)
                if name is not None:
                    found[name] = path.stem
    return found


def _task_name(decorator: ast.expr) -> str | None:
    """The ``name=`` of a ``@celery_app.task(name="...")`` decorator, or None."""
    if not isinstance(decorator, ast.Call):
        return None
    func = decorator.func
    if not (isinstance(func, ast.Attribute) and func.attr == "task"):
        return None
    if not (isinstance(func.value, ast.Name) and func.value.id == "celery_app"):
        return None
    for keyword in decorator.keywords:
        if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
            return str(keyword.value.value)
    return None


def test_the_source_declares_tasks_at_all() -> None:
    """A guard on the guard: an AST walk that finds nothing passes everything."""
    assert len(_declared()) >= 15


def test_every_declared_task_is_registered() -> None:
    celery_app.loader.import_default_modules()

    missing = {
        name: module for name, module in _declared().items() if name not in celery_app.tasks
    }

    assert not missing, (
        "these tasks exist in the source and not in the app, so a worker "
        f"answers 'unregistered task' and discards them: {missing}. "
        "Add the module to TASK_MODULES in celery_app.py."
    )


def test_every_module_that_declares_a_task_is_listed() -> None:
    """The same failure, caught one step earlier and with a better message."""
    missing = set(_declared().values()) - set(TASK_MODULES)

    assert not missing, f"modules declaring tasks but absent from TASK_MODULES: {missing}"


def test_no_module_is_listed_twice() -> None:
    assert len(TASK_MODULES) == len(set(TASK_MODULES))
