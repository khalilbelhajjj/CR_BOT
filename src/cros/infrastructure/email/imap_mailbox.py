"""IMAP mailbox reader (SPEC 16.1, SPEC 39).

The transport half of :mod:`cros.campaign.discovery.email_source`. It knows how
to open a mailbox, list what has not been read, hand over bytes, and mark a
message seen. It knows nothing about campaigns, and nothing here decides whether
a message is trustworthy.

Three deliberate limits:

**UIDs, never sequence numbers.** IMAP sequence numbers renumber when anything
is expunged, so a message marked seen by sequence number can be a different
message than the one that was read. Every command here is a UID command.

**Read and flag, nothing else.** No delete, no move, no append. The narrow
:class:`~cros.campaign.discovery.email_source.MailboxReader` protocol is what
the source depends on; this class implements exactly that and does not offer
more, because the credentials it holds open somebody's mail.

**TLS from the first byte.** ``IMAP4_SSL`` rather than ``IMAP4`` with STARTTLS:
an implicit-TLS connection cannot be downgraded by a server that declines to
upgrade.
"""

from __future__ import annotations

import imaplib
from collections.abc import Iterator
from datetime import datetime
from typing import Final

from cros.campaign.discovery.email_source import InboundMessage
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger

logger = get_logger(__name__)

#: How many messages one poll will read. A mailbox that has been ignored for a
#: month should produce a long first run rather than an unbounded one.
DEFAULT_BATCH: Final[int] = 50

DEFAULT_PORT: Final[int] = 993
DEFAULT_TIMEOUT_S: Final[int] = 30


class ImapMailbox:
    """Reads unseen mail from one folder of one mailbox."""

    def __init__(
        self,
        *,
        host: str,
        username: str,
        password: str,
        port: int = DEFAULT_PORT,
        folder: str = "INBOX",
        batch: int = DEFAULT_BATCH,
        timeout_s: int = DEFAULT_TIMEOUT_S,
    ) -> None:
        self._host = host
        self._port = port
        self._username = username
        #: Held as a plain string because ``imaplib`` needs one. It arrives from
        #: ``Settings`` as a ``SecretStr`` and is never logged, never put in an
        #: exception message, and never returned.
        self._password = password
        self._folder = folder
        self._batch = batch
        self._timeout_s = timeout_s

    # --- MailboxReader ------------------------------------------------------

    def unread(self, *, since: datetime | None = None) -> Iterator[InboundMessage]:
        """Yield unseen messages, oldest first.

        Nothing is marked seen here. Flagging is the caller's decision and it
        makes it only once a message has become a campaign - so a crash in
        between leaves the message unread rather than silently consumed.
        """
        with self._connection() as client:
            criteria = ["UNSEEN"]
            if since is not None:
                # IMAP dates have no time component: SINCE is a whole-day filter
                # and is a coarse pre-filter, not the precise one the caller
                # asked for. The caller's own `since` still applies downstream.
                criteria += ["SINCE", since.strftime("%d-%b-%Y")]

            status, data = client.uid("SEARCH", None, *criteria)  # type: ignore[arg-type]
            if status != "OK":
                raise ProviderError("The mailbox refused the search", folder=self._folder)

            uids = (data[0] or b"").split()[: self._batch]
            logger.info("imap.unread", folder=self._folder, found=len(uids))
            for uid in uids:
                status, payload = client.uid("FETCH", uid.decode(), "(BODY.PEEK[])")
                if status != "OK" or not payload or not isinstance(payload[0], tuple):
                    logger.warning("imap.fetch_failed", uid=uid.decode())
                    continue
                # BODY.PEEK rather than BODY: fetching must not be what marks a
                # message read, or a crash mid-run would consume mail silently.
                yield InboundMessage(raw=payload[0][1], uid=uid.decode())

    def mark_seen(self, uid: str) -> None:
        with self._connection() as client:
            status, _ = client.uid("STORE", uid, "+FLAGS", "(\\Seen)")
            if status != "OK":
                # Not fatal: the campaign exists, and a message that stays
                # unread is re-read next poll and deduplicated on its content
                # hash. Worth a warning, not an exception.
                logger.warning("imap.flag_failed", uid=uid, folder=self._folder)

    # --- Connection ---------------------------------------------------------

    def _connection(self) -> _Session:
        return _Session(self)

    def _connect(self) -> imaplib.IMAP4_SSL:
        try:
            client = imaplib.IMAP4_SSL(self._host, self._port, timeout=self._timeout_s)
        except OSError as exc:
            raise ProviderUnavailableError(
                "Cannot reach the mailbox",
                host=self._host,
                port=self._port,
                error=str(exc),
            ) from exc
        try:
            client.login(self._username, self._password)
            status, _ = client.select(self._folder)
            if status != "OK":
                raise ProviderError("No such mailbox folder", folder=self._folder)
        except imaplib.IMAP4.error as exc:
            # ``str(exc)`` from imaplib can echo the failing command. The
            # command here is LOGIN, so the message is not repeated.
            with _quiet():
                client.logout()
            raise ProviderUnavailableError(
                "The mailbox refused the connection",
                host=self._host,
                username=self._username,
            ) from exc
        return client


class _Session:
    """A logged-in connection that always closes, however it ends."""

    def __init__(self, mailbox: ImapMailbox) -> None:
        self._mailbox = mailbox
        self._client: imaplib.IMAP4_SSL | None = None

    def __enter__(self) -> imaplib.IMAP4_SSL:
        self._client = self._mailbox._connect()
        return self._client

    def __exit__(self, *_: object) -> None:
        if self._client is None:  # pragma: no cover - defensive
            return
        with _quiet():
            self._client.close()
        with _quiet():
            self._client.logout()


class _quiet:
    """Swallow errors from a teardown step that has nothing left to protect."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: type[BaseException] | None, *_: object) -> bool:
        return exc_type is not None and issubclass(exc_type, OSError | imaplib.IMAP4.error)
