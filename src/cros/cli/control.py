"""Run the Telegram control plane (SPEC 4).

    python -m cros.cli.control                 # poll until interrupted
    python -m cros.cli.control --check         # verify the bot and exit
    python -m cros.cli.control --inline        # run pipeline steps in-process

This is the process an operator talks to. It holds no decisions of its own: it
wires a bot token to a :class:`~cros.control.ControlPlane` and hands it the
updates.

**It refuses to start unconfigured.** No token, or an empty allowlist, and it
exits non-zero with the variable to set. An allowlist that defaults to "anyone"
would be a control plane for the whole internet (SPEC 49), so the empty case is
"nobody" and the empty case is loud.

``--inline`` chooses where the pipeline runs when a button puts a campaign back
into it. The default hands the walk to a Celery worker, which is right when one
is running; ``--inline`` runs it in this process, which is right on a laptop
with no broker and honest about the cost - the poll loop blocks until the walk
finishes.
"""

from __future__ import annotations

import argparse
import signal
import sys
from collections.abc import Sequence
from datetime import timedelta
from types import FrameType

from cros.control import CeleryDispatcher, ControlPlane, Dispatcher, InlineDispatcher
from cros.control.alert import CampaignAlerter
from cros.control.announce import Announcer
from cros.control.dispatch import (
    TaskBriefIntake,
    TaskClipDecider,
    TaskEthicalReleaser,
    TaskMediaIntake,
    TaskPostRecorder,
    TaskScreenshotIntake,
)
from cros.control.nudge import Nudge
from cros.core.config import get_settings
from cros.core.errors import ConfigurationError, CrosError
from cros.core.logging import configure_logging, get_logger
from cros.core.ports.storage import StorageProvider
from cros.infrastructure.providers.wiring import configure_providers_from_settings
from cros.infrastructure.storage.s3_storage import S3Storage
from cros.infrastructure.telegram import (
    BotApi,
    TelegramNotificationProvider,
    TelegramUpdates,
    UpdateOffsetStore,
)

logger = get_logger(__name__)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    configure_logging()
    settings = get_settings()

    try:
        token, allowed = settings.require_telegram()
    except ConfigurationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print(
            "Set CROS_TELEGRAM_BOT_TOKEN and CROS_TELEGRAM_ALLOWED_USER_IDS "
            "(comma-separated numeric ids).",
            file=sys.stderr,
        )
        return 2

    api = BotApi(token)

    try:
        identity = api.call("getMe")
    except CrosError as exc:
        print(f"error: could not reach Telegram: {exc}", file=sys.stderr)
        return 1

    username = identity.get("username", "unknown") if isinstance(identity, dict) else "unknown"
    print(f"Connected as @{username}. {len(allowed)} authorised user(s).")

    # Said at start-up rather than discovered at the first press. With
    # ``--inline`` this process runs the gates itself, so an unconfigured model
    # means a button that parks the campaign instead of advancing it - worth
    # knowing before the operator presses one, not after.
    if configure_providers_from_settings(settings):
        print(f"Language model: {settings.llm_model} (effort {settings.llm_effort}).")
    else:
        print(
            "No language model is configured, so briefs cannot be parsed or ethically\n"
            "reviewed and no campaign will reach you. Set CROS_ANTHROPIC_API_KEY.",
            file=sys.stderr,
        )

    if args.check:
        return 0

    dispatcher: Dispatcher = InlineDispatcher() if args.inline else CeleryDispatcher()
    ttl = timedelta(seconds=settings.telegram_action_ttl_seconds)

    # Said at start-up, for the same reason the model is. A clip card carries
    # its video as a short-lived presigned URL that *Telegram* fetches, so the
    # object store has to be reachable from the internet - which it is not on a
    # laptop with MinIO bound to 127.0.0.1. The cards still work and still say
    # so on their face; knowing before the first /clips is better than
    # wondering why the video is missing.
    storage: StorageProvider | None
    try:
        storage = S3Storage(settings)
    except Exception as exc:  # pragma: no cover - a misconfigured bucket
        storage = None
        print(f"No object store: clip cards will carry no video ({exc}).", file=sys.stderr)

    def control_for(chat_id: int) -> ControlPlane:
        """One control plane per chat, sharing everything but the destination.

        Cheap to build - it holds no connections of its own - and it means a
        reply always goes back to the chat the command came from rather than to
        one configured chat that may not be the one the operator is in.
        """
        return ControlPlane(
            TelegramNotificationProvider(api, chat_id=chat_id),
            allowed_user_ids=allowed,
            action_ttl=ttl,
            dispatcher=dispatcher,
            clip_decider=TaskClipDecider(),
            post_recorder=TaskPostRecorder(),
            ethical_releaser=TaskEthicalReleaser(),
            brief_intake=TaskBriefIntake(),
            media_intake=TaskMediaIntake(),
            screenshot_intake=TaskScreenshotIntake(),
            storage=storage,
        )

    nudge = (
        Nudge(
            control_for,
            recipients=allowed,
            interval=timedelta(minutes=settings.nudge_interval_minutes),
        )
        if settings.nudge_enabled
        else None
    )
    if nudge is None:
        # Said at start-up beside the object-store note, and for the same
        # reason: an operator who expects to be told about waiting work and is
        # not would conclude there is none. Silence has to be announced.
        print(
            "Nudges are off: nothing will tell you when work is waiting.\n"
            "Set CROS_NUDGE_ENABLED=true to be told. /waiting always answers.",
            file=sys.stderr,
        )

    announcer = (
        Announcer(
            control_for,
            recipients=allowed,
            interval=timedelta(minutes=settings.announce_interval_minutes),
        )
        if settings.announce_enabled
        else None
    )
    if announcer is None:
        print(
            "Announcements are off: nothing will tell you when something happens.\n"
            "Set CROS_ANNOUNCE_ENABLED=true to be told about payouts, posts going\n"
            "live, campaigns found, and anything that fails.",
            file=sys.stderr,
        )

    alerter = (
        CampaignAlerter(
            control_for,
            recipients=allowed,
            interval=timedelta(minutes=settings.campaign_alert_interval_minutes),
            per_pass=settings.campaign_alert_per_pass,
        )
        if settings.campaign_alert_enabled
        else None
    )
    if alerter is None:
        print(
            "Campaign alerts are off: a new campaign will not announce itself.\n"
            "Set CROS_CAMPAIGN_ALERT_ENABLED=true to get one message per campaign\n"
            "with its summary, niche, rate and link. /queue always answers.",
            file=sys.stderr,
        )

    updates = TelegramUpdates(
        api,
        control_for=control_for,
        allowed_user_ids=allowed,
        offsets=UpdateOffsetStore(),
        nudge=nudge,
        announcer=announcer,
        alerter=alerter,
    )

    stopping = _StopFlag()
    signal.signal(signal.SIGINT, stopping.request)
    signal.signal(signal.SIGTERM, stopping.request)

    print("Polling. Ctrl-C to stop.")
    try:
        updates.run_forever(should_stop=stopping.requested)
    finally:
        api.close()
    print("Stopped.")
    return 0


class _StopFlag:
    """Stop after the update in flight, not in the middle of one.

    A press that has consumed its token and not yet transitioned is the one
    moment a hard exit would be expensive, so the signal sets a flag and the
    loop finishes what it was doing.
    """

    def __init__(self) -> None:
        self._requested = False

    def request(self, signum: int, frame: FrameType | None) -> None:
        logger.info("control.stop_requested", signal=signum)
        self._requested = True

    def requested(self) -> bool:
        return self._requested


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.control",
        description="Run the Telegram control plane.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify the token and the allowlist, then exit without polling",
    )
    parser.add_argument(
        "--inline",
        action="store_true",
        help="run pipeline steps in this process instead of queueing them",
    )
    return parser


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
