"""In-memory fakes for every port (SPEC 36).

Mock-first development: the interface and its fake exist before any real
adapter, and both are held to the same contract test suite. That is what lets
the domain, the state machines and the whole M0 foundation be built and tested
without a single external API key.

These are *fakes*, not mocks: they implement real behaviour (they store, they
count, they fail on invalid input) rather than asserting on calls. A contract
test that passes against a fake and then against a real adapter is evidence the
two are substitutable; a test built on call assertions proves only that the
test matches itself.
"""

from cros.infrastructure.fakes.distribution import (
    FakeAssistedPublisher,
    FakeMetricsProvider,
    FakeNotificationProvider,
    FakeOfficialPublisher,
    FakePayoutProvider,
    FakeUnsupportedPublisher,
)
from cros.infrastructure.fakes.media import FakeMediaFetcher
from cros.infrastructure.fakes.providers import (
    FakeAvatarClient,
    FakeBriefParser,
    FakeLLMClient,
    FakeTranscriptionClient,
    FakeVoiceClient,
)
from cros.infrastructure.fakes.salience import FakeSalienceScanner
from cros.infrastructure.fakes.storage import InMemoryStorage
from cros.infrastructure.fakes.video import FakeVideoRenderer

__all__ = [
    "FakeAssistedPublisher",
    "FakeAvatarClient",
    "FakeBriefParser",
    "FakeLLMClient",
    "FakeMediaFetcher",
    "FakeMetricsProvider",
    "FakeNotificationProvider",
    "FakeOfficialPublisher",
    "FakePayoutProvider",
    "FakeSalienceScanner",
    "FakeTranscriptionClient",
    "FakeUnsupportedPublisher",
    "FakeVideoRenderer",
    "FakeVoiceClient",
    "InMemoryStorage",
]
