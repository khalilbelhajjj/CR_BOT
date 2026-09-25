"""The board against a real database, and against the real control plane.

Two things can only be tested here, and both are the ones that would be
expensive to get wrong:

* **the buckets are a ``WHERE`` clause.** "Needs you" holding a campaign that
  needs nobody, or - worse - missing one that does, is a defect that looks like
  an empty queue rather than like an error. The counts are asserted against
  hand-placed rows in known states.
* **a press is a transaction.** The board's whole claim is that it decides
  nothing of its own: the button it draws was minted by ``ControlPlane``, and
  pressing it moves the campaign through the same state machine, spends the
  same one-shot token and writes the same audit row. That claim is only worth
  anything if it is asserted through the routes, so it is.

The CSRF header is asserted here too rather than in the unit file, because the
thing worth proving is that the *route* refuses - not that a helper returns
False.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete
from sqlalchemy.orm import Session, sessionmaker

from cros.api import board as board_api
from cros.control.dispatch import NullDispatcher
from cros.control.web import WebNotifier, board_control
from cros.core.domain.enums import ConfidenceLevel, ContentType, SaturationLevel, ScoreVerdict
from cros.core.domain.rules_spec import (
    PayoutModel,
    PayoutTerms,
    PublicationRules,
    RulesSpec,
)
from cros.core.economics.models import CampaignScore as Score
from cros.core.ports.brief_parser import ParseResult
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.board import board_store
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.models import Campaign, TelegramAction
from cros.infrastructure.postgres.scores import score_store
from cros.infrastructure.workers import guards

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC)
OPERATOR = 4242


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def wired(
    db_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """The routes commit for real, so they cannot use the rollback session."""
    from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch

    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)
    switch = PostgresKillSwitch(session_factory=factory)
    guards.set_kill_switch(switch)
    switch.deactivate(reason="test setup", actor="tests")
    yield
    switch.deactivate(reason="test teardown", actor="tests")
    guards.set_kill_switch(None)


@pytest.fixture
def cleanup(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
    created: list[uuid.UUID] = []
    yield created
    session = factory()
    try:
        if created:
            session.execute(delete(TelegramAction).where(TelegramAction.entity_id.in_(created)))
            session.execute(delete(Campaign).where(Campaign.id.in_(created)))
        session.commit()
    finally:
        session.close()


@pytest.fixture
def client(wired: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The routes only, mounted bare.

    ``create_app`` would drag in the lifespan and the correlation middleware,
    neither of which is what is under test, and both of which want settings
    this suite does not set.
    """
    from cros.core.config import get_settings

    # The board acts as somebody the *control plane* authorises, not as
    # somebody the board invented: the allowlist is the same one the phone
    # uses, so the test has to be on it for the press to be a real press.
    settings = get_settings().model_copy(
        update={"telegram_allowed_user_ids": frozenset({OPERATOR})}
    )
    monkeypatch.setattr(board_api, "board_user_id", lambda *_a, **_k: OPERATOR)
    monkeypatch.setattr(
        board_api,
        "board_control",
        lambda **_kwargs: board_control(
            settings=settings,
            notifier=WebNotifier(),
            dispatcher=NullDispatcher(),
            storage=None,
        ),
    )
    app = FastAPI()
    app.include_router(board_api.router)
    with TestClient(app) as test_client:
        yield test_client


def _campaign(
    session: Session,
    *,
    state: str,
    title: str = "a campaign",
    source: str = "listing:contentrewards.com",
    site_name: str | None = "Content Rewards",
) -> uuid.UUID:
    row = Campaign(
        source=source,
        external_id=f"ext-{uuid.uuid4().hex[:12]}",
        title=title,
        url=f"https://example.test/{uuid.uuid4().hex[:8]}",
        raw_brief=f"brief {uuid.uuid4().hex}",
        content_hash=uuid.uuid4().hex * 2,
        state=state,
        discovered_at=NOW - timedelta(hours=2),
        state_changed_at=NOW - timedelta(hours=1),
        extra={"site_name": site_name} if site_name else {},
    )
    session.add(row)
    session.flush()
    return row.id


# =============================================================================
# The store
# =============================================================================


def test_a_campaign_with_no_spec_is_on_the_board_and_says_nobody_read_it(
    db_session: Session,
) -> None:
    campaign_id = _campaign(db_session, state="DISCOVERED")
    row = board_store.get(db_session, campaign_id)
    assert row is not None
    assert row.parsed is False
    assert row.rate is None
    assert row.summary is None
    assert row.site_name == "Content Rewards"


def test_the_terms_on_the_board_are_the_terms_in_the_spec(db_session: Session) -> None:
    campaign_id = _campaign(db_session, state="REVIEW_REQUIRED")
    campaign_rules_store.save(
        db_session,
        campaign_id=campaign_id,
        result=ParseResult(
            rules=RulesSpec(
                summary="Clip the podcast.",
                payout=PayoutTerms(model_type="PER_THOUSAND_VIEWS", rate="1.75", pool_total="5000"),
                publication=PublicationRules(allowed_platforms=("tiktok", "instagram")),
            ),
            parser_version="test-1",
            model_id="test",
            content_hash=uuid.uuid4().hex,
        ),
    )
    db_session.flush()

    row = board_store.get(db_session, campaign_id)
    assert row is not None
    assert row.parsed is True
    assert str(row.rate) == "1.75"
    assert row.platforms == ("tiktok", "instagram")
    assert row.summary == "Clip the podcast."


def test_a_source_with_no_display_name_still_says_where_it_came_from(
    db_session: Session,
) -> None:
    """Never blank: a campaign whose origin the operator cannot see is one they
    cannot sanity-check."""
    campaign_id = _campaign(
        db_session, state="DISCOVERED", source="listing:whop.com", site_name=None
    )
    row = board_store.get(db_session, campaign_id)
    assert row is not None
    assert row.site_name == "whop.com"


def test_the_waiting_bucket_holds_what_is_waiting_on_a_person(db_session: Session) -> None:
    waiting = _campaign(db_session, state="REVIEW_REQUIRED")
    unread = _campaign(db_session, state="DISCOVERED")
    db_session.flush()

    ids = {row.campaign_id for row in board_store.page(db_session, bucket="waiting").rows}
    assert waiting in ids
    assert unread not in ids


def test_the_closed_bucket_excludes_everything_still_open(db_session: Session) -> None:
    dead = _campaign(db_session, state="HUMAN_REJECTED")
    alive = _campaign(db_session, state="DISCOVERED")
    db_session.flush()

    closed = {row.campaign_id for row in board_store.page(db_session, bucket="closed").rows}
    opened = {row.campaign_id for row in board_store.page(db_session, bucket="open").rows}
    assert dead in closed and dead not in opened
    assert alive in opened and alive not in closed


def test_the_total_is_counted_against_the_filter_not_read_off_the_page(
    db_session: Session,
) -> None:
    """A capped page would report its own length for ever, and an operator
    reading it would think a backlog of forty was a screenful."""
    for _ in range(3):
        _campaign(db_session, state="DISCOVERED")
    db_session.flush()

    page = board_store.page(db_session, bucket="unread", limit=1)
    assert len(page.rows) == 1
    assert page.total >= 3
    assert page.next_offset == 1


def test_search_matches_the_title_and_not_the_brief(db_session: Session) -> None:
    """Grepping the brief would find campaigns by words nobody can see on the
    card, which reads as the filter being broken."""
    found = _campaign(db_session, state="DISCOVERED", title="Yomi Denzel clipping")
    other = _campaign(db_session, state="DISCOVERED", title="Something else")
    db_session.flush()

    ids = {row.campaign_id for row in board_store.page(db_session, search="yomi").rows}
    assert found in ids
    assert other not in ids


# =============================================================================
# The routes
# =============================================================================


def test_the_page_renders_with_real_rows(
    client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    session = factory()
    try:
        campaign_id = _campaign(session, state="DISCOVERED", title="A board row")
        session.commit()
    finally:
        session.close()
    cleanup.append(campaign_id)

    response = client.get("/board", params={"bucket": "unread"})
    assert response.status_code == 200
    assert "A board row" in response.text


def test_the_json_carries_the_same_rows_as_the_page(
    client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    session = factory()
    try:
        campaign_id = _campaign(session, state="DISCOVERED")
        session.commit()
    finally:
        session.close()
    cleanup.append(campaign_id)

    payload = client.get("/board.json", params={"bucket": "unread"}).json()
    assert any(row["campaign_id"] == str(campaign_id) for row in payload["rows"])
    assert payload["counts"]["unread"] >= 1


def test_a_scored_campaigns_confidence_is_a_word_not_a_number(
    client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """``confidence`` is ``NO_DATA``/``LOW``/``MEDIUM``/``HIGH`` (SPEC 46's
    "no fabricated numbers" rule) - never a float. ``_row_json`` fed it through
    the same ``_num()`` helper as the money fields and every row with a score
    turned the whole page into a 500."""
    session = factory()
    try:
        campaign_id = _campaign(session, state="REVIEW_REQUIRED")
        score_store.record(
            session,
            campaign_id=campaign_id,
            rules_content_hash="a" * 64,
            score=Score(
                verdict=ScoreVerdict.UNSCOREABLE,
                content_type=ContentType.DIRECT_CLIP,
                payout_model=PayoutModel.PER_THOUSAND_VIEWS,
                currency="USD",
                cost_per_clip=None,
                revenue_per_unit=None,
                margin_per_unit=None,
                break_even_views=None,
                brief_minimum_views=None,
                capacity_posts=None,
                saturation=SaturationLevel.UNKNOWN,
                confidence=ConfidenceLevel.NO_DATA,
                observation_count=0,
                expected_value=None,
                factors=(),
                policy_version="test",
                scored_at=NOW,
            ),
        )
        session.commit()
    finally:
        session.close()
    cleanup.append(campaign_id)

    response = client.get("/board.json", params={"bucket": "waiting"})
    assert response.status_code == 200
    row = next(r for r in response.json()["rows"] if r["campaign_id"] == str(campaign_id))
    assert row["score"]["confidence"] == "NO_DATA"


def test_a_scored_campaigns_expected_value_is_a_number_not_a_money(
    client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """``expected_value`` is the one field on ``CampaignScore`` that is a
    ``Money``, not a plain ``Decimal`` - every other figure ``_row_json`` reads
    comes pre-reduced off ``board_store``'s query. Found the same way as the
    ``confidence`` defect above and by the same mechanism: nothing populated
    this field with a real value until a campaign had matured observations."""
    from cros.core.ports.usage import Money

    session = factory()
    try:
        campaign_id = _campaign(session, state="REVIEW_REQUIRED")
        score_store.record(
            session,
            campaign_id=campaign_id,
            rules_content_hash="b" * 64,
            score=Score(
                verdict=ScoreVerdict.VIABLE,
                content_type=ContentType.DIRECT_CLIP,
                payout_model=PayoutModel.PER_THOUSAND_VIEWS,
                currency="USD",
                cost_per_clip=None,
                revenue_per_unit=None,
                margin_per_unit=None,
                break_even_views=2000,
                brief_minimum_views=None,
                capacity_posts=None,
                saturation=SaturationLevel.LOW,
                confidence=ConfidenceLevel.LOW,
                observation_count=3,
                expected_value=Money(Decimal("12.50")),
                factors=(),
                policy_version="test",
                scored_at=NOW,
            ),
        )
        session.commit()
    finally:
        session.close()
    cleanup.append(campaign_id)

    response = client.get("/board.json", params={"bucket": "waiting"})
    assert response.status_code == 200
    row = next(r for r in response.json()["rows"] if r["campaign_id"] == str(campaign_id))
    assert row["score"]["expected_value"] == 12.50


def test_a_scored_campaigns_decision_is_its_verdict(
    client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """``CampaignScore`` has no ``decision`` field - it is ``verdict``. The same
    getattr-default shape as ``confidence`` and ``expected_value`` above, found
    the same way, except this one had no test at all: every card's "decision"
    silently read as ``""`` instead of the verdict CROS actually reached."""
    session = factory()
    try:
        campaign_id = _campaign(session, state="REVIEW_REQUIRED")
        score_store.record(
            session,
            campaign_id=campaign_id,
            rules_content_hash="c" * 64,
            score=Score(
                verdict=ScoreVerdict.VIABLE,
                content_type=ContentType.DIRECT_CLIP,
                payout_model=PayoutModel.PER_THOUSAND_VIEWS,
                currency="USD",
                cost_per_clip=None,
                revenue_per_unit=None,
                margin_per_unit=None,
                break_even_views=None,
                brief_minimum_views=None,
                capacity_posts=None,
                saturation=SaturationLevel.UNKNOWN,
                confidence=ConfidenceLevel.NO_DATA,
                observation_count=0,
                expected_value=None,
                factors=(),
                policy_version="test",
                scored_at=NOW,
            ),
        )
        session.commit()
    finally:
        session.close()
    cleanup.append(campaign_id)

    response = client.get("/board.json", params={"bucket": "waiting"})
    assert response.status_code == 200
    row = next(r for r in response.json()["rows"] if r["campaign_id"] == str(campaign_id))
    assert row["score"]["decision"] == "VIABLE"


def test_opening_a_campaign_mints_the_buttons_its_state_allows(
    client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    session = factory()
    try:
        campaign_id = _campaign(session, state="REVIEW_REQUIRED")
        session.commit()
    finally:
        session.close()
    cleanup.append(campaign_id)

    payload = client.get(f"/board/campaign/{campaign_id}").json()
    assert payload["buttons"], "a parked campaign must offer the operator something"
    assert payload["card"]
    assert payload["row"]["state"] == "REVIEW_REQUIRED"


def test_a_campaign_that_does_not_exist_is_a_404(client: TestClient) -> None:
    assert client.get(f"/board/campaign/{uuid.uuid4()}").status_code == 404


def test_a_press_without_the_header_changes_nothing(
    client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """The one that matters. Loopback stops a stranger; it does not stop
    somebody else's tab aiming the operator's own browser at this port."""
    session = factory()
    try:
        campaign_id = _campaign(session, state="REVIEW_REQUIRED")
        session.commit()
    finally:
        session.close()
    cleanup.append(campaign_id)

    action_id = client.get(f"/board/campaign/{campaign_id}").json()["buttons"][0]["action_id"]
    refused = client.post("/board/press", json={"action_id": action_id})
    assert refused.status_code == 403

    session = factory()
    try:
        assert session.get(Campaign, campaign_id).state == "REVIEW_REQUIRED"
    finally:
        session.close()


def test_a_press_with_the_header_moves_the_campaign_through_the_control_plane(
    client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    session = factory()
    try:
        campaign_id = _campaign(session, state="REVIEW_REQUIRED")
        session.commit()
    finally:
        session.close()
    cleanup.append(campaign_id)

    buttons = client.get(f"/board/campaign/{campaign_id}").json()["buttons"]
    rerun = next(button for button in buttons if "Re-run" in button["label"])
    outcome = client.post(
        "/board/press",
        json={"action_id": rerun["action_id"]},
        headers={board_api.TOKEN_HEADER: board_api.board_token()},
    ).json()

    assert outcome["applied"] is True
    assert outcome["from_state"] == "REVIEW_REQUIRED"
    session = factory()
    try:
        assert session.get(Campaign, campaign_id).state != "REVIEW_REQUIRED"
    finally:
        session.close()


def test_a_button_pressed_twice_is_spent_the_second_time(
    client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """A page left open is scrollback with a different name."""
    session = factory()
    try:
        campaign_id = _campaign(session, state="REVIEW_REQUIRED")
        session.commit()
    finally:
        session.close()
    cleanup.append(campaign_id)

    buttons = client.get(f"/board/campaign/{campaign_id}").json()["buttons"]
    rerun = next(button for button in buttons if "Re-run" in button["label"])
    headers = {board_api.TOKEN_HEADER: board_api.board_token()}
    first = client.post("/board/press", json={"action_id": rerun["action_id"]}, headers=headers)
    second = client.post("/board/press", json={"action_id": rerun["action_id"]}, headers=headers)

    assert first.json()["applied"] is True
    assert second.json()["applied"] is False
    assert second.status_code == 200, "a spent button is an ordinary event, not an error"


def test_an_answer_to_no_question_is_said_plainly_rather_than_raised(
    client: TestClient,
) -> None:
    outcome = client.post(
        "/board/answer",
        json={"chat_id": -777, "message_id": 999999, "text": "a reason"},
        headers={board_api.TOKEN_HEADER: board_api.board_token()},
    )
    assert outcome.status_code == 200
    assert outcome.json()["matched"] is False


def test_an_empty_answer_is_refused_before_anything_is_claimed(client: TestClient) -> None:
    outcome = client.post(
        "/board/answer",
        json={"chat_id": -777, "message_id": 1, "text": "   "},
        headers={board_api.TOKEN_HEADER: board_api.board_token()},
    )
    assert outcome.status_code == 400


# =============================================================================
# The verdict on a campaign the scoring gate never reached
# =============================================================================


def test_a_parked_campaign_is_priced_even_though_no_score_was_ever_stored(
    db_session: Session,
) -> None:
    """Only testable here: the fallback is "no row in campaign_scores", and a
    fake cannot be wrong about that.

    Reported as "y a pas tous des scores sur eux" on 2026-09-25, when 81 of the
    82 campaigns at REVIEW_REQUIRED showed no number at all - the board read the
    scoring gate's row and stopped, and a campaign parked before that gate has
    none. The spec was on file the whole time and the engine is pure.
    """
    campaign_id = _campaign(db_session, state="REVIEW_REQUIRED")
    campaign_rules_store.save(
        db_session,
        campaign_id=campaign_id,
        result=ParseResult(
            rules=RulesSpec(
                summary="Clip the podcast.",
                payout=PayoutTerms(
                    model_type="PER_THOUSAND_VIEWS", rate="1.75", minimum_views=2000
                ),
                publication=PublicationRules(allowed_platforms=("tiktok",)),
            ),
            parser_version="test-1",
            model_id="test",
            content_hash=uuid.uuid4().hex,
        ),
    )
    db_session.flush()

    row = board_store.get(db_session, campaign_id)

    assert row is not None
    assert score_store.current(db_session, campaign_id) is None
    assert row.view.score is not None
    # The whole point of the flag: the figure is real, and it is not the gate's.
    assert row.view.score_is_estimate is True


def test_a_stored_score_is_preferred_to_an_estimate_and_is_not_flagged_as_one(
    db_session: Session,
) -> None:
    """The gate's own verdict is the audited one, so it wins wherever it exists
    - an estimate must never quietly displace it."""
    campaign_id = _campaign(db_session, state="RECOMMENDED")
    campaign_rules_store.save(
        db_session,
        campaign_id=campaign_id,
        result=ParseResult(
            rules=RulesSpec(
                payout=PayoutTerms(model_type="PER_THOUSAND_VIEWS", rate="1.75"),
                publication=PublicationRules(allowed_platforms=("tiktok",)),
            ),
            parser_version="test-1",
            model_id="test",
            content_hash=uuid.uuid4().hex,
        ),
    )
    score_store.record(
        db_session,
        campaign_id=campaign_id,
        rules_content_hash="b" * 64,
        score=Score(
            verdict=ScoreVerdict.VIABLE,
            content_type=ContentType.CREATIVE_CLIP,
            payout_model=PayoutModel.PER_THOUSAND_VIEWS,
            currency="USD",
            cost_per_clip=None,
            revenue_per_unit=None,
            margin_per_unit=None,
            break_even_views=4242,
            brief_minimum_views=None,
            capacity_posts=None,
            saturation=SaturationLevel.UNKNOWN,
            confidence=ConfidenceLevel.NO_DATA,
            observation_count=0,
            expected_value=None,
            factors=(),
            policy_version="test+000000000000",
            scored_at=NOW,
        ),
    )
    db_session.flush()

    row = board_store.get(db_session, campaign_id)

    assert row is not None
    assert row.view.score is not None
    assert row.view.score.break_even_views == 4242
    assert row.view.score_is_estimate is False


def test_a_campaign_nobody_read_is_priced_by_nothing(db_session: Session) -> None:
    """No spec, no estimate - and not an error either. The board already says
    "not read yet" in the slot where the rate would be."""
    campaign_id = _campaign(db_session, state="DISCOVERED")

    row = board_store.get(db_session, campaign_id)

    assert row is not None
    assert row.view.score is None
    assert row.view.score_is_estimate is False
