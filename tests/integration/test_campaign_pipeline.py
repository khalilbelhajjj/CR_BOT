"""The campaign pipeline end to end (SPEC 5, 7, 16, 17, 18, 46).

Unit tests already prove each gate decides correctly. What only a real database
shows is that the gates *compose*: that a campaign walks the states in order,
that every step leaves an event explaining itself, that the caches actually
prevent the second payment, and that a rejected campaign stops.

The one property worth stating up front, because it is the reason the layers
are ordered the way they are: a campaign whose brief trips the deterministic
denylist reaches ``REJECTED_ETHICAL`` **without any model being called at all**.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from cros.cli import score as score_cli
from cros.core.domain.enums import (
    AccountHealth,
    CampaignState,
    ConfidenceLevel,
    ContentType,
    PublishMode,
    ScoreVerdict,
    Verdict,
)
from cros.core.domain.events import Actor, EventType
from cros.core.domain.rules_spec import (
    AudienceRequirements,
    ContentConstraints,
    PayoutModel,
    PayoutTerms,
    PayoutTier,
    PublicationRules,
    RulesSpec,
    TierBasis,
)
from cros.core.domain.state_machine import CAMPAIGN_MACHINE
from cros.core.economics.market import MarketSnapshot
from cros.core.errors import CrosError
from cros.core.policies import load_economic_policy
from cros.core.ports.brief_parser import ParseResult
from cros.core.risk import RiskContext, assess
from cros.infrastructure.fakes import FakeLLMClient
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.campaign_market import campaign_market_store
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import Account, Campaign, CampaignRules, Cost, Event
from cros.infrastructure.postgres.models import CampaignScore as CampaignScoreRow
from cros.infrastructure.postgres.models import EthicalReview as EthicalReviewRow
from cros.infrastructure.postgres.scores import score_store
from cros.infrastructure.postgres.transitions import transition_service
from cros.infrastructure.workers import campaign_tasks, guards, pipeline
from cros.infrastructure.workers.tasks import ingest_campaign

pytestmark = pytest.mark.integration

CLEAN_BRIEF = (
    "Create short vertical edits about our new running shoe. "
    "We pay $2 per 1000 views. Please include #ad in the caption."
)
BANNED_BRIEF = "Promote our AAA quality replica handbags. Great margins for creators."

#: What the scripted model returns for a parse. Quantified and fully parsed, so
#: the campaign proceeds rather than parking in REVIEW_REQUIRED.
PARSED_SPEC = RulesSpec(
    advertiser="Acme",
    summary="Short vertical edits of a running shoe.",
    payout=PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("2")),
)

APPROVING_VERDICT = {"verdict": "APPROVE", "reasoning": "Nothing in the policy is engaged."}

#: Boxer AI's terms: a rate that looks fine and a floor almost nobody reaches.
HIGH_FLOOR_SPEC = PARSED_SPEC.model_copy(
    update={
        "payout": PayoutTerms(
            model_type=PayoutModel.PER_THOUSAND_VIEWS,
            rate=Decimal("1"),
            minimum_views=30_000,
        )
    }
)

#: A brief that names one production type, so asking the legal gate about any
#: other one is refused and the clearance comes back empty.
RESTRICTED_SPEC = PARSED_SPEC.model_copy(
    update={"content": ContentConstraints(allowed_content_types=(ContentType.CREATIVE_CLIP,))}
)

#: A brief that permits two, so "what the brief allows" and "what rights
#: cleared" are different sets and it is visible which one was priced.
PERMISSIVE_SPEC = PARSED_SPEC.model_copy(
    update={
        "content": ContentConstraints(
            allowed_content_types=(ContentType.CREATIVE_CLIP, ContentType.CAMPAIGN_SPECIFIC)
        )
    }
)


# =============================================================================
# Wiring
# =============================================================================


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def wired(
    db_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Point ``session_scope`` at the test database and release the kill switch.

    The pipeline manages its own transactions, so it cannot run inside the
    rollback-per-test session other integration tests use. It commits for real
    and cleans up after itself.
    """
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)
    guards.set_kill_switch(PostgresKillSwitch(session_factory=factory))
    yield
    guards.set_kill_switch(None)
    campaign_tasks.reset_providers()


@pytest.fixture
def cleanup(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
    """Remove the campaigns a test created.

    Costs go first. ``costs.campaign_id`` is ``ON DELETE SET NULL`` while
    ``ck_costs_has_attribution`` requires at least one attribution, so deleting
    a campaign that spent money fails unless its costs go too.

    ``events`` rows stay: the table is append-only by trigger, which is the
    point of it.
    """
    created: list[uuid.UUID] = []
    yield created

    session = factory()
    try:
        if created:
            session.execute(delete(Cost).where(Cost.campaign_id.in_(created)))
            session.execute(delete(Campaign).where(Campaign.id.in_(created)))
        session.commit()
    finally:
        session.close()


@pytest.fixture
def healthy_account(factory: sessionmaker[Session]) -> Iterator[uuid.UUID]:
    session = factory()
    try:
        account = Account(
            platform="tiktok",
            handle=f"@pipeline-test-{uuid.uuid4().hex[:8]}",
            health=AccountHealth.HEALTHY.value,
            followers=50_000,
            niches=["fitness"],
            primary_country="FR",
            primary_language="fr",
            platform_created_at=datetime(2023, 1, 1, tzinfo=UTC),
        )
        session.add(account)
        session.commit()
        account_id = account.id
    finally:
        session.close()

    yield account_id

    session = factory()
    try:
        session.execute(delete(Account).where(Account.id == account_id))
        session.commit()
    finally:
        session.close()


def _scripted_llm(*payloads: dict[str, Any]) -> FakeLLMClient:
    llm = FakeLLMClient(model_id="scripted-model-1")
    for payload in payloads:
        llm.queue_json(payload)
    return llm


def _ingest(brief: str, created: list[uuid.UUID]) -> uuid.UUID:
    result = ingest_campaign(
        source="test-source",
        external_id=f"ext-{uuid.uuid4().hex[:12]}",
        title="Running shoe campaign",
        raw_brief=brief,
        advertiser="Acme",
    )
    campaign_id = uuid.UUID(str(result["campaign_id"]))
    created.append(campaign_id)
    return campaign_id


def _state(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> str:
    session = factory()
    try:
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        return str(campaign.state)
    finally:
        session.close()


def _events(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> list[Event]:
    session = factory()
    try:
        return list(
            session.execute(
                select(Event).where(Event.entity_id == campaign_id).order_by(Event.occurred_at)
            )
            .scalars()
            .all()
        )
    finally:
        session.close()


def _force_state(
    factory: sessionmaker[Session], campaign_id: uuid.UUID, state: CampaignState
) -> None:
    """Rewind a campaign so a step can be re-run.

    Only a test does this. Production reaches a state through a transition or
    not at all - which is exactly why the cache assertions below need it.
    """
    session = factory()
    try:
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        campaign.state = state.value
        session.commit()
    finally:
        session.close()


# =============================================================================
# The happy path
# =============================================================================


@pytest.mark.usefixtures("wired")
class TestFullPipeline:
    def test_a_clean_campaign_reaches_scoring(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)

        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        assert _state(factory, campaign_id) == CampaignState.DISCOVERED.value

        assert campaign_tasks.dedupe_campaign(campaign_id)["state"] == CampaignState.DEDUPED.value
        assert campaign_tasks.parse_campaign(campaign_id)["state"] == CampaignState.PARSED.value
        assert (
            campaign_tasks.ethical_review_campaign(campaign_id)["state"]
            == CampaignState.LEGAL_REVIEW.value
        )
        assert (
            campaign_tasks.legal_review_campaign(campaign_id, (ContentType.CREATIVE_CLIP,))["state"]
            == CampaignState.RISK_REVIEW.value
        )
        assert (
            campaign_tasks.risk_review_campaign(
                campaign_id,
                (ContentType.CREATIVE_CLIP,),
                RiskContext(publish_mode=PublishMode.OFFICIAL_API),
            )["state"]
            == CampaignState.ELIGIBILITY_CHECK.value
        )

        outcome = campaign_tasks.check_eligibility_campaign(campaign_id)
        assert outcome["state"] == CampaignState.SCORING.value
        assert outcome["eligible_accounts"] >= 1
        assert _state(factory, campaign_id) == CampaignState.SCORING.value

    def test_every_step_leaves_an_explained_event(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """A state change with no event is a change nobody can account for."""
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)
        campaign_id = _run_to_scoring(cleanup)

        campaign_tasks.score_campaign(campaign_id)

        recorded = {event.event_type for event in _events(factory, campaign_id)}
        assert {
            EventType.CAMPAIGN_DISCOVERED.value,
            EventType.CAMPAIGN_DEDUPED.value,
            EventType.CAMPAIGN_PARSED.value,
            EventType.ETHICAL_REVIEWED.value,
            EventType.LEGAL_REVIEWED.value,
            EventType.RISK_REVIEWED.value,
            EventType.ELIGIBILITY_CHECKED.value,
            EventType.CAMPAIGN_SCORED.value,
        } <= recorded

        for event in _events(factory, campaign_id):
            assert event.reason.strip(), f"{event.event_type} has no stated reason"

    def test_the_ethical_verdict_is_stored_with_its_evidence(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)
        campaign_id = _run_to_scoring(cleanup)

        session = factory()
        try:
            review = session.execute(
                select(EthicalReviewRow).where(EthicalReviewRow.campaign_id == campaign_id)
            ).scalar_one()
            campaign = session.get(Campaign, campaign_id)
            assert campaign is not None

            assert review.content_hash == campaign.content_hash
            assert review.llm_model == "scripted-model-1"
            assert review.llm_prompt and review.llm_response
            assert review.policy_version
        finally:
            session.close()

    def test_the_parsed_spec_is_stored_and_current(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)
        campaign_id = _run_to_scoring(cleanup)

        session = factory()
        try:
            rows = list(
                session.execute(
                    select(CampaignRules).where(CampaignRules.campaign_id == campaign_id)
                )
                .scalars()
                .all()
            )
            assert len(rows) == 1
            assert rows[0].is_current
            # Not the answer verbatim: since the per-100k fix, the parser records
            # the unit a rate is in beside it, and an answer that states no unit
            # is read as per-thousand - which this fixture's rate is. So the
            # stored spec is the answer *plus* the unit it was understood in, and
            # asserting the round trip is identity would assert that the unit is
            # never written down.
            stored = RulesSpec.model_validate(rows[0].rules_spec)
            assert stored.payout.rate_basis_views == 1000
            assert stored == PARSED_SPEC.model_copy(
                update={"payout": PARSED_SPEC.payout.model_copy(update={"rate_basis_views": 1000})}
            )
        finally:
            session.close()

    def test_provider_spend_is_booked_against_the_campaign(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)
        campaign_id = _run_to_scoring(cleanup)

        session = factory()
        try:
            costs = list(
                session.execute(select(Cost).where(Cost.campaign_id == campaign_id)).scalars().all()
            )
            assert costs, "the parse and the ethical review both spend; neither was booked"
            assert all(c.amount_actual is not None or c.amount_estimated is not None for c in costs)
            assert all(c.idempotency_key for c in costs)
        finally:
            session.close()


def _run_to_scoring(created: list[uuid.UUID]) -> uuid.UUID:
    campaign_id = _ingest(CLEAN_BRIEF, created)
    campaign_tasks.dedupe_campaign(campaign_id)
    campaign_tasks.parse_campaign(campaign_id)
    campaign_tasks.ethical_review_campaign(campaign_id)
    campaign_tasks.legal_review_campaign(campaign_id, (ContentType.CREATIVE_CLIP,))
    campaign_tasks.risk_review_campaign(
        campaign_id,
        (ContentType.CREATIVE_CLIP,),
        RiskContext(publish_mode=PublishMode.OFFICIAL_API),
    )
    campaign_tasks.check_eligibility_campaign(campaign_id)
    return campaign_id


def _run_to_scoring_with(spec: RulesSpec, created: list[uuid.UUID], brief: str) -> uuid.UUID:
    """Walk a campaign to SCORING under a spec the test chose.

    The brief text has to differ per test: ``campaigns.content_hash`` is unique,
    which is the dedup guarantee doing its job.
    """
    campaign_tasks.configure_providers(
        llm=_scripted_llm(spec.model_dump(mode="json"), APPROVING_VERDICT)
    )
    campaign_id = _ingest(brief, created)
    campaign_tasks.dedupe_campaign(campaign_id)
    campaign_tasks.parse_campaign(campaign_id)
    campaign_tasks.ethical_review_campaign(campaign_id)
    campaign_tasks.legal_review_campaign(campaign_id, (ContentType.CREATIVE_CLIP,))
    campaign_tasks.risk_review_campaign(
        campaign_id,
        (ContentType.CREATIVE_CLIP,),
        RiskContext(publish_mode=PublishMode.OFFICIAL_API),
    )
    campaign_tasks.check_eligibility_campaign(campaign_id)
    return campaign_id


# =============================================================================
# Eligibility, and the difference between "no" and "not yet"
# =============================================================================


def _run_to_eligibility(spec: RulesSpec, created: list[uuid.UUID], brief: str) -> dict[str, Any]:
    campaign_tasks.configure_providers(
        llm=_scripted_llm(spec.model_dump(mode="json"), APPROVING_VERDICT)
    )
    campaign_id = _ingest(brief, created)
    campaign_tasks.dedupe_campaign(campaign_id)
    campaign_tasks.parse_campaign(campaign_id)
    campaign_tasks.ethical_review_campaign(campaign_id)
    campaign_tasks.legal_review_campaign(campaign_id, (ContentType.CREATIVE_CLIP,))
    campaign_tasks.risk_review_campaign(
        campaign_id,
        (ContentType.CREATIVE_CLIP,),
        RiskContext(publish_mode=PublishMode.OFFICIAL_API),
    )
    outcome = campaign_tasks.check_eligibility_campaign(campaign_id)
    outcome["id"] = campaign_id
    return outcome


@pytest.mark.usefixtures("wired")
class TestEligibilityRemedies:
    """SPEC 17, and the reason ``NOT_ELIGIBLE`` is not the answer to everything.

    ``NOT_ELIGIBLE`` is terminal. Reaching it because the operator does not own
    a channel on the platform the brief names throws away a campaign that one
    afternoon's work would qualify for - and does it silently, since the
    terminal state has no card and no button. The gate therefore parks the
    campaign and records what to do about it.
    """

    def test_a_brief_needing_a_channel_we_lack_parks_with_the_remedy(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """The fixture account is on tiktok; this brief only allows youtube."""
        spec = PARSED_SPEC.model_copy(
            update={"publication": PublicationRules(allowed_platforms=("youtube",))}
        )
        outcome = _run_to_eligibility(spec, cleanup, CLEAN_BRIEF + " YouTube only.")

        assert outcome["state"] == CampaignState.REVIEW_REQUIRED.value
        assert outcome["remedy"] == "NEW_CHANNEL"

        session = factory()
        try:
            row = session.get(Campaign, outcome["id"])
            assert row is not None
            # On the row, not only in the event. A conclusion the system
            # needs and nothing can query is the mistake ``cleared_types`` made
            # from M1 until it became ``campaign_rules.cleared_content_types``.
            assert row.review_remedy == "NEW_CHANNEL"
            assert "requires a new dedicated channel" in (row.state_reason or "")
            assert "Platform: youtube" in (row.state_reason or "")
        finally:
            session.close()

    def test_a_brief_needing_history_still_ends_terminal(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """No new channel would qualify, so there is no bounded job to offer.

        The other half of the rule: parking every rejection would turn
        REVIEW_REQUIRED into a queue of campaigns nobody can ever act on.
        """
        spec = PARSED_SPEC.model_copy(
            update={"audience": AudienceRequirements(min_followers=5_000_000)}
        )
        outcome = _run_to_eligibility(spec, cleanup, CLEAN_BRIEF + " Large accounts only.")

        assert outcome["state"] == CampaignState.NOT_ELIGIBLE.value
        assert outcome["remedy"] == "ESTABLISHED_CHANNEL"

    def test_an_eligible_campaign_carries_no_remedy(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        outcome = _run_to_eligibility(PARSED_SPEC, cleanup, CLEAN_BRIEF + " Anywhere.")

        assert outcome["state"] == CampaignState.SCORING.value
        assert outcome["remedy"] is None

        session = factory()
        try:
            row = session.get(Campaign, outcome["id"])
            assert row is not None
            assert row.review_remedy is None
        finally:
            session.close()

    def test_re_entering_the_gates_clears_the_remedy(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """What the operator's RE-EVALUATE press does, taken at the task level.

        ``TransitionService`` writes the remedy with the state and defaults it
        to NULL, so the move out of REVIEW_REQUIRED clears it without anyone
        having to remember to.
        """
        spec = PARSED_SPEC.model_copy(
            update={"publication": PublicationRules(allowed_platforms=("youtube",))}
        )
        outcome = _run_to_eligibility(spec, cleanup, CLEAN_BRIEF + " YouTube exclusive.")
        campaign_id = outcome["id"]

        session = factory()
        try:
            transition_service.transition(
                session,
                entity_type="campaign",
                entity_id=campaign_id,
                to_state=CampaignState.ETHICAL_REVIEW,
                expected_from=CampaignState.REVIEW_REQUIRED,
                actor=Actor.human("operator"),
                reason="The operator reports the missing channel is now linked.",
            )
            session.commit()
            row = session.get(Campaign, campaign_id)
            assert row is not None
            assert row.review_remedy is None
        finally:
            session.close()


# =============================================================================
# What rights actually cleared
#
# The LegalGate has always computed this and always thrown it away into an
# event payload. These are the tests that it now lands where the two stages
# that need it can read it - and that NULL and [] stay different claims.
# =============================================================================


@pytest.mark.usefixtures("wired")
class TestClearedContentTypes:
    def test_the_legal_gate_writes_its_clearance_onto_the_spec(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_tasks.configure_providers(
            llm=_scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        )
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)
        campaign_tasks.parse_campaign(campaign_id)
        campaign_tasks.ethical_review_campaign(campaign_id)

        # Before the gate: unknown, not empty. Readers fall back to the brief,
        # which is what every reader did before the column existed.
        assert _cleared(factory, campaign_id) is None

        campaign_tasks.legal_review_campaign(campaign_id, (ContentType.CREATIVE_CLIP,))

        assert _cleared(factory, campaign_id) == (ContentType.CREATIVE_CLIP,)

    def test_a_refused_type_is_recorded_as_cleared_nothing_not_as_unknown(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """A REJECT clears nothing, and ``[]`` says so where ``None`` would not.

        The two are one value apart in the database and opposite claims in the
        reader: ``None`` sends scoring back to the brief's own list, which is
        exactly the superset this column exists to stop it pricing.
        """
        campaign_tasks.configure_providers(
            llm=_scripted_llm(RESTRICTED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        )
        campaign_id = _ingest(CLEAN_BRIEF + " Creative edits only.", cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)
        campaign_tasks.parse_campaign(campaign_id)
        campaign_tasks.ethical_review_campaign(campaign_id)
        # A type this brief does not permit: refused, and nothing is cleared.
        outcome = campaign_tasks.legal_review_campaign(campaign_id, (ContentType.DIRECT_CLIP,))

        assert outcome["verdict"] == Verdict.REJECT.value
        assert _cleared(factory, campaign_id) == ()

        session = factory()
        try:
            row = campaign_rules_store.current(session, campaign_id)
            assert row is not None
            # The stored value itself, not only what the reader makes of it.
            assert row.cleared_content_types == []
        finally:
            session.close()

    def test_scoring_prices_the_cleared_type_and_not_the_rest_of_the_brief(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """The gap this closes, stated as a test.

        The brief permits two types and rights clear one. The uncleared type
        must not be priced at all - not as the winner, and not as the runner-up
        that ``best_of`` discloses on the winner either.
        """
        campaign_id = _run_to_scoring_with(
            PERMISSIVE_SPEC, cleanup, CLEAN_BRIEF + " Edits or campaign-specific, your call."
        )

        outcome = campaign_tasks.score_campaign(campaign_id)

        assert outcome["state"] == CampaignState.RECOMMENDED.value
        # ``_run_to_scoring_with`` sends only CREATIVE_CLIP through the gate.
        assert outcome["content_type"] == ContentType.CREATIVE_CLIP.value
        scored = [
            event
            for event in _events(factory, campaign_id)
            if event.event_type == EventType.CAMPAIGN_SCORED.value
        ]
        factors = scored[-1].payload["output"]["factors"]
        assert not [f for f in factors if f["code"] == "alternative_content_type"]

    def test_asking_to_price_an_uncleared_type_parks_rather_than_answering(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """A price for work rights forbid is worse than no price.

        It is the input to a decision to do that work. So an operator naming an
        uncleared type is narrowed to nothing and the campaign goes to a human,
        rather than coming back with a number.
        """
        campaign_id = _run_to_scoring_with(
            PERMISSIVE_SPEC, cleanup, CLEAN_BRIEF + " Edits or campaign-specific, either is fine."
        )

        outcome = campaign_tasks.score_campaign(campaign_id, (ContentType.CAMPAIGN_SPECIFIC,))

        assert outcome["state"] == CampaignState.REVIEW_REQUIRED.value
        assert _state(factory, campaign_id) == CampaignState.REVIEW_REQUIRED.value

        session = factory()
        try:
            row = session.get(Campaign, campaign_id)
            assert row is not None
            assert "cleared no production type" in (row.state_reason or "")
        finally:
            session.close()

    def test_a_preview_of_an_uncleared_type_shows_nothing(
        self,
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """The read-only path narrows the same way, and moves nothing.

        A preview that answered where the task refuses would be a way to get
        the forbidden number anyway.
        """
        campaign_id = _run_to_scoring_with(
            PERMISSIVE_SPEC, cleanup, CLEAN_BRIEF + " Edits or campaign-specific, as you like."
        )

        assert campaign_tasks.preview_score(campaign_id, (ContentType.CAMPAIGN_SPECIFIC,)) is None
        priced = campaign_tasks.preview_score(campaign_id)
        assert priced is not None
        assert priced.content_type is ContentType.CREATIVE_CLIP

    def test_a_re_read_of_the_same_brief_keeps_the_clearance_it_earned(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """A cached parse is the same spec, so the gate's conclusion still holds.

        Re-parsing an unchanged brief hits the cache on
        ``(campaign_id, parser_version, content_hash)`` and reuses the row - the
        thing that stops a rediscovered campaign being billed thirty times (V7
        #4/#8). The clearance travels with it, correctly: it was a statement
        about this spec, and this is still that spec.
        """
        campaign_tasks.configure_providers(
            llm=_scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        )
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)
        campaign_tasks.parse_campaign(campaign_id)
        campaign_tasks.ethical_review_campaign(campaign_id)
        campaign_tasks.legal_review_campaign(campaign_id, (ContentType.CREATIVE_CLIP,))
        assert _cleared(factory, campaign_id) == (ContentType.CREATIVE_CLIP,)

        # Back to the first gate, the only re-entry SPEC 5.4 allows, and parse
        # again. No provider call is queued: a cache hit must not need one.
        session = factory()
        try:
            transition_service.transition(
                session,
                entity_type="campaign",
                entity_id=campaign_id,
                to_state=CampaignState.REVIEW_REQUIRED,
                expected_from=CampaignState.RISK_REVIEW,
                actor=Actor.human("operator"),
                reason="The operator wants the brief read again.",
            )
            transition_service.transition(
                session,
                entity_type="campaign",
                entity_id=campaign_id,
                to_state=CampaignState.DEDUPED,
                expected_from=CampaignState.REVIEW_REQUIRED,
                actor=Actor.human("operator"),
                reason="Re-parse from the first gate.",
            )
            session.commit()
        finally:
            session.close()
        campaign_tasks.parse_campaign(campaign_id)

        assert _cleared(factory, campaign_id) == (ContentType.CREATIVE_CLIP,)

    def test_a_newly_parsed_spec_starts_without_the_previous_clearance(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Why the column is on the spec and not on the campaign.

        A clearance is a statement about one interpretation of a brief. A new
        interpretation - a new parser version, a changed brief - has not been
        reviewed, and a row born holding the old answer would assert a legal
        conclusion nobody reached about it. The superseded row keeps its own
        answer, because it is still the spec that decision was taken on.
        """
        campaign_tasks.configure_providers(
            llm=_scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        )
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)
        campaign_tasks.parse_campaign(campaign_id)
        campaign_tasks.ethical_review_campaign(campaign_id)
        campaign_tasks.legal_review_campaign(campaign_id, (ContentType.CREATIVE_CLIP,))

        session = factory()
        try:
            superseded = campaign_rules_store.current(session, campaign_id)
            assert superseded is not None
            superseded_id = superseded.id

            campaign_rules_store.save(
                session,
                campaign_id=campaign_id,
                result=ParseResult(
                    rules=RESTRICTED_SPEC,
                    parser_version="test-parser-2",
                    model_id="scripted-model-1",
                    content_hash="a" * 64,
                ),
            )
            session.commit()

            current = campaign_rules_store.current(session, campaign_id)
            assert current is not None
            assert current.id != superseded_id
            assert campaign_rules_store.cleared_types_of(current) is None

            old = session.get(CampaignRules, superseded_id)
            assert old is not None
            assert campaign_rules_store.cleared_types_of(old) == (ContentType.CREATIVE_CLIP,)
        finally:
            session.close()


def _cleared(
    factory: sessionmaker[Session], campaign_id: uuid.UUID
) -> tuple[ContentType, ...] | None:
    session = factory()
    try:
        row = campaign_rules_store.current(session, campaign_id)
        assert row is not None
        return campaign_rules_store.cleared_types_of(row)
    finally:
        session.close()


# =============================================================================
# Scoring
#
# The transition M2 exists to make. Everything above answers "may we?"; these
# answer "is it worth it?", and the three ways that question can come out are
# the three transitions out of SCORING.
# =============================================================================


@pytest.mark.usefixtures("wired")
class TestScoring:
    def test_a_priced_campaign_is_recommended(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)
        campaign_id = _run_to_scoring(cleanup)

        outcome = campaign_tasks.score_campaign(campaign_id)

        assert outcome["state"] == CampaignState.RECOMMENDED.value
        assert _state(factory, campaign_id) == CampaignState.RECOMMENDED.value
        # $2 per thousand views against the shipped recipe for an edited clip.
        assert outcome["break_even_views"] and outcome["break_even_views"] < 1000
        assert Decimal(outcome["cost_per_clip"]) > 0
        assert outcome["currency"] == "USD"

    def test_the_score_names_the_price_table_and_the_spec_it_judged(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """A score that cannot name either is a number nobody can re-derive."""
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)
        campaign_id = _run_to_scoring(cleanup)
        campaign_tasks.score_campaign(campaign_id)

        session = factory()
        try:
            row = session.execute(
                select(CampaignScoreRow).where(CampaignScoreRow.campaign_id == campaign_id)
            ).scalar_one()
            rules = session.execute(
                select(CampaignRules).where(CampaignRules.campaign_id == campaign_id)
            ).scalar_one()

            assert row.policy_version == load_economic_policy().version_tag
            assert row.rules_content_hash == rules.content_hash
            assert row.verdict == ScoreVerdict.VIABLE.value
            assert row.factors, "a score with no factors explains nothing"
            # No post history exists yet, and the row says so rather than
            # holding a plausible figure.
            assert row.expected_value is None
            assert row.confidence == ConfidenceLevel.NO_DATA.value
            assert row.observation_count == 0
        finally:
            session.close()

    def test_the_scored_event_explains_itself(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)
        campaign_id = _run_to_scoring(cleanup)
        campaign_tasks.score_campaign(campaign_id)

        scored = [
            e
            for e in _events(factory, campaign_id)
            if e.event_type == EventType.CAMPAIGN_SCORED.value
        ]
        assert len(scored) == 1
        assert scored[0].policy_version == load_economic_policy().version_tag
        # The one misreading that would matter, closed off in the audit trail.
        assert "not a forecast" in scored[0].reason
        assert scored[0].payload["output"]["expected_value"] == "UNKNOWN"

    def test_a_passed_deadline_abandons_the_campaign(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """Terminal, because no review makes a closed submission window open."""
        expired = PARSED_SPEC.model_copy(
            update={
                "publication": PublicationRules(
                    submission_deadline=datetime(2020, 1, 1, tzinfo=UTC).isoformat()
                )
            }
        )
        campaign_id = _run_to_scoring_with(
            expired,
            cleanup,
            "Clip our launch stream. We pay $2 per 1000 views. Include #ad. Closed campaign.",
        )

        outcome = campaign_tasks.score_campaign(campaign_id)
        assert outcome["state"] == CampaignState.ABANDONED.value
        assert _state(factory, campaign_id) == CampaignState.ABANDONED.value

    def test_a_payout_model_cros_cannot_represent_is_parked(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """Parked rather than abandoned: what CROS cannot read, a human can.

        The ladder is stated and the *reading* of it is not - whether each band
        pays its own rate or the band reached reprices everything. On the same
        rungs those differ by most of the answer, so this is a brief to hand to
        a person rather than one to guess at.
        """
        tiered = PARSED_SPEC.model_copy(
            update={
                "payout": PayoutTerms(
                    model_type=PayoutModel.TIERED,
                    tiers=(
                        PayoutTier(min_views=0, rate=Decimal("0.50")),
                        PayoutTier(min_views=100_000, rate=Decimal("1.50")),
                    ),
                ),
            }
        )
        campaign_id = _run_to_scoring_with(
            tiered,
            cleanup,
            "Edit our podcast into shorts. Payment rises with views. Include #ad please.",
        )

        outcome = campaign_tasks.score_campaign(campaign_id)

        # **Parked after the gates, not before them** - the 2026-10-09 decision.
        # An unreadable payout is unquantified, so this campaign cannot be
        # RECOMMENDED; but the gates are local and free, what they say about the
        # brief is worth having, and parking at the parse meant they were never
        # asked at all. The park is moved, not removed.
        assert outcome["state"] == CampaignState.REVIEW_REQUIRED.value
        assert _state(factory, campaign_id) == CampaignState.REVIEW_REQUIRED.value

    def test_a_readable_tier_ladder_is_priced_end_to_end(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """Known gaps #6, closed against a real database.

        A ladder that states how it is read now reaches RECOMMENDED instead of
        a human's inbox, and the break-even on the row is computed over the
        whole ladder rather than from its entry rate.
        """
        tiered = PARSED_SPEC.model_copy(
            update={
                "payout": PayoutTerms(
                    model_type=PayoutModel.TIERED,
                    tier_basis=TierBasis.MARGINAL,
                    tiers=(
                        PayoutTier(min_views=0, rate=Decimal("0.50")),
                        PayoutTier(min_views=100_000, rate=Decimal("1.50")),
                    ),
                ),
            }
        )
        campaign_id = _run_to_scoring_with(
            tiered,
            cleanup,
            "Clip our podcast. We pay 0.50 per 1000 views, 1.50 per 1000 past 100k. #ad",
        )

        outcome = campaign_tasks.score_campaign(campaign_id)

        assert outcome["state"] == CampaignState.RECOMMENDED.value
        assert outcome["break_even_views"] and outcome["break_even_views"] > 0

        session = factory()
        try:
            row = session.execute(
                select(CampaignScoreRow).where(CampaignScoreRow.campaign_id == campaign_id)
            ).scalar_one()
            assert row.verdict == ScoreVerdict.VIABLE.value
            codes = {factor["code"] for factor in row.factors}
            assert "payout_tiered" in codes
            assert "payout_unquantified" not in codes
            # The ladder itself is in the record, so the figure above can be
            # checked against the rungs it was computed from.
            ladder = next(f for f in row.factors if f["code"] == "payout_tiered")
            assert "MARGINAL" in ladder["detail"]
        finally:
            session.close()

    def test_re_scoring_appends_rather_than_overwrites(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """The score a past decision was taken under must survive the next one."""
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)
        campaign_id = _run_to_scoring(cleanup)

        campaign_tasks.score_campaign(campaign_id)
        _force_state(factory, campaign_id, CampaignState.SCORING)
        campaign_tasks.score_campaign(campaign_id)

        session = factory()
        try:
            rows = list(
                session.execute(
                    select(CampaignScoreRow).where(CampaignScoreRow.campaign_id == campaign_id)
                )
                .scalars()
                .all()
            )
            assert len(rows) == 2
            assert score_store.current(session, campaign_id) is not None
        finally:
            session.close()

    def test_scoring_out_of_order_refuses(self, cleanup: list[uuid.UUID]) -> None:
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        with pytest.raises(CrosError, match="expected state"):
            campaign_tasks.score_campaign(campaign_id)


@pytest.mark.usefixtures("wired")
class TestWhatTheFieldIsAchieving:
    """A campaign's own listing page, reaching the scoring path.

    Both tests run the *same* brief terms. The only difference between them is
    whether somebody has written down what the campaign's page showed, which is
    the only way to prove the reading is genuinely reaching the engine rather
    than sitting in a table nothing reads.
    """

    def _walk(self, cleanup: list[uuid.UUID], brief: str) -> uuid.UUID:
        campaign_tasks.configure_providers(
            llm=_scripted_llm(HIGH_FLOOR_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        )
        return _run_to_scoring_with(HIGH_FLOOR_SPEC, cleanup, brief)

    def test_without_a_reading_the_campaign_is_recommended(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """The control. Nothing about these terms is refusable on its own."""
        campaign_id = self._walk(cleanup, CLEAN_BRIEF + " Paid from 30k views.")

        outcome = campaign_tasks.score_campaign(campaign_id)

        assert outcome["state"] == CampaignState.RECOMMENDED.value

    def test_a_page_showing_nobody_clears_the_floor_stops_the_campaign(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """The same terms, plus the one fact the brief never carries: the best
        submission on the whole campaign got 205 views against a 30,000-view
        floor. The campaign goes to a human instead of being recommended, and
        no clip is spent on it.
        """
        campaign_id = self._walk(cleanup, CLEAN_BRIEF + " Paid from 30k views, per creator.")
        session = factory()
        try:
            campaign_market_store.record(
                session,
                campaign_id,
                MarketSnapshot(top_submission_views=205, submissions=4),
                observed_at=datetime.now(UTC),
            )
            session.commit()
        finally:
            session.close()

        outcome = campaign_tasks.score_campaign(campaign_id)

        assert outcome["state"] == CampaignState.REVIEW_REQUIRED.value
        assert _state(factory, campaign_id) == CampaignState.REVIEW_REQUIRED.value
        scored = [
            event
            for event in _events(factory, campaign_id)
            if event.event_type == EventType.CAMPAIGN_SCORED.value
        ]
        factors = scored[-1].payload["output"]["factors"]
        reachability = [f for f in factors if f["code"] == "market_reachability"]
        assert reachability, "the reading never reached the engine"
        assert "205" in reachability[0]["detail"]


@pytest.mark.usefixtures("wired")
class TestScoreCli:
    """The operator's way in, until M5 builds a real approval queue."""

    def test_a_dry_run_prints_the_answer_and_changes_nothing(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)
        campaign_id = _run_to_scoring(cleanup)

        assert score_cli.main(["--campaign", str(campaign_id), "--dry-run"]) == 0

        printed = capsys.readouterr().out
        assert "DRY RUN" in printed
        assert "not a forecast" in printed
        assert _state(factory, campaign_id) == CampaignState.SCORING.value

        session = factory()
        try:
            assert score_store.current(session, campaign_id) is None
        finally:
            session.close()

    def test_scoring_everything_moves_the_campaigns(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)
        campaign_id = _run_to_scoring(cleanup)

        assert score_cli.main(["--all"]) == 0

        assert "Recommended" in capsys.readouterr().out
        assert _state(factory, campaign_id) == CampaignState.RECOMMENDED.value

    def test_an_empty_queue_is_not_an_error(
        self, capsys: pytest.CaptureFixture[str], cleanup: list[uuid.UUID]
    ) -> None:
        """Nothing to do is a normal Tuesday, not a failure."""
        assert score_cli.main(["--all"]) == 0
        assert "Nothing is waiting" in capsys.readouterr().out


# =============================================================================
# Refusal
# =============================================================================


@pytest.mark.usefixtures("wired")
class TestRefusal:
    def test_a_banned_brief_is_rejected_without_calling_the_model(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The reason the denylist runs first, demonstrated end to end."""
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"))
        campaign_tasks.configure_providers(llm=llm)

        campaign_id = _ingest(BANNED_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)
        campaign_tasks.parse_campaign(campaign_id)
        calls_after_parse = len(llm.calls)

        outcome = campaign_tasks.ethical_review_campaign(campaign_id)

        assert outcome["state"] == CampaignState.REJECTED_ETHICAL.value
        assert len(llm.calls) == calls_after_parse, "the gate consulted a model on a banned brief"
        assert _state(factory, campaign_id) == CampaignState.REJECTED_ETHICAL.value

    def test_a_rejected_campaign_cannot_be_advanced(self, cleanup: list[uuid.UUID]) -> None:
        """REJECTED_ETHICAL is terminal: no retry walks it into the pipeline."""
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"))
        campaign_tasks.configure_providers(llm=llm)

        campaign_id = _ingest(BANNED_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)
        campaign_tasks.parse_campaign(campaign_id)
        campaign_tasks.ethical_review_campaign(campaign_id)

        with pytest.raises(CrosError):
            campaign_tasks.legal_review_campaign(campaign_id)

    def test_republication_without_rights_is_blocked_at_the_legal_gate(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)

        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)
        campaign_tasks.parse_campaign(campaign_id)
        campaign_tasks.ethical_review_campaign(campaign_id)

        outcome = campaign_tasks.legal_review_campaign(campaign_id, (ContentType.DIRECT_CLIP,))

        assert outcome["state"] == CampaignState.REJECTED_LEGAL.value
        assert _state(factory, campaign_id) == CampaignState.REJECTED_LEGAL.value

    def test_an_incomplete_spec_walks_the_gates_and_parks_after_them(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """It reaches the gates, and it still cannot be recommended.

        Until 2026-10-09 it parked at the parse. Measured over the whole base
        that day, *every* brief carries an unmapped clause, so that branch fired
        on 195 campaigns of 196 and no campaign had ever reached the ethical
        gate automatically - `ETHICS_NOT_ASKED` was a gate nobody asked, not a
        gate that failed. The operator chose to walk them and park after.
        """
        vague = RulesSpec(unparsed_clauses=("Bonus terms negotiated case by case.",))
        llm = _scripted_llm(vague.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)

        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)

        assert campaign_tasks.parse_campaign(campaign_id)["state"] == CampaignState.PARSED.value

        # The gate is asked, which is the whole point of the change, and it
        # leaves a row behind saying so.
        campaign_tasks.ethical_review_campaign(campaign_id)
        session = factory()
        try:
            reviews = (
                session.execute(
                    select(EthicalReviewRow).where(EthicalReviewRow.campaign_id == campaign_id)
                )
                .scalars()
                .all()
            )
        finally:
            session.close()
        assert reviews, "the ethical gate was still never asked"
        assert _state(factory, campaign_id) != CampaignState.PARSED.value

    def test_an_unusable_model_answer_parks_rather_than_invents(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The spec records that nothing was understood; it does not default to permissive."""
        llm = FakeLLMClient()
        llm.queue_response("I'd love to help! Here's a summary of the campaign...")
        campaign_tasks.configure_providers(llm=llm)

        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)

        outcome = campaign_tasks.parse_campaign(campaign_id)
        # PARSED since 2026-10-09, and the point of this test is the *spec*: a
        # model answer nobody could use records the whole brief as unread rather
        # than defaulting to permissive. Where that parks is the walk's business.
        assert outcome["state"] == CampaignState.PARSED.value

        session = factory()
        try:
            row = session.execute(
                select(CampaignRules).where(CampaignRules.campaign_id == campaign_id)
            ).scalar_one()
            spec = RulesSpec.model_validate(row.rules_spec)
            assert spec.unparsed_clauses == (CLEAN_BRIEF,)
            assert spec.requires_human_review()
            assert not spec.permits_content_type(ContentType.DIRECT_CLIP)
        finally:
            session.close()


# =============================================================================
# One campaign, two ways in
# =============================================================================


def _ingest_at(brief: str, url: str | None, created: list[uuid.UUID]) -> uuid.UUID:
    """Ingest a campaign that came from a page, so dedup can see the page."""
    result = ingest_campaign(
        source="test-source",
        external_id=f"ext-{uuid.uuid4().hex[:12]}",
        title="Running shoe campaign",
        raw_brief=brief,
        url=url,
        advertiser="Acme",
    )
    campaign_id = uuid.UUID(str(result["campaign_id"]))
    created.append(campaign_id)
    return campaign_id


@pytest.mark.usefixtures("wired")
class TestTheSamePageArrivingTwice:
    """The defect that burned 1.80 USD in an hour on 2026-09-08.

    Dedup hashed the brief's *text*. The routes into CROS do not produce the
    same text for one campaign - a link the operator pastes and the same page
    read by the sweep are two strings - so both were parsed and both were paid
    for. The more ways in that work, the more often this fires.
    """

    def test_a_second_route_to_one_page_is_abandoned_before_it_is_parsed(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        first = _ingest_at(CLEAN_BRIEF, "https://example.test/c/shoes", cleanup)
        assert campaign_tasks.dedupe_campaign(first)["state"] == CampaignState.DEDUPED.value

        # The same page, extracted differently and linked with a tracking tag.
        second = _ingest_at(
            CLEAN_BRIEF + "\n\nRead the full terms on the campaign page.",
            "https://www.example.test/c/shoes/?ref=telegram",
            cleanup,
        )

        outcome = campaign_tasks.dedupe_campaign(second)

        assert outcome["state"] == CampaignState.ABANDONED.value
        assert _state(factory, second) == CampaignState.ABANDONED.value

    def test_the_duplicate_names_the_campaign_it_lost_to(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Abandoned against a named winner, never quietly."""
        first = _ingest_at(CLEAN_BRIEF, "https://example.test/c/named", cleanup)
        campaign_tasks.dedupe_campaign(first)
        second = _ingest_at(CLEAN_BRIEF + " (page copy)", "https://example.test/c/named", cleanup)
        campaign_tasks.dedupe_campaign(second)

        session = factory()
        try:
            campaign = session.get(Campaign, second)
            assert campaign is not None
            assert str(first) in str(campaign.state_reason)
            assert "same page" in str(campaign.state_reason)
        finally:
            session.close()

    def test_two_campaigns_on_one_host_are_still_two_campaigns(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The failure worth avoiding is the other one. Merging two live
        campaigns abandons a real one against a stranger."""
        first = _ingest_at(CLEAN_BRIEF, "https://example.test/c/shoes-a", cleanup)
        campaign_tasks.dedupe_campaign(first)
        second = _ingest_at(CLEAN_BRIEF + " (b)", "https://example.test/c/shoes-b", cleanup)

        assert campaign_tasks.dedupe_campaign(second)["state"] == CampaignState.DEDUPED.value

    def test_a_campaign_with_no_link_is_not_a_duplicate_of_every_other_one(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        first = _ingest_at(CLEAN_BRIEF, None, cleanup)
        campaign_tasks.dedupe_campaign(first)
        second = _ingest_at(CLEAN_BRIEF + " (pasted separately)", None, cleanup)

        assert campaign_tasks.dedupe_campaign(second)["state"] == CampaignState.DEDUPED.value

    def test_a_campaign_already_abandoned_does_not_block_a_resend(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Handing a dropped campaign over again is a deliberate act, and it
        is allowed to cost a parse."""
        first = _ingest_at(CLEAN_BRIEF, "https://example.test/c/resent", cleanup)
        campaign_tasks.dedupe_campaign(first)
        second = _ingest_at(CLEAN_BRIEF + " (again)", "https://example.test/c/resent", cleanup)
        campaign_tasks.dedupe_campaign(second)
        assert _state(factory, second) == CampaignState.ABANDONED.value

        third = _ingest_at(CLEAN_BRIEF + " (third)", "https://example.test/c/resent", cleanup)
        campaign_tasks.dedupe_campaign(third)

        # Still abandoned - the *live* first campaign is what it lost to, and
        # that is correct. What must not happen is losing to the dead one.
        session = factory()
        try:
            campaign = session.get(Campaign, third)
            assert campaign is not None
            assert str(first) in str(campaign.state_reason)
            assert str(second) not in str(campaign.state_reason)
        finally:
            session.close()


# =============================================================================
# Caching and re-entry
# =============================================================================


@pytest.mark.usefixtures("wired")
class TestCaching:
    def test_reparsing_an_unchanged_brief_costs_nothing(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """A campaign rediscovered thirty times is not billed thirty times."""
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"))
        campaign_tasks.configure_providers(llm=llm)

        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)
        campaign_tasks.parse_campaign(campaign_id)
        calls_after_first = len(llm.calls)

        _force_state(factory, campaign_id, CampaignState.DEDUPED)
        campaign_tasks.parse_campaign(campaign_id)

        assert len(llm.calls) == calls_after_first
        assert _state(factory, campaign_id) == CampaignState.PARSED.value

    def test_re_reviewing_under_the_same_policy_costs_nothing(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """What makes re-entry at ETHICAL_REVIEW affordable (SPEC 5.4)."""
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm)

        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)
        campaign_tasks.parse_campaign(campaign_id)
        campaign_tasks.ethical_review_campaign(campaign_id)
        calls_after_first = len(llm.calls)

        _force_state(factory, campaign_id, CampaignState.PARSED)
        outcome = campaign_tasks.ethical_review_campaign(campaign_id)

        assert len(llm.calls) == calls_after_first
        assert outcome["state"] == CampaignState.LEGAL_REVIEW.value

    def test_a_second_parse_does_not_create_a_second_spec(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"))
        campaign_tasks.configure_providers(llm=llm)

        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)
        campaign_tasks.parse_campaign(campaign_id)
        _force_state(factory, campaign_id, CampaignState.DEDUPED)
        campaign_tasks.parse_campaign(campaign_id)

        session = factory()
        try:
            rows = list(
                session.execute(
                    select(CampaignRules).where(CampaignRules.campaign_id == campaign_id)
                )
                .scalars()
                .all()
            )
            assert len(rows) == 1
        finally:
            session.close()


# =============================================================================
# Safety
# =============================================================================


@pytest.mark.usefixtures("wired")
class TestSafety:
    def test_a_step_run_out_of_order_refuses_before_spending(
        self, cleanup: list[uuid.UUID]
    ) -> None:
        """The cheap state check runs before the paid call, not after."""
        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"))
        campaign_tasks.configure_providers(llm=llm)

        campaign_id = _ingest(CLEAN_BRIEF, cleanup)  # still DISCOVERED

        with pytest.raises(CrosError):
            campaign_tasks.parse_campaign(campaign_id)
        assert llm.calls == []

    def test_the_kill_switch_stops_the_pipeline(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Work queued before the switch was thrown must still refuse to run."""
        from cros.core.errors import KillSwitchActiveError

        llm = _scripted_llm(PARSED_SPEC.model_dump(mode="json"))
        campaign_tasks.configure_providers(llm=llm)
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)

        switch = PostgresKillSwitch(session_factory=factory)
        switch.activate(reason="integration test", actor="operator")
        try:
            with pytest.raises(KillSwitchActiveError):
                campaign_tasks.dedupe_campaign_guarded(campaign_id)
            assert _state(factory, campaign_id) == CampaignState.DISCOVERED.value
        finally:
            switch.deactivate(reason="test cleanup", actor="operator")

    def test_the_pipeline_refuses_to_run_without_providers(self, cleanup: list[uuid.UUID]) -> None:
        """No silent fallback to something permissive when nothing is wired."""
        campaign_tasks.reset_providers()
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)

        with pytest.raises(CrosError, match="No brief parser is configured"):
            campaign_tasks.parse_campaign(campaign_id)


# =============================================================================
# Walking the whole thing in one call (M5)
#
# Until M5 the seven steps existed and nothing joined them up: this suite called
# them in sequence, which proved they compose but left every caller doing it by
# hand. ``pipeline.advance`` is what a button press drives.
# =============================================================================


# =============================================================================
# The risk context, built per campaign rather than read from a constant
#
# ``publish_mode`` is a property of the process - which adapters are wired - and
# stays declared once at start-up. The other two are properties of *this*
# campaign, and until they were read from the accounts table they were defaults
# for every one: no target platforms and no quarantine, which made two real
# factors unraisable. Neither can talk a level down, so what this fixes is
# silence rather than a wrong verdict - and the tests below are as much about
# not replacing it with a wrong verdict as about ending the silence.
# =============================================================================


def _channel(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    *,
    platform: str,
    health: AccountHealth = AccountHealth.HEALTHY,
) -> uuid.UUID:
    session = factory()
    try:
        account = Account(
            platform=platform,
            handle=f"@risk-{uuid.uuid4().hex[:8]}",
            health=health.value,
        )
        session.add(account)
        session.commit()
        created.append(account.id)
        return account.id
    finally:
        session.close()


@pytest.fixture
def channels(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
    created: list[uuid.UUID] = []
    yield created
    session = factory()
    try:
        if created:
            session.execute(delete(Account).where(Account.id.in_(created)))
        session.commit()
    finally:
        session.close()


@pytest.mark.usefixtures("wired", "publishing")
class TestTheRiskContext:
    def test_the_targets_are_the_channels_the_brief_permits(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        channels: list[uuid.UUID],
    ) -> None:
        """The case that must *not* raise a factor.

        A TikTok-only brief and an operator who also owns a YouTube channel: the
        post is going to TikTok. Reporting "target platform outside the brief"
        because of a channel nothing would have used would be a wrong verdict
        where there used to be silence, which is a bad trade.
        """
        _channel(factory, channels, platform="tiktok")
        _channel(factory, channels, platform="youtube")
        campaign_id = _run_to_scoring_with(
            PARSED_SPEC.model_copy(
                update={"publication": PublicationRules(allowed_platforms=("tiktok",))}
            ),
            cleanup,
            brief=f"targets brief {uuid.uuid4().hex}",
        )

        context = pipeline.risk_context_for(campaign_id)

        assert context.target_platforms == ("tiktok",)

    def test_a_brief_permitting_nothing_linked_names_what_is_linked(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        channels: list[uuid.UUID],
    ) -> None:
        """The factor that could never fire before.

        A brief that permits only platforms nobody has a channel on is a
        campaign that cannot be served, and the gate should say so before a
        render is spent on it.
        """
        _channel(factory, channels, platform="tiktok")
        spec = PARSED_SPEC.model_copy(
            update={"publication": PublicationRules(allowed_platforms=("youtube",))}
        )
        campaign_id = _run_to_scoring_with(
            spec, cleanup, brief=f"unservable brief {uuid.uuid4().hex}"
        )

        context = pipeline.risk_context_for(campaign_id)
        assessment = assess(spec, (), context)

        assert context.target_platforms == ("tiktok",)
        assert any(f.code == "platform_not_permitted" for f in assessment.factors)

    def test_a_channel_that_may_not_be_published_as_is_not_a_target(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        channels: list[uuid.UUID],
    ) -> None:
        """UNKNOWN health is where every channel starts and it is not a target.

        Counting its platform would raise "outside the brief" about a channel
        nothing would have posted from (SPEC 29, SPEC 49).
        """
        _channel(factory, channels, platform="youtube", health=AccountHealth.UNKNOWN)
        campaign_id = _run_to_scoring_with(
            PARSED_SPEC.model_copy(
                update={"publication": PublicationRules(allowed_platforms=("tiktok",))}
            ),
            cleanup,
            brief=f"unknown health brief {uuid.uuid4().hex}",
        )

        assert pipeline.risk_context_for(campaign_id).target_platforms == ()

    def test_a_quarantine_on_a_target_platform_is_counted(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        channels: list[uuid.UUID],
    ) -> None:
        """The second factor that could never fire.

        A quarantined channel is evidence the platform is acting on this niche
        right now, which is a fact about the campaign being assessed and not
        about the process assessing it.
        """
        _channel(factory, channels, platform="tiktok")
        _channel(factory, channels, platform="tiktok", health=AccountHealth.QUARANTINE)
        spec = PARSED_SPEC.model_copy(
            update={"publication": PublicationRules(allowed_platforms=("tiktok",))}
        )
        campaign_id = _run_to_scoring_with(
            spec, cleanup, brief=f"quarantine brief {uuid.uuid4().hex}"
        )

        context = pipeline.risk_context_for(campaign_id)
        assessment = assess(spec, (), context)

        assert context.quarantined_accounts == 1
        assert any(f.code == "accounts_quarantined" for f in assessment.factors)

    def test_the_publishing_capability_still_comes_from_the_process(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        channels: list[uuid.UUID],
    ) -> None:
        """Which adapters are wired is not a property of any brief.

        It is the one field that was right as a constant, and it stays one.
        """
        _channel(factory, channels, platform="tiktok")
        campaign_id = _run_to_scoring_with(
            PARSED_SPEC, cleanup, brief=f"capability brief {uuid.uuid4().hex}"
        )

        assert pipeline.risk_context_for(campaign_id).publish_mode is PublishMode.OFFICIAL_API


@pytest.fixture
def publishing() -> Iterator[None]:
    """Declare that an authorised publishing path exists.

    A test has to say so explicitly, because the system genuinely does not know
    - no publisher adapter exists yet. That is the point of
    ``configure_publishing``: the capability is asserted by whoever holds the
    evidence, never assumed by the code that needs it.
    """
    pipeline.configure_publishing(RiskContext(publish_mode=PublishMode.OFFICIAL_API))
    yield
    pipeline.reset_publishing()


@pytest.mark.usefixtures("wired", "publishing")
class TestAdvance:
    def test_one_call_carries_a_campaign_from_ingestion_to_recommended(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        campaign_tasks.configure_providers(
            llm=_scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        )
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)

        walk = pipeline.advance(campaign_id)

        assert walk.finished_in == CampaignState.RECOMMENDED.value
        assert _state(factory, campaign_id) == CampaignState.RECOMMENDED.value
        assert walk.error is None
        assert walk.visited[0] == CampaignState.DISCOVERED.value
        assert CampaignState.SCORING.value in walk.visited

    def test_the_walk_stops_where_a_human_is_owed_a_decision(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """RECOMMENDED is not a step the pipeline can take.

        Running past it would be the system approving a campaign, which is the
        one thing SPEC 3.1 says it may never do.
        """
        campaign_tasks.configure_providers(
            llm=_scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        )
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        pipeline.advance(campaign_id)

        again = pipeline.advance(campaign_id)
        assert not again.moved
        assert again.summary() == "stayed in RECOMMENDED"

    def test_a_step_that_refuses_stops_the_walk_and_reports_why(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The campaign keeps the state the failed step left it in.

        Not rolled back to the start, and not retried: a gate that just refused
        will refuse again, and the second attempt would cost the same money for
        the same answer.
        """
        campaign_tasks.reset_providers()
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)

        walk = pipeline.advance(campaign_id)

        assert walk.error is not None
        assert "No brief parser is configured" in walk.error
        assert walk.finished_in == CampaignState.DEDUPED.value
        assert _state(factory, campaign_id) == CampaignState.DEDUPED.value

    def test_a_released_campaign_is_re_parsed_before_any_gate_runs(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """The gap M5 closed, end to end.

        A campaign parked at REVIEW_REQUIRED and sent back to DEDUPED walks the
        parser and all four gates again. The parse is served from cache when the
        brief has not changed - a database read, not a second model call - which
        is what makes re-entering this far back cheap enough to be the default
        answer to "the operator fixed something".
        """
        campaign_tasks.configure_providers(
            llm=_scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        )
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        pipeline.advance(campaign_id)
        assert _state(factory, campaign_id) == CampaignState.RECOMMENDED.value

        # Park it, as an operator resolving a review would find it, then take
        # the real REVIEW_REQUIRED -> DEDUPED edge rather than forcing DEDUPED
        # directly: the edge is the thing M5 added and the thing under test.
        _force_state(factory, campaign_id, CampaignState.REVIEW_REQUIRED)
        session = factory()
        try:
            transition_service.transition(
                session,
                entity_type="campaign",
                entity_id=campaign_id,
                to_state=CampaignState.DEDUPED,
                expected_from=CampaignState.REVIEW_REQUIRED,
                actor=Actor.human("operator"),
                reason="Re-parse requested by the operator.",
            )
            session.commit()
        finally:
            session.close()

        # No new model answers are queued: a second parse or a second ethical
        # review would raise on the exhausted script rather than pass.
        walk = pipeline.advance(campaign_id)

        assert walk.error is None
        assert walk.finished_in == CampaignState.RECOMMENDED.value

    def test_the_ethical_gate_can_be_re_driven_from_inside_itself(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """What a crash between the gate's two transitions leaves behind.

        ``campaign_tasks`` promises such a campaign is "visibly parked in the
        gate - a state an operator can see and re-drive". Until M5 there was
        nothing to re-drive it with, because the gate's entry transition had
        already happened and re-running it would be refused.
        """
        campaign_tasks.configure_providers(
            llm=_scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        )
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)
        campaign_tasks.parse_campaign(campaign_id)

        # Exactly what the entry transition does, and then nothing.
        _force_state(factory, campaign_id, CampaignState.ETHICAL_REVIEW)

        walk = pipeline.advance(campaign_id)
        assert walk.error is None
        assert walk.finished_in == CampaignState.RECOMMENDED.value


@pytest.mark.usefixtures("wired")
class TestAdvanceWithoutAPublishingCapability:
    def test_the_walk_parks_at_the_risk_gate_rather_than_guessing(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        """The state of the system today, asserted rather than assumed.

        No publisher adapter exists, so nobody can say whether an authorised
        path to publish exists. Both available guesses are wrong in expensive
        ways: OFFICIAL_API fabricates the capability the gate exists to check,
        and UNSUPPORTED is terminal - it would record REJECTED_RISK against
        every campaign because a later milestone has not shipped.

        So the walk stops inside RISK_REVIEW: a non-terminal state an operator
        can see, and one the same walk resumes from the moment M6 declares a
        capability.
        """
        pipeline.reset_publishing()
        campaign_tasks.configure_providers(
            llm=_scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        )
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)

        walk = pipeline.advance(campaign_id)

        assert walk.error is not None
        assert "publishing capability" in walk.error
        assert walk.finished_in == CampaignState.RISK_REVIEW.value
        assert not CAMPAIGN_MACHINE.is_terminal(walk.finished_in)

    def test_declaring_the_capability_resumes_the_same_campaign(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        healthy_account: uuid.UUID,
    ) -> None:
        pipeline.reset_publishing()
        campaign_tasks.configure_providers(
            llm=_scripted_llm(PARSED_SPEC.model_dump(mode="json"), APPROVING_VERDICT)
        )
        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        pipeline.advance(campaign_id)

        pipeline.configure_publishing(RiskContext(publish_mode=PublishMode.OFFICIAL_API))
        try:
            walk = pipeline.advance(campaign_id)
            assert walk.error is None
            assert walk.finished_in == CampaignState.RECOMMENDED.value
        finally:
            pipeline.reset_publishing()


@pytest.mark.usefixtures("wired")
def test_a_viable_spec_with_an_unread_clause_is_asked_of_the_gates_and_parks(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    healthy_account: uuid.UUID,
) -> None:
    """The teeth of the 2026-10-09 decision: walk the gates, and still park.

    The same spec that reaches ``RECOMMENDED`` elsewhere in this file, with one
    clause nobody could map added. Before the change it parked at the parse and
    no gate ever saw it. Now the ethical and legal gates both answer, and the
    *risk* gate is what parks it - `unparsed_clauses` is a HIGH factor, and one
    a human may release by name, which is the whole reason that park is a better
    place for it than the parse was.
    """
    incomplete = PARSED_SPEC.model_copy(
        update={"unparsed_clauses": ("Bonus terms negotiated case by case.",)}
    )
    campaign_tasks.configure_providers(
        llm=_scripted_llm(incomplete.model_dump(mode="json"), APPROVING_VERDICT)
    )
    campaign_id = _ingest(
        "Clip our launch stream. We pay $1.00 per 1000 views. Bonus terms vary. #ad", cleanup
    )
    campaign_tasks.dedupe_campaign(campaign_id)

    assert campaign_tasks.parse_campaign(campaign_id)["state"] == CampaignState.PARSED.value
    campaign_tasks.ethical_review_campaign(campaign_id)
    campaign_tasks.legal_review_campaign(campaign_id, (ContentType.CREATIVE_CLIP,))
    outcome = campaign_tasks.risk_review_campaign(
        campaign_id,
        (ContentType.CREATIVE_CLIP,),
        RiskContext(publish_mode=PublishMode.OFFICIAL_API),
    )

    assert outcome["state"] == CampaignState.REVIEW_REQUIRED.value
    assert _state(factory, campaign_id) == CampaignState.REVIEW_REQUIRED.value

    session = factory()
    try:
        reviews = (
            session.execute(
                select(EthicalReviewRow).where(EthicalReviewRow.campaign_id == campaign_id)
            )
            .scalars()
            .all()
        )
    finally:
        session.close()
    assert reviews, "the ethical gate was still never asked"


@pytest.mark.usefixtures("wired")
def test_an_unquantified_payout_cannot_be_recommended_even_past_the_risk_gate(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    healthy_account: uuid.UUID,
) -> None:
    """`payout_unquantified` is MEDIUM, so the risk gate lets it through.

    With no unparsed clause to raise HIGH, an unpriceable brief now reaches the
    economic engine, where before 2026-10-09 the parse had parked it. It must
    not come out the far side as RECOMMENDED.

    A guard was written on the scoring exit for exactly this and then removed:
    disabled, this test stayed green, because the engine cannot price an
    unquantified payout and routes it here itself. The test is kept and the
    guard is not - it is the behaviour that matters, and a second predicate
    beside the engine is a thing that drifts from it.
    """
    unpriceable = PARSED_SPEC.model_copy(
        update={"payout": PayoutTerms(model_type=PayoutModel.UNKNOWN)}
    )
    campaign_id = _run_to_scoring_with(
        unpriceable, cleanup, "Clip our show. We pay well, terms on request. #ad"
    )

    outcome = campaign_tasks.score_campaign(campaign_id)

    assert outcome["state"] == CampaignState.REVIEW_REQUIRED.value
    assert _state(factory, campaign_id) == CampaignState.REVIEW_REQUIRED.value
