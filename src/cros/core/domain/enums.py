"""Domain enumerations.

All states are ``StrEnum`` so they serialise to readable strings in JSONB
payloads and database columns. Columns store ``VARCHAR`` with a ``CHECK``
constraint rather than a native Postgres ``ENUM``: adding a value to a native
enum requires a migration that cannot run inside a transaction, which turns a
routine change into an outage risk.
"""

from __future__ import annotations

from enum import StrEnum


class CampaignState(StrEnum):
    """Campaign lifecycle (SPEC 14, extended per V7 correction #9).

    The happy path runs DISCOVERED -> ... -> COMPLETED. Everything else is a
    terminal outcome that must be representable, because a campaign that was
    rejected on ethical grounds is a permanent, auditable fact - not an absence
    of data.
    """

    DISCOVERED = "DISCOVERED"
    DEDUPED = "DEDUPED"
    PARSED = "PARSED"
    ETHICAL_REVIEW = "ETHICAL_REVIEW"
    LEGAL_REVIEW = "LEGAL_REVIEW"
    RISK_REVIEW = "RISK_REVIEW"
    ELIGIBILITY_CHECK = "ELIGIBILITY_CHECK"
    SCORING = "SCORING"
    RECOMMENDED = "RECOMMENDED"
    HUMAN_APPROVED = "HUMAN_APPROVED"
    MANUAL_JOIN_REQUIRED = "MANUAL_JOIN_REQUIRED"
    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"

    # Terminal outcomes
    REJECTED_ETHICAL = "REJECTED_ETHICAL"
    REJECTED_LEGAL = "REJECTED_LEGAL"
    REJECTED_RISK = "REJECTED_RISK"
    NOT_ELIGIBLE = "NOT_ELIGIBLE"
    HUMAN_REJECTED = "HUMAN_REJECTED"
    EXPIRED = "EXPIRED"
    ABANDONED = "ABANDONED"
    KILLED = "KILLED"

    # Non-terminal holding state for anything a gate could not decide
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class ClipState(StrEnum):
    """Content lifecycle (SPEC 14, extended per V7 correction #9)."""

    ASSET_INGESTED = "ASSET_INGESTED"
    TRANSCRIBED = "TRANSCRIBED"
    MOMENT_DETECTED = "MOMENT_DETECTED"
    CLIP_GENERATED = "CLIP_GENERATED"
    QC_PENDING = "QC_PENDING"
    VIDEO_REVIEW_REQUIRED = "VIDEO_REVIEW_REQUIRED"
    HUMAN_APPROVED = "HUMAN_APPROVED"
    PUBLISH_PENDING = "PUBLISH_PENDING"
    PUBLISHED = "PUBLISHED"

    # Terminal outcomes
    QC_FAILED = "QC_FAILED"
    HUMAN_REJECTED = "HUMAN_REJECTED"
    PUBLISH_FAILED = "PUBLISH_FAILED"
    KILLED = "KILLED"


class AssetState(StrEnum):
    REGISTERED = "REGISTERED"
    DOWNLOADING = "DOWNLOADING"
    STORED = "STORED"
    TRANSCRIBED = "TRANSCRIBED"
    INDEXED = "INDEXED"
    FAILED = "FAILED"
    PURGED = "PURGED"


class PostState(StrEnum):
    """A publication attempt against one account."""

    PENDING = "PENDING"
    SUBMITTED = "SUBMITTED"
    LIVE = "LIVE"
    FAILED = "FAILED"
    REMOVED = "REMOVED"


class PostVisibility(StrEnum):
    """Who the *platform* says can watch a post, at the moment it was measured.

    Not a state CROS decides and not one it can set - a measured fact about the
    world, read back with the counters and recorded beside them. A post is
    ``LIVE`` because CROS published it; whether anybody can reach it is a
    different question, and on this machine the two disagreed for three days
    before anything asked.

    ``UNLISTED`` is deliberately not lumped in with ``PRIVATE``. An unlisted
    video is watchable by anyone holding the link - which is exactly how a
    campaign's reviewer opens one - so it earns fewer views than a public post
    because nothing distributes it, not none. Only ``PRIVATE`` means nobody but
    the owner can see it, and only ``PRIVATE`` makes a view count evidence
    about nothing.
    """

    PUBLIC = "PUBLIC"
    UNLISTED = "UNLISTED"
    PRIVATE = "PRIVATE"

    @property
    def reachable(self) -> bool:
        """Whether somebody other than the owner could have watched it."""
        return self is not PostVisibility.PRIVATE


class SubmissionState(StrEnum):
    PENDING = "PENDING"
    SUBMITTED = "SUBMITTED"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    DISPUTED = "DISPUTED"


class PayoutState(StrEnum):
    EXPECTED = "EXPECTED"
    RECEIVED = "RECEIVED"
    PARTIAL = "PARTIAL"
    MISSING = "MISSING"
    DISPUTED = "DISPUTED"


class AccountHealth(StrEnum):
    """SPEC 29. ``UNKNOWN`` blocks allocation: an account whose state we cannot
    establish is not a healthy account (SPEC 49)."""

    HEALTHY = "HEALTHY"
    WATCH = "WATCH"
    QUARANTINE = "QUARANTINE"
    DISABLED = "DISABLED"
    UNKNOWN = "UNKNOWN"

    @property
    def allows_publication(self) -> bool:
        return self in (AccountHealth.HEALTHY, AccountHealth.WATCH)

    @property
    def allows_allocation(self) -> bool:
        return self is AccountHealth.HEALTHY


class CredentialState(StrEnum):
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"
    UNKNOWN = "UNKNOWN"


class ContentType(StrEnum):
    """The five supported production types (SPEC 22)."""

    DIRECT_CLIP = "A_DIRECT_CLIP"
    CREATIVE_CLIP = "B_CREATIVE_CLIP"
    CAMPAIGN_SPECIFIC = "C_CAMPAIGN_SPECIFIC"
    NO_MODIFICATION = "D_NO_MODIFICATION"
    AI_UGC = "E_AI_UGC"

    @property
    def requires_rights_grant(self) -> bool:
        """Types that republish third-party material need documented rights.

        V7 correction #3: a brief permitting clipping is not proof that the
        advertiser holds or transfers the rights. A DMCA strike ends an account
        faster than a shadowban.
        """
        return self in (ContentType.DIRECT_CLIP, ContentType.NO_MODIFICATION)


class PublishMode(StrEnum):
    """Ordered capability ladder (SPEC 6.1, SPEC 26).

    There is no rung below ``UNSUPPORTED``. When no authorised path exists the
    system stops; it does not improvise one.
    """

    OFFICIAL_API = "OFFICIAL_API"
    AUTHORIZED_INTEGRATION = "AUTHORIZED_INTEGRATION"
    ASSISTED = "ASSISTED"
    UNSUPPORTED = "UNSUPPORTED"

    @property
    def is_automatic(self) -> bool:
        return self in (PublishMode.OFFICIAL_API, PublishMode.AUTHORIZED_INTEGRATION)


class EvidenceSource(StrEnum):
    """Where a metric came from (V7 correction #6).

    Credited views live on the campaign platform's dashboard, not on the
    publishing platform. When that number is typed in by a human, the dispute
    file must say so.
    """

    OFFICIAL_API = "OFFICIAL_API"
    HUMAN_ENTRY = "HUMAN_ENTRY"
    EXPORT_FILE = "EXPORT_FILE"
    ESTIMATED = "ESTIMATED"


class Verdict(StrEnum):
    """Shared verdict vocabulary for the ethical, legal and eligibility gates.

    ``REVIEW_REQUIRED`` is never upgraded to ``APPROVE`` automatically
    (SPEC 5.3).
    """

    APPROVE = "APPROVE"
    REJECT = "REJECT"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"

    @property
    def rank(self) -> int:
        """Severity order, so verdicts from several layers can be combined.

        Used by the EthicalGate to take the *maximum* of its deterministic and
        model layers. Because the order is total and the combination is a max,
        a later layer can only harden an earlier verdict - which is the whole
        reason the model is allowed to speak at all (SPEC 5.3).
        """
        return {"APPROVE": 0, "REVIEW_REQUIRED": 1, "REJECT": 2}[self.value]

    @staticmethod
    def strictest(*verdicts: Verdict) -> Verdict:
        """The most severe of the given verdicts. Empty means ``APPROVE``."""
        return max(verdicts, key=lambda v: v.rank, default=Verdict.APPROVE)


class Remedy(StrEnum):
    """What would make an ineligible campaign runnable (SPEC 17).

    A verdict says whether we may run a campaign today. This says what the
    operator would have to change for the answer to become yes - and it is a
    closed set, because a remedy that cannot be named is a remedy nobody can
    act on. "No eligible accounts" is a true sentence that leaves the operator
    with nothing to do; "create a channel on TikTok in the fitness niche" is
    the same fact with the next step attached.

    The distinction that matters is between the two actionable values and the
    two that are not:

    * :attr:`NEW_CHANNEL` and :attr:`RESOLVE_UNKNOWNS` are bounded jobs. Make
      one account, or fill in one number. Both are finishable this afternoon,
      so a campaign waiting on either is *parked*, not rejected.
    * :attr:`ESTABLISHED_CHANNEL` is not a job, it is a wait. A brief demanding
      50,000 followers is not answered by anything the operator can do before
      the window closes, and pretending otherwise would put a button on a card
      that leads nowhere.
    * :attr:`NONE` is the honest absence: nothing we can name would help.
    """

    #: A channel created today would satisfy the brief. The requirements that
    #: rejected every existing account are all choosable at creation - the
    #: platform, the niche, the language - and the brief asks for no history
    #: that a new account could not have.
    NEW_CHANNEL = "NEW_CHANNEL"
    #: The brief demands history: followers, account age, an engagement rate.
    #: No new channel qualifies, however it is set up.
    ESTABLISHED_CHANNEL = "ESTABLISHED_CHANNEL"
    #: An account may already qualify and CROS cannot tell, because a metric
    #: the brief tests is not established. Refresh the account before creating
    #: another one.
    RESOLVE_UNKNOWNS = "RESOLVE_UNKNOWNS"
    #: Nothing nameable would change the answer.
    NONE = "NONE"

    @property
    def is_actionable(self) -> bool:
        """Whether a human has a bounded job that would change the outcome.

        Load-bearing: this is what decides whether an ineligible campaign is
        parked at ``REVIEW_REQUIRED`` or closed at the terminal
        ``NOT_ELIGIBLE``. Terminal states are for conclusions that no operator
        action reverses, and "you do not own the right channel yet" is not one
        of them.
        """
        return self in (Remedy.NEW_CHANNEL, Remedy.RESOLVE_UNKNOWNS)


class RiskLevel(StrEnum):
    """Ordinal risk, never a probability (SPEC 7.2 / assessment A.6).

    Publishing "ban risk: 3%" would be a fabricated number. Risk is reported as
    a level plus its contributing factors.
    """

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    BLOCKED = "BLOCKED"

    @property
    def rank(self) -> int:
        return {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "BLOCKED": 3}[self.value]


class SaturationLevel(StrEnum):
    """How contested a campaign's reward pool is (SPEC 18).

    Ordinal like :class:`RiskLevel`, and for the same reason: "this pool is
    probably 70% claimed" would be a fabricated number. What CROS can state is
    how many creators the pool can pay at all, which is arithmetic on two
    figures the brief either gives or does not.

    ``UNKNOWN`` deliberately has **no rank**. It is not a severity between two
    others, it is the absence of one, and a brief that states no pool total is
    not the same thing as a brief with a comfortable pool. Routing therefore
    tests membership explicitly rather than comparing ranks, so "we do not know"
    can never be aggregated away as "fine".
    """

    UNKNOWN = "UNKNOWN"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"

    @property
    def blocks_automatic_recommendation(self) -> bool:
        """Whether this level alone sends the campaign to a human.

        Only ``HIGH`` does. ``UNKNOWN`` is disclosed as a factor and left to the
        rest of the assessment - refusing every campaign whose pool total was
        not published would refuse almost all of them.
        """
        return self is SaturationLevel.HIGH


class ScoreVerdict(StrEnum):
    """What the EconomicEngine concluded about one campaign (SPEC 46).

    Deliberately separate from :class:`Verdict`. The gates answer "may we?";
    this answers "is it worth it?", and the two failures must never render the
    same way: "decided against" and "could not decide" lead to different states
    and different operator actions.

    The three map one-to-one onto the three transitions out of ``SCORING``:
    ``VIABLE`` -> ``RECOMMENDED``, ``NOT_WORTHWHILE`` -> ``ABANDONED``,
    ``UNSCOREABLE`` -> ``REVIEW_REQUIRED``.
    """

    VIABLE = "VIABLE"
    #: Arithmetic on the brief itself proves the work is not worth doing. This
    #: is the only verdict that reaches a terminal state, so it is reserved for
    #: conclusions no configuration change could reverse.
    NOT_WORTHWHILE = "NOT_WORTHWHILE"
    #: CROS declines to decide alone: either the numbers were not there, or they
    #: were and they landed outside a ceiling only the operator can move.
    UNSCOREABLE = "UNSCOREABLE"


class ConfidenceLevel(StrEnum):
    """Ordinal confidence (V7 correction #2).

    A single operator produces tens of clips per month. Any percentage derived
    from that sample would be theatre, so confidence is a bucket that is always
    reported together with its observation count.
    """

    NO_DATA = "NO_DATA"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"

    @staticmethod
    def from_sample_size(n: int) -> ConfidenceLevel:
        if n <= 0:
            return ConfidenceLevel.NO_DATA
        if n < 5:
            return ConfidenceLevel.LOW
        if n < 20:
            return ConfidenceLevel.MEDIUM
        return ConfidenceLevel.HIGH


class ActorKind(StrEnum):
    """Who caused an audited action (SPEC 13: the WHO)."""

    HUMAN = "HUMAN"
    SYSTEM = "SYSTEM"
    LLM = "LLM"
    PROVIDER = "PROVIDER"


class CostCategory(StrEnum):
    LLM = "LLM"
    TRANSCRIPTION = "TRANSCRIPTION"
    VOICE = "VOICE"
    AVATAR = "AVATAR"
    STORAGE = "STORAGE"
    COMPUTE = "COMPUTE"
    EXTERNAL_API = "EXTERNAL_API"
    OTHER = "OTHER"
