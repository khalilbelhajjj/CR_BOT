"""Releasing a deterministic ethical finding, against a real database.

The unit tests prove the release is computed correctly. What only a database
shows is the part that was actually broken: that pressing the button *moves*
the campaign, that the second run of the gate reads the release rather than the
cached park, and that a campaign parked for anything else is offered nothing.

The scenario is the real one. A brief that says "do not use #crypto" trips
``crypto_assets``, the model says so and cannot clear it, and the campaign
parks. Before this existed, every route out of that state led back into it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from cros.core.domain.enums import CampaignState, Verdict
from cros.core.domain.events import Actor, EventType
from cros.core.domain.rules_spec import ContentConstraints, PayoutModel, PayoutTerms, RulesSpec
from cros.core.errors import CrosError
from cros.core.ethical.gate import EthicalGate
from cros.core.policies.loader import EthicalPolicy, PolicyCategory
from cros.infrastructure.fakes import FakeBriefParser, FakeLLMClient
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.ethical_reviews import gate_clearance_store
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import Campaign, Cost, Event, GateClearance
from cros.infrastructure.postgres.models import EthicalReview as EthicalReviewRow
from cros.infrastructure.workers import campaign_tasks, guards
from cros.infrastructure.workers.tasks import ingest_campaign

pytestmark = pytest.mark.integration

#: **The policy these tests screen against, and why it is not the shipped one.**
#: What is under test is the *release mechanism* - that a deterministic finding
#: can be cleared, that the clearance moves the campaign, that the second run
#: of the gate reads it. None of that is a claim about which subjects CROS
#: happens to refuse this month, and the shipped file is exactly the kind of
#: thing an operator edits: when the nine REVIEW_REQUIRED categories were
#: removed on 2026-08-26, eight tests of a mechanism nobody had touched went
#: red. A test that breaks when a policy is edited is testing the policy.
CLEARANCE_POLICY = EthicalPolicy(
    policy_version="test-1.0",
    content_digest="0" * 64,
    categories=(
        PolicyCategory(
            id="crypto_assets",
            label="Crypto assets and token promotion",
            verdict=Verdict.REVIEW_REQUIRED,
            rationale="A deferring category, which is what a release is for.",
            patterns=[r"\b(crypto(currency)?|bitcoin|ethereum|altcoins?)\b", r"\b(nft|web3)\b"],
        ),
    ),
)


def _gate(llm: FakeLLMClient) -> EthicalGate:
    """The real gate, over the policy above rather than the shipped one."""
    return EthicalGate(llm, policy=CLEARANCE_POLICY)


#: The brief that started all this: crypto appears once, as a prohibition.
FORBIDS_CRYPTO = (
    "Make short vertical edits of our running shoe. We pay $2 per 1000 views. "
    "Use #ad in every caption. Do not use #crypto or #nft under any circumstances."
)

#: The same brief with the tag list parsed off it, which is what makes the
#: masking applicable: the gate can only mask what the parser recorded.
PARSED_SPEC = RulesSpec(
    advertiser="Acme",
    summary="Short vertical edits of a running shoe.",
    payout=PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("2")),
    content=ContentConstraints(
        required_hashtags=("#ad",),
        forbidden_hashtags=("#crypto", "#nft"),
    ),
)

#: The same spec with nothing recorded about tags - a parse that did not notice
#: the prohibition, which is what the clearance exists for.
SPEC_WITHOUT_TAGS = PARSED_SPEC.model_copy(update={"content": ContentConstraints()})

APPROVING_VERDICT = {"verdict": "APPROVE", "reasoning": "The brief forbids it; it is not about it."}


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def wired(
    db_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)
    guards.set_kill_switch(PostgresKillSwitch(session_factory=factory))
    yield
    guards.set_kill_switch(None)
    campaign_tasks.reset_providers()


@pytest.fixture
def cleanup(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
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


def _llm(*payloads: dict[str, Any]) -> FakeLLMClient:
    llm = FakeLLMClient(model_id="scripted-model-1")
    for payload in payloads:
        llm.queue_json(payload)
    return llm


def _park_on_crypto(
    cleanup: list[uuid.UUID],
    *,
    spec: RulesSpec = SPEC_WITHOUT_TAGS,
    verdict: dict[str, Any] | None = None,
) -> uuid.UUID:
    """Drive a brief to the parked state the release is the answer to."""
    llm = _llm(verdict or APPROVING_VERDICT)
    campaign_tasks.configure_providers(
        llm=llm,
        parser=_parser(spec),
        gate=_gate(llm),
    )
    result = ingest_campaign(
        source="test-source",
        external_id=f"ext-{uuid.uuid4().hex[:12]}",
        title="Running shoe campaign",
        raw_brief=FORBIDS_CRYPTO,
        advertiser="Acme",
    )
    campaign_id = uuid.UUID(str(result["campaign_id"]))
    cleanup.append(campaign_id)

    campaign_tasks.dedupe_campaign(campaign_id)
    campaign_tasks.parse_campaign(campaign_id)
    campaign_tasks.ethical_review_campaign(campaign_id)
    return campaign_id


def _parser(spec: RulesSpec) -> FakeBriefParser:
    """The shipped fake, told what to answer.

    The forbidden tags have to be on the *spec* and not only in the brief: the
    mask reads what the parser recorded, which is the honest constraint - CROS
    cannot mask a prohibition nobody parsed.
    """
    return FakeBriefParser(spec_factory=lambda _: spec)


def _state(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> str:
    session = factory()
    try:
        row = session.get(Campaign, campaign_id)
        assert row is not None
        return row.state
    finally:
        session.close()


class TestTheDeadEnd:
    """What the state looked like before, proved rather than remembered."""

    def test_a_prohibition_parks_the_campaign(
        self, wired: None, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _park_on_crypto(cleanup)

        assert _state(factory, campaign_id) == CampaignState.REVIEW_REQUIRED.value

    def test_the_model_agreeing_does_not_release_it(
        self, wired: None, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The invariant that makes the human release necessary.

        The model said APPROVE and read the brief correctly. The verdict is
        still REVIEW_REQUIRED, because a model may harden and never soften.
        """
        campaign_id = _park_on_crypto(cleanup)

        session = factory()
        try:
            review = session.execute(
                select(EthicalReviewRow).where(EthicalReviewRow.campaign_id == campaign_id)
            ).scalar_one()
            assert review.verdict == Verdict.REVIEW_REQUIRED.value
            assert review.categories["model_verdict"] == "APPROVE"
        finally:
            session.close()


class TestReleasing:
    def test_the_release_moves_the_campaign_back_into_the_gate(
        self, wired: None, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _park_on_crypto(cleanup)

        result = campaign_tasks.clear_findings(
            campaign_id,
            reason="The only mention is the brief forbidding the tag.",
            actor=Actor.human("42"),
        )

        assert result["cleared"] == ["crypto_assets"]
        assert _state(factory, campaign_id) == CampaignState.ETHICAL_REVIEW.value

    def test_the_gate_then_passes_it(
        self, wired: None, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The whole point: the loop is no longer a loop.

        A second model answer is queued because the release changes the
        question, so the cached park is deliberately not reused.
        """
        campaign_id = _park_on_crypto(cleanup)
        llm = _llm(APPROVING_VERDICT)
        campaign_tasks.configure_providers(
            llm=llm, parser=_parser(SPEC_WITHOUT_TAGS), gate=_gate(llm)
        )

        campaign_tasks.clear_findings(
            campaign_id, reason="Checked: it is a prohibition.", actor=Actor.human("42")
        )
        state = campaign_tasks.resume_ethical_review(campaign_id)["state"]

        assert state == CampaignState.LEGAL_REVIEW.value

    def test_it_is_recorded_with_its_reason_and_its_author(
        self, wired: None, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _park_on_crypto(cleanup)

        campaign_tasks.clear_findings(
            campaign_id, reason="A prohibition, not a subject.", actor=Actor.human("42")
        )

        session = factory()
        try:
            row = session.execute(
                select(GateClearance).where(GateClearance.campaign_id == campaign_id)
            ).scalar_one()
            assert row.categories == {"cleared": ["crypto_assets"]}
            assert row.reason == "A prohibition, not a subject."
            assert row.cleared_by == "HUMAN:42"

            kinds = {
                event.event_type
                for event in session.execute(
                    select(Event).where(Event.entity_id == campaign_id)
                ).scalars()
            }
            assert EventType.ETHICAL_FLAG_CLEARED.value in kinds
        finally:
            session.close()

    def test_an_empty_reason_is_refused(
        self, wired: None, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _park_on_crypto(cleanup)

        with pytest.raises(CrosError, match="needs a reason"):
            campaign_tasks.clear_findings(campaign_id, reason="   ", actor=Actor.human("42"))

        assert _state(factory, campaign_id) == CampaignState.REVIEW_REQUIRED.value

    def test_a_finding_that_did_not_fire_cannot_be_released(
        self, wired: None, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _park_on_crypto(cleanup)

        with pytest.raises(CrosError, match="Not releasable"):
            campaign_tasks.clear_findings(
                campaign_id,
                reason="-",
                actor=Actor.human("42"),
                categories=["gambling"],
            )

    def test_it_does_not_carry_to_a_re_parsed_brief(
        self, wired: None, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The scope that matters most.

        A release is about the words somebody read. Nobody read the new ones,
        so a clearance keyed on a different content hash does not apply.
        """
        campaign_id = _park_on_crypto(cleanup)
        campaign_tasks.clear_findings(campaign_id, reason="Checked.", actor=Actor.human("42"))

        session = factory()
        try:
            still_applies = gate_clearance_store.categories_for(
                session,
                campaign_id=campaign_id,
                content_hash="a" * 64,
                policy_version="whatever-1.0",
            )
        finally:
            session.close()

        assert still_applies == ()


class TestWhatIsNotOffered:
    def test_a_campaign_parked_for_something_else_has_nothing_to_release(
        self, wired: None, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """An unpriceable payout is not an ethical finding.

        The button must not appear here: it would promise a fix for a problem
        it has no bearing on. Nothing has asked the ethical gate about this
        campaign yet, which is the emptiest version of that case and the one a
        naive implementation - "parked plus REVIEW_REQUIRED means clearable" -
        gets wrong.
        """
        unpriceable = PARSED_SPEC.model_copy(
            update={"payout": PayoutTerms(model_type=PayoutModel.UNKNOWN)}
        )
        llm = _llm(APPROVING_VERDICT)
        campaign_tasks.configure_providers(llm=llm, parser=_parser(unpriceable), gate=_gate(llm))
        result = ingest_campaign(
            source="test-source",
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title="Unpriceable campaign",
            raw_brief="Make videos. We pay well.",
            advertiser="Acme",
        )
        campaign_id = uuid.UUID(str(result["campaign_id"]))
        cleanup.append(campaign_id)
        campaign_tasks.dedupe_campaign(campaign_id)
        # **PARSED, not REVIEW_REQUIRED, since 2026-10-09**: an incomplete spec
        # walks the gates and parks after them. What this test needs is
        # unchanged and is the reason it stops here - no gate has run, so there
        # is no ethical review on file and nothing can be releasable.
        assert campaign_tasks.parse_campaign(campaign_id)["state"] == CampaignState.PARSED.value

        session = factory()
        try:
            findings = campaign_tasks.clearable_findings(
                session, campaign_id, policy=campaign_tasks._require_gate().policy
            )
        finally:
            session.close()

        assert findings == ()

    def test_a_brief_whose_tags_were_parsed_never_parks_at_all(
        self, wired: None, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The other half of the fix, and the one that should fire most often.

        When the parser records the forbidden tags, the deterministic layer
        never sees the word, so no human is ever asked about it.
        """
        campaign_id = _park_on_crypto(cleanup, spec=PARSED_SPEC)

        assert _state(factory, campaign_id) == CampaignState.LEGAL_REVIEW.value
