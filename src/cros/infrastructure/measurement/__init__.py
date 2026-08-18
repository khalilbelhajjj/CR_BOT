"""Measurement adapters (SPEC 27, SPEC 28, M7).

One of each port so far, and both are manual: no platform API access exists
(open questions 2 and 4), so the numbers reach CROS through a person. An
automatic collector joins these behind the same ports on the day access lands,
and nothing that calls them changes.
"""

from cros.infrastructure.measurement.manual import ManualMetricsProvider, ManualPayoutProvider

__all__ = ["ManualMetricsProvider", "ManualPayoutProvider"]
