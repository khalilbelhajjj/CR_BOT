"""In-memory SalienceScanner fake.

It does not decode anything. What it does is the part the pipeline depends on:
it answers a request with samples at the requested rate, over the requested
span, saying whatever it was told to say - so a clip planned against the fake
gets a real crop path, produced by the real
:mod:`cros.core.render.framing`, rather than by a scanner that was skipped.

**The knobs are the three answers a real scan gives**, and each one is a
different path through everything downstream:

* ``centre_x`` steady - a crop placed off-centre and held there;
* ``moves_to`` - a subject that crosses, which produces an eased move;
* ``share`` below the policy's floor, or ``fails`` - **no opinion**, which is
  the answer that has to leave the clip exactly as CROS has always made it.

That last one is the reason this fake exists rather than a stub returning a
fixed list. The measurement declining is not an error path, it is the ordinary
case for footage the measurement does not suit, and a pipeline test that never
exercises it is a pipeline test that never checks the fallback everything is
built on.
"""

from __future__ import annotations

from decimal import Decimal

from cros.core.domain.enums import CostCategory
from cros.core.errors import ProviderError
from cros.core.ports.salience import (
    SalienceRequest,
    SalienceSample,
    SalienceScan,
)
from cros.core.ports.usage import Money, ProviderCall, Usage

SCANNER_ID = "fake-salience"


class FakeSalienceScanner:
    """Answers with the picture it was told to see."""

    def __init__(
        self,
        *,
        centre_x: Decimal = Decimal("0.5"),
        moves_to: Decimal | None = None,
        share: Decimal = Decimal("0.7"),
        fails: bool = False,
    ) -> None:
        self._centre_x = centre_x
        self._moves_to = moves_to
        self._share = share
        self._fails = fails
        #: Every request, in order. A caller that scans a piece once instead of
        #: once per span still passes every assertion about the path, and fails
        #: on this.
        self.requests: list[SalienceRequest] = []

    @property
    def detector_id(self) -> str:
        return SCANNER_ID

    def scan(self, request: SalienceRequest) -> ProviderCall[SalienceScan]:
        self.requests.append(request)
        if self._fails:
            raise ProviderError(
                "This scanner was told to fail",
                scanner=SCANNER_ID,
                storage_key=request.storage_key,
            )

        step = Decimal("1") / request.samples_per_second
        span = request.end_s - request.start_s
        # Halfway through, when there is a move to make. Before that the subject
        # is where it started, after it where it went - which is the shape the
        # framing rules are written against: a settled position, a change, a
        # settled position.
        turns_at = request.start_s + span / 2

        samples: list[SalienceSample] = []
        at = request.start_s
        while at < request.end_s:
            centre = self._centre_x
            if self._moves_to is not None and at >= turns_at:
                centre = self._moves_to
            samples.append(SalienceSample(at_s=at, centre_x=centre, share=self._share))
            at += step

        return ProviderCall(
            result=SalienceScan(
                samples=tuple(samples),
                detector_id=SCANNER_ID,
                start_s=request.start_s,
                end_s=request.end_s,
            ),
            usage=Usage(
                provider=SCANNER_ID,
                category=CostCategory.COMPUTE,
                cost=Money.zero(),
                units={"scanned_seconds": span},
            ),
        )
