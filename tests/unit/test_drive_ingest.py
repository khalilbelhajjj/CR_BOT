"""Briefs sitting in a Drive folder, and what is believed about them (SPEC 6).

The second ingress a stranger can reach, so these tests are mostly about trust -
and about the two ways a folder loses provenance that a mailbox cannot: a shared
drive records no owner, and a collaborator can rewrite a file somebody else
created.

The rule they encode is the mailbox's: an unverified brief is *quarantined and
visible*, never dropped and never silently trusted. The rule they add is this
source's: nothing is ever written back to the folder.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from cros.campaign.discovery import DriveFile, DriveIngestSource, TrustLevel
from cros.campaign.discovery.drive_source import (
    GOOGLE_DOC,
    GOOGLE_FOLDER,
    GOOGLE_SHEET,
    GOOGLE_SHORTCUT,
    MAX_FILE_BYTES,
)
from cros.campaign.discovery.trust import MAX_BRIEF_CHARS
from cros.core.clock import FrozenClock
from cros.core.errors import ProviderError

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 25, 12, 0, tzinfo=UTC)
MODIFIED = datetime(2026, 8, 24, 9, 15, tzinfo=UTC)
BRIEF = "Clip our podcast into 20-25 second vertical edits. Pays $1.50 per 1000 views."
OPERATOR = "operator@studio.example"


class StubFolder:
    """A folder that hands over files and records every read.

    ``reads`` is the assertion that matters twice over: it proves the size and
    type caps refuse a file *before* its content is fetched, and - since there
    is no write method here at all - the protocol itself is the proof that a
    poll cannot change the folder.
    """

    def __init__(self, *files: DriveFile, text: str = BRIEF) -> None:
        self._files = list(files)
        self._text = text
        self.reads: list[str] = []
        self.since: datetime | None = None

    def files(self, *, since: datetime | None = None) -> list[DriveFile]:
        self.since = since
        return list(self._files)

    def text_of(self, file: DriveFile) -> str:
        self.reads.append(file.file_id)
        return self._text


def _file(
    *,
    file_id: str = "1AbC",
    name: str = "Focus Podcast - clipping brief.txt",
    mime_type: str = "text/plain",
    owner: str | None = OPERATOR,
    last_modifier: str | None = None,
    size_bytes: int | None = 512,
    modified_at: datetime | None = MODIFIED,
    web_link: str | None = "https://docs.google.com/document/d/1AbC",
    via_shortcut: str | None = None,
) -> DriveFile:
    return DriveFile(
        file_id=file_id,
        name=name,
        mime_type=mime_type,
        modified_at=modified_at,
        size_bytes=size_bytes,
        owner=owner,
        last_modifier=last_modifier,
        web_link=web_link,
        via_shortcut=via_shortcut,
    )


def _source(folder: StubFolder, **kwargs: object) -> DriveIngestSource:
    defaults: dict[str, object] = {
        "folder": folder,
        "allowed_contributors": ("@studio.example",),
        "clock": FrozenClock(NOW),
    }
    defaults.update(kwargs)
    return DriveIngestSource(**defaults)  # type: ignore[arg-type]


# =============================================================================
# The ordinary case
# =============================================================================


class TestAReadableBrief:
    def test_it_becomes_one_campaign(self) -> None:
        folder = StubFolder(_file())
        campaigns = _source(folder).fetch()

        assert len(campaigns) == 1
        assert campaigns[0].raw_brief == BRIEF
        assert campaigns[0].source == "drive"

    def test_the_file_name_is_the_title(self) -> None:
        campaigns = _source(StubFolder(_file(name="Q3 clipping brief.md"))).fetch()
        assert campaigns[0].title == "Q3 clipping brief.md"

    def test_an_unnamed_file_still_gets_a_title(self) -> None:
        """``RawCampaign`` does not demand a title, but a card has to show one."""
        campaigns = _source(StubFolder(_file(name="   "))).fetch()
        assert campaigns[0].title == "Untitled brief in drive"

    def test_the_web_link_survives_as_the_campaign_url(self) -> None:
        """The operator's way back to the document they are being asked about."""
        campaigns = _source(StubFolder(_file())).fetch()
        assert campaigns[0].url == "https://docs.google.com/document/d/1AbC"

    def test_discovery_time_is_the_file_s_own_modified_time(self) -> None:
        """Not the clock: when CROS noticed is not when the brief was written."""
        campaigns = _source(StubFolder(_file())).fetch()
        assert campaigns[0].discovered_at == MODIFIED

    def test_a_file_with_no_modified_time_falls_back_to_the_clock(self) -> None:
        campaigns = _source(StubFolder(_file(modified_at=None))).fetch()
        assert campaigns[0].discovered_at == NOW

    def test_the_file_is_identified_on_the_campaign(self) -> None:
        """The id and the version, so an edited brief's twin can be related."""
        campaigns = _source(StubFolder(_file())).fetch()
        metadata = campaigns[0].metadata
        assert metadata["file_id"] == "1AbC"
        assert metadata["modified_at"] == MODIFIED.isoformat()
        assert metadata["mime_type"] == "text/plain"

    def test_a_google_doc_is_read_like_anything_else(self) -> None:
        """Exporting is the transport's problem, not the source's."""
        folder = StubFolder(_file(mime_type=GOOGLE_DOC, size_bytes=None))
        assert len(_source(folder).fetch()) == 1


class TestTheFolderIsNeverChanged:
    def test_nothing_is_written_back_after_a_successful_ingest(self) -> None:
        """The whole reason the grant can stay read-only.

        There is no ``mark_seen`` here to call, unlike the mailbox: a re-poll
        re-reads the same file and the duplicate is caught downstream on the
        content hash.
        """
        folder = StubFolder(_file())
        source = _source(folder)

        first = source.fetch()
        second = source.fetch()

        assert first[0].external_id == second[0].external_id
        assert not hasattr(folder, "mark_seen")

    def test_since_is_passed_through_to_the_folder(self) -> None:
        """The only thing keeping a re-poll cheap, given nothing is flagged."""
        folder = StubFolder(_file())
        _source(folder).fetch(since=MODIFIED)
        assert folder.since == MODIFIED


# =============================================================================
# Trust: who put this here, and who wrote it
# =============================================================================


class TestTrust:
    def test_an_allowlisted_owner_is_verified(self) -> None:
        campaigns = _source(StubFolder(_file())).fetch()
        assert campaigns[0].metadata["trust"] == TrustLevel.VERIFIED
        assert OPERATOR in campaigns[0].metadata["trust_reason"]

    def test_an_exact_address_allowlist_works_too(self) -> None:
        folder = StubFolder(_file())
        campaigns = _source(folder, allowed_contributors=(OPERATOR,)).fetch()
        assert campaigns[0].metadata["trust"] == TrustLevel.VERIFIED

    def test_a_stranger_s_file_is_quarantined_not_dropped(self) -> None:
        """The mailbox's rule. A brief nobody learns about is the worse failure."""
        folder = StubFolder(_file(owner="stranger@elsewhere.example"))
        campaigns = _source(folder).fetch()

        assert len(campaigns) == 1
        assert campaigns[0].metadata["trust"] == TrustLevel.QUARANTINED
        assert "not on the allowlist" in campaigns[0].metadata["trust_reason"]

    def test_an_empty_allowlist_pre_trusts_nothing(self) -> None:
        """Fail closed: an unconfigured allowlist is not a permissive one."""
        folder = StubFolder(_file())
        campaigns = _source(folder, allowed_contributors=()).fetch()

        assert campaigns[0].metadata["trust"] == TrustLevel.QUARANTINED
        assert "No contributor allowlist" in campaigns[0].metadata["trust_reason"]

    def test_a_file_with_no_owner_is_quarantined(self) -> None:
        """A shared drive owns its files, so no person can be named.

        Unknown provenance is unknown - not "probably fine because it is in our
        folder".
        """
        folder = StubFolder(_file(owner=None))
        campaigns = _source(folder).fetch()

        assert campaigns[0].metadata["trust"] == TrustLevel.QUARANTINED
        assert "no owner" in campaigns[0].metadata["trust_reason"]

    def test_the_last_modifier_is_named_when_there_is_no_owner(self) -> None:
        """A hint for the human reviewing it, never a substitute for the owner."""
        folder = StubFolder(_file(owner=None, last_modifier="someone@studio.example"))
        campaigns = _source(folder).fetch()

        reason = campaigns[0].metadata["trust_reason"]
        assert campaigns[0].metadata["trust"] == TrustLevel.QUARANTINED
        assert "someone@studio.example" in reason

    def test_a_stranger_s_edit_quarantines_an_allowlisted_owner_s_file(self) -> None:
        """The case the owner check alone gets wrong.

        The owner created the document; the text that becomes the prompt was
        written by whoever last changed it. A brief rewritten by a stranger is a
        stranger's brief, whoever owns the file.
        """
        folder = StubFolder(_file(last_modifier="stranger@elsewhere.example"))
        campaigns = _source(folder).fetch()

        reason = campaigns[0].metadata["trust_reason"]
        assert campaigns[0].metadata["trust"] == TrustLevel.QUARANTINED
        assert "stranger@elsewhere.example" in reason
        assert "last to change it" in reason

    def test_an_allowlisted_editor_keeps_the_file_verified(self) -> None:
        folder = StubFolder(_file(last_modifier="colleague@studio.example"))
        campaigns = _source(folder).fetch()
        assert campaigns[0].metadata["trust"] == TrustLevel.VERIFIED

    def test_an_unknown_last_modifier_is_not_held_against_the_file(self) -> None:
        """Drive omits it for a file nobody has touched since it was created."""
        folder = StubFolder(_file(last_modifier=None))
        campaigns = _source(folder).fetch()
        assert campaigns[0].metadata["trust"] == TrustLevel.VERIFIED

    def test_case_does_not_decide_trust(self) -> None:
        folder = StubFolder(_file(owner="Operator@Studio.Example"))
        campaigns = _source(folder).fetch()
        assert campaigns[0].metadata["trust"] == TrustLevel.VERIFIED


# =============================================================================
# What is refused, and how much it costs to refuse it
# =============================================================================


class TestWhatIsNotRead:
    def test_an_unreadable_type_is_skipped_without_being_downloaded(self) -> None:
        """The refusal is decided from metadata, so it costs no bytes."""
        folder = StubFolder(_file(mime_type="application/pdf"))
        assert _source(folder).fetch() == []
        assert folder.reads == []

    def test_trust_is_decidable_without_downloading_anything(self) -> None:
        """What ``--check`` rests on: a folder can be triaged for free.

        Every input to the verdict is metadata, so an operator can be told which
        briefs will arrive quarantined before a byte moves.
        """
        folder = StubFolder(_file(owner="stranger@elsewhere.example"))
        trust, reason = _source(folder).trust_of(_file(owner="stranger@elsewhere.example"))

        assert trust == TrustLevel.QUARANTINED
        assert "not on the allowlist" in reason
        assert folder.reads == []

    def test_the_reason_names_the_fix(self) -> None:
        source = _source(StubFolder())
        reason = source.unreadable_reason(_file(mime_type="application/pdf"))
        assert reason is not None
        assert "Save it as text" in reason

    def test_an_oversized_file_is_skipped_without_being_downloaded(self) -> None:
        folder = StubFolder(_file(size_bytes=MAX_FILE_BYTES + 1))
        assert _source(folder).fetch() == []
        assert folder.reads == []

    def test_a_file_at_the_cap_is_read(self) -> None:
        folder = StubFolder(_file(size_bytes=MAX_FILE_BYTES))
        assert len(_source(folder).fetch()) == 1

    def test_a_sizeless_google_doc_is_not_refused_for_its_size(self) -> None:
        """Drive reports no size for a native Doc; that is not "too big"."""
        doc = _file(mime_type=GOOGLE_DOC, size_bytes=None)
        assert _source(StubFolder(doc)).unreadable_reason(doc) is None

    def test_type_is_refused_before_size(self) -> None:
        """A huge PDF is refused for being a PDF, which is the fixable problem."""
        source = _source(StubFolder())
        reason = source.unreadable_reason(
            _file(mime_type="application/pdf", size_bytes=MAX_FILE_BYTES + 1)
        )
        assert reason is not None
        assert "application/pdf" in reason

    def test_a_subfolder_is_skipped(self) -> None:
        folder = StubFolder(_file(mime_type=GOOGLE_FOLDER, size_bytes=None))
        assert _source(folder).fetch() == []

    def test_an_empty_file_produces_no_campaign(self) -> None:
        """``RawCampaign`` refuses an empty brief, and so does this."""
        folder = StubFolder(_file(), text="   \n  ")
        assert _source(folder).fetch() == []

    def test_one_bad_file_does_not_stop_the_rest(self) -> None:
        """A folder must not be blocked by whatever is at the top of it."""
        folder = StubFolder(
            _file(file_id="bad", mime_type="application/pdf"),
            _file(file_id="good"),
        )
        campaigns = _source(folder).fetch()
        assert len(campaigns) == 1
        assert campaigns[0].metadata["file_id"] == "good"


# =============================================================================
# Identity: the same brief twice, and the same brief edited
# =============================================================================


class TestIdentity:
    def test_the_same_text_in_two_files_is_one_campaign_id(self) -> None:
        """A brief copied into a second file is the same brief."""
        folder = StubFolder(_file(file_id="one"), _file(file_id="two"))
        campaigns = _source(folder).fetch()
        assert campaigns[0].external_id == campaigns[1].external_id

    def test_editing_a_brief_produces_a_new_campaign_id(self) -> None:
        """The structural difference from a mailbox, stated as a test.

        Keying on the file id instead would make an edited brief collide with
        the version already scored and be silently ignored - an operator fixing
        a brief and being told nothing. Two visible campaigns is the better
        failure.
        """
        original = _source(StubFolder(_file(), text=BRIEF)).fetch()[0]
        # Same file id, same everything except the words.
        revised = _source(StubFolder(_file(), text=BRIEF + " Minimum 30 seconds.")).fetch()[0]

        assert revised.metadata["file_id"] == original.metadata["file_id"]
        assert revised.external_id != original.external_id

    def test_a_very_long_document_is_capped_and_says_so(self) -> None:
        """The cap exists because the text becomes an LLM prompt."""
        folder = StubFolder(_file(), text="x" * (MAX_BRIEF_CHARS + 5_000))
        campaigns = _source(folder).fetch()

        assert "[truncated by CROS" in campaigns[0].raw_brief
        assert len(campaigns[0].raw_brief) < MAX_BRIEF_CHARS + 200


# =============================================================================
# The port
# =============================================================================


class TestThePort:
    def test_it_polls_and_says_so(self) -> None:
        """Authorised polling: the operator's folder, grant and vendor API."""
        assert _source(StubFolder()).supports_polling() is True

    def test_it_satisfies_the_campaign_source_protocol(self) -> None:
        from cros.core.ports.campaign_source import CampaignSource

        assert isinstance(_source(StubFolder()), CampaignSource)


# =============================================================================
# What arrives through a shortcut, and what a Sheet is
# =============================================================================


class TestSheetsAndShortcuts:
    def test_a_sheet_is_read(self) -> None:
        """On the list where a .xlsx is not, and the difference is who decodes
        it: Google exports a Sheet to CSV, so nothing here parses a spreadsheet.
        The objection to .xlsx is to running a parser over a stranger's bytes."""
        folder = StubFolder(_file(mime_type=GOOGLE_SHEET, size_bytes=None))

        assert len(_source(folder).fetch()) == 1

    def test_a_shortcut_that_reached_this_layer_had_an_unopenable_target(self) -> None:
        """The reader resolves shortcuts, so one arriving here is not an
        unsupported type - it is a pointer at something that could not be
        opened, and saying "unsupported type" sends the operator to fix the
        wrong thing."""
        source = _source(StubFolder())

        reason = source.unreadable_reason(_file(mime_type=GOOGLE_SHORTCUT))

        assert reason is not None
        assert "still shared with you" in reason
        assert "Save it as text" not in reason

    def test_how_a_brief_arrived_is_recorded_on_it(self) -> None:
        """Provenance. The operator put a pointer in their folder and CROS
        followed it out of that folder; the record should say so rather than
        imply the file was sitting there."""
        folder = StubFolder(_file(mime_type=GOOGLE_DOC, via_shortcut="Goli x ClipFarm"))

        campaign = _source(folder).fetch()[0]

        assert campaign.metadata["via_shortcut"] == "Goli x ClipFarm"

    def test_a_brief_that_was_not_a_shortcut_says_nothing_about_one(self) -> None:
        """Absent rather than empty: "" would read as a shortcut with no name."""
        campaign = _source(StubFolder(_file())).fetch()[0]

        assert "via_shortcut" not in campaign.metadata


# =============================================================================
# When the folder is the allowlist
# =============================================================================


class TestTheFolderAsTheAllowlist:
    """The operator's own rule, and the reason it is not the default.

    A campaign document is written by whoever runs the campaign, so on a
    content-reward platform *every* brief is a stranger's - and the operator
    still went and filed it in their own folder, which is the act of vouching
    for it. With ``trust_folder_contents`` that act is the check, and the
    allowlist becomes unnecessary rather than wrong.

    It is off by default because it is a claim about the folder's *write*
    access, which nothing here can see.
    """

    def test_a_strangers_brief_in_the_operators_folder_is_trusted(self) -> None:
        source = _source(StubFolder(), trust_folder_contents=True)

        trust, why = source.trust_of(_file(owner="adi@clipfarm.biz"))

        assert trust == TrustLevel.VERIFIED
        assert "adi@clipfarm.biz" in why, "trusted must never mean unattributed"

    def test_a_shortcut_out_of_the_folder_is_trusted_too(self) -> None:
        """The normal shape: nobody copies a document a stranger shared, they
        file a pointer to it."""
        source = _source(StubFolder(), trust_folder_contents=True)

        trust, why = source.trust_of(
            _file(owner="adi@clipfarm.biz", via_shortcut="Goli x ClipFarm")
        )

        assert trust == TrustLevel.VERIFIED
        assert "shortcut" in why

    def test_an_empty_allowlist_stops_meaning_quarantine_everything(self) -> None:
        """The one interaction worth pinning: the allowlist is *replaced*, not
        consulted first, or the rule would only work for people who had already
        configured the thing it exists to make unnecessary."""
        source = _source(StubFolder(), allowed_contributors=(), trust_folder_contents=True)

        trust, _ = source.trust_of(_file(owner="adi@clipfarm.biz"))

        assert trust == TrustLevel.VERIFIED

    def test_a_file_drive_names_nobody_for_is_still_trusted_and_says_so(self) -> None:
        """A shared drive reports no owner. Under this rule that changes
        nothing about the verdict - it was still filed here - but the reason
        must not silently claim an author."""
        source = _source(StubFolder(), trust_folder_contents=True)

        trust, why = source.trust_of(_file(owner=None, last_modifier=None))

        assert trust == TrustLevel.VERIFIED
        assert "names nobody" in why

    def test_off_by_default_it_quarantines_the_same_stranger(self) -> None:
        trust, _ = _source(StubFolder()).trust_of(_file(owner="adi@clipfarm.biz"))

        assert trust == TrustLevel.QUARANTINED


# =============================================================================
# One brief, named by link, with no folder in sight
# =============================================================================


class TestABriefNamedByHand:
    """``campaign_of`` - the single-document counterpart to ``fetch``.

    It exists because the folder is not where most briefs are: a content-reward
    platform links its rules from the campaign page, so the operator has a URL
    and nothing to poll. The rules are deliberately the same ones - same source
    object, same type and size caps, same trust verdict - and only the failure
    mode differs.
    """

    def test_it_is_the_same_campaign_a_poll_would_have_made(self) -> None:
        file = _file(mime_type=GOOGLE_DOC)
        source = _source(StubFolder(file))

        named = source.campaign_of(file)
        polled = source.fetch()[0]

        assert named.external_id == polled.external_id
        assert named.raw_brief == polled.raw_brief
        assert named.metadata["trust"] == polled.metadata["trust"]

    def test_a_file_it_will_not_read_raises_instead_of_being_skipped(self) -> None:
        """The difference from a poll, and the whole reason this is separate.

        A poll skips what it cannot read, because nineteen good briefs must not
        fail on the twentieth. Here the operator named one file: silence about
        it would be a worse answer than an error.
        """
        source = _source(StubFolder())

        with pytest.raises(ProviderError) as raised:
            source.campaign_of(_file(mime_type="application/pdf"))

        assert "will not read" in str(raised.value)

    def test_the_refusal_carries_the_reason_a_listing_would_have_printed(self) -> None:
        source = _source(StubFolder())

        with pytest.raises(ProviderError) as raised:
            source.campaign_of(_file(mime_type=GOOGLE_FOLDER))

        assert "folder" in str(raised.value)

    def test_an_empty_document_is_refused_rather_than_ingested_blank(self) -> None:
        file = _file(mime_type=GOOGLE_DOC)
        source = _source(StubFolder(file, text="   \n  "))

        with pytest.raises(ProviderError):
            source.campaign_of(file)
