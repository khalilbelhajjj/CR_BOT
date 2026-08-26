"""Campaign briefs that sit in a Drive folder (SPEC 6, SPEC 16.1).

The second ingress somebody other than the operator can reach, and the second
place a stranger's text becomes an LLM prompt. Most of the interesting parts of
this module are therefore the same *kind* of decision the mailbox makes, and
almost none of them have the same answer.

**Polling here is authorised, for the mailbox's reason.** ``supports_polling()``
is ``True`` because what is polled is a folder the operator owns, reached with a
grant the operator issued, over Google's own documented API, on a **read-only**
scope. No anti-bot measure is circumvented and no private API is called
(SPEC 6). If the folder ever becomes someone else's, this stops being true.

**Where authenticity comes from, and why there is no DKIM here.** A ``From``
header is written by whoever sent the message, so the mailbox has to re-check it
against what the receiving host attests. A Drive file's owner is not a claim in
the document - it is Google's own record of which authenticated account put the
file there, returned by the API to a caller Google has already authenticated. So
there is no signature to verify and none is invented. The allowlist is checked
against that record, and *that is the whole check*.

**Two things a folder can be that a mailbox cannot**, both of which cost
provenance:

* A file on a **shared drive** is owned by the drive, not by a person, so the
  API reports no owner at all. Who put it there cannot be established, and the
  answer to that is quarantine with the reason - not a guess from whoever
  touched it last.
* A file the operator owns can have been **edited by a collaborator**. The
  owner is then a fact about who created an empty document, and the text that
  will become the prompt was written by somebody else. So the last modifier is
  checked as well, and an unrecognised one quarantines a file its owner is
  allowlisted for.

**Nothing is written back, and that is the design.** There is no read flag on a
Drive file, so "already ingested" could only be recorded by moving the file,
renaming it, or stamping ``appProperties`` on it - all of which need write
scope, and write scope on the operator's Drive is a much larger thing to hold
than this feature is worth. Instead: the folder is re-read, ``since`` narrows it
to what changed, a size cap is applied to metadata *before* any bytes are
fetched, and the duplicate is caught downstream on the content hash - exactly
the path a mail message takes when it could not be flagged.

**A file is mutable and a message is not**, which is the one structural
difference that changes behaviour rather than plumbing. ``external_id`` is the
hash of the *text*, so editing a brief produces a second campaign beside the
first rather than colliding with it and being silently ignored. That is the
worse-looking of the two options and the right one: an operator who fixes a
brief and sees nothing happen has been told nothing, and an operator who sees
two campaigns can abandon one.

**Prompt injection is a live concern from here on**, in precisely the way the
mailbox module describes: what defends against it is not this module, it is that
the parser must produce a validated ``RulesSpec``, that the ethical gate runs
afterwards, and that approval is a human pressing a one-shot button.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol

from cros.campaign.discovery.trust import TrustLevel
from cros.campaign.discovery.trust import matches as _matches
from cros.campaign.discovery.trust import truncate as _truncate
from cros.core.clock import Clock, SystemClock
from cros.core.errors import ProviderError
from cros.core.logging import get_logger
from cros.core.ports.campaign_source import RawCampaign
from cros.core.services.idempotency import content_hash

logger = get_logger(__name__)

#: Google's own MIME type for a native Doc. It has no bytes to download - it is
#: exported - which is why it is named here rather than handled as text.
GOOGLE_DOC: Final[str] = "application/vnd.google-apps.document"
GOOGLE_SHEET: Final[str] = "application/vnd.google-apps.spreadsheet"

#: A pointer, not a brief. The reader resolves these to whatever they point
#: at before this layer sees them, so one arriving here means the target could
#: not be read - and that is a different failure from an unsupported type.
GOOGLE_SHORTCUT: Final[str] = "application/vnd.google-apps.shortcut"

#: A folder is not an unreadable brief, it is not a brief at all. Skipped
#: quietly, where an unreadable *file* is skipped loudly: somebody probably
#: meant that PDF to be read.
GOOGLE_FOLDER: Final[str] = "application/vnd.google-apps.folder"

#: What this source will read. Everything else is left where it is.
#:
#: Deliberately short. A PDF or a .docx would have to be decoded by a library
#: that parses hostile input, on behalf of anyone the folder is shared with,
#: to produce text that then goes to a model - and "we could probably extract
#: most of it" is not a good enough reason to take that on. An unreadable file
#: is a five-second fix for the operator (open it, save as text) and is named
#: in the log so they know to make it.
#:
#: A Sheet is on the list and a .xlsx is not, which looks inconsistent and is
#: not: a Sheet is converted to CSV by *Google*, through the same export
#: endpoint a Doc uses, so nothing in this process decodes it. The objection
#: above is to running a parser over a stranger's bytes, not to spreadsheets.
READABLE_TYPES: Final[frozenset[str]] = frozenset(
    {
        GOOGLE_DOC,
        GOOGLE_SHEET,
        "text/plain",
        "text/markdown",
        "text/x-markdown",
    }
)

#: Refused before a single byte is fetched. A Google Doc reports no size (it has
#: no fixed bytes), so for those the cap that applies is the brief cap, after
#: export - which is the honest order, not an oversight.
MAX_FILE_BYTES: Final[int] = 1_000_000


@dataclass(frozen=True, slots=True)
class DriveFile:
    """One file as the API described it, before any of it is believed.

    Metadata only. The text is fetched separately and deliberately: everything
    that can refuse a file - its type, its size, who put it there - is decidable
    from this object, so most refusals cost no download at all.
    """

    file_id: str
    name: str
    mime_type: str
    modified_at: datetime | None = None
    #: Absent for Google-native documents, which have no fixed byte size.
    size_bytes: int | None = None
    #: The account Google records as owner. ``None`` on a shared drive, where
    #: the drive owns the file and no person is recorded.
    owner: str | None = None
    last_modifier: str | None = None
    web_link: str | None = None
    #: The name of the shortcut this file was reached through, when it was not
    #: in the folder itself. Provenance, not decoration: the operator put a
    #: pointer in their folder and CROS followed it out, and the record of a
    #: brief should say so rather than imply the file was sitting there.
    via_shortcut: str | None = None


class DriveFolderReader(Protocol):
    """The two Drive operations this source needs, and no others.

    Narrow for the mailbox's reason, doubled: it is the whole surface a test has
    to stand in for, *and* it is the whole surface of somebody's Drive that this
    feature can reach. There is no delete here, no move, no upload and no
    rename, and the credential behind it is scoped so that adding one would not
    work anyway.
    """

    def files(self, *, since: datetime | None = None) -> Iterable[DriveFile]: ...

    def text_of(self, file: DriveFile) -> str:
        """The file's content as text, exporting a native Doc if need be."""
        ...


def _filed_by_the_operator(file: DriveFile) -> str:
    """Why a file in the operator's own folder is trusted, naming its author.

    The author is not the point of the verdict and is the point of the
    sentence: an operator reading a trusted brief should still be able to see
    that a stranger wrote it, because that is what they will want to know when
    the brief turns out to say something odd.
    """
    author = file.owner or file.last_modifier
    if file.via_shortcut and author:
        return f"It is in the operator's own folder, filed there as a shortcut. {author} wrote it."
    if author:
        return f"It is in the operator's own folder. {author} wrote it."
    return "It is in the operator's own folder, and Drive names nobody for it."


class DriveIngestSource:
    """Campaign briefs from a Drive folder the operator owns.

    Implements :class:`~cros.core.ports.campaign_source.CampaignSource`.
    """

    def __init__(
        self,
        *,
        folder: DriveFolderReader,
        allowed_contributors: Sequence[str] = (),
        trust_folder_contents: bool = False,
        source_id: str = "drive",
        max_file_bytes: int = MAX_FILE_BYTES,
        clock: Clock | None = None,
    ) -> None:
        self._folder = folder
        #: **The folder itself is the allowlist.** The operator's answer to
        #: "who wrote this?", which is that it does not matter: a brief only
        #: reaches this folder because they put it there, and filing it is the
        #: act of vouching for it. It is off by default because it is only true
        #: of a folder nobody else can write to, and CROS cannot check that -
        #: a folder shared with edit rights turns this into "anyone I collaborate
        #: with can pre-trust a brief".
        self._trust_folder = trust_folder_contents
        #: Accounts and domains briefs may come from. A domain is written with
        #: its leading "@". Empty means nothing is pre-trusted, which is the
        #: safe default and makes every file arrive quarantined - visibly,
        #: rather than by silently accepting whatever is in the folder.
        self._allowed = tuple(entry.lower().strip() for entry in allowed_contributors)
        self._source_id = source_id
        self._max_file_bytes = max_file_bytes
        self._clock = clock or SystemClock()

    @property
    def source_id(self) -> str:
        return self._source_id

    def supports_polling(self) -> bool:
        """True: the operator's own folder, their own grant, Google's own API.

        See the module docstring. This is the second of the two places in CROS
        where polling is authorised by construction rather than by guessing at a
        platform's terms.
        """
        return True

    def fetch(self, since: datetime | None = None) -> list[RawCampaign]:
        """Read the folder and return one campaign per readable file.

        A file this source will not read is skipped and left exactly where it
        is. Nothing is moved, renamed, flagged or deleted - the scope does not
        allow it and the design does not need it, because the operator's own
        folder is where an unreadable file belongs: visible, in front of the
        person who can fix it.
        """
        campaigns: list[RawCampaign] = []
        for file in self._folder.files(since=since):
            reason = self.unreadable_reason(file)
            if reason is not None:
                if file.mime_type != GOOGLE_FOLDER:
                    logger.warning(
                        "drive_ingest.skipped",
                        file_id=file.file_id,
                        name=file.name,
                        mime_type=file.mime_type,
                        reason=reason,
                    )
                continue
            try:
                campaigns.append(self._to_campaign(file))
            except ProviderError as exc:
                logger.warning(
                    "drive_ingest.unusable",
                    file_id=file.file_id,
                    name=file.name,
                    error=str(exc),
                )
        return campaigns

    # --- Deciding without downloading ---------------------------------------

    def unreadable_reason(self, file: DriveFile) -> str | None:
        """Why this file will not be read, or ``None`` if it will be.

        Public because it is half of what an operator needs to know about their
        own folder: "nothing was ingested" and "everything in there is a PDF"
        produce the same empty poll, and only one of them is fixable. ``--check``
        asks this so it can say which.

        Decided from metadata alone.

        Ordered so that the cheapest and most common answer comes first, and so
        that a file is never refused for its size when the real objection is
        that CROS cannot read its type at all.
        """
        if file.mime_type == GOOGLE_FOLDER:
            return "it is a folder, not a brief"
        if file.mime_type == GOOGLE_SHORTCUT:
            # The reader resolves shortcuts. One that survives to here points at
            # something it could not open - almost always a file that was
            # unshared or trashed after the shortcut was made - and saying
            # "unsupported type" about it would send the operator to fix the
            # wrong thing.
            return (
                "it is a shortcut whose target could not be opened; check that the "
                "file it points to still exists and is still shared with you"
            )
        if file.mime_type not in READABLE_TYPES:
            return (
                f"CROS reads plain text, Markdown, Google Docs and Google Sheets; "
                f"{file.mime_type} is none of those. Save it as text and it will be "
                "picked up."
            )
        if file.size_bytes is not None and file.size_bytes > self._max_file_bytes:
            return (
                f"{file.size_bytes} bytes is past the {self._max_file_bytes}-byte cap "
                "for a single brief"
            )
        return None

    # --- Turning a file into a campaign -------------------------------------

    def campaign_of(self, file: DriveFile) -> RawCampaign:
        """One named file as a campaign, or a refusal saying why not.

        The single-brief counterpart to :meth:`fetch`, and it exists because
        the folder is not where most briefs are. A content-reward platform
        links its rules document from the campaign page - one Doc, shared with
        anybody holding the link - so the operator reading that page has a URL
        and nothing to poll.

        Every rule :meth:`fetch` applies still applies: the type, the size cap
        and the trust verdict are computed the same way over the same metadata.
        The only difference is who chose the file. Where a poll *skips* what it
        cannot read - nineteen good briefs must not fail on the twentieth -
        this raises, because a file the operator named by hand and got silence
        about is a worse outcome than an error.
        """
        reason = self.unreadable_reason(file)
        if reason is not None:
            raise ProviderError(f"CROS will not read {file.name!r}", reason=reason)
        return self._to_campaign(file)

    def _to_campaign(self, file: DriveFile) -> RawCampaign:
        text = _truncate(self._folder.text_of(file))
        if not text.strip():
            raise ProviderError("The file has no readable text", file_id=file.file_id)

        trust, reason = self.trust_of(file)
        digest = content_hash(text)
        metadata = {
            "trust": trust,
            "trust_reason": reason,
            "owner": file.owner or "(no owner recorded)",
            "last_modifier": file.last_modifier or "(unknown)",
            "file_id": file.file_id,
            "file_name": file.name,
            "mime_type": file.mime_type,
        }
        if file.via_shortcut:
            metadata["via_shortcut"] = file.via_shortcut
        if file.modified_at is not None:
            # The version this text came from. With the content hash as the
            # external id, an edited brief becomes a second campaign; this is
            # what relates the two afterwards.
            metadata["modified_at"] = file.modified_at.isoformat()

        campaign = RawCampaign(
            source=self._source_id,
            # The text's hash, not the file id: see the module docstring. An
            # edited brief is a new campaign, visibly, rather than a silent
            # collision with the version that has already been scored.
            external_id=digest[:32],
            url=file.web_link,
            title=file.name.strip() or f"Untitled brief in {self._source_id}",
            raw_brief=text,
            discovered_at=file.modified_at or self._clock.now(),
            advertiser=None,
            metadata=metadata,
        )
        logger.info(
            "drive_ingest.received",
            file_id=file.file_id,
            owner=file.owner,
            trust=trust,
            chars=len(text),
        )
        return campaign

    def trust_of(self, file: DriveFile) -> tuple[str, str]:
        """Whether this file came from somebody CROS expects, and why.

        Public for the reason :meth:`unreadable_reason` is, and it is the more
        useful half: trust is decided from metadata alone, so ``--check`` can
        tell an operator which files will arrive quarantined *before* anything
        is downloaded or ingested. A listing that marked an unowned file "OK"
        because CROS can read it would be answering a question nobody asked.

        Both people are checked, because they answer different questions: the
        owner is who put the file in the folder, and the last modifier is who
        wrote the words. A brief created by an allowlisted account and then
        rewritten by a stranger is a stranger's brief.

        An *unknown* last modifier is not held against the file. Drive reports
        one for anything that has been touched since it was created, so its
        absence is what an untouched file looks like, and the owner's own
        authorship is then the whole story.

        **All of that is skipped when the folder is the allowlist.** With
        ``trust_folder_contents``, who wrote the words stops being the question
        and who filed them becomes it - and the answer is the operator, for
        every file, or it would not be in their folder. The author is still
        named in the reason, because "trusted" should never mean "unattributed".
        """
        if self._trust_folder:
            return (TrustLevel.VERIFIED, _filed_by_the_operator(file))

        if not self._allowed:
            return (
                TrustLevel.QUARANTINED,
                "No contributor allowlist is configured, so nothing is pre-trusted.",
            )

        owner = (file.owner or "").lower()
        if not owner:
            hint = (
                f" The last account to change it was {file.last_modifier}."
                if file.last_modifier
                else ""
            )
            return (
                TrustLevel.QUARANTINED,
                "Drive records no owner for this file, which is what a shared drive "
                "does, so who put it in the folder cannot be established." + hint,
            )
        if not _matches(owner, self._allowed):
            return (TrustLevel.QUARANTINED, f"{owner} is not on the allowlist.")

        modifier = (file.last_modifier or "").lower()
        if modifier and not _matches(modifier, self._allowed):
            return (
                TrustLevel.QUARANTINED,
                f"{owner} owns this file, but {modifier} was the last to change it "
                "and is not on the allowlist.",
            )

        return (TrustLevel.VERIFIED, f"{owner} owns this file and is allowlisted.")
