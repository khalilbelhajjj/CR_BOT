"""How loud a span was, so the frame knows when to push in (SPEC 24).

**The defect this exists for is a clip that holds one framing for forty
seconds.** Nothing about it is wrong - the cut is right, the crop is right, the
captions are right - and it reads as a recording of something rather than as an
edit of it, because nothing in the picture ever changes. Every short-form
editor answers that the same way: the frame tightens on the line that matters.

**What is measured, stated plainly.** Not excitement, not emphasis, not a
"moment". This port answers *how loud the source was, window by window*, which
is a fact about a file and the only one available without a model. Whether a
rise in it is worth a zoom is a judgement, and it lives in
:mod:`cros.core.render.dynamics` rather than here - the same separation the
salience port keeps from :mod:`cros.core.render.framing`, and for the same
reason: a measurement that also decided things could not be argued with.

**It is optional, and its absence is not a failure.** A deployment with no
probe wired plans no punch-ins and renders exactly the clips it rendered
before. That is why the pipeline holds it as ``| None`` and why every failure
path in the caller means "no punch" rather than "no clip".
"""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol, runtime_checkable

from cros.core.ports.usage import ProviderCall
from cros.core.render.dynamics import LoudnessEnvelope


@runtime_checkable
class LoudnessProbe(Protocol):
    """Measures one span of one file and says how loud it was."""

    @property
    def probe_id(self) -> str: ...

    def envelope(
        self, storage_key: str, *, start_s: Decimal, end_s: Decimal
    ) -> ProviderCall[LoudnessEnvelope]:
        """The levels across the span, on the **source's** clock.

        On the source's clock like every other measurement that leaves a
        provider here: putting it on the cut's would mean this adapter knowing
        what a cut is, and the same file is measured for several cuts.
        """
        ...
