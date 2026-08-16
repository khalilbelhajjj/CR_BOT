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
)
from cros.core.domain.events import EventType
from cros.core.domain.rules_spec import (
    PayoutModel,
    PayoutTerms,
    PublicationRules,
    RulesSpec,
)
from cros.core.errors import CrosError
from cros.core.policies import load_economic_policy
from cros.core.risk import RiskContext
from cros.infrastructure.fakes import FakeLLMClient
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import Account, Campaign, CampaignRules, Cost, Event
from cros.infrastructure.postgres.models import CampaignScore as CampaignScoreRow
from cros.infrastructure.postgres.models import EthicalReview as EthicalReviewRow
from cros.infrastructure.postgres.scores import score_store
from cros.infrastructure.workers import campaign_tasks, guards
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
            niche="fitness",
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
            assert RulesSpec.model_validate(rows[0].rules_spec) == PARSED_SPEC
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
        """Parked rather than abandoned: a tier ladder is a gap in CROS."""
        tiered = PARSED_SPEC.model_copy(
            update={
                "payout": PayoutTerms(model_type=PayoutModel.TIERED, rate=Decimal("2")),
            }
        )
        campaign_id = _run_to_scoring_with(
            tiered,
            cleanup,
            "Edit our podcast into shorts. Payment rises with views. Include #ad please.",
        )

        outcome = campaign_tasks.score_campaign(campaign_id)
        assert outcome["state"] == CampaignState.REVIEW_REQUIRED.value

        session = factory()
        try:
            row = session.execute(
                select(CampaignScoreRow).where(CampaignScoreRow.campaign_id == campaign_id)
            ).scalar_one()
            assert row.verdict == ScoreVerdict.UNSCOREABLE.value
            codes = {factor["code"] for factor in row.factors}
            assert "payout_tiered_unmodelled" in codes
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

    def test_an_incomplete_spec_parks_the_campaign(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """An unquantified payout must not reach the economic engine."""
        vague = RulesSpec(unparsed_clauses=("Bonus terms negotiated case by case.",))
        llm = _scripted_llm(vague.model_dump(mode="json"))
        campaign_tasks.configure_providers(llm=llm)

        campaign_id = _ingest(CLEAN_BRIEF, cleanup)
        campaign_tasks.dedupe_campaign(campaign_id)

        outcome = campaign_tasks.parse_campaign(campaign_id)

        assert outcome["state"] == CampaignState.REVIEW_REQUIRED.value
        assert _state(factory, campaign_id) == CampaignState.REVIEW_REQUIRED.value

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
        assert outcome["state"] == CampaignState.REVIEW_REQUIRED.value

        session = factory()
        try:
            row = session.execute(
                select(CampaignRules).where(CampaignRules.campaign_id == campaign_id)
            ).scalar_one()
            spec = RulesSpec.model_validate(row.rules_spec)
            assert spec.unparsed_clauses == (CLEAN_BRIEF,)
            assert not spec.permits_content_type(ContentType.DIRECT_CLIP)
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
