"""Publishing a Reel to the Instagram account that granted the token.

**Why this one and not TikTok.** Both were assisted, and the reason was the
same sentence in the port - no authorised path exists - but the two platforms
stopped being alike once the paths were actually read. TikTok's Content Posting
API restricts an unaudited client to `SELF_ONLY` posts, and the audit requires
an app "intended for a wide audience, not limited to internal groups/private
use", which CROS is not and is not going to become. A private post earns
nothing, so TikTok publishing stays assisted and that is a finding, not a
backlog item.

Instagram's is open on the one path that matters here: an app in development
mode, publishing to the account that owns it, needs no App Review at all.
Review is what gates publishing on behalf of *other people's* accounts. So this
is the first platform where CROS can publish somewhere that pays.

**Three requests, because Meta processes the video asynchronously.** A
container is created, Meta transcodes it, and only then can it be published.
The middle step is a poll, and it is the reason this adapter is longer than
YouTube's: there is a window where the container exists, the post does not, and
crashing in it must not leave a video that gets published by a retry hours
later under a caption for a campaign that has since closed.

**Meta fetches the file itself, and that is the deployment trap.** The API
takes a `video_url` and cURLs it: "it must be on a public server". CROS keeps
clips in an object store that is deliberately not public - bound to localhost on
the laptop, and on the server published on no port at all. A presigned URL
pointing at either is a URL only this machine can resolve, and Meta's failure
for that is a container stuck in `ERROR` with a message about the media, which
reads as a bad video rather than as an unreachable host. So the URL is checked
here, before the call, and the refusal says which of the two problems it is.
"""

from __future__ import annotations

import time
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

from cros.core.clock import Clock, SystemClock
from cros.core.domain.enums import CostCategory, PostVisibility, PublishMode
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.core.ports.publisher import AssistedPackage, PublishRequest, PublishResult
from cros.core.ports.storage import StorageProvider
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.infrastructure.publishing.assisted import AssistedPublisher

logger = get_logger(__name__)

PLATFORM: Final[str] = "instagram"

#: The host the Instagram Login flow talks to. Configurable because the same
#: calls exist under ``graph.facebook.com`` for an app using Facebook Login,
#: and which one an operator's app is depends on how they registered it.
DEFAULT_API_BASE: Final[str] = "https://graph.instagram.com"
DEFAULT_API_VERSION: Final[str] = "v23.0"

DEFAULT_TIMEOUT: Final[float] = 120.0

#: How long the presigned URL Meta is given stays valid. Longer than a review
#: link because Meta downloads the whole file before answering, and a link that
#: dies mid-transfer produces a container in ``ERROR`` with no useful reason.
DEFAULT_MEDIA_TTL_SECONDS: Final[int] = 3600

#: Meta's own guidance: "querying a container's status once per minute, for no
#: more than 5 minutes". Followed rather than tightened - polling harder does
#: not transcode faster, and it is the documented shape of the contract.
POLL_INTERVAL_S: Final[float] = 60.0
POLL_ATTEMPTS: Final[int] = 5

#: What the status endpoint can say. ``PUBLISHED`` is included because a retry
#: can find a container that a previous attempt already published, and that is
#: a success to be recognised rather than an unknown state to fail on.
_FINISHED: Final[str] = "FINISHED"
_IN_PROGRESS: Final[str] = "IN_PROGRESS"
_PUBLISHED: Final[str] = "PUBLISHED"

#: Documented ceiling: 100 API-published posts per rolling 24 hours. Recorded
#: as a usage unit, like YouTube's quota, so something can one day refuse the
#: hundred-and-first before Meta does.
POST_QUOTA_UNITS: Final[int] = 1

#: Hosts Meta cannot reach, whatever this process can. Checked by name rather
#: than by resolving, because resolving would answer for *this* machine's
#: network and the question is about Meta's.
_UNREACHABLE_HOSTS: Final[tuple[str, ...]] = (
    "localhost",
    "127.0.0.1",
    "0.0.0.0",  # noqa: S104 - a host to refuse, never one to bind to
    "::1",
    "minio",
)

#: Private ranges, by prefix. Crude on purpose: a false positive refuses a
#: publish that would have worked, and a false negative spends a transcode to
#: learn the same thing from an error that does not name the cause.
_PRIVATE_PREFIXES: Final[tuple[str, ...]] = ("10.", "192.168.", "172.16.", "172.17.", "169.254.")


class InstagramPublisher:
    """Publishes a rendered clip as a Reel on the account that granted the token.

    Implements :class:`~cros.core.ports.publisher.Publisher`.
    """

    def __init__(
        self,
        *,
        storage: StorageProvider,
        access_token: str,
        user_id: str,
        api_base: str = DEFAULT_API_BASE,
        api_version: str = DEFAULT_API_VERSION,
        media_ttl_seconds: int = DEFAULT_MEDIA_TTL_SECONDS,
        share_to_feed: bool = True,
        poll_interval_s: float = POLL_INTERVAL_S,
        poll_attempts: int = POLL_ATTEMPTS,
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.Client | None = None,
        clock: Clock | None = None,
        sleep: Any = time.sleep,
    ) -> None:
        if not access_token:
            raise ValueError("InstagramPublisher needs an access token")
        if not user_id:
            raise ValueError("InstagramPublisher needs the Instagram user id to post as")

        self._storage = storage
        self._token = access_token
        self._user_id = user_id
        self._root = f"{api_base.rstrip('/')}/{api_version.strip('/')}"
        self._ttl = media_ttl_seconds
        #: Whether the Reel also appears on the profile grid. A declaration the
        #: operator makes, not something CROS infers from a brief.
        self._share_to_feed = share_to_feed
        self._poll_interval = poll_interval_s
        self._poll_attempts = poll_attempts
        self._client = client or httpx.Client(timeout=timeout)
        self._clock = clock or SystemClock()
        #: Injectable so a test can prove the polling without waiting minutes.
        self._sleep = sleep
        #: Kept, like YouTube's: assisted mode is a capability the port requires
        #: of every publisher, not a fallback this one has outgrown.
        self._assisted = AssistedPublisher(PLATFORM, storage=storage)

    @property
    def platform(self) -> str:
        return PLATFORM

    def capability(self) -> PublishMode:
        """``OFFICIAL_API``: a documented endpoint, reached with a real token.

        A claim about this process, not about Instagram: the object only exists
        because the composition root found a token configured.
        """
        return PublishMode.OFFICIAL_API

    def prepare_assisted(self, request: PublishRequest) -> AssistedPackage:
        """Still available, and still correct. Delegated to the assisted path."""
        return self._assisted.prepare_assisted(request)

    def owner_account(self) -> tuple[str, str]:
        """Which account this token actually opens: ``(id, username)``.

        The check YouTube needed and this needs for the same reason: the token
        posts to whatever account issued it, and CROS records the post against
        whichever row carries ``platform="instagram"``. With one account those
        agree by luck; with two they agree by assumption, and the failure is
        silent - the Reel appears on one account while the audit trail, the
        submission and the operator all name the other.
        """
        body = self._get(f"{self._root}/me", {"fields": "id,username"})
        return str(body.get("id") or ""), str(body.get("username") or "")

    # --- The publication ----------------------------------------------------

    def publish(self, request: PublishRequest) -> ProviderCall[PublishResult]:
        """Create the container, wait for Meta to transcode it, publish it.

        The container id is logged before the wait and carried on ``raw``. It
        is the only handle on a video Meta already holds: a crash between the
        two calls leaves a container that expires by itself in 24 hours, and
        knowing its id is the difference between waiting that out knowingly and
        wondering whether something is about to appear.
        """
        started = self._clock.now()
        video_url = self._public_url(request.media_key)

        container = self._create_container(request, video_url)
        logger.info(
            "instagram.container_created",
            clip_id=str(request.clip_id),
            container_id=container,
        )

        status = self._await_container(container, clip_id=str(request.clip_id))
        media_id = container if status == _PUBLISHED else self._publish_container(container)

        logger.info(
            "instagram.published",
            clip_id=str(request.clip_id),
            media_id=media_id,
            container_id=container,
            already_published=status == _PUBLISHED,
        )

        permalink = self._permalink(media_id)
        elapsed_ms = int((self._clock.now() - started).total_seconds() * 1000)
        result = PublishResult(
            external_post_id=media_id,
            url=permalink,
            mode=PublishMode.OFFICIAL_API,
            published=True,
            # Instagram has no per-post privacy to ask for or be refused: a Reel
            # on a public account is public and on a private one is not, and
            # that is a property of the account rather than of this request.
            # Asserted as PUBLIC would be CROS claiming something it did not
            # check, so it is left unsaid.
            visibility=None,
        )
        return ProviderCall(
            result=result,
            usage=Usage(
                provider=PLATFORM,
                category=CostCategory.EXTERNAL_API,
                # Free in money. What runs out is the 100-posts-a-day ceiling.
                cost=Money.zero(),
                units={"posts": POST_QUOTA_UNITS},
                provider_request_id=media_id,
                latency_ms=elapsed_ms,
            ),
            raw={"container_id": container, "container_status": status},
        )

    def _public_url(self, media_key: str) -> str:
        """A URL Meta can fetch, or a refusal that says why it cannot.

        Checked before the container call rather than after, because Meta's own
        answer to an unreachable host is a container in ``ERROR`` describing the
        media - which sends the operator to look at the video.
        """
        url = self._storage.presigned_url(media_key, ttl_seconds=self._ttl)
        host = (urlsplit(url).hostname or "").lower()

        if not host:
            raise ProviderError(
                "The object store produced no fetchable URL for this clip",
                platform=PLATFORM,
                media_key=media_key,
            )
        if host in _UNREACHABLE_HOSTS or host.startswith(_PRIVATE_PREFIXES):
            raise ProviderError(
                f"Instagram must download the clip itself, and {host} is not a host it can reach",
                platform=PLATFORM,
                host=host,
                remediation=(
                    "point CROS_S3_PUBLIC_ENDPOINT at an address reachable from the "
                    "internet, or publish this one through the assisted path"
                ),
            )
        return url

    def _create_container(self, request: PublishRequest, video_url: str) -> str:
        payload = {
            "media_type": "REELS",
            "video_url": video_url,
            "caption": request.full_caption(),
            "share_to_feed": "true" if self._share_to_feed else "false",
        }
        body = self._post(f"{self._root}/{self._user_id}/media", payload)
        container = str(body.get("id") or "")
        if not container:
            raise ProviderError(
                "Instagram accepted the container request but returned no id",
                platform=PLATFORM,
                clip_id=str(request.clip_id),
            )
        return container

    def _await_container(self, container: str, *, clip_id: str) -> str:
        """Poll until Meta has finished transcoding, or give up saying so.

        Giving up is not the same as failing: the container survives for 24
        hours and the video is already uploaded, so the honest report is "not
        ready yet, here is its id" rather than an error implying nothing
        happened. Publishing it later is then a decision somebody makes, which
        is the right shape for an irreversible act.
        """
        last = ""
        for attempt in range(self._poll_attempts):
            body = self._get(f"{self._root}/{container}", {"fields": "status_code,status"})
            last = str(body.get("status_code") or "")

            if last in (_FINISHED, _PUBLISHED):
                return last
            if last not in (_IN_PROGRESS, ""):
                # ERROR or EXPIRED. Meta's prose reason is on ``status`` and is
                # the only thing that says which of a dozen causes it was.
                raise ProviderError(
                    f"Instagram could not process the video: {body.get('status') or last}",
                    platform=PLATFORM,
                    clip_id=clip_id,
                    container_id=container,
                    status_code=last,
                )
            if attempt + 1 < self._poll_attempts:
                self._sleep(self._poll_interval)

        raise ProviderUnavailableError(
            "Instagram is still processing the video after "
            f"{self._poll_attempts} check(s); it was not published",
            platform=PLATFORM,
            clip_id=clip_id,
            container_id=container,
            status_code=last,
            remediation=(
                "the container is valid for 24 hours - the upload is not lost, and "
                "publishing it is one more call with this container id"
            ),
        )

    def _publish_container(self, container: str) -> str:
        body = self._post(f"{self._root}/{self._user_id}/media_publish", {"creation_id": container})
        media_id = str(body.get("id") or "")
        if not media_id:
            raise ProviderError(
                "Instagram published the container but returned no media id",
                platform=PLATFORM,
                container_id=container,
            )
        return media_id

    def _permalink(self, media_id: str) -> str:
        """The Reel's public address, asked for rather than assembled.

        There is no documented way to build an Instagram permalink from a media
        id - the shortcode in the URL is not the id - so guessing one would
        produce a link that 404s on the operator's card. A failure to read it is
        not a failure to publish, so it degrades to the API address, which at
        least identifies the post.
        """
        try:
            body = self._get(f"{self._root}/{media_id}", {"fields": "permalink"})
        except (ProviderError, ProviderUnavailableError) as exc:
            logger.info("instagram.permalink_unavailable", media_id=media_id, error=str(exc))
            return f"{self._root}/{media_id}"
        return str(body.get("permalink") or f"{self._root}/{media_id}")

    # --- Transport ----------------------------------------------------------

    def _get(self, url: str, params: dict[str, str]) -> dict[str, Any]:
        return self._send("GET", url, params={**params, "access_token": self._token})

    def _post(self, url: str, data: dict[str, str]) -> dict[str, Any]:
        return self._send("POST", url, data={**data, "access_token": self._token})

    def _send(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = self._client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                "Instagram request failed",
                platform=PLATFORM,
                error_type=type(exc).__name__,
            ) from None

        if response.status_code >= 400:
            raise _refusal(response)
        body = response.json()
        return body if isinstance(body, dict) else {}

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> InstagramPublisher:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def _refusal(response: httpx.Response) -> ProviderError:
    """Meta's own reason, kept, and an expired token named as one.

    A 60-day token that has run out answers every call identically, so without
    this the operator's evidence is a publisher that stopped working - which
    reads as a code problem and sends them to look at the wrong thing. The same
    lesson as the unpaid Anthropic account.
    """
    try:
        error = (response.json() or {}).get("error") or {}
    except ValueError:
        error = {}

    message = str(error.get("message") or response.text[:200] or "Instagram refused the request")
    code = error.get("code")
    subcode = error.get("error_subcode")

    if response.status_code in (400, 401) and code in (190, 102):
        return ProviderError(
            f"Instagram rejected the access token: {message}",
            platform=PLATFORM,
            status=response.status_code,
            code=code,
            subcode=subcode,
            remediation=(
                "an Instagram long-lived token lasts 60 days and must be refreshed "
                "before it expires; re-issue it and set CROS_INSTAGRAM_ACCESS_TOKEN"
            ),
        )

    if response.status_code == 429 or code == 4:
        return ProviderUnavailableError(
            f"Instagram is rate limiting this account: {message}",
            platform=PLATFORM,
            status=response.status_code,
            code=code,
            remediation="an account may publish 100 posts per rolling 24 hours",
        )

    if response.status_code >= 500:
        return ProviderUnavailableError(
            f"Instagram is unavailable: {message}",
            platform=PLATFORM,
            status=response.status_code,
        )

    return ProviderError(
        f"Instagram refused the request: {message}",
        platform=PLATFORM,
        status=response.status_code,
        code=code,
        subcode=subcode,
    )


__all__ = ["PLATFORM", "InstagramPublisher", "PostVisibility"]
