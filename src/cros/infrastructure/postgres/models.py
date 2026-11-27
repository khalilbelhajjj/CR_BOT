"""ORM models - the complete CROS schema (SPEC 12, extended by V7).

The fifteen tables mandated by SPEC 12, plus five added by the V7 corrections
because the original list could not support the behaviour the rest of the spec
demands, plus the ones each milestone has needed since:

===========================  ==========================================
``account_credentials``      OAuth tokens had nowhere to live (V7 #4)
``rate_limit_state``         "max posts per account per day" was
                             unenforceable without it (V7 #5)
``telegram_actions``         one-shot, replay-proof callback tokens
                             (SPEC 4 + SPEC 15)
``system_flags``             durable kill switch (SPEC 31 + SPEC 32)
``idempotency_records``      generic operation dedup (SPEC 15)
``campaign_scores``          the ranked list has to be queryable, and
                             ``events`` is evidence, not a query
                             surface (SPEC 18 + SPEC 46)
``campaign_external_``       whether anybody has read the document a
``rulesets``                 campaign says governs it - the one thing
                             about a ruleset that cannot be re-derived
                             from the brief
===========================  ==========================================

Alembic is the only source of truth for the physical schema (SPEC 12). These
classes describe it; ``migrations/versions/`` applies it. A test asserts the
two never diverge.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from cros.core.domain.enums import (
    AccountHealth,
    AssetState,
    CampaignState,
    ClipState,
    ConfidenceLevel,
    ContentType,
    CostCategory,
    CredentialState,
    EvidenceSource,
    PayoutState,
    PostState,
    PostVisibility,
    PublishMode,
    Remedy,
    SaturationLevel,
    ScoreVerdict,
    SubmissionState,
    Verdict,
)
from cros.core.scoring.models import RulesetKind, RulesetState
from cros.infrastructure.postgres.base import (
    Base,
    created_at_column,
    enum_check,
    pk_column,
    timestamp_column,
    updated_at_column,
)

#: Monetary columns. 18 digits with 6 decimals: sub-cent provider costs stay
#: exact and no realistic payout overflows.
MONEY = Numeric(18, 6)


# =============================================================================
# Campaign intelligence
# =============================================================================


class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[uuid.UUID] = pk_column()
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    external_id: Mapped[str] = mapped_column(String(256), nullable=False)
    url: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    advertiser: Mapped[str | None] = mapped_column(String(256))

    #: The brief exactly as received. Never rewritten - every downstream
    #: decision is only reproducible while the original input survives.
    raw_brief: Mapped[str] = mapped_column(Text, nullable=False)
    #: SHA-256 of the whitespace-normalised brief. Drives dedup (V7 #8).
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    state_reason: Mapped[str | None] = mapped_column(Text)
    state_changed_at: Mapped[datetime | None] = timestamp_column()
    #: What a human would have to change for this campaign to move, when the
    #: gate that parked it knew (SPEC 17). ``state_reason`` says it in prose;
    #: this says it in one queryable value, which is what lets the control
    #: plane offer the RE-EVALUATE button to the campaigns it means something
    #: for and to no others. Written by ``TransitionService`` on every
    #: transition, so it cannot outlive the state it explains.
    review_remedy: Mapped[str | None] = mapped_column(String(32))

    discovered_at: Mapped[datetime] = mapped_column(nullable=False)
    starts_at: Mapped[datetime | None] = timestamp_column()
    ends_at: Mapped[datetime | None] = timestamp_column()

    extra: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    #: Who makes this campaign's videos, when that is a friend's PC rather than
    #: this one (2026-11-27). Null is the operator's own machine, as before.
    maker_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_campaigns_source_external_id"),
        # Dedup is a hard database guarantee, not a best-effort check in code:
        # two workers discovering the same brief concurrently cannot both win.
        UniqueConstraint("content_hash", name="uq_campaigns_content_hash"),
        enum_check("state", CampaignState),
        # NULL passes: a campaign that is not waiting on anything nameable has
        # no remedy, and CHECK only fails on FALSE.
        enum_check("review_remedy", Remedy),
        Index("ix_campaigns_state_created_at", "state", "created_at"),
    )


class CampaignRules(Base):
    """A parsed ``RulesSpec`` snapshot.

    Versioned rather than updated in place: when the parser or the model
    changes, the new interpretation is a new row. A decision taken last month
    must remain explainable against the spec it was actually taken on.
    """

    __tablename__ = "campaign_rules"

    id: Mapped[uuid.UUID] = pk_column()
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    rules_spec: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    parser_version: Mapped[str] = mapped_column(String(32), nullable=False)
    model_id: Mapped[str | None] = mapped_column(String(128))
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    #: V7 #3: evidence that the advertiser grants usage rights. NULL means no
    #: evidence, which blocks TYPE A / TYPE D at the LegalGate.
    rights_grant: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    #: What the LegalGate cleared against *this* spec, as ``ContentType``
    #: values. NULL means the gate has not run on it and readers fall back to
    #: the brief's own list; ``[]`` means the gate ran and cleared nothing,
    #: which is a refusal rather than an absence of one. Written by
    #: ``legal_review_campaign``; read by scoring and by the risk gate.
    cleared_content_types: Mapped[list[str] | None] = mapped_column(JSONB)

    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (
        UniqueConstraint(
            "campaign_id",
            "parser_version",
            "content_hash",
            name="uq_campaign_rules_campaign_parser_hash",
        ),
        Index("ix_campaign_rules_campaign_id", "campaign_id"),
    )


class CampaignMarket(Base):
    """What a campaign's own listing page said, at one moment.

    The facts a brief never carries: how much of the pool is spent, how many
    creators submitted, what the best of them earned, and what fraction of
    submissions is approved. They decide profitability more than the rate does.

    Snapshots, never updated in place, for the reason ``metrics`` are: a pool
    that was 14% spent last week and 90% spent today is a fact about the
    campaign, and a mutable row would erase it.
    """

    __tablename__ = "campaign_market"

    id: Mapped[uuid.UUID] = pk_column()
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    observed_at: Mapped[datetime] = mapped_column(nullable=False)
    evidence_source: Mapped[str] = mapped_column(String(32), nullable=False)

    #: A fraction between 0 and 1. The page shows 14%; this holds 0.1400.
    approval_rate: Mapped[Decimal | None] = mapped_column(Numeric(6, 4))
    pool_total: Mapped[Decimal | None] = mapped_column(MONEY)
    pool_spent: Mapped[Decimal | None] = mapped_column(MONEY)
    currency: Mapped[str | None] = mapped_column(String(3))

    submissions: Mapped[int | None] = mapped_column(BigInteger)
    #: Views on the best submission the page shows - the most informative
    #: number on it, and one no brief states.
    top_submission_views: Mapped[int | None] = mapped_column(BigInteger)
    total_views: Mapped[int | None] = mapped_column(BigInteger)
    #: The payout floor the page states. Routinely absent from the brief, and
    #: the number the field's best attempt has to be measured against.
    minimum_views: Mapped[int | None] = mapped_column(BigInteger)
    note: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (
        Index("ix_campaign_market_campaign_observed", "campaign_id", "observed_at"),
        CheckConstraint(
            "minimum_views IS NULL OR minimum_views >= 0",
            name="ck_campaign_market_minimum_views_not_negative",
        ),
        CheckConstraint(
            "approval_rate IS NULL OR (approval_rate >= 0 AND approval_rate <= 1)",
            name="ck_campaign_market_approval_rate_is_a_fraction",
        ),
        CheckConstraint(
            "(submissions IS NULL OR submissions >= 0) AND "
            "(top_submission_views IS NULL OR top_submission_views >= 0) AND "
            "(total_views IS NULL OR total_views >= 0)",
            name="ck_campaign_market_counts_not_negative",
        ),
        CheckConstraint(
            "(pool_total IS NULL AND pool_spent IS NULL) OR currency IS NOT NULL",
            name="ck_campaign_market_money_has_currency",
        ),
    )


class EthicalReview(Base):
    """One recorded verdict of the EthicalGate (SPEC 5).

    The prompt, the raw response, the model id and the policy version are all
    kept. When the policy changes, this table is what makes a targeted
    re-review possible instead of a blind re-run of everything.
    """

    __tablename__ = "ethical_reviews"

    id: Mapped[uuid.UUID] = pk_column()
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    #: SHA-256 of the brief this verdict actually judged. Denormalised from
    #: ``campaigns.content_hash`` on purpose: if the brief is later updated, a
    #: past verdict must stay attached to the text it was reached on, and the
    #: cache must miss rather than return a verdict about different words.
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    verdict: Mapped[str] = mapped_column(String(32), nullable=False)
    #: Name of the deterministic rule that fired, if any. A deterministic
    #: REJECT is never overridden by the model layer.
    deterministic_rule: Mapped[str | None] = mapped_column(String(128))
    categories: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    reasoning: Mapped[str | None] = mapped_column(Text)

    llm_model: Mapped[str | None] = mapped_column(String(128))
    llm_prompt: Mapped[str | None] = mapped_column(Text)
    llm_response: Mapped[str | None] = mapped_column(Text)

    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (
        enum_check("verdict", Verdict),
        Index("ix_ethical_reviews_campaign_id", "campaign_id"),
        # The cache lookup. Not unique: a policy can legitimately be re-run
        # against the same brief (a retry after a provider outage), and losing
        # the earlier attempt would erase evidence. ``find`` takes the latest.
        Index(
            "ix_ethical_reviews_cache",
            "campaign_id",
            "content_hash",
            "policy_version",
        ),
    )


class GateClearance(Base):
    """One finding a human looked at and released (SPEC 5.3).

    The gap it closes: the denylist is a pattern list, so it fires on the word
    and not on the sentence. A brief that says *"do not use #crypto"* tripped
    ``crypto_assets`` and parked for a human - who could then re-run the gates
    (same patterns, same brief, parks again), re-parse (same text, parks
    again), or discard a good campaign. There was no way to say *"I looked, it
    is fine"*, and this is the row that says it.

    **Scoped three ways, and every one of them matters.**

    * ``content_hash`` - a clearance is about the words that were read. Edit
      the brief and it stops applying, because nobody looked at the new ones.
    * ``policy_version`` - it carries a digest of the policy file, so
      tightening a category invalidates the releases taken under the looser
      one. Nobody has to remember to revoke anything.
    * ``categories`` - the finding, not the campaign. A campaign released for
      ``crypto_assets`` that later trips ``gambling`` parks again. Findings
      from different gates are namespaced: a bare id is a policy category,
      ``model_judgement`` is the model's own deferral, and ``risk:<code>`` is a
      risk factor. Only a few are releasable at all, and each gate decides
      which of its own.

    Append-only, like ``ethical_reviews`` and for the same reason: a release is
    evidence about what a person decided on a day, and deleting it would erase
    the trail rather than change the decision.

    A ``REJECT`` category is deliberately not releasable, and the gate refuses
    it rather than this table: what CROS will not promote at all is written in
    the policy file, and a per-campaign exception would make that file
    advisory. Changing it means editing the YAML and bumping the version -
    a decision with a diff, reviewable by someone who was not there.
    """

    __tablename__ = "gate_clearances"

    id: Mapped[uuid.UUID] = pk_column()
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    #: Denormalised from ``campaigns.content_hash`` for the reason
    #: ``ethical_reviews`` denormalises it: the release must stay attached to
    #: the text it was granted against.
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    #: ``{"cleared": ["crypto_assets", ...]}``. JSONB rather than text[]
    #: because it is what the rest of this schema stores lists in.
    categories: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    #: Why, in the operator's own words. Mandatory at every entry point: a
    #: release with no reason is the one thing this row must never be able to
    #: record, because six months later the reason is all there is.
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    #: "HUMAN:<telegram id>", same shape as ``events.actor``.
    cleared_by: Mapped[str] = mapped_column(String(128), nullable=False)
    cleared_at: Mapped[datetime] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (
        Index("ix_gate_clearances_campaign_id", "campaign_id"),
        Index(
            "ix_gate_clearances_lookup",
            "campaign_id",
            "content_hash",
            "policy_version",
        ),
    )


class CampaignScore(Base):
    """One economic assessment of one campaign (SPEC 18, SPEC 46).

    Append-only and versioned, following ``ethical_reviews`` rather than
    ``campaign_rules``: re-scoring under a new price table must not erase the
    score a past decision was taken under. ``policy_version`` and
    ``rules_content_hash`` together say exactly which cost model judged which
    brief.

    A table rather than the audit event alone because the recommendation list
    has to be *queried*, and ``events`` is append-only evidence protected by a
    trigger - building queries on it would make the evidence log load-bearing.

    **Almost every number here is nullable, and that is the design.** A NULL is
    "could not be derived from what the brief said", never zero: a campaign with
    no stated posting cap has ``capacity_posts`` NULL, while one whose budget is
    spent has it at 0, and those are different facts. ``cost_per_clip`` is
    nullable for the same reason - a production type with no recipe is
    unpriceable, and recording it as 0.00 would make it look free.
    """

    __tablename__ = "campaign_scores"

    id: Mapped[uuid.UUID] = pk_column()
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    #: SHA-256 of the brief that was scored, denormalised from
    #: ``campaign_rules.content_hash`` for the same reason ``ethical_reviews``
    #: denormalises it: a past score must stay attached to the spec it judged.
    rules_content_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    content_type: Mapped[str] = mapped_column(String(32), nullable=False)
    verdict: Mapped[str] = mapped_column(String(32), nullable=False)
    payout_model: Mapped[str] = mapped_column(String(32), nullable=False)

    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    cost_per_clip: Mapped[Decimal | None] = mapped_column(MONEY)
    revenue_per_unit: Mapped[Decimal | None] = mapped_column(MONEY)
    margin_per_unit: Mapped[Decimal | None] = mapped_column(MONEY)
    #: BigInteger because a break-even count is unbounded by construction: a
    #: tiny rate against a real cost produces an arbitrarily large number, and
    #: overflowing it would turn "implausible reach" into a crash.
    break_even_views: Mapped[int | None] = mapped_column(BigInteger)
    brief_minimum_views: Mapped[int | None] = mapped_column(BigInteger)
    capacity_posts: Mapped[int | None] = mapped_column(Integer)

    saturation: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[str] = mapped_column(String(16), nullable=False)
    observation_count: Mapped[int] = mapped_column(Integer, nullable=False)
    #: NULL until M6/M7 produce observations. The payload spells it "UNKNOWN"
    #: rather than omitting it, and this column is the same statement.
    expected_value: Mapped[Decimal | None] = mapped_column(MONEY)

    #: The factor list from the score's payload, verbatim. A JSON array rather
    #: than an object because the order is meaningful - it is the order the
    #: engine reached its conclusions in, which is how the explanation reads.
    factors: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    scored_at: Mapped[datetime] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (
        enum_check("content_type", ContentType),
        enum_check("verdict", ScoreVerdict),
        enum_check("saturation", SaturationLevel),
        enum_check("confidence", ConfidenceLevel),
        # "The current score for this campaign": ORDER BY scored_at DESC LIMIT 1.
        Index("ix_campaign_scores_campaign_scored_at", "campaign_id", text("scored_at DESC")),
        # The ranked list the CLI and M5's queue both read.
        Index("ix_campaign_scores_verdict_scored_at", "verdict", "scored_at"),
    )


class CampaignExternalRuleset(Base):
    """One document, folder or conversation a campaign says governs it.

    **Why this is a table at all, when the detector is pure.**
    ``external_rules.detector`` re-derives every row of this table from the
    brief on every read, for free, and that is exactly why the scoring layer
    shipped on 2026-10-03 without persistence. What it cannot re-derive is
    anything *acquired*: that a fetcher opened the Google Doc, failed on it, or
    read constraints out of it. ``REFERENCED`` is a conclusion about the brief
    and survives a restart because the brief does; ``PARSED`` is work somebody
    paid for and does not.

    So the division of labour is fixed and it is the opposite of the usual one:
    **the detector is authoritative about which rulesets exist, and this table
    is authoritative about how far each one has got.** The board merges them on
    read (``external_rules.merge``), the detector's side never being read off a
    row and this side never being recomputed.

    Mutable per ``(campaign_id, source_id)``, unlike ``campaign_scores`` beside
    it, and the difference is real rather than stylistic. A score is a judgement
    taken on a day and re-scoring must not erase what a past decision was taken
    under. This is a *lifecycle* - one document walking REFERENCED -> FETCHED ->
    PARSED - and an append-only version of it would make "has this been read"
    a query over history rather than a fact. The history that matters is in
    ``events``, where every fetch already writes.

    **Two rules this table may not break**, both of them the same rule the
    detector states for itself - *absence is never permission*:

    1. **A re-detect never regresses a state.** The detector only ever produces
       ``REFERENCED`` or ``UNSUPPORTED``; writing that over a ``PARSED`` row
       would silently un-read a document whose contents are already load-bearing
       in a score.
    2. **A row is never deleted because the detector stopped seeing it.** A
       re-fetch rewrites ``raw_brief``, and a brief that no longer names its
       Google Doc has not stopped being governed by it. Deleting the row would
       take COVERAGE from 0 to 100 - "we know the corpus and it is empty" -
       which is the one conclusion this subsystem may never reach by accident.
       ``last_seen_at`` records that the detector no longer finds it; a person
       decides what that means.
    """

    __tablename__ = "campaign_external_rulesets"

    id: Mapped[uuid.UUID] = pk_column()
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    #: ``detector._source_id`` - a digest of the campaign and the evidence that
    #: produced the row, so two detections over an unchanged brief agree. It is
    #: the join key between a derived ruleset and its acquired state, which is
    #: why it is unique per campaign rather than merely indexed: two rows for
    #: one document would mean two answers to "has it been read".
    source_id: Mapped[str] = mapped_column(String(32), nullable=False)
    #: The block's own words, or the material link's label. Hostile input - it
    #: came off somebody else's page - and ``Text`` rather than a bounded string
    #: because the unrecognised-block fallback uses 80 characters of the brief.
    label: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    #: Whether the brief presents this as governing rather than as a nicety.
    #: A mandatory ruleset that is not ``PARSED`` is what makes COVERAGE zero,
    #: so this column is the one that decides whether a campaign is approvable.
    mandatory: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    #: Which detector rule produced the row. A conservative detector earns its
    #: keep only if a false positive can be traced to the rule that caused it.
    detected_by: Mapped[str] = mapped_column(String(64), nullable=False)
    url: Mapped[str | None] = mapped_column(Text)
    host: Mapped[str | None] = mapped_column(String(253))
    #: The constraints the document imposes, as a ``RulesSpec`` payload, once
    #: something has read it. **NULL until then, and never ``{}``**: "we read it
    #: and it said nothing" and "nobody has read it" are different facts and
    #: only the first one can raise COVERAGE. Same rule as every nullable number
    #: on ``campaign_scores``.
    spec_delta: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: Why a ``FETCHED`` attempt did not become ``PARSED``, or why it is
    #: ``UNREACHABLE``. Text, not a code: the useful version of this is the
    #: provider's own sentence, which an operator reads and acts on.
    last_error: Mapped[str | None] = mapped_column(Text)
    #: The document as text, once something has fetched it. **Having the bytes is
    #: not having read them** - this is why ``FETCHED`` is a state of its own and
    #: why it is outside ``COVERING_STATES``. A fetch costs one request; turning
    #: the text into constraints costs a model call, and keeping them apart is
    #: what lets the cheap half be measured over 194 documents before the
    #: expensive half is paid for even once.
    fetched_text: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime | None] = timestamp_column()
    #: SHA-256 of ``fetched_text``. A re-fetch that changes nothing should be
    #: visible as such rather than looking like new evidence - the same reason
    #: ``campaigns`` carries a ``content_hash``.
    fetch_sha256: Mapped[str | None] = mapped_column(String(64))
    #: When the detector first saw it, and when it last did. The second is not
    #: ``updated_at``: a detection pass that changes nothing still proves the
    #: brief still names the document, and that is the fact rule 2 above needs.
    first_seen_at: Mapped[datetime] = mapped_column(nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(nullable=False)
    #: When ``state`` last moved. The answer to "how long has this been
    #: REFERENCED", which is the backlog the external-document reader exists to
    #: clear.
    state_changed_at: Mapped[datetime] = mapped_column(nullable=False)

    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        enum_check("kind", RulesetKind),
        enum_check("state", RulesetState),
        UniqueConstraint(
            "campaign_id",
            "source_id",
            name="uq_campaign_external_rulesets_campaign_id_source_id",
        ),
        # "Every ruleset of these sixty campaigns", which is how the board reads
        # a page: one query for the overlay, not one per card.
        Index("ix_campaign_external_rulesets_campaign_id", "campaign_id"),
        # "What is still unread", the reader's own work queue.
        Index("ix_campaign_external_rulesets_state_kind", "state", "kind"),
    )


# =============================================================================
# Content
# =============================================================================


class Asset(Base):
    __tablename__ = "assets"

    id: Mapped[uuid.UUID] = pk_column()
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="SET NULL")
    )
    source_url: Mapped[str | None] = mapped_column(Text)
    storage_key: Mapped[str | None] = mapped_column(Text)
    media_type: Mapped[str] = mapped_column(String(64), nullable=False)
    #: SHA-256 of the file. Unique, so the same source video ingested twice is
    #: stored and transcribed once.
    checksum_sha256: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    duration_s: Mapped[float | None] = mapped_column(Float)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    #: The footage already has its words in the picture, so a template's own
    #: captions are left off rather than burned over them. Not detectable from
    #: a container - burned subtitles are pixels - so a person records it.
    carries_subtitles: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )

    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    state_reason: Mapped[str | None] = mapped_column(Text)
    state_changed_at: Mapped[datetime | None] = timestamp_column()
    extra: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        UniqueConstraint("checksum_sha256", name="uq_assets_checksum_sha256"),
        enum_check("state", AssetState),
    )


class Transcript(Base):
    __tablename__ = "transcripts"

    id: Mapped[uuid.UUID] = pk_column()
    asset_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("assets.id", ondelete="CASCADE"), nullable=False
    )
    language: Mapped[str] = mapped_column(String(16), nullable=False)
    language_confidence: Mapped[float | None] = mapped_column(Float)
    #: List of {start_s, end_s, text, confidence}. JSONB so a segment can be
    #: queried without a join table nobody would ever write to individually.
    #: Typed as a list rather than a mapping - the column always held one, and
    #: the annotation said otherwise until M3 came to write to it.
    segments: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    full_text: Mapped[str] = mapped_column(Text, nullable=False)
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (UniqueConstraint("asset_id", "model_id", name="uq_transcripts_asset_model"),)


class Moment(Base):
    """A candidate span worth clipping."""

    __tablename__ = "moments"

    id: Mapped[uuid.UUID] = pk_column()
    asset_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("assets.id", ondelete="CASCADE"), nullable=False
    )
    transcript_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("transcripts.id", ondelete="SET NULL")
    )
    start_s: Mapped[float] = mapped_column(Float, nullable=False)
    end_s: Mapped[float] = mapped_column(Float, nullable=False)
    score: Mapped[float | None] = mapped_column(Float)
    reason: Mapped[str | None] = mapped_column(Text)
    transcript_excerpt: Mapped[str | None] = mapped_column(Text)
    detector_version: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (
        CheckConstraint(text("end_s > start_s"), name="ck_moments_span_positive"),
        CheckConstraint(text("start_s >= 0"), name="ck_moments_start_non_negative"),
        Index("ix_moments_asset_id_score", "asset_id", "score"),
    )


class Template(Base):
    __tablename__ = "templates"

    id: Mapped[uuid.UUID] = pk_column()
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    content_type: Mapped[str] = mapped_column(String(32), nullable=False)
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (
        UniqueConstraint("name", "version", name="uq_templates_name_version"),
        enum_check("content_type", ContentType),
    )


class Clip(Base):
    __tablename__ = "clips"

    id: Mapped[uuid.UUID] = pk_column()
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="SET NULL"), index=True
    )
    asset_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("assets.id", ondelete="SET NULL")
    )
    moment_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("moments.id", ondelete="SET NULL")
    )
    template_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("templates.id", ondelete="SET NULL")
    )
    #: Set when this clip was produced by "regenerate variant". The rejected
    #: parent stays terminal; the variant is a new entity (SPEC 25).
    parent_clip_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("clips.id", ondelete="SET NULL")
    )

    content_type: Mapped[str] = mapped_column(String(32), nullable=False)
    storage_key: Mapped[str | None] = mapped_column(Text)
    checksum_sha256: Mapped[str | None] = mapped_column(String(64))
    duration_s: Mapped[float | None] = mapped_column(Float)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)

    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    state_reason: Mapped[str | None] = mapped_column(Text)
    state_changed_at: Mapped[datetime | None] = timestamp_column()
    qc_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: The whole planning result - the executed plan, the policy it was planned
    #: under, and every adjustment and disclosure behind it. On the row rather
    #: than only in the audit event, because those are conclusions the system
    #: needs to query (M1's ``cleared_types`` was the counter-example, until it
    #: became ``campaign_rules.cleared_content_types``).
    render_plan: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: A plan means whatever the renderer that executed it does with it, so two
    #: clips from one plan under different renderers are not the same clip.
    renderer_version: Mapped[str | None] = mapped_column(String(32))
    #: The pieces an *edited* clip is cut from, in the order they play: each
    #: entry is ``{moment_id, start_s, end_s}``. NULL is an ordinary trim, fully
    #: described by ``moment_id``, which for an edit points at the first piece
    #: so de-duplication, QC and the audit trail all go on working unchanged.
    #:
    #: The span is stored rather than only the moment id because they are not
    #: the same length: a moment is 20-60s because the detector looks for a
    #: self-contained passage, and a piece of an edit is a few seconds because
    #: several have to fit in one post.
    assembled_from: Mapped[list[dict[str, str]] | None] = mapped_column(JSONB)
    #: The line burned over the opening seconds, in the words of whoever chose
    #: the cuts. On the clip and not on the template because a fixed hook is the
    #: same promise on every clip, and not on the plan because the plan is
    #: written at render time and this is decided when the edit is.
    #:
    #: NULL is a clip nobody wrote one for - every clip cut before hook cards
    #: existed, and every clip planned from a detected moment rather than an
    #: edit. A template that burns a card discloses that it went without.
    hook_card: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        enum_check("state", ClipState),
        enum_check("content_type", ContentType),
        Index("ix_clips_state_created_at", "state", "created_at"),
    )


# =============================================================================
# Distribution
# =============================================================================


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[uuid.UUID] = pk_column()
    platform: Mapped[str] = mapped_column(String(64), nullable=False)
    handle: Mapped[str] = mapped_column(String(256), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(256))
    display_name: Mapped[str | None] = mapped_column(String(256))

    #: Defaults to UNKNOWN, which blocks allocation. An account CROS knows
    #: nothing about is not a healthy account (SPEC 49).
    health: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text(f"'{AccountHealth.UNKNOWN.value}'")
    )
    health_reason: Mapped[str | None] = mapped_column(Text)
    health_changed_at: Mapped[datetime | None] = timestamp_column()

    followers: Mapped[int | None] = mapped_column(BigInteger)
    #: Every niche this channel posts in, because a clipper's channel is
    #: routinely several. NULL means nobody has established what it posts - the
    #: state a newly linked account is in, and why the gate says "not
    #: established" rather than "does not match". ``[]`` means the operator was
    #: asked and answered "none", which is a refusal rather than an absence.
    niches: Mapped[list[str] | None] = mapped_column(JSONB)
    primary_country: Mapped[str | None] = mapped_column(String(2))
    primary_language: Mapped[str | None] = mapped_column(String(16))
    platform_created_at: Mapped[datetime | None] = timestamp_column()

    #: Operator-set ceiling, enforced together with rate_limit_state.
    max_posts_per_day: Mapped[int | None] = mapped_column(Integer)

    extra: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        UniqueConstraint("platform", "handle", name="uq_accounts_platform_handle"),
        enum_check("health", AccountHealth),
    )


class AccountCredential(Base):
    """Encrypted platform credentials (V7 correction #4).

    The payload is Fernet-encrypted application-side with a key that lives only
    in the environment, so a database dump - a backup file, a restored copy on
    a laptop - does not hand over live account access.
    """

    __tablename__ = "account_credentials"

    id: Mapped[uuid.UUID] = pk_column()
    account_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    encrypted_payload: Mapped[bytes] = mapped_column(nullable=False)
    key_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text(f"'{CredentialState.UNKNOWN.value}'")
    )
    expires_at: Mapped[datetime | None] = timestamp_column(index=True)
    refreshed_at: Mapped[datetime | None] = timestamp_column()
    scopes: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        UniqueConstraint("account_id", "provider", name="uq_account_credentials_account_provider"),
        enum_check("state", CredentialState),
    )


class RateLimitState(Base):
    """Publication counters per account per window (V7 correction #5).

    Lives in Postgres, not Redis: a rate limit that resets because a cache was
    evicted is exactly the failure that gets an account flagged.
    """

    __tablename__ = "rate_limit_state"

    id: Mapped[uuid.UUID] = pk_column()
    account_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    window_start: Mapped[datetime] = mapped_column(nullable=False)
    window_end: Mapped[datetime] = mapped_column(nullable=False)
    published_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    limit_value: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        UniqueConstraint("account_id", "window_start", name="uq_rate_limit_account_window"),
        CheckConstraint(text("published_count >= 0"), name="ck_rate_limit_count_non_negative"),
        CheckConstraint(text("window_end > window_start"), name="ck_rate_limit_window_positive"),
    )


class Post(Base):
    """One publication of one clip on one account."""

    __tablename__ = "posts"

    id: Mapped[uuid.UUID] = pk_column()
    clip_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("clips.id", ondelete="RESTRICT"), nullable=False
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False
    )
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="SET NULL"), index=True
    )
    platform: Mapped[str] = mapped_column(String(64), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)

    external_post_id: Mapped[str | None] = mapped_column(String(256))
    url: Mapped[str | None] = mapped_column(Text)
    caption: Mapped[str | None] = mapped_column(Text)
    #: Proposed from the clip's own transcript and filtered against the brief.
    #: **NULL is not []**: NULL means nothing ever proposed tags for this post,
    #: `[]` means a model looked and found nothing usable. Treating them alike
    #: re-bills a model call for every re-read of the same package.
    suggested_tags: Mapped[list[str] | None] = mapped_column(JSONB)

    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    state_reason: Mapped[str | None] = mapped_column(Text)
    state_changed_at: Mapped[datetime | None] = timestamp_column()
    published_at: Mapped[datetime | None] = timestamp_column(index=True)

    #: Derived from (clip, account, platform). The unique constraint is what
    #: actually prevents a double publication under retry (SPEC 15).
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)

    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_posts_idempotency_key"),
        UniqueConstraint("platform", "external_post_id", name="uq_posts_platform_external_post_id"),
        enum_check("state", PostState),
        enum_check("mode", PublishMode),
    )


# =============================================================================
# Measurement
# =============================================================================


class Metric(Base):
    """An immutable, timestamped observation (V7 correction #6).

    Append-only by design. Reconciliation compares observed / credited /
    submitted / paid over time; overwriting a "current value" would destroy the
    very history that comparison needs.
    """

    __tablename__ = "metrics"

    id: Mapped[uuid.UUID] = pk_column()
    post_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("posts.id", ondelete="CASCADE"), nullable=False
    )
    observed_at: Mapped[datetime] = mapped_column(nullable=False)
    evidence_source: Mapped[str] = mapped_column(String(32), nullable=False)

    #: NULL means "not reported by this source", which is different from 0.
    views: Mapped[int | None] = mapped_column(BigInteger)
    likes: Mapped[int | None] = mapped_column(BigInteger)
    comments: Mapped[int | None] = mapped_column(BigInteger)
    shares: Mapped[int | None] = mapped_column(BigInteger)
    saves: Mapped[int | None] = mapped_column(BigInteger)
    credited_views: Mapped[int | None] = mapped_column(BigInteger)

    #: What the platform said the audience was when this was read. NULL means
    #: the source does not report it, which is not the same as "public": every
    #: observation taken before this column existed is NULL, and none of them
    #: is evidence that anybody could reach the post.
    visibility: Mapped[str | None] = mapped_column(String(16))

    raw: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (
        enum_check("evidence_source", EvidenceSource),
        enum_check("visibility", PostVisibility),
        Index("ix_metrics_post_id_observed_at", "post_id", "observed_at"),
    )


class Submission(Base):
    __tablename__ = "submissions"

    id: Mapped[uuid.UUID] = pk_column()
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    post_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("posts.id", ondelete="CASCADE"), nullable=False
    )
    external_id: Mapped[str | None] = mapped_column(String(256))
    submitted_views: Mapped[int | None] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    state_reason: Mapped[str | None] = mapped_column(Text)
    state_changed_at: Mapped[datetime | None] = timestamp_column()
    submitted_at: Mapped[datetime | None] = timestamp_column()
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_submissions_idempotency_key"),
        enum_check("state", SubmissionState),
    )


class Payout(Base):
    __tablename__ = "payouts"

    id: Mapped[uuid.UUID] = pk_column()
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False
    )
    submission_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("submissions.id", ondelete="SET NULL")
    )
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default=text("'USD'"))
    expected_amount: Mapped[Decimal | None] = mapped_column(MONEY)
    external_id: Mapped[str | None] = mapped_column(String(256))
    evidence_source: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    #: Written by ``TransitionService`` like every other transitionable entity.
    #: On these two tables the reason carries more than usual: it is what a
    #: counterparty said, and a bare REJECTED is a dispute nobody can argue.
    state_reason: Mapped[str | None] = mapped_column(Text)
    state_changed_at: Mapped[datetime | None] = timestamp_column()
    received_at: Mapped[datetime | None] = timestamp_column()
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_payouts_idempotency_key"),
        enum_check("state", PayoutState),
        enum_check("evidence_source", EvidenceSource),
    )


class Cost(Base):
    """One unit of spend, attributable to what caused it (SPEC 34).

    ``amount_estimated`` vs ``amount_actual`` (V7 correction #7): the first is
    what the price table predicted before the call, the second is what the
    provider reported after. Their difference is the only honest input the
    Learning Engine has for cost calibration.
    """

    __tablename__ = "costs"

    id: Mapped[uuid.UUID] = pk_column()
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False, index=True)

    amount_estimated: Mapped[Decimal | None] = mapped_column(MONEY)
    amount_actual: Mapped[Decimal | None] = mapped_column(MONEY)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default=text("'USD'"))
    units: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )

    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("campaigns.id", ondelete="SET NULL"), index=True
    )
    asset_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("assets.id", ondelete="SET NULL")
    )
    clip_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("clips.id", ondelete="SET NULL")
    )
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("accounts.id", ondelete="SET NULL")
    )
    post_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("posts.id", ondelete="SET NULL")
    )

    provider_request_id: Mapped[str | None] = mapped_column(String(256))
    correlation_id: Mapped[str | None] = mapped_column(String(64), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    incurred_at: Mapped[datetime] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_costs_idempotency_key"),
        enum_check("category", CostCategory),
        # A cost with no amount at all is a bookkeeping hole.
        CheckConstraint(
            text("amount_estimated IS NOT NULL OR amount_actual IS NOT NULL"),
            name="ck_costs_has_amount",
        ),
        # An unattributable cost cannot be divided by anything, so profit per
        # campaign, per clip and per hour all silently drift.
        CheckConstraint(
            text(
                "campaign_id IS NOT NULL OR asset_id IS NOT NULL OR clip_id IS NOT NULL "
                "OR account_id IS NOT NULL OR post_id IS NOT NULL"
            ),
            name="ck_costs_has_attribution",
        ),
    )


# =============================================================================
# Audit, control plane, system
# =============================================================================


class Event(Base):
    """Append-only audit log (SPEC 13).

    Immutability is enforced by a database trigger created in the migration,
    not by application convention. Convention is what a future maintainer
    overrides at 3am; a trigger is what refuses them.
    """

    __tablename__ = "events"

    id: Mapped[uuid.UUID] = pk_column()
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True), index=True)
    #: "HUMAN:khalil", "SYSTEM:discovery", "LLM:<model-id>"
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    correlation_id: Mapped[str | None] = mapped_column(String(64), index=True)
    policy_version: Mapped[str | None] = mapped_column(String(32))
    #: {"input": ..., "decision": ..., "output": ...} (SPEC 13)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    occurred_at: Mapped[datetime] = mapped_column(nullable=False, index=True)
    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (
        Index("ix_events_entity_type_entity_id", "entity_type", "entity_id"),
        Index("ix_events_event_type_occurred_at", "event_type", "occurred_at"),
    )


class TelegramAction(Base):
    """A one-shot control-plane token (SPEC 4, SPEC 15).

    Telegram ``callback_data`` is unsigned, replayable and capped at 64 bytes,
    so it carries only this row's id. Everything that matters - which entity,
    which action, which state the entity must still be in - lives here, where
    it can be checked and consumed atomically.

    ``consumed_at`` is set with ``UPDATE ... WHERE consumed_at IS NULL``. Zero
    rows updated means the button was already pressed, which answers
    double-click, replay and stale-scrollback with one mechanism.
    """

    __tablename__ = "telegram_actions"

    id: Mapped[uuid.UUID] = pk_column()
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    #: The state the entity must still be in for this action to be valid.
    expected_state: Mapped[str] = mapped_column(String(32), nullable=False)

    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    message_id: Mapped[int | None] = mapped_column(BigInteger)

    issued_to_user_id: Mapped[int | None] = mapped_column(BigInteger)
    expires_at: Mapped[datetime] = mapped_column(nullable=False, index=True)
    consumed_at: Mapped[datetime | None] = timestamp_column()
    consumed_by_user_id: Mapped[int | None] = mapped_column(BigInteger)

    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = created_at_column()

    __table_args__ = (Index("ix_telegram_actions_entity", "entity_type", "entity_id", "action"),)


class SystemFlag(Base):
    """Durable system-wide switches - the kill switch above all (SPEC 31).

    In Postgres rather than Redis so it survives an eviction, a restart and a
    broker wipe (SPEC 32).
    """

    __tablename__ = "system_flags"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str | None] = mapped_column(String(128))
    updated_at: Mapped[datetime] = updated_at_column()


class User(Base):
    """A person who may sign in to the dashboard.

    Added 2026-10-22, when the dashboard was meant for the internet and for the
    operator's friends rather than for one person on loopback. ``admin`` is the
    operator: everything, as before. ``member`` is a friend: they see the pages
    and change nothing, until assignment gives members something of their own
    to act on.

    ``session_epoch`` is how every login of a person is ended at once - a
    password reset or a disable bumps it, and every cookie signed with the old
    value stops working. ``email`` is stored lower-cased; that is the identity.
    """

    __tablename__ = "users"
    __table_args__ = (CheckConstraint("role IN ('admin', 'member', 'maker')", name="role"),)

    id: Mapped[uuid.UUID] = pk_column()
    email: Mapped[str] = mapped_column(String(254), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(String(80), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    session_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    disabled_at: Mapped[datetime | None] = timestamp_column()
    last_login_at: Mapped[datetime | None] = timestamp_column()
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class Agent(Base):
    """A friend's PC that makes the videos of the campaigns its owner makes.

    The key is shown once when it is made and only its SHA-256 is kept. A
    revoked agent keeps its row, so the calls it answered still say who
    answered them.
    """

    __tablename__ = "agents"

    id: Mapped[uuid.UUID] = pk_column()
    user_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    key_sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    capabilities: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    last_seen_at: Mapped[datetime | None] = timestamp_column()
    revoked_at: Mapped[datetime | None] = timestamp_column()
    created_at: Mapped[datetime] = created_at_column()


class AgentCall(Base):
    """One port call a worker handed to an agent, and its answer.

    ``queued`` until the agent takes it, ``claimed`` while it works, then
    ``done`` with a result or ``failed`` with the sentence why. ``lease_s`` is
    how long a claimed call may stay unanswered before the waiting worker
    treats the PC as gone.
    """

    __tablename__ = "agent_calls"
    __table_args__ = (
        CheckConstraint("state IN ('queued', 'claimed', 'done', 'failed')", name="state"),
        Index("ix_agent_calls_agent_state_created", "agent_id", "state", "created_at"),
    )

    id: Mapped[uuid.UUID] = pk_column()
    agent_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    request: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    lease_s: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = created_at_column()
    claimed_at: Mapped[datetime | None] = timestamp_column()
    finished_at: Mapped[datetime | None] = timestamp_column()


class IdempotencyRecord(Base):
    """Generic operation-level dedup (SPEC 15).

    Used for operations that have no natural table of their own to hang a
    unique constraint on. The stored ``result`` lets a retry return the
    original outcome rather than re-running the side effect.
    """

    __tablename__ = "idempotency_records"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    operation: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity_type: Mapped[str | None] = mapped_column(String(32))
    entity_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True))
    result: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    correlation_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = created_at_column()


# =============================================================================
# Reading a platform automatically
# =============================================================================


class FetchGrantRow(Base):
    """One platform's written consent to be read by machine.

    A record of correspondence, not configuration. Everything in it was
    transcribed from a reply somebody received, and the reason it is a table
    rather than an environment variable is that the day it matters - a
    complaint, a suspended account, a letter - the question is *who agreed to
    what, when, and where can I read it*. An env var answers none of those.

    See ``cros.campaign.discovery.consent`` for what each column means and why
    the scope, the rate and the user-agent are constraints on **us**.
    """

    __tablename__ = "fetch_grants"

    id: Mapped[uuid.UUID] = pk_column()
    #: One grant per host, and the uniqueness is the point: two rows for one
    #: domain would mean two answers to "may we", and the code would take
    #: whichever the query happened to order first.
    domain: Mapped[str] = mapped_column(String(253), nullable=False, unique=True)
    granted_by: Mapped[str] = mapped_column(Text, nullable=False)
    granted_on: Mapped[date] = mapped_column(Date, nullable=False)
    #: Where the written consent can be read. Not verifiable by anything here,
    #: and required anyway: a grant nobody can produce evidence for is the
    #: situation this table exists to prevent.
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    #: Path prefixes, as a JSON array. A whole-site grant is ``["/"]`` and has
    #: to be written out, so that it is a thing somebody decided rather than a
    #: default nobody noticed.
    scope_prefixes: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    requests_per_minute: Mapped[int] = mapped_column(Integer, nullable=False)
    user_agent: Mapped[str] = mapped_column(Text, nullable=False)
    expires_on: Mapped[date | None] = mapped_column(Date)
    revoked_at: Mapped[datetime | None] = timestamp_column()
    revoked_reason: Mapped[str | None] = mapped_column(Text)
    #: Whether the consent supersedes the site's own ``robots.txt``. False
    #: unless somebody recorded otherwise: two instructions from one
    #: organisation disagreeing is a thing a person resolves, not the code.
    overrides_robots: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    notes: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class CrawlPlanRow(Base):
    """Which page CROS reads on a granted host, and which links it follows.

    Separate from :class:`FetchGrantRow` because they are different kinds of
    fact. The grant is what somebody at the platform agreed to and is evidence
    in a disagreement; this is what CROS chose to do with that permission, and
    changes whenever a menu moves. A plan whose domain has no live grant is
    simply never run - which is why a plan can be written before consent
    arrives, and does nothing until it does.
    """

    __tablename__ = "crawl_plans"

    id: Mapped[uuid.UUID] = pk_column()
    domain: Mapped[str] = mapped_column(String(253), nullable=False, index=True)
    listing_url: Mapped[str] = mapped_column(Text, nullable=False)
    #: A regular expression matched against a link's path. Without it a listing
    #: page's links to its own terms, its login and its blog would each be
    #: fetched, parsed and turned into a campaign nobody wants.
    campaign_path_pattern: Mapped[str] = mapped_column(Text, nullable=False)
    max_campaigns: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("25"))
    #: Off is the way a plan is retired. Deleting one would lose which listing
    #: a campaign on file came from.
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))

    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()

    __table_args__ = (UniqueConstraint("listing_url", name="uq_crawl_plans_listing_url"),)


#: Every model, in dependency order. Used by the schema-parity test.
ALL_MODELS = (
    Campaign,
    CampaignRules,
    EthicalReview,
    GateClearance,
    CampaignScore,
    CampaignExternalRuleset,
    Asset,
    Transcript,
    Moment,
    Template,
    Clip,
    Account,
    AccountCredential,
    RateLimitState,
    Post,
    Metric,
    Submission,
    Payout,
    Cost,
    Event,
    TelegramAction,
    SystemFlag,
    IdempotencyRecord,
    FetchGrantRow,
    CrawlPlanRow,
)
