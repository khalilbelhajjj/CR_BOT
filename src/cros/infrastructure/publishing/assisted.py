"""Assisted publication: CROS prepares, a human posts (SPEC 26, SPEC 6.1).

The M6 milestone is "publisher adapters, assisted mode, idempotent publication",
and the adapters are blocked - no TikTok or YouTube developer access exists yet
(open questions 2 and 4). Assisted mode is not blocked by that and never was:
it needs no API, no token and no audit, because the final action is taken by a
person on their own phone.

The port has always called this **a first-class success case, not a degraded
one**. That is worth taking literally. A vague package shifts the risk back onto
the operator at 2am - "post this somewhere with a good caption" is not a
deliverable - so what this produces is everything needed and nothing to guess:
the file behind a short-lived link, the caption exactly as it should be pasted,
the hashtags the brief requires, and numbered steps ending in how to tell CROS
it is done.

**Why one class serves every platform.** There is nothing platform-specific to
do when the platform's API is not being called. A TikTok assisted package and a
YouTube one differ in the words of one instruction, and inventing a subclass per
platform now would be guessing at differences that only become real when the
API access arrives - at which point the difference belongs in a *real* adapter,
not here.

**What it will never do.** ``publish`` raises. Assisted mode is honest about
being manual, and a publisher that quietly returned success for a video nobody
uploaded would poison every measurement M7 is built to make.
"""

from __future__ import annotations

from typing import Final

from cros.core.domain.enums import PublishMode
from cros.core.errors import UnsupportedCapabilityError
from cros.core.ports.publisher import AssistedPackage, PublishRequest, PublishResult
from cros.core.ports.storage import StorageProvider
from cros.core.ports.usage import ProviderCall

#: How long the operator has to download the file before the link dies.
#:
#: Longer than the presign default used for a review card: reviewing happens at
#: the phone, publishing happens wherever the operator can get the file onto the
#: device they post from, and a link that expires mid-transfer costs a whole
#: round trip. The bucket is still never public (SPEC 39).
DEFAULT_TTL_SECONDS: Final[int] = 3600


#: The platforms an account can be linked on, and therefore the publishers the
#: composition root registers.
#:
#: Not a capability claim. Every one of these is ``ASSISTED`` - a person posts
#: it - which is exactly why one list can name them all: nothing here depends on
#: an API, a token or an audit. A platform absent from it refuses at
#: ``_require_publisher`` with the platform named, which is a better failure
#: than a publisher that guesses.
ASSISTED_PLATFORMS: Final[tuple[str, ...]] = ("tiktok", "youtube", "instagram")


class AssistedPublisher:
    """Prepares a manual publication. Implements
    :class:`~cros.core.ports.publisher.Publisher`."""

    def __init__(
        self,
        platform: str,
        *,
        storage: StorageProvider,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> None:
        self._platform = platform
        self._storage = storage
        self._ttl = ttl_seconds

    @property
    def platform(self) -> str:
        return self._platform

    def capability(self) -> PublishMode:
        """Always ``ASSISTED``.

        What is *verified* to work (SPEC 48), not what the vendor's page
        implies: a human posting a file by hand works everywhere, today, with
        no credentials on file.
        """
        return PublishMode.ASSISTED

    def publish(self, request: PublishRequest) -> ProviderCall[PublishResult]:
        """Never. Assisted mode is manual by definition.

        Raising rather than returning an unpublished ``PublishResult``: a
        result carrying ``published=False`` is the shape a caller forgets to
        check, and the failure would be a clip marked published that nobody
        ever uploaded.
        """
        raise UnsupportedCapabilityError(
            f"{self._platform} has no authorised automatic publication path",
            remediation="call prepare_assisted() and hand the package to a human",
            platform=self._platform,
            clip_id=str(request.clip_id),
            capability=PublishMode.ASSISTED.value,
        )

    def prepare_assisted(self, request: PublishRequest) -> AssistedPackage:
        """Everything a human needs, in the order they need it."""
        media_url = self._storage.presigned_url(request.media_key, ttl_seconds=self._ttl)
        caption = _full_caption(request)

        return AssistedPackage(
            media_url=media_url,
            caption=caption,
            hashtags=request.hashtags,
            mentions=request.mentions,
            target_url=request.metadata.get("campaign_url"),
            instructions=(
                f"1. Download the video from the link above (it expires in "
                f"{self._ttl // 60} minutes).",
                f"2. Open {self._platform} as the account this was allocated to.",
                "3. Upload the video and paste the caption below. It carries what "
                "the brief obliges - the disclosure, the hashtags, the mentions - "
                "so keep all of it and add your own words around it.",
                "4. Publish it.",
                "5. Copy the URL of the published post and confirm it in CROS, so "
                "that what was posted can be measured later.",
            ),
            expires_at=None,
        )


def _full_caption(request: PublishRequest) -> str:
    """The caption exactly as it should be pasted, hashtags included.

    Assembled here rather than left to the operator, because a required hashtag
    is a contractual obligation of the brief (a missing ``#ad`` is an
    undisclosed advertisement) and "remember to add the tags" is the instruction
    people skip at 2am. Anything already present in the caption is not repeated.
    """
    parts = [request.caption.strip()] if request.caption.strip() else []
    existing = request.caption.lower()

    for mention in request.mentions:
        if mention.lower() not in existing:
            parts.append(mention)
    for hashtag in request.hashtags:
        if hashtag.lower() not in existing:
            parts.append(hashtag)

    return " ".join(parts)
