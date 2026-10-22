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
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete
from sqlalchemy.orm import Session, sessionmaker

from cros.api import board as board_api
from cros.campaign.external_rules.detector import detect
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
from cros.core.scoring.models import Recommendation, RulesetState
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.board import board_store
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.external_rulesets import external_ruleset_store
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
    # somebody the board invented, so the test has to be on that list for the
    # press to be a real press.
    settings = get_settings().model_copy(update={"control_operator_ids": frozenset({OPERATOR})})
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


def _extra(site_name: str | None, materials: list[list[str]] | None) -> dict[str, Any]:
    """What discovery hangs off a campaign, as the stores actually write it."""
    extra: dict[str, Any] = {}
    if site_name:
        extra["site_name"] = site_name
    if materials:
        extra["materials"] = materials
    return extra


def _campaign(
    session: Session,
    *,
    state: str,
    title: str = "a campaign",
    source: str = "listing:contentrewards.com",
    site_name: str | None = "Content Rewards",
    materials: list[list[str]] | None = None,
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
        extra=_extra(site_name, materials),
    )
    session.add(row)
    session.flush()
    return row.id


def _spec(session: Session, campaign_id: uuid.UUID, **fields: Any) -> None:
    """A spec on file, so there is something to price.

    Priced rather than parked: the 0-100 decision is ``None`` without a spec, and
    most of what is worth asserting about it needs one.
    """
    campaign_rules_store.save(
        session,
        campaign_id=campaign_id,
        result=ParseResult(
            rules=RulesSpec(
                summary=str(fields.get("summary", "Clip the podcast.")),
                payout=PayoutTerms(model_type="PER_THOUSAND_VIEWS", rate="1.75"),
                publication=PublicationRules(allowed_platforms=("tiktok",)),
            ),
            parser_version="test-1",
            model_id="test",
            content_hash=uuid.uuid4().hex,
        ),
    )
    session.flush()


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
    # "Approve" since 2026-09-26, and from REVIEW_REQUIRED that is the release
    # back into the gates - there is no transition from here to HUMAN_APPROVED
    # and there must not be one. Found by label because that is what the
    # operator presses; which action it is, is asserted in the control-plane
    # suite.
    rerun = next(button for button in buttons if button["label"] == "Approve")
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
    rerun = next(button for button in buttons if button["label"] == "Approve")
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


# =============================================================================
# Going and looking now, and the board noticing on its own
#
# The operator asked for both on 2026-09-26: a button that refreshes, and new
# campaigns appearing without anybody being asked to run anything. The button is
# `POST /board/refresh` and "appearing" is `GET /board/pulse`, which an open tab
# compares against the fingerprint it was served with.
# =============================================================================


def _headers() -> dict[str, str]:
    """The header the page is served with, which every mutating route demands."""
    return {board_api.TOKEN_HEADER: board_api.board_token()}


class TestThePulse:
    def test_the_fingerprint_changes_when_a_campaign_arrives(
        self, client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """What the reload rests on. A board that gained a campaign and reports
        the same fingerprint is a tab that never redraws."""
        before = client.get("/board/pulse").json()

        session = factory()
        try:
            cleanup.append(_campaign(session, state="DISCOVERED"))
            session.commit()
        finally:
            session.close()

        after = client.get("/board/pulse").json()

        assert after["fingerprint"] != before["fingerprint"]
        assert after["counts"]["unread"] == before["counts"]["unread"] + 1

    def test_asking_twice_over_an_unchanged_board_answers_the_same_thing(
        self, client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The other half: a fingerprint that moved on its own would reload the
        page every fifteen seconds for ever."""
        session = factory()
        try:
            cleanup.append(_campaign(session, state="REVIEW_REQUIRED"))
            session.commit()
        finally:
            session.close()

        first = client.get("/board/pulse").json()
        second = client.get("/board/pulse").json()

        assert first["fingerprint"] == second["fingerprint"]
        assert first["at"] != second["at"], "the timestamp is not part of the comparison"

    def test_it_is_a_read_and_needs_no_token(self, client: TestClient) -> None:
        """Same fence as /board.json - the bind address. It carries counts and
        two timestamps and nothing about any campaign."""
        response = client.get("/board/pulse")

        assert response.status_code == 200
        assert set(response.json()) == {
            "at",
            "fingerprint",
            "counts",
            "newest_discovery",
            "latest_change",
        }


class TestGoingAndLookingNow:
    @staticmethod
    def _capture(monkeypatch: pytest.MonkeyPatch) -> list[str]:
        """Every task name the route publishes, without a broker in sight."""
        from cros.infrastructure.workers.celery_app import celery_app

        sent: list[str] = []

        def send(name: str, *_args: object, **_kwargs: object) -> None:
            sent.append(name)

        monkeypatch.setattr(celery_app, "send_task", send)
        return sent

    @staticmethod
    def _watching(monkeypatch: pytest.MonkeyPatch, **switches: object) -> None:
        """What this deployment watches, decided by the test rather than by the
        developer's .env - which is the difference between asserting behaviour
        and asserting a local configuration."""
        from cros.core.config import get_settings

        settings = get_settings().model_copy(update=switches)
        monkeypatch.setattr(board_api, "get_settings", lambda: settings)

    def test_a_press_dispatches_the_sources_this_deployment_watches(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = self._capture(monkeypatch)
        self._watching(
            monkeypatch,
            listing_discovery_enabled=True,
            site_scrape_enabled=True,
            discovery_poll_enabled=False,
        )

        outcome = client.post("/board/refresh", json={}, headers=_headers()).json()

        assert sent == [
            "cros.critical.poll_listings",
            "cros.critical.scrape_sites",
            # The step that *reads* what the two scrapes found, brought forward
            # with them. Last, so an ingest is ahead of the walk that wants it.
            "cros.default.sweep",
        ]
        assert outcome["swept"] is True
        assert "by themselves" in outcome["message"]

    def test_a_source_that_is_switched_off_is_reported_not_silently_skipped(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ "Refresh found nothing" and "nothing was looked at" are different
        answers, and only one of them is worth pressing again."""
        self._capture(monkeypatch)
        self._watching(
            monkeypatch,
            listing_discovery_enabled=True,
            site_scrape_enabled=False,
            discovery_poll_enabled=False,
        )

        outcome = client.post("/board/refresh", json={}, headers=_headers()).json()

        off = {item["what"]: item["why"] for item in outcome["skipped"]}
        assert "CROS_SITE_SCRAPE_ENABLED is off" in " ".join(off.values())
        assert any("aggregator" in what for what in off)
        assert "Not looked at" in outcome["message"]

    def test_a_deployment_watching_nothing_says_so(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = self._capture(monkeypatch)
        self._watching(
            monkeypatch,
            listing_discovery_enabled=False,
            site_scrape_enabled=False,
            discovery_poll_enabled=False,
        )

        outcome = client.post("/board/refresh", json={}, headers=_headers()).json()

        assert outcome["queued"] == []
        assert "Nothing is being watched" in outcome["message"]
        # The sweep still runs: what is already on the board can still be read,
        # and a deployment that watches no source is the one most likely to have
        # a backlog nobody has walked.
        assert sent == ["cros.default.sweep"]

    def test_a_press_without_the_header_looks_at_nothing(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It spends - a scrape fetches pages and the sweep walks a campaign
        through a model - so it is refused exactly as a decision is."""
        sent = self._capture(monkeypatch)

        refused = client.post("/board/refresh", json={})

        assert refused.status_code == 403
        assert sent == []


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


def test_a_page_reads_the_shared_scoring_facts_once_and_prices_the_same(
    db_session: Session,
) -> None:
    """The board prices every card on one session; the account inventory, the
    day's budget and the view history are the same for all of them and were
    read once per card - 421 queries for 60 cards on 2026-10-22. Read once per
    session now, and a shared read must not change any price."""
    from sqlalchemy import event

    from cros.core.policies import load_economic_policy
    from cros.infrastructure.workers.campaign_tasks import estimate_score

    ids = []
    for rate in ("1.75", "3"):
        campaign_id = _campaign(db_session, state="REVIEW_REQUIRED")
        campaign_rules_store.save(
            db_session,
            campaign_id=campaign_id,
            result=ParseResult(
                rules=RulesSpec(
                    payout=PayoutTerms(model_type="PER_THOUSAND_VIEWS", rate=rate),
                    publication=PublicationRules(allowed_platforms=("tiktok",)),
                ),
                parser_version="test-1",
                model_id="test",
                content_hash=uuid.uuid4().hex,
            ),
        )
        ids.append(campaign_id)
    db_session.flush()
    now = datetime.now(UTC)
    policy = load_economic_policy()

    alone = []
    for campaign_id in ids:
        db_session.info.pop("cros.score_context_memo", None)
        alone.append(estimate_score(db_session, campaign_id, now=now, policy=policy))

    db_session.info.pop("cros.score_context_memo", None)
    account_reads: list[str] = []

    def count(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        if "FROM accounts" in statement:
            account_reads.append(statement)

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", count)
    try:
        together = [estimate_score(db_session, i, now=now, policy=policy) for i in ids]
    finally:
        event.remove(engine, "before_cursor_execute", count)

    assert together == alone
    assert len(account_reads) == 1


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


# =============================================================================
# The kill switch
#
# Added 2026-09-29, with the removal of Telegram. `/kill` was a chat command,
# so deleting that transport would have left CROS with a switch `/status` can
# read and nothing able to throw it. These tests are on the route because the
# decision underneath is already covered where it lives: what is under test
# here is that the board reaches it, refuses without the header, and insists
# on a reason.
# =============================================================================


class TestTheSwitchIsReachableFromTheBoard:
    @staticmethod
    def _switch() -> Any:
        """The switch's own state, read through the control plane the routes
        use. Not through ``/status``: that route lives on the health app and
        this client only mounts the board."""
        control, _ = board_api.board_control()
        return control.kill_switch_state()

    @staticmethod
    def _release(client: TestClient) -> None:
        """Put the switch back. It is deployment-wide, like the digest flag."""
        client.post(
            "/board/switch",
            json={"active": False, "reason": "test teardown"},
            headers=_headers(),
        )

    def test_a_switch_without_the_header_changes_nothing(self, client: TestClient) -> None:
        """The same fence every mutating route has, on the one route whose
        misuse stops the whole system."""
        refused = client.post("/board/switch", json={"active": True, "reason": "no"})

        assert refused.status_code == 403
        assert self._switch().active is False

    def test_a_switch_without_a_reason_is_refused(self, client: TestClient) -> None:
        """In both directions. The audit row answers "why", and it has to have
        something to answer with."""
        refused = client.post(
            "/board/switch", json={"active": True, "reason": "   "}, headers=_headers()
        )

        assert refused.status_code == 400
        assert self._switch().active is False

    def test_the_switch_can_be_thrown_and_released(self, client: TestClient) -> None:
        try:
            thrown = client.post(
                "/board/switch",
                json={"active": True, "reason": "a clip went out wrong"},
                headers=_headers(),
            ).json()

            assert thrown["applied"] is True
            assert thrown["active"] is True
            state = self._switch()
            assert state.active is True
            assert state.reason == "a clip went out wrong"
        finally:
            self._release(client)

        assert self._switch().active is False

    def test_throwing_a_switch_already_thrown_is_reported_not_repeated(
        self, client: TestClient
    ) -> None:
        """Two operators each believing they stopped it is the confusion the
        audit log exists to settle, so the second press says so."""
        try:
            client.post(
                "/board/switch",
                json={"active": True, "reason": "first"},
                headers=_headers(),
            )
            again = client.post(
                "/board/switch",
                json={"active": True, "reason": "second"},
                headers=_headers(),
            ).json()

            assert again["applied"] is False
            assert again["active"] is True
            assert self._switch().reason == "first"
        finally:
            self._release(client)


# =============================================================================
# Two buttons, and the materials the operator needs to press them
#
# Asked for on 2026-09-25 - "je veux seulement ces deux la pas d'autre chose" -
# and asked for again on 2026-09-29, because the card still held a third
# button. These are on the payload the panel is drawn from, which is the only
# thing a test can reach from here: the panel itself is built in the page's own
# script. The materials' *placement* - in the card body, above "What the site
# said" - is held down in tests/unit/test_board_page.py, which can read the
# markup.
# =============================================================================


class TestTheCardIsTwoButtonsAndWhatYouNeedToPressThem:
    def test_a_parked_campaign_offers_approve_and_reject_and_nothing_else(
        self, client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Not "at most two" - exactly these two, by name."""
        session = factory()
        try:
            campaign_id = _campaign(session, state="REVIEW_REQUIRED")
            session.commit()
        finally:
            session.close()
        cleanup.append(campaign_id)

        card = client.get(f"/board/campaign/{campaign_id}").json()
        labels = [b["label"] for b in card["buttons"]]

        assert labels == ["Approve", "Reject"]

    def test_the_materials_are_on_the_payload_a_decision_is_drawn_from(
        self, client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Approving is a claim to have read what the campaign asks for, and
        what it asks for is behind this link. What this pins is that it
        survives the round trip to JSON as a label and a URL, because a link
        that reaches the page malformed is a link the operator has to go and
        find by hand."""
        session = factory()
        try:
            campaign_id = _campaign(
                session,
                state="REVIEW_REQUIRED",
                materials=[["Google Drive", "https://drive.google.com/drive/folders/ABC123"]],
            )
            session.commit()
        finally:
            session.close()
        cleanup.append(campaign_id)

        row = client.get(f"/board/campaign/{campaign_id}").json()["row"]

        assert row["materials"] == [
            {"label": "Google Drive", "url": "https://drive.google.com/drive/folders/ABC123"}
        ]

    def test_a_campaign_with_no_materials_carries_an_empty_list_not_a_missing_key(
        self, client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Anything reading `row.materials` off this payload iterates it, so
        "absent" and "empty" must not be two different shapes to it."""
        session = factory()
        try:
            campaign_id = _campaign(session, state="REVIEW_REQUIRED")
            session.commit()
        finally:
            session.close()
        cleanup.append(campaign_id)

        row = client.get(f"/board/campaign/{campaign_id}").json()["row"]

        assert row["materials"] == []

    def test_the_board_cannot_dispatch_a_parse_any_more(
        self, client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The third button's route, removed with it on 2026-09-29.

        Nothing is stranded: `campaign` is one of the sweeper's kinds, so an
        unread brief is read on a timer rather than by being asked for.
        """
        session = factory()
        try:
            campaign_id = _campaign(session, state="DISCOVERED")
            session.commit()
        finally:
            session.close()
        cleanup.append(campaign_id)

        gone = client.post(f"/board/campaign/{campaign_id}/parse", headers=_headers())

        assert gone.status_code == 404


# =============================================================================
# What the payload says while a gate walk is running
#
# The panel is drawn by the page's own JavaScript and no test here can see its
# DOM, so what is pinned is the payload it is drawn from. The complaint this
# answers is a card at ETHICAL_REVIEW with `buttons: []` and nothing else -
# twenty-five minutes of real work that read, on screen, as a dead button.
# =============================================================================


class TestARunningWalkIsOnThePayloadThePanelIsDrawnFrom:
    def test_a_campaign_mid_walk_says_which_step_and_since_when(
        self, client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        session = factory()
        try:
            campaign_id = _campaign(session, state="ETHICAL_REVIEW")
            session.commit()
        finally:
            session.close()
        cleanup.append(campaign_id)

        row = client.get(f"/board/campaign/{campaign_id}").json()["row"]

        assert row["running"] is not None
        assert row["running"]["step"] == "checking the ethics"
        # `_campaign` writes state_changed_at an hour back, and this is the
        # column the walk is timed from - not discovered_at, two hours back.
        assert row["running"]["since"] == (NOW - timedelta(hours=1)).isoformat()
        assert "Nothing to press" in row["running"]["says"]

    def test_the_same_payload_offers_no_buttons_which_is_why_it_has_to_say_so(
        self, client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The two halves of the defect, in one assertion.

        `buttons: []` is correct - a walk in flight is not the operator's to
        interrupt - and on its own it is the whole reason the card looked
        broken. `running` is what makes the empty list legible.
        """
        session = factory()
        try:
            campaign_id = _campaign(session, state="SCORING")
            session.commit()
        finally:
            session.close()
        cleanup.append(campaign_id)

        card = client.get(f"/board/campaign/{campaign_id}").json()

        assert card["buttons"] == []
        assert card["row"]["running"] is not None

    def test_a_parked_campaign_carries_the_key_set_to_null(
        self, client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """A reader has to be able to tell "not running" from "old payload"."""
        session = factory()
        try:
            campaign_id = _campaign(session, state="REVIEW_REQUIRED")
            session.commit()
        finally:
            session.close()
        cleanup.append(campaign_id)

        row = client.get(f"/board/campaign/{campaign_id}").json()["row"]

        assert "running" in row
        assert row["running"] is None

    def test_a_walk_is_on_the_rows_of_board_json_too(
        self, client: TestClient, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Because the reader most likely to mistake a walk for a stall is a
        script reading the whole board, not somebody who opened one card."""
        session = factory()
        try:
            campaign_id = _campaign(session, state="LEGAL_REVIEW")
            session.commit()
        finally:
            session.close()
        cleanup.append(campaign_id)

        rows = client.get("/board.json?bucket=all&limit=200").json()["rows"]
        row = next(r for r in rows if r["campaign_id"] == str(campaign_id))

        assert row["running"]["step"] == "checking the law"


# =============================================================================
# The 0-100 decision on a real row
# =============================================================================


def test_a_campaign_with_no_spec_carries_no_decision(db_session: Session) -> None:
    """Same absence ``score`` reports, and for the same reason: nothing to judge."""
    campaign_id = _campaign(db_session, state="DISCOVERED")
    row = board_store.get(db_session, campaign_id)
    assert row is not None
    assert row.decision is None


def test_a_parsed_campaign_carries_three_figures_and_is_not_approvable(
    db_session: Session,
) -> None:
    """The live base's answer, on one row: nothing is approvable yet.

    No ethical review exists for a fixture campaign, so ``ETHICS_NOT_ASKED``
    alone forbids it - which is the correct answer and not a number to tune. An
    APPROVE here would mean the thresholds had been lowered to produce one.
    """
    campaign_id = _campaign(db_session, state="REVIEW_REQUIRED")
    _spec(db_session, campaign_id)

    row = board_store.get(db_session, campaign_id)
    assert row is not None
    card = row.decision
    assert card is not None
    assert 0 <= card.score <= 100
    assert 0 <= card.confidence <= 100
    assert card.coverage in (0, 100)
    assert card.recommendation is not Recommendation.APPROVE
    assert "ETHICS_NOT_ASKED" in {b.code for b in card.blockers}


def test_a_brief_naming_a_governing_document_has_zero_coverage(
    db_session: Session,
) -> None:
    """Detected from the brief alone, with nothing in the ruleset table.

    This is the state of 93 campaigns on the live base, and the blocker is what
    stops an excellent set of economics reaching Approve on rules nobody read.
    """
    campaign_id = _campaign(db_session, state="REVIEW_REQUIRED")
    campaign = db_session.get(Campaign, campaign_id)
    assert campaign is not None
    campaign.raw_brief = "Reference materials Google Docs here. Content requirements follow."
    _spec(db_session, campaign_id)

    row = board_store.get(db_session, campaign_id)
    assert row is not None
    assert row.decision is not None
    assert row.decision.coverage == 0
    assert "EXTERNAL_RULES_UNREAD" in {b.code for b in row.decision.blockers}
    assert [r.label for r in row.decision.rulesets] == ["Google Docs"]


def test_reading_that_document_takes_coverage_to_100_with_no_refetch(
    db_session: Session,
) -> None:
    """The merge, end to end, and the point of persisting anything at all.

    The brief is unchanged and the detector still reports REFERENCED. What moved
    is one row in ``campaign_external_rulesets``, and the card picks it up on the
    next read - which is why a document read today improves every score tomorrow
    with no backfill.
    """
    campaign_id = _campaign(db_session, state="REVIEW_REQUIRED")
    campaign = db_session.get(Campaign, campaign_id)
    assert campaign is not None
    campaign.raw_brief = "Reference materials Google Docs here. Content requirements follow."
    _spec(db_session, campaign_id)

    before = board_store.get(db_session, campaign_id)
    assert before is not None and before.decision is not None
    assert before.decision.coverage == 0
    source_id = before.decision.rulesets[0].source_id

    detected = detect(campaign_id=str(campaign_id), brief=campaign.raw_brief, extra={})
    external_ruleset_store.sync(db_session, campaign_id=campaign_id, detected=detected, now=NOW)
    db_session.flush()
    external_ruleset_store.record_state(
        db_session,
        campaign_id=campaign_id,
        source_id=source_id,
        state=RulesetState.PARSED,
        now=NOW,
        spec_delta=RulesSpec(),
    )
    db_session.flush()

    after = board_store.get(db_session, campaign_id)
    assert after is not None and after.decision is not None
    assert after.decision.coverage == 100
    assert "EXTERNAL_RULES_UNREAD" not in {b.code for b in after.decision.blockers}
    # The brief never changed, so CONFIDENCE rose on the coverage component
    # alone - which is the one thing reading a document is supposed to buy.
    assert after.decision.confidence > before.decision.confidence


def test_a_page_prices_every_row_it_returns(db_session: Session) -> None:
    """The context is built once and handed to all of them.

    A page where only the first card carried a score would be the symptom of
    each row fetching its own, which is the cost this is batched to avoid.
    """
    for _ in range(3):
        _spec(db_session, _campaign(db_session, state="REVIEW_REQUIRED"))

    page = board_store.page(db_session, bucket="waiting", limit=10)

    priced = [row for row in page.rows if row.decision is not None]
    assert len(priced) >= 3
    assert all(row.decision is not None for row in page.rows if row.parsed)


def test_the_board_json_carries_the_decision_on_every_row(db_session: Session) -> None:
    """A script reading the board must see what the card shows.

    ``running`` is on every row for the same reason, and the reasoning is the
    same: a reader that has to open a card to learn whether it is approvable is
    a reader the JSON has failed.
    """
    campaign_id = _campaign(db_session, state="REVIEW_REQUIRED")
    _spec(db_session, campaign_id)

    row = board_store.get(db_session, campaign_id)
    assert row is not None
    payload = board_api._row_json(row)
    assert payload["decision"] is not None
    assert set(payload["decision"]) >= {"score", "confidence", "coverage", "recommendation"}
    assert payload["decision"]["coverage"] in (0, 100)
