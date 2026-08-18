"""Briefs arriving by email, and what is believed about them (SPEC 6, SPEC 16.1).

This is the first ingress anyone but the operator can reach, so most of these
tests are about trust rather than about parsing. The rule they encode: an
unverified message is *quarantined and visible*, never dropped and never
silently trusted.
"""

from __future__ import annotations

from datetime import UTC, datetime
from email.message import EmailMessage

import pytest

from cros.campaign.discovery import (
    EmailIngestSource,
    InboundMessage,
    TrustLevel,
)
from cros.campaign.discovery.email_source import MAX_BRIEF_CHARS
from cros.core.clock import FrozenClock

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)
BRIEF = "Clip our podcast into 20-25 second vertical edits. Pays $1.50 per 1000 views."


class StubMailbox:
    """A mailbox that hands over messages and remembers what was flagged."""

    def __init__(self, *messages: InboundMessage) -> None:
        self._messages = list(messages)
        self.seen: list[str] = []

    def unread(self, *, since: datetime | None = None) -> list[InboundMessage]:
        return list(self._messages)

    def mark_seen(self, uid: str) -> None:
        self.seen.append(uid)


def _message(
    *,
    body: str = BRIEF,
    sender: str = "briefs@creatorplatform.example",
    subject: str = "New clipping campaign: Focus Podcast",
    auth_results: str | None = "mx.example.com; dkim=pass header.d=creatorplatform.example",
    html: str | None = None,
    uid: str = "101",
) -> InboundMessage:
    message = EmailMessage()
    message["From"] = f"Campaign Bot <{sender}>"
    message["To"] = "briefs@cros.example"
    message["Subject"] = subject
    message["Date"] = "Mon, 17 Aug 2026 09:15:00 +0000"
    message["Message-ID"] = f"<{uid}@creatorplatform.example>"
    if auth_results is not None:
        message["Authentication-Results"] = auth_results
    if html is None:
        message.set_content(body)
    else:
        message.set_content(body)
        message.add_alternative(html, subtype="html")
    return InboundMessage(raw=message.as_bytes(), uid=uid)


def _source(**kwargs: object) -> EmailIngestSource:
    defaults: dict[str, object] = {
        "allowed_senders": ("@creatorplatform.example",),
        "clock": FrozenClock(NOW),
    }
    defaults.update(kwargs)
    return EmailIngestSource(**defaults)  # type: ignore[arg-type]


# =============================================================================
# The ordinary case
# =============================================================================


def test_an_allowlisted_authenticated_brief_becomes_a_campaign() -> None:
    mailbox = StubMailbox(_message())

    campaigns = _source(mailbox=mailbox).fetch()

    assert len(campaigns) == 1
    campaign = campaigns[0]
    assert campaign.source == "email"
    # The body as the MIME part carries it, trailing newline and all: nothing
    # here tidies the text a decision will later be reproduced from.
    assert campaign.raw_brief == BRIEF + "\n"
    assert campaign.title == "New clipping campaign: Focus Podcast"
    assert campaign.metadata["trust"] == TrustLevel.VERIFIED


def test_the_brief_is_the_body_verbatim() -> None:
    """``RawCampaign`` is what the source provided, before interpretation:
    every downstream decision is reproducible only if it survives unmodified."""
    mailbox = StubMailbox(_message(body="  Exactly these words.  \n\nAnd this line. "))

    campaign = _source(mailbox=mailbox).fetch()[0]

    assert campaign.raw_brief == "  Exactly these words.  \n\nAnd this line. \n"


def test_the_same_brief_forwarded_twice_is_one_campaign() -> None:
    """Keyed on the body's hash rather than the Message-ID, which differs on
    every forward of the same text."""
    first = _message(uid="1")
    second = _message(uid="2", subject="Fwd: New clipping campaign")
    mailbox = StubMailbox(first, second)

    campaigns = _source(mailbox=mailbox).fetch()

    assert campaigns[0].external_id == campaigns[1].external_id


def test_the_send_time_is_preferred_over_the_time_it_was_read() -> None:
    campaign = _source(mailbox=StubMailbox(_message())).fetch()[0]

    assert campaign.discovered_at.hour == 9, "the Date header, not the clock"


def test_a_message_is_only_flagged_once_it_has_become_a_campaign() -> None:
    """A crash before that leaves it unread, and the next poll picks it up -
    where the duplicate is caught on the content hash. Flagging first would
    consume mail silently."""
    mailbox = StubMailbox(_message(uid="77"))

    _source(mailbox=mailbox).fetch()

    assert mailbox.seen == ["77"]


def test_an_unusable_message_is_left_unread(caplog: pytest.LogCaptureFixture) -> None:
    """It stays in the operator's own mailbox, visible, rather than being
    marked read by the thing that could not understand it."""
    mailbox = StubMailbox(_message(body="   "))

    campaigns = _source(mailbox=mailbox).fetch()

    assert campaigns == []
    assert mailbox.seen == []


# =============================================================================
# Trust
# =============================================================================


def test_an_unknown_sender_is_quarantined_not_dropped() -> None:
    """A false positive costs a glance. A false negative is a campaign nobody
    ever hears about, silently."""
    mailbox = StubMailbox(_message(sender="stranger@elsewhere.example"))

    campaigns = _source(mailbox=mailbox).fetch()

    assert len(campaigns) == 1
    assert campaigns[0].metadata["trust"] == TrustLevel.QUARANTINED
    assert "not on the allowlist" in campaigns[0].metadata["trust_reason"]


def test_mail_with_no_authentication_results_is_quarantined() -> None:
    """The mailbox host stamps that header. Its absence means nothing checked
    whether the sender is who the From line says."""
    mailbox = StubMailbox(_message(auth_results=None))

    campaign = _source(mailbox=mailbox).fetch()[0]

    assert campaign.metadata["trust"] == TrustLevel.QUARANTINED
    assert "Authentication-Results" in campaign.metadata["trust_reason"]


def test_failed_dkim_from_an_allowlisted_domain_is_quarantined() -> None:
    """An allowlist alone trusts a From header, which anyone can write."""
    mailbox = StubMailbox(
        _message(auth_results="mx.example.com; dkim=fail header.d=creatorplatform.example")
    )

    campaign = _source(mailbox=mailbox).fetch()[0]

    assert campaign.metadata["trust"] == TrustLevel.QUARANTINED


def test_spf_alone_is_enough_when_dkim_says_nothing() -> None:
    mailbox = StubMailbox(_message(auth_results="mx.example.com; spf=pass smtp.mailfrom=x"))

    campaign = _source(mailbox=mailbox).fetch()[0]

    assert campaign.metadata["trust"] == TrustLevel.VERIFIED


def test_with_no_allowlist_nothing_is_pre_trusted() -> None:
    """The safe default. Every message still arrives - visibly quarantined -
    rather than an empty allowlist meaning "allow everything"."""
    mailbox = StubMailbox(_message())

    campaign = _source(mailbox=mailbox, allowed_senders=()).fetch()[0]

    assert campaign.metadata["trust"] == TrustLevel.QUARANTINED


def test_an_exact_address_can_be_allowlisted_as_well_as_a_domain() -> None:
    mailbox = StubMailbox(_message(sender="briefs@creatorplatform.example"))

    campaign = _source(
        mailbox=mailbox, allowed_senders=("briefs@creatorplatform.example",)
    ).fetch()[0]

    assert campaign.metadata["trust"] == TrustLevel.VERIFIED


def test_a_lookalike_domain_does_not_match_the_allowlist() -> None:
    """``@creatorplatform.example`` must not match
    ``evilcreatorplatform.example``."""
    mailbox = StubMailbox(_message(sender="briefs@evilcreatorplatform.example"))

    campaign = _source(mailbox=mailbox).fetch()[0]

    assert campaign.metadata["trust"] == TrustLevel.QUARANTINED


def test_the_reason_is_carried_so_a_human_can_release_it() -> None:
    mailbox = StubMailbox(_message(sender="stranger@elsewhere.example"))

    campaign = _source(mailbox=mailbox).fetch()[0]

    assert campaign.metadata["trust_reason"]
    assert campaign.metadata["from"] == "stranger@elsewhere.example"


# =============================================================================
# Bodies
# =============================================================================


def test_a_plain_text_part_is_preferred_over_html() -> None:
    mailbox = StubMailbox(_message(body=BRIEF, html="<p>Marketing version</p>"))

    campaign = _source(mailbox=mailbox).fetch()[0]

    assert campaign.raw_brief.strip() == BRIEF
    assert campaign.metadata["body_format"] == "text/plain"


def test_stripping_html_is_disclosed_because_it_is_interpretation() -> None:
    message = EmailMessage()
    message["From"] = "briefs@creatorplatform.example"
    message["Subject"] = "HTML only"
    message["Authentication-Results"] = "mx; dkim=pass"
    message.set_content("<h1>Clip us</h1><p>20-25s vertical.</p>", subtype="html")
    mailbox = StubMailbox(InboundMessage(raw=message.as_bytes(), uid="9"))

    campaign = _source(mailbox=mailbox).fetch()[0]

    assert "Clip us" in campaign.raw_brief
    assert "<h1>" not in campaign.raw_brief
    assert campaign.metadata["body_format"] == "text/html stripped to text"


def test_script_and_style_bodies_are_dropped_whole() -> None:
    """The one thing a naive tag-stripper gets actively wrong: flattening a
    stylesheet into the brief and sending it to a parser."""
    message = EmailMessage()
    message["From"] = "briefs@creatorplatform.example"
    message["Subject"] = "HTML"
    message["Authentication-Results"] = "mx; dkim=pass"
    message.set_content(
        "<style>.a{color:red}</style><script>alert(1)</script><p>Real brief.</p>",
        subtype="html",
    )
    mailbox = StubMailbox(InboundMessage(raw=message.as_bytes(), uid="9"))

    campaign = _source(mailbox=mailbox).fetch()[0]

    assert "Real brief." in campaign.raw_brief
    assert "color:red" not in campaign.raw_brief
    assert "alert" not in campaign.raw_brief


def test_an_enormous_message_is_capped_and_says_so_inside_the_brief() -> None:
    """The body becomes an LLM prompt. A newsletter with a hundred campaigns in
    it should be refused as one parse rather than become an expensive ambiguous
    one - and whatever reads it next should see that it is partial."""
    mailbox = StubMailbox(_message(body="word " * 20_000))

    campaign = _source(mailbox=mailbox).fetch()[0]

    assert len(campaign.raw_brief) <= MAX_BRIEF_CHARS + 100
    assert "truncated by CROS" in campaign.raw_brief
