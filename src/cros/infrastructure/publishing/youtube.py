"""YouTube Data API v3: the first automatic publication path (SPEC 26, SPEC 6.1).

M6's milestone is "publisher adapters, assisted mode, idempotent publication".
Assisted mode shipped first because it needed nothing from anybody. This is the
other half, and it exists for YouTube before TikTok for one reason worth stating
plainly: **YouTube is the only one of the three that grants upload access to an
ordinary account.** A Google Cloud project with the YouTube Data API enabled and
an OAuth consent from the channel's own owner is the whole prerequisite - no
partnership, no audit, no review queue. TikTok's Content Posting API requires an
audit and, unaudited, will only post privately; Instagram needs a Business
account behind a Facebook app. Those stay `ASSISTED`, and that is honest rather
than degraded.

**What this actually costs, and it is not money.** The API is free. The scarce
resource is *quota*: ``videos.insert`` costs :data:`UPLOAD_QUOTA_UNITS` units
against a project's default of :data:`DEFAULT_DAILY_QUOTA` per day - **six
uploads**, and the seventh fails until midnight Pacific. Raising it means asking
Google and passing an audit. So :class:`Usage` here reports a zero *cost* and a
real *unit count*: the thing that runs out is recorded as the thing that runs
out, and a future budget guard has a number to read.

**This adapter is not idempotent and cannot be.** YouTube has no idempotency
key; uploading the same bytes twice produces two videos. The guard is upstream -
``publish_tasks`` claims the post row on a derived key before this is ever
called (SPEC 15). Calling ``publish`` directly, twice, uploads twice. That is
worth knowing before anybody wires a retry around it.

**Nothing here decides what to post.** Not the title, not the tags, not whether
a hashtag is allowed. The request arrives assembled - the brief's required
hashtags and mentions are already in it, and the forbidden ones are already out -
because the only place that knows what a brief forbids is the layer that read
the brief. A transport that added ``#Shorts`` on its own initiative would be a
transport making a content decision it cannot check.
"""

from __future__ import annotations

import json
from typing import Any, Final

import httpx

from cros.core.clock import Clock, SystemClock
from cros.core.domain.enums import CostCategory, PublishMode
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.core.ports.publisher import (
    AssistedPackage,
    PublishRequest,
    PublishResult,
)
from cros.core.ports.storage import StorageProvider
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.infrastructure.google import GoogleOAuth, read_privacy_status
from cros.infrastructure.publishing.assisted import AssistedPublisher

logger = get_logger(__name__)

PLATFORM: Final[str] = "youtube"

UPLOAD_URL: Final[str] = "https://www.googleapis.com/upload/youtube/v3/videos"
API_URL: Final[str] = "https://www.googleapis.com/youtube/v3"

#: The narrowest scope that can upload. ``youtube.readonly`` cannot;
#: ``youtube.force-ssl`` also grants deleting videos and moderating comments,
#: which nothing here does.
SCOPE: Final[str] = "https://www.googleapis.com/auth/youtube.upload"

#: What one upload costs against the project's daily quota, and what a project
#: gets per day unless Google has granted more. Their ratio is the real limit on
#: automatic publication: **6 uploads a day**.
UPLOAD_QUOTA_UNITS: Final[int] = 1600
DEFAULT_DAILY_QUOTA: Final[int] = 10_000

#: YouTube's own limits, enforced here rather than discovered as a 400.
MAX_TITLE_CHARS: Final[int] = 100
MAX_DESCRIPTION_CHARS: Final[int] = 5_000
#: Total across *all* tags, not per tag.
MAX_TAGS_CHARS: Final[int] = 500

#: A title cannot contain these at all - YouTube rejects the whole request.
_TITLE_FORBIDDEN: Final[tuple[str, ...]] = ("<", ">")

DEFAULT_TIMEOUT: Final[float] = 300.0


class YouTubePublisher:
    """Uploads a rendered clip to the channel that granted the token.

    Implements :class:`~cros.core.ports.publisher.Publisher`.
    """

    def __init__(
        self,
        *,
        storage: StorageProvider,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        privacy_status: str = "private",
        category_id: str = "22",
        made_for_kids: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.Client | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._storage = storage
        #: **A declaration, not a guess.** ``private`` is the default because the
        #: first automatic upload of a pipeline nobody has watched run should not
        #: be broadcast - and because an accidentally public video cannot be made
        #: un-seen. It also earns nothing: a private video gets no views, so no
        #: reward campaign pays for it. Set it to ``public`` deliberately, once
        #: you have watched a few uploads land.
        self._privacy_status = privacy_status
        self._category_id = category_id
        #: Also a declaration, and a legal one (COPPA). CROS cannot look at a
        #: video and know whether it is made for children, so it does not decide
        #: this - the operator does, in configuration, and it is sent verbatim.
        self._made_for_kids = made_for_kids
        self._client = client or httpx.Client(timeout=timeout)
        self._grant = GoogleOAuth(
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            client=self._client,
            clock=clock or SystemClock(),
            grant_name="YouTube",
            remediation=(
                "re-issue the grant with the youtube.upload scope and set "
                "CROS_YOUTUBE_REFRESH_TOKEN"
            ),
        )
        #: Assisted mode is not a fallback here, it is a second capability the
        #: port requires every publisher to keep. Delegated rather than
        #: reimplemented: there is nothing YouTube-specific about handing a file
        #: and a caption to a human.
        self._assisted = AssistedPublisher(PLATFORM, storage=storage)

    @property
    def platform(self) -> str:
        return PLATFORM

    def owner_channel(self) -> tuple[str, str]:
        """Which channel this grant actually opens: ``(channel_id, title)``.

        **The check nothing was doing.** The publisher uploads to whatever
        channel the refresh token belongs to, and CROS records the upload
        against whichever account row carries ``platform="youtube"``. With one
        channel those are the same thing by luck. With two they are the same
        thing by assumption, and the failure is silent: the video appears on
        one channel while the audit trail, the campaign submission and the
        operator all say the other.

        One quota unit, and the answer is what
        :func:`~cros.core.accounts.capabilities.capabilities_of` compares
        against ``accounts.external_id``.
        """
        try:
            response = self._client.get(
                f"{API_URL}/channels",
                params={"part": "snippet", "mine": "true"},
                headers=self._grant.authorization(),
            )
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                "YouTube channel lookup failed",
                platform=PLATFORM,
                error_type=type(exc).__name__,
            ) from None

        if response.status_code >= 400:
            raise ProviderError(
                "YouTube refused the channel lookup",
                platform=PLATFORM,
                status=response.status_code,
                remediation="the grant may no longer cover any channel",
            )

        items = response.json().get("items") or []
        if not items:
            raise ProviderError(
                "This grant opens no channel",
                platform=PLATFORM,
                remediation=(
                    "the account it was issued for has no YouTube channel; "
                    "create one and re-issue the grant"
                ),
            )
        first = items[0]
        return str(first.get("id") or ""), str((first.get("snippet") or {}).get("title") or "")

    def capability(self) -> PublishMode:
        """``OFFICIAL_API``: a documented endpoint, reached with a real grant.

        What is *verified* to work (SPEC 48). This object only exists when a
        refresh token was configured, and the composition root is what decides
        whether one was - so this is not a claim about YouTube in general, it is
        a claim about this process.
        """
        return PublishMode.OFFICIAL_API

    def prepare_assisted(self, request: PublishRequest) -> AssistedPackage:
        """Still available, and still correct. Delegated to the assisted path."""
        return self._assisted.prepare_assisted(request)

    # --- The upload ---------------------------------------------------------

    def publish(self, request: PublishRequest) -> ProviderCall[PublishResult]:
        """Upload the clip and return where it landed.

        Two requests, which is what "resumable" means: the first registers the
        metadata and is answered with a URL, the second carries the bytes to it.
        Registering first is what makes a rejected *title* cost no upload.
        """
        stat = self._storage.stat(request.media_key)
        snippet = self._snippet(request)
        session_url = self._begin(snippet, size_bytes=stat.size_bytes)

        with self._storage.get(request.media_key) as media:
            video = self._send(session_url, media.read(), size_bytes=stat.size_bytes)

        video_id = str(video.get("id", ""))
        if not video_id:
            raise ProviderError(
                "YouTube accepted the upload but returned no video id",
                clip_id=str(request.clip_id),
            )

        # What YouTube *did*, not what was asked for. The two can differ and the
        # difference is expensive: an unaudited API client's uploads are locked
        # to private, unappealably, and a CROS that recorded its own request as
        # the outcome would call that post LIVE and measure it for days before
        # anybody found out. Which is exactly what happened to the first one.
        granted = read_privacy_status((video.get("status") or {}).get("privacyStatus"))
        if granted is not None and granted.value.lower() != self._privacy_status:
            logger.warning(
                "youtube.privacy_overridden",
                clip_id=str(request.clip_id),
                video_id=video_id,
                requested=self._privacy_status,
                granted=granted.value.lower(),
                consequence=("the post is recorded as YouTube left it, not as it was asked for"),
            )

        logger.info(
            "youtube.published",
            clip_id=str(request.clip_id),
            video_id=video_id,
            privacy=granted.value.lower() if granted else self._privacy_status,
            bytes=stat.size_bytes,
        )
        result = PublishResult(
            external_post_id=video_id,
            # The /shorts/ form, because a vertical clip under three minutes is
            # what this pipeline produces. YouTube serves the same video from
            # /watch?v= either way, so a wrong guess costs a redirect, not a
            # broken link.
            url=f"https://www.youtube.com/shorts/{video_id}",
            mode=PublishMode.OFFICIAL_API,
            published=True,
            visibility=granted,
        )
        return ProviderCall(
            result=result,
            usage=Usage(
                provider=PLATFORM,
                category=CostCategory.EXTERNAL_API,
                # Free in money. The resource that runs out is quota, and it is
                # recorded as a unit so that something can one day refuse the
                # seventh upload of the day before Google does.
                cost=Money.zero(),
                units={"quota_units": UPLOAD_QUOTA_UNITS, "bytes": stat.size_bytes},
                provider_request_id=video_id,
            ),
            # Both, because a disagreement between them is the fact worth
            # keeping: one is a request and the other is what happened to it.
            raw={
                "requested_privacy_status": self._privacy_status,
                "privacy_status": (video.get("status") or {}).get("privacyStatus"),
            },
        )

    def _begin(self, snippet: dict[str, Any], *, size_bytes: int) -> str:
        """Register the metadata; get back the URL the bytes go to."""
        body = {
            "snippet": snippet,
            "status": {
                "privacyStatus": self._privacy_status,
                "selfDeclaredMadeForKids": self._made_for_kids,
            },
        }
        headers = {
            **self._grant.authorization(),
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "video/mp4",
            "X-Upload-Content-Length": str(size_bytes),
        }
        try:
            response = self._client.post(
                UPLOAD_URL,
                params={"uploadType": "resumable", "part": "snippet,status"},
                headers=headers,
                content=json.dumps(body),
            )
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                "Could not reach YouTube to start the upload",
                error_type=type(exc).__name__,
            ) from None

        _raise_for(response)
        session_url = response.headers.get("location")
        if not session_url:
            raise ProviderError(
                "YouTube did not return an upload session URL",
                status=response.status_code,
            )
        return str(session_url)

    def _send(self, session_url: str, media: bytes, *, size_bytes: int) -> dict[str, Any]:
        """Put the bytes. One shot - no chunking, no resume.

        Deliberately simple: a Short is a few megabytes, and a resume protocol
        that is never exercised is a resume protocol that does not work. If clips
        ever get large enough for this to matter, the session URL is exactly what
        a chunked implementation would need, and it is already here.
        """
        try:
            response = self._client.put(
                session_url,
                content=media,
                headers={
                    "Content-Type": "video/mp4",
                    "Content-Length": str(size_bytes),
                },
            )
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                "The upload to YouTube failed in transit",
                error_type=type(exc).__name__,
            ) from None

        _raise_for(response)
        payload = response.json()
        if not isinstance(payload, dict):  # pragma: no cover - defensive
            raise ProviderError("YouTube returned a body that was not an object")
        return payload

    # --- What gets sent -----------------------------------------------------

    def _snippet(self, request: PublishRequest) -> dict[str, Any]:
        """Title, description, tags and category, within YouTube's own limits.

        Every limit here is enforced rather than discovered: a 101-character
        title is a 400 that costs a round trip and tells the operator nothing.
        """
        return {
            "title": _title(request),
            "description": _description(request),
            "tags": _tags(request.hashtags),
            "categoryId": self._category_id,
        }

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> YouTubePublisher:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# =============================================================================
# Fitting a caption into YouTube's fields
# =============================================================================


def _title(request: PublishRequest) -> str:
    """An explicit title, or the caption's first line.

    The caption is written to be read under a video, not as a headline, so its
    first line is a reasonable title and a poor one is better than none: YouTube
    refuses an upload with an empty title outright.
    """
    explicit = request.metadata.get("title", "").strip()
    caption = request.caption.strip()
    first_line = caption.splitlines()[0].strip() if caption else ""
    raw: str = explicit or first_line or f"Clip {request.clip_id}"
    for character in _TITLE_FORBIDDEN:
        raw = raw.replace(character, "")
    raw = raw.strip()
    if len(raw) <= MAX_TITLE_CHARS:
        return raw
    # Cut on a word boundary where there is one in reach; a title ending
    # mid-word reads as a bug to whoever sees it on the channel.
    clipped = raw[:MAX_TITLE_CHARS]
    spaced = clipped.rsplit(" ", 1)[0]
    return spaced if len(spaced) > MAX_TITLE_CHARS - 20 else clipped


def _description(request: PublishRequest) -> str:
    """The caption as assembled upstream, capped.

    ``full_caption`` rather than ``caption``: the hashtags and mentions the
    brief obliges belong *in the description*, which is the caption a viewer
    reads. They used to travel only in YouTube's ``tags`` field below - which is
    metadata, invisible on the video, and not what a brief means by "MUST use
    these hashtags". A person publishing the same clip by hand pasted them; CROS
    publishing it did not, and nothing on the video showed the difference.

    Nothing is reordered and nothing is invented: the assembly is the request's
    own, shared with the assisted path so both post the same words.
    """
    text = request.full_caption().strip()
    if len(text) <= MAX_DESCRIPTION_CHARS:
        return text
    return text[: MAX_DESCRIPTION_CHARS - 1].rstrip()


def _tags(hashtags: tuple[str, ...]) -> list[str]:
    """Hashtags as YouTube tags, without the ``#``, within the 500-char budget.

    The budget is across all tags together. **A tag is dropped whole or kept
    whole** - truncating one would post a different word than the brief asked
    for, which is worse than posting one tag fewer. Order is preserved, so the
    ones the brief required (which come first) are the last to be dropped.
    """
    tags: list[str] = []
    used = 0
    for hashtag in hashtags:
        tag = hashtag.lstrip("#").strip()
        if not tag:
            continue
        # YouTube counts the separators too.
        cost = len(tag) + (1 if tags else 0)
        if used + cost > MAX_TAGS_CHARS:
            continue
        tags.append(tag)
        used += cost
    return tags


def _raise_for(response: httpx.Response) -> None:
    """Split "try again" from "you asked for the wrong thing".

    The 403 is the one that matters here and it is ambiguous in the protocol:
    YouTube answers 403 both for a quota that is exhausted - which is fixed by
    waiting until midnight Pacific - and for a scope that is missing, which is
    not fixed by anything except re-consenting. The reason string is what
    separates them, so it is read rather than guessed at.
    """
    if response.status_code < 400:
        return
    detail = _message_from(response)

    if response.status_code == 403 and "quota" in detail.lower():
        raise ProviderUnavailableError(
            "YouTube's daily upload quota is exhausted",
            status=403,
            detail=detail,
            remediation=(
                f"an upload costs {UPLOAD_QUOTA_UNITS} units against a default "
                f"{DEFAULT_DAILY_QUOTA}/day, so about "
                f"{DEFAULT_DAILY_QUOTA // UPLOAD_QUOTA_UNITS} uploads; it resets at "
                "midnight Pacific, and more requires a quota increase from Google"
            ),
        )
    if response.status_code == 429 or response.status_code >= 500:
        raise ProviderUnavailableError(
            "YouTube is unavailable",
            status=response.status_code,
            detail=detail,
        )
    raise ProviderError(
        "YouTube refused the upload",
        status=response.status_code,
        detail=detail,
    )


def _message_from(response: httpx.Response) -> str:
    """YouTube's own explanation, if it gave one that parses."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:300]
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return str(error or "")[:300]
    reasons = [
        str(item.get("reason", ""))
        for item in (error.get("errors") or [])
        if isinstance(item, dict)
    ]
    message = str(error.get("message", ""))
    joined = " ".join([message, *reasons]).strip()
    return joined[:300]
