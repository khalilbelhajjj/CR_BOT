"""Re-reading a page the brief on file was taken from.

``--reparse`` walks a campaign back to ``DEDUPED`` and the parser then runs off
the ``raw_brief`` already stored, so an extraction fix reaches campaigns
discovered *after* it and no others. On 2026-09-29 that was 82 clipping.net
briefs averaging 1635 characters where the same pages, read through
``readable_text``, come to 355: four fifths of every stored brief was the site's
own navigation, and a twelve-hour re-parse could not remove a word of it.

These tests are about the one action that can, and mostly about what it refuses
to do: it is dry unless told otherwise, it will not touch a campaign that is not
parked, and it asks consent again rather than trusting the grant that happened to
be live when the campaign was discovered.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date

import pytest
from sqlalchemy import Engine, delete
from sqlalchemy.orm import Session, sessionmaker

from cros.campaign.discovery.guarded_read import PageReader
from cros.core.domain.enums import CampaignState
from cros.core.domain.events import Actor
from cros.core.errors import CrosError
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.consent import consent_store
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import Campaign, FetchGrantRow
from cros.infrastructure.workers import campaign_tasks, guards
from cros.infrastructure.workers.tasks import ingest_campaign

pytestmark = pytest.mark.integration

HOST = "refetch.example"

#: A page shaped like the ones this exists for: a navigation and a footer that
#: are the same on every campaign of the site, and an offer that is a fraction
#: of the bytes.
PAGE = """
<html><head><title>Cheese clips | REFETCH</title></head>
<body>
  <header><nav><a href="/">Home</a> <a href="/blog">Blog</a> <a href="/docs">Docs</a>
    <a href="/pricing">Pricing</a> <a href="/about">About</a> <a href="/login">Sign in</a>
  </nav></header>
  <main>
    <h1>Cheese Co clips</h1>
    <p>Earn $2.00 per 1000 views clipping Cheese Co streams. Minimum payout $10.
       Maximum payout $500. TikTok and Instagram Reels only. Videos must be at
       least 15 seconds and no longer than 3 minutes. No reposting other
       people's edits. Payment in USD by PayPal within 30 days of approval.</p>
  </main>
  <footer><a href="/terms">Terms</a> (c) 2026 REFETCH. All rights reserved.</footer>
</body></html>
"""

#: What is on file from before: the same offer, with the furniture the old
#: extraction kept. Long enough to clear the floor either way, so a test that
#: sees a change is seeing the trim and not a length accident.
STORED = (
    "Home Blog Docs Pricing About Sign in Cheese Co clips Earn $2.00 per 1000 views "
    "clipping Cheese Co streams. Minimum payout $10. Maximum payout $500. TikTok and "
    "Instagram Reels only. Videos must be at least 15 seconds and no longer than 3 "
    "minutes. No reposting other people's edits. Payment in USD by PayPal within 30 "
    "days of approval. Terms (c) 2026 REFETCH. All rights reserved."
)

REASON = "the stored brief is mostly navigation"


def _reader(page: str | None = PAGE) -> PageReader:
    """A reader that serves one page, and an empty robots.txt so nothing is
    refused for a reason this test did not intend."""

    def fetch(url: str, user_agent: str) -> str | None:
        if url.endswith("/robots.txt"):
            return ""
        return page

    return PageReader(fetch)


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def wired(
    db_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """``session_scope`` pointed at the test database, kill switch released.

    The same arrangement ``test_campaign_pipeline.py`` uses and for the same
    reason: this action manages its own transactions and commits for real.
    """
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)
    guards.set_kill_switch(PostgresKillSwitch(session_factory=factory))
    yield
    guards.set_kill_switch(None)
    campaign_tasks.reset_providers()


@pytest.fixture
def granted(factory: sessionmaker[Session]) -> Iterator[None]:
    """A live whole-site grant for the fixture host, removed afterwards."""
    session = factory()
    try:
        consent_store.record_grant(
            session,
            domain=HOST,
            granted_by="the fixture, standing in for a written reply",
            granted_on=date(2026, 1, 1),
            evidence="tests/integration/test_refetch_brief.py",
            scope_prefixes=("/",),
            requests_per_minute=60,
            user_agent="CROS/1.0 (test)",
        )
        session.commit()
    finally:
        session.close()
    yield
    session = factory()
    try:
        session.execute(delete(FetchGrantRow).where(FetchGrantRow.domain == HOST))
        session.commit()
    finally:
        session.close()


@pytest.fixture
def cleanup(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
    created: list[uuid.UUID] = []
    yield created
    session = factory()
    try:
        for campaign_id in created:
            session.execute(delete(Campaign).where(Campaign.id == campaign_id))
        session.commit()
    finally:
        session.close()


def _parked(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    *,
    brief: str = STORED,
    url: str | None = f"https://{HOST}/c/cheese",
) -> uuid.UUID:
    """A campaign sitting where a human left it, with a brief already on file."""
    result = ingest_campaign(
        source="listing:refetch.example",
        external_id=f"ext-{uuid.uuid4().hex[:12]}",
        title="Cheese Co clips",
        raw_brief=brief,
        url=url,
        advertiser="Cheese Co",
    )
    campaign_id = uuid.UUID(str(result["campaign_id"]))
    created.append(campaign_id)
    _park(factory, campaign_id)
    return campaign_id


def _park(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> None:
    _set_state(factory, campaign_id, CampaignState.REVIEW_REQUIRED)


def _set_state(
    factory: sessionmaker[Session], campaign_id: uuid.UUID, state: CampaignState
) -> None:
    session = factory()
    try:
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        campaign.state = state.value
        session.commit()
    finally:
        session.close()


def _campaign(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> Campaign:
    session = factory()
    try:
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        return campaign
    finally:
        session.close()


@pytest.mark.usefixtures("wired", "granted")
class TestItSaysWhatWouldChangeAndChangesNothing:
    def test_a_dry_run_reports_the_trim_and_leaves_the_brief_alone(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _parked(factory, cleanup)

        result = campaign_tasks.refetch_brief(
            campaign_id, reason=REASON, actor=Actor.human("test"), reader=_reader()
        )

        assert result["outcome"] == "would_change"
        assert result["removed_chars"] > 0
        assert result["now_chars"] < result["was_chars"]
        assert _campaign(factory, campaign_id).raw_brief == STORED

    def test_the_furniture_is_what_goes(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The offer survives and the site talking about itself does not, which
        is the whole reason to read a page that was already read once."""
        campaign_id = _parked(factory, cleanup)

        campaign_tasks.refetch_brief(
            campaign_id,
            reason=REASON,
            actor=Actor.human("test"),
            write=True,
            reader=_reader(),
        )

        brief = _campaign(factory, campaign_id).raw_brief
        assert "Earn $2.00 per 1000 views" in brief
        assert "Payment in USD by PayPal" in brief
        assert "All rights reserved" not in brief
        assert "Pricing" not in brief
        assert "| REFETCH" not in brief

    def test_writing_it_sends_the_campaign_back_to_the_parser(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """A new brief nobody re-parses leaves a campaign parked on a spec read
        from text that is no longer on file."""
        campaign_id = _parked(factory, cleanup)

        result = campaign_tasks.refetch_brief(
            campaign_id,
            reason=REASON,
            actor=Actor.human("test"),
            write=True,
            reader=_reader(),
        )

        assert result["outcome"] == "refetched"
        assert result["reparse"] == CampaignState.DEDUPED.value

    def test_the_content_hash_moves_with_the_brief(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Both caches are keyed on it. Left behind, the parse cache would answer
        about the old text and so would the ethical verdict."""
        campaign_id = _parked(factory, cleanup)
        old_hash = _campaign(factory, campaign_id).content_hash

        campaign_tasks.refetch_brief(
            campaign_id,
            reason=REASON,
            actor=Actor.human("test"),
            write=True,
            reader=_reader(),
        )

        assert _campaign(factory, campaign_id).content_hash != old_hash

    def test_a_page_that_reads_as_the_brief_on_file_is_left_alone(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Not an error and not a write. It is the normal state of most campaigns
        after one pass, so a second pass over all of them must be cheap."""
        campaign_id = _parked(factory, cleanup)
        campaign_tasks.refetch_brief(
            campaign_id,
            reason=REASON,
            actor=Actor.human("test"),
            write=True,
            reader=_reader(),
        )
        cleaned = _campaign(factory, campaign_id).raw_brief
        _park(factory, campaign_id)

        again = campaign_tasks.refetch_brief(
            campaign_id,
            reason="second pass",
            actor=Actor.human("test"),
            write=True,
            reader=_reader(),
        )

        assert again["outcome"] == "unchanged"
        assert _campaign(factory, campaign_id).raw_brief == cleaned


@pytest.mark.usefixtures("wired", "granted")
class TestWhatItRefuses:
    def test_a_campaign_that_is_not_parked_is_refused(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """A campaign mid-walk would have its text changed under the gate reading
        it, and an approved one was approved on those words."""
        campaign_id = _parked(factory, cleanup)
        _set_state(factory, campaign_id, CampaignState.RECOMMENDED)

        with pytest.raises(CrosError):
            campaign_tasks.refetch_brief(
                campaign_id, reason=REASON, actor=Actor.human("test"), reader=_reader()
            )

        assert _campaign(factory, campaign_id).raw_brief == STORED

    def test_a_reason_is_mandatory(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Replacing the record of what a platform said is worth a sentence, for
        the same reason ``--reparse`` and ``--rerun`` are."""
        campaign_id = _parked(factory, cleanup)

        with pytest.raises(CrosError):
            campaign_tasks.refetch_brief(
                campaign_id, reason="   ", actor=Actor.human("test"), reader=_reader()
            )

    def test_a_campaign_with_no_page_is_not_a_failure(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """A brief pasted or mailed in has no page to re-read. That is a fact
        about the ingress rather than a fault, and it must not read as one when a
        pass walks every parked campaign."""
        campaign_id = _parked(factory, cleanup, url=None)

        result = campaign_tasks.refetch_brief(
            campaign_id, reason="no page", actor=Actor.human("test"), reader=_reader()
        )

        assert result["outcome"] == "no_url"

    def test_a_page_stripped_to_nothing_does_not_replace_a_brief(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """An interstitial, a consent wall, or a campaign taken down. The floor
        is what stops any of those overwriting the terms on file."""
        campaign_id = _parked(factory, cleanup)
        shell = "<html><head><title>x</title></head><body><nav>Home</nav></body></html>"

        result = campaign_tasks.refetch_brief(
            campaign_id,
            reason="thin page",
            actor=Actor.human("test"),
            write=True,
            reader=_reader(shell),
        )

        assert result["outcome"] == "too_thin"
        assert _campaign(factory, campaign_id).raw_brief == STORED

    def test_an_unreadable_page_leaves_the_brief_standing(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _parked(factory, cleanup)

        result = campaign_tasks.refetch_brief(
            campaign_id,
            reason="declined",
            actor=Actor.human("test"),
            write=True,
            reader=_reader(None),
        )

        assert result["outcome"] == "unreadable"
        assert _campaign(factory, campaign_id).raw_brief == STORED


@pytest.mark.usefixtures("wired")
class TestConsentIsAskedAgain:
    def test_a_host_with_no_grant_is_refused_and_the_page_is_never_read(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The grant that was live at discovery is not the grant that matters
        now. Withdrawn, this refuses too, and the brief on file stays.

        ``granted`` is deliberately absent from this class.
        """
        asked: list[str] = []

        def fetch(url: str, user_agent: str) -> str | None:
            asked.append(url)
            return "" if url.endswith("/robots.txt") else PAGE

        campaign_id = _parked(factory, cleanup)

        result = campaign_tasks.refetch_brief(
            campaign_id,
            reason="no consent on file",
            actor=Actor.human("test"),
            write=True,
            reader=PageReader(fetch),
        )

        assert result["outcome"] == "refused"
        assert _campaign(factory, campaign_id).raw_brief == STORED
        assert [url for url in asked if not url.endswith("/robots.txt")] == []


def _slugged(slug: str, text: str) -> str:
    """The same offer, made this campaign's own.

    ``campaigns.content_hash`` is unique, so two campaigns cannot share a brief -
    and two campaigns whose *pages* read alike could not both be re-fetched
    either, which is the ``collides_with`` outcome rather than something a pass
    test should be asserting about. One distinguishing word per campaign avoids
    both and changes nothing else.
    """
    return text.replace("Cheese Co clips", f"Cheese Co clips {slug}")


def _reader_by_slug() -> PageReader:
    """A page per URL, each with its own offer, derived from the last path
    segment - so a pass over three campaigns reads three different pages."""

    def fetch(url: str, user_agent: str) -> str | None:
        if url.endswith("/robots.txt"):
            return ""
        return _slugged(url.rsplit("/", 1)[-1], PAGE)

    return PageReader(fetch)


def _parked_own_page(
    factory: sessionmaker[Session], created: list[uuid.UUID]
) -> tuple[uuid.UUID, str]:
    """A parked campaign with a page and a brief that belong only to it."""
    slug = uuid.uuid4().hex[:8]
    campaign_id = _parked(
        factory,
        created,
        brief=_slugged(slug, STORED),
        url=f"https://{HOST}/c/{slug}",
    )
    return campaign_id, slug


@pytest.mark.usefixtures("wired", "granted")
class TestThePassOverEveryParkedCampaign:
    """Scoped to the fixture host on purpose: the test database holds campaigns
    other tests made, and a pass that swept those would be asserting about
    somebody else's rows."""

    def test_the_promised_rate_is_kept_across_the_whole_pass(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The reason this is one process and not a shell loop.

        The budget that keeps a grant's promised rate lives on one
        ``GuardedReader`` - one per host *and per instance*, as its own docstring
        says. A loop calling the single-campaign action per campaign would build a
        fresh reader, and a fresh budget, every time: unpaced requests against a
        rate somebody undertook in writing, with nothing anywhere reporting it.

        Asserted through ``robots.txt``, which one reader caches per host: a
        three-campaign pass reads it once. Three reads would mean three readers.
        """
        for _ in range(3):
            _parked_own_page(factory, cleanup)
        asked: list[str] = []

        def fetch(url: str, user_agent: str) -> str | None:
            asked.append(url)
            if url.endswith("/robots.txt"):
                return ""
            return _slugged(url.rsplit("/", 1)[-1], PAGE)

        summary = campaign_tasks.refetch_parked(
            reason=REASON, actor=Actor.human("test"), host=HOST, reader=PageReader(fetch)
        )

        assert summary["considered"] == 3
        assert len([url for url in asked if url.endswith("/robots.txt")]) == 1

    def test_a_dry_pass_counts_what_it_would_change_and_writes_nothing(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        made = [_parked_own_page(factory, cleanup) for _ in range(2)]

        summary = campaign_tasks.refetch_parked(
            reason=REASON, actor=Actor.human("test"), host=HOST, reader=_reader_by_slug()
        )

        assert summary["outcomes"]["would_change"] == 2
        assert summary["written"] is False
        assert summary["removed_chars"] > 0
        for campaign_id, slug in made:
            assert _campaign(factory, campaign_id).raw_brief == _slugged(slug, STORED)

    def test_writing_the_pass_cleans_every_one_of_them(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        made = [_parked_own_page(factory, cleanup) for _ in range(2)]

        summary = campaign_tasks.refetch_parked(
            reason=REASON,
            actor=Actor.human("test"),
            host=HOST,
            write=True,
            reader=_reader_by_slug(),
        )

        assert summary["outcomes"]["refetched"] == 2
        for campaign_id, _slug in made:
            brief = _campaign(factory, campaign_id).raw_brief
            assert "Earn $2.00 per 1000 views" in brief
            assert "All rights reserved" not in brief

    def test_a_limit_stops_it_early(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """For looking at two before committing to eighty."""
        for _ in range(3):
            _parked_own_page(factory, cleanup)

        summary = campaign_tasks.refetch_parked(
            reason=REASON,
            actor=Actor.human("test"),
            host=HOST,
            limit=1,
            reader=_reader_by_slug(),
        )

        assert summary["considered"] == 1

    def test_a_campaign_that_is_not_parked_is_not_in_the_pass(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The pass must not reach a campaign mid-walk or already decided, and it
        selects on state rather than refusing them one at a time."""
        parked, parked_slug = _parked_own_page(factory, cleanup)
        decided, decided_slug = _parked_own_page(factory, cleanup)
        _set_state(factory, decided, CampaignState.RECOMMENDED)

        summary = campaign_tasks.refetch_parked(
            reason=REASON,
            actor=Actor.human("test"),
            host=HOST,
            write=True,
            reader=_reader_by_slug(),
        )

        assert summary["considered"] == 1
        assert _campaign(factory, decided).raw_brief == _slugged(decided_slug, STORED)
        assert _campaign(factory, parked).raw_brief != _slugged(parked_slug, STORED)

    def test_a_reason_is_mandatory_for_the_pass_too(self) -> None:
        with pytest.raises(CrosError):
            campaign_tasks.refetch_parked(
                reason="  ", actor=Actor.human("test"), host=HOST, reader=_reader_by_slug()
            )
