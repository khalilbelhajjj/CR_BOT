"""What an advertiser's brief does to a Windows console.

The CLI prints briefs. Briefs are written by people in word processors, so they
carry en dashes, curly quotes and the occasional emoji, and a Windows console
encodes cp1252. The first real brief to reach ``cros.cli.review --show`` killed
it a third of the way down its own clause list - which on a terminal is
indistinguishable from a brief that ends there.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit

#: An en dash and the warning sign, both of which a real brief carried and
#: neither of which cp1252 can encode.
AWKWARD = "1\u20133 seconds \u26a0"


def _run(script: str, encoding: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(  # noqa: S603 - the interpreter running this test
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONIOENCODING": encoding},
        capture_output=True,
        check=False,
    )


def test_importing_the_cli_package_survives_a_cp1252_console() -> None:
    result = _run(f"import cros.cli; print({AWKWARD!r})", "cp1252")

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert AWKWARD in result.stdout.decode("utf-8")


def test_the_same_print_without_it_is_what_this_guards_against() -> None:
    """Not a test of CPython for its own sake.

    It is the evidence that the test above is testing something: without the
    import, the identical line fails on the identical console, and a future
    change that quietly drops the reconfiguration would otherwise leave both
    tests green.
    """
    result = _run(f"print({AWKWARD!r})", "cp1252")

    assert result.returncode != 0
    assert "UnicodeEncodeError" in result.stderr.decode("utf-8", "replace")


def test_a_console_that_can_encode_it_is_left_alone() -> None:
    """The reconfiguration is to utf-8, so this is the ordinary path, not a
    special case that has to be argued for."""
    result = _run(f"import cros.cli; print({AWKWARD!r})", "utf-8")

    assert result.returncode == 0
    assert AWKWARD in result.stdout.decode("utf-8")
