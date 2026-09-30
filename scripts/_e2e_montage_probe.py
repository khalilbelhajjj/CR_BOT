"""Drive one real clip from a real moment through the real renderer, timed.

No fakes: the moment, the asset bytes, the template and FFmpeg are the ones in
service. Prints a phase-by-phase timeline so a hang has a location.
"""

from __future__ import annotations

import sys
import time
import traceback
import uuid

T0 = time.monotonic()


def mark(label: str) -> None:
    print(f"[{time.monotonic() - T0:8.2f}s] {label}", flush=True)


def main() -> int:
    moment_id = uuid.UUID(sys.argv[1])
    template = sys.argv[2]

    mark("wiring providers")
    from cros.infrastructure.providers.wiring import configure_providers_from_settings

    configure_providers_from_settings()

    from cros.infrastructure.workers.clip_tasks import create_clip, generate_clip, qc_clip
    from cros.infrastructure.workers.pipeline import clip_state

    mark("create_clip")
    clip_id = create_clip(moment_id, template_name=template)
    mark(f"clip {clip_id} at {clip_state(clip_id)}")

    mark("generate_clip (plan + ffmpeg)")
    try:
        answer = generate_clip(clip_id)
        mark(f"generate_clip -> {answer}")
    except Exception:
        mark("generate_clip RAISED")
        traceback.print_exc()
        mark(f"state left at {clip_state(clip_id)}")
        return 1

    mark(f"state now {clip_state(clip_id)}")
    if clip_state(clip_id) != "CLIP_GENERATED":
        mark("did not reach CLIP_GENERATED - stopping before QC")
        return 2

    mark("qc_clip")
    try:
        mark(f"qc_clip -> {qc_clip(clip_id)}")
    except Exception:
        mark("qc_clip RAISED")
        traceback.print_exc()
        return 3
    mark(f"final state {clip_state(clip_id)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
