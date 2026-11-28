"""The program on a friend's PC carries the media adapters and nothing that decides.

The standing rule (2026-10-22): friends get the interface, never the code.
What runs on a maker's PC may make videos; it may not carry the campaign
pipeline, the gates, the API, the control plane, the database code or the
task queue. This imports the agent in a clean interpreter - the way the packaged
program starts - and lists every module that came with it.

A failure here is an import to cut - move a constant, defer an import, make a
package's ``__init__`` stop pulling a sibling in - and never a widened list.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Final

FORBIDDEN: Final = (
    "cros.campaign",
    "cros.api",
    "cros.control",
    "cros.infrastructure.postgres",
    "cros.infrastructure.workers",
    "sqlalchemy",
    "celery",
)

#: The agent itself, and every adapter its executor builds on first use. The
#: adapters are imported lazily at run time, so importing only the entry point
#: would pass while the first transcription dragged the rest in.
ENTRY_POINTS: Final = (
    "cros.agent.__main__",
    "cros.agent.executor",
    "cros.infrastructure.providers.whisper",
    "cros.infrastructure.video",
    "cros.infrastructure.video.loudness",
    "cros.infrastructure.video.face_scanner",
    "cros.infrastructure.video.text_scanner",
)


def _modules_loaded_by(*modules: str) -> list[str]:
    script = "import sys\n" + "".join(f"import {name}\n" for name in modules)
    script += "print('\\n'.join(sorted(sys.modules)))\n"
    env = {key: value for key, value in os.environ.items() if not key.startswith("CROS_")}
    completed = subprocess.run(  # noqa: S603 - the interpreter running this test
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.split()


def test_the_agent_carries_no_decision_engine_no_database_and_no_queue() -> None:
    loaded = _modules_loaded_by(*ENTRY_POINTS)

    carried = sorted(
        name for name in loaded if any(name == f or name.startswith(f + ".") for f in FORBIDDEN)
    )
    assert carried == [], f"the agent would carry: {carried[:15]}"


def test_the_instrument_sees_a_forbidden_import_when_there_is_one() -> None:
    """Without this, an empty list would be a claim about the check rather than
    about the agent - a subprocess that imported nothing passes the test above."""
    loaded = _modules_loaded_by("cros.infrastructure.postgres.session")

    assert "sqlalchemy" in loaded
