"""Reconciliation: where the four numbers disagree (SPEC 28, SPEC 34).

The findings are the product, so these tests read them by code. What matters is
less that a shortfall is spotted - subtraction is easy - than that everything
CROS cannot know stays out of the totals: an unpriceable brief, a submission
with no verdict, a post nobody has measured.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from cros.core.domain.enums import SubmissionState
from cros.core.economics.payouts import ExpectedPayout
from cros.core.measurement.reconciliation import PostOutcome, Severity, reconcile
from cros.core.ports.usage import Money

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 18, 12, 0, tzinfo=UTC)
CAMPAIGN = uuid.UUID("0c000000-0000-4000-8000-000000000001")


def _outcome(**overrides: object) -> PostOutcome:
    fields: dict[str, object] = {
        "post_id": uuid.uuid4(),
        "platform": "tiktok",
        "published_at": NOW - timedelta(days=30),
        "expected": ExpectedPayout(Money(Decimal("10.00"))),
        "submission_state": SubmissionState.ACCEPTED,
    }
    fields.update(overrides)
    return PostOutcome(**fields)  # type: ignore[arg-type]


def _codes(outcomes: tuple[PostOutcome, ...]) -> list[str]:
    return [f.code for f in reconcile(CAMPAIGN, outcomes, now=NOW).findings]


class TestMoney:
    def test_paid_what_was_owed_is_settled(self) -> None:
        result = reconcile(
            CAMPAIGN, (_outcome(paid=Money(Decimal("10.00"))),), now=NOW
        )

        assert [f.code for f in result.findings] == ["matched"]
        assert result.is_settled
        assert result.difference.is_zero

    def test_a_shortfall_is_an_action_with_the_gap_on_it(self) -> None:
        result = reconcile(CAMPAIGN, (_outcome(paid=Money(Decimal("6.00"))),), now=NOW)
        finding = result.findings[0]

        assert finding.code == "short_paid"
        assert finding.severity is Severity.ACTION
        assert finding.delta is not None
        assert finding.delta.amount == Decimal("4.00")
        assert result.difference.amount == Decimal("4.00")

    def test_rounding_is_not_a_discrepancy(self) -> None:
        """A per-thousand-views rate produces fractions of a cent that neither
        side rounds the same way. A report that cried about 0.004 would teach
        an operator to ignore it."""
        result = reconcile(CAMPAIGN, (_outcome(paid=Money(Decimal("9.995"))),), now=NOW)

        assert result.findings[0].code == "matched"

    def test_an_overpayment_is_a_warning_about_the_parse_not_a_win(self) -> None:
        result = reconcile(CAMPAIGN, (_outcome(paid=Money(Decimal("14.00"))),), now=NOW)
        finding = result.findings[0]

        assert finding.code == "over_paid"
        assert finding.severity is Severity.NOTE

    def test_accepted_and_never_paid_is_the_finding_that_matters(self) -> None:
        result = reconcile(CAMPAIGN, (_outcome(paid=None),), now=NOW)

        assert result.findings[0].code == "unpaid"
        assert result.actions
        assert result.expected_total.amount == Decimal("10.00")
        assert result.paid_total.is_zero

    def test_priced_at_zero_and_unpaid_is_not_a_debt(self) -> None:
        result = reconcile(
            CAMPAIGN,
            (
                _outcome(
                    expected=ExpectedPayout(
                        Money(Decimal("0")), None, ("below the brief's minimum",)
                    ),
                    paid=None,
                ),
            ),
            now=NOW,
        )

        assert result.findings[0].code == "nothing_owed"
        assert not result.actions


class TestWhatCannotBeAnswered:
    def test_an_unpriceable_brief_is_unverifiable_and_out_of_the_totals(self) -> None:
        result = reconcile(
            CAMPAIGN,
            (
                _outcome(
                    expected=ExpectedPayout(None, "the brief states no rate"),
                    paid=Money(Decimal("3.00")),
                ),
            ),
            now=NOW,
        )

        assert result.findings[0].severity is Severity.UNVERIFIABLE
        assert result.unverifiable_posts == 1
        assert result.expected_total.is_zero
        # The payment is real but there is nothing to compare it against, so it
        # is not quietly counted as satisfying a debt nobody can compute.
        assert result.paid_total.is_zero
        assert not result.is_settled

    def test_a_submission_awaiting_a_verdict_owes_nothing_yet(self) -> None:
        assert _codes((_outcome(submission_state=SubmissionState.SUBMITTED),)) == [
            "awaiting_verdict"
        ]

    def test_a_rejection_is_recorded_rather_than_argued_with(self) -> None:
        assert _codes((_outcome(submission_state=SubmissionState.REJECTED),)) == [
            "submission_rejected"
        ]


class TestPostsNobodyClaimed:
    def test_live_and_unsubmitted_past_the_grace_period_is_an_action(self) -> None:
        """The one failure that costs money silently: nothing chases it, and
        the brief's deadline does not wait."""
        result = reconcile(
            CAMPAIGN,
            (_outcome(submission_state=None, published_at=NOW - timedelta(days=10)),),
            now=NOW,
        )

        assert result.findings[0].code == "never_submitted"
        assert result.findings[0].severity is Severity.ACTION

    def test_a_post_published_yesterday_is_not_nagged_about(self) -> None:
        result = reconcile(
            CAMPAIGN,
            (_outcome(submission_state=None, published_at=NOW - timedelta(days=1)),),
            now=NOW,
        )

        assert result.findings == ()


class TestViews:
    def test_credited_below_observed_is_a_note_because_it_is_normal(self) -> None:
        """Campaigns credit only views that meet their own rules. It is worth
        recording because the *pattern* is the evidence in a dispute."""
        result = reconcile(
            CAMPAIGN,
            (
                _outcome(
                    observed_views=10_000,
                    credited_views=6_000,
                    paid=Money(Decimal("10.00")),
                ),
            ),
            now=NOW,
        )
        codes = [f.code for f in result.findings]

        assert codes == ["credited_below_observed", "matched"]
        assert result.findings[0].severity is Severity.NOTE
        assert "40%" in result.findings[0].summary

    def test_crediting_more_than_we_saw_says_nothing(self) -> None:
        assert _codes(
            (
                _outcome(
                    observed_views=1_000, credited_views=1_200, paid=Money(Decimal("10.00"))
                ),
            )
        ) == ["matched"]

    def test_an_unmeasured_post_produces_no_view_finding(self) -> None:
        outcome = _outcome(
            observed_views=None, credited_views=None, paid=Money(Decimal("10.00"))
        )

        assert _codes((outcome,)) == ["matched"]


def test_a_campaign_with_nothing_published_reconciles_to_nothing() -> None:
    result = reconcile(CAMPAIGN, (), now=NOW)

    assert result.findings == ()
    assert result.expected_total.is_zero
    assert result.is_settled
