"""Operator command line.

Small on purpose. The control plane for CROS is the web dashboard (Telegram
until 2026-09-29); what lives here is what an operator needs when that is not
the right tool - a way to run a decision and read the answer without a broker,
a worker or a browser.

Every command is run as ``python -m cros.cli.<name>``. There is no
``[project.scripts]`` entry point, because adding one would mean a packaging
surface to maintain for a convenience that ``python -m`` already provides.

The one thing this module *does* is fix the console encoding, and it does it on
import because that is the only place every ``python -m cros.cli.<name>`` passes
through. A Windows console is cp1252 and an advertiser's brief is not: the first
one that reached this CLI carried en dashes in "1-3 seconds" and "Global -
creators from all regions", and printing its clauses died halfway through with a
``UnicodeEncodeError``. Halfway is the part that matters - the command exists to
show an operator every obligation in a brief, and a crash after the eleventh of
fifteen looks, on a terminal, like a brief with eleven.

``errors="replace"`` rather than ``strict``: a character the console cannot draw
should cost that character, not the sentence around it and not the rest of the
list.
"""

from __future__ import annotations

import contextlib
import sys

for _stream in (sys.stdout, sys.stderr):
    # Guarded because pytest replaces both with objects that capture rather than
    # encode, and a test run must not depend on this having happened.
    if hasattr(_stream, "reconfigure"):
        with contextlib.suppress(ValueError, OSError):  # a detached stream
            _stream.reconfigure(encoding="utf-8", errors="replace")
