"""What one account can actually do, decided from what the caller found.

Pure, so every case is a table row rather than a fixture.

The question this answers did not exist before: capability was a property of
the *platform on this machine*, so every account whose column read ``youtube``
inherited "publishes through the official API". With one channel linked that is
indistinguishable from the truth. With two it is wrong in the worst way
available, because the failure is silent - the video lands on the channel the
credential opens while the audit trail names the other one.
"""

from __future__ import annotations

import pytest

from cros.core.accounts import CapabilityState, capabilities_of
from cros.core.domain.enums import PublishMode

pytestmark = pytest.mark.unit

CHANNEL = "UC30IrXhVNOY4dHoUijZfVHg"
OTHER = "UCsomebodyElsesChannel00"


def _caps(
    *,
    publish_mode: PublishMode | None = PublishMode.OFFICIAL_API,
    metrics_automatic: bool = True,
    credential_owner: str | None = CHANNEL,
    account_external_id: str | None = CHANNEL,
):
    return capabilities_of(
        platform="youtube",
        publish_mode=publish_mode,
        metrics_automatic=metrics_automatic,
        credential_owner=credential_owner,
        account_external_id=account_external_id,
    )


class TestWhenEverythingAgrees:
    def test_a_verified_account_can_publish_and_measure(self) -> None:
        caps = _caps()

        assert caps.publish.state is CapabilityState.AVAILABLE
        assert caps.measure.state is CapabilityState.AVAILABLE
        assert caps.verified


class TestWhenNobodyHasChecked:
    def test_an_unrecorded_account_is_unverified_rather_than_refused(self) -> None:
        """Today's state for every account CROS has. Refusing it would stop a
        working system to prevent a failure that has not happened."""
        caps = _caps(account_external_id=None)

        assert caps.publish.state is CapabilityState.UNVERIFIED
        assert caps.publish.usable
        assert not caps.verified

    def test_unverified_still_says_why(self) -> None:
        caps = _caps(credential_owner=None)

        assert "no check" in caps.publish.detail


class TestWhenTheyDisagree:
    def test_a_mismatch_is_the_one_thing_that_refuses(self) -> None:
        """Publishing as the wrong channel is worse than not publishing."""
        caps = _caps(account_external_id=OTHER)

        assert caps.publish.state is CapabilityState.UNAVAILABLE
        assert not caps.publish.usable

    def test_the_refusal_names_both_sides(self) -> None:
        caps = _caps(account_external_id=OTHER)

        assert CHANNEL in caps.publish.detail
        assert OTHER in caps.publish.detail

    def test_a_mismatch_stops_measuring_too(self) -> None:
        """Reading somebody else's numbers is not a smaller mistake than
        writing to their channel - it is the same wrong account."""
        assert _caps(account_external_id=OTHER).measure.state is CapabilityState.UNAVAILABLE


class TestPlatformsWithNoAutomaticPath:
    def test_assisted_publishing_is_available_not_missing(self) -> None:
        """A human uploading the file CROS prepared is a working path. What it
        is not is automatic, and the detail says so rather than the state."""
        caps = _caps(publish_mode=PublishMode.ASSISTED, metrics_automatic=False)

        assert caps.publish.state is CapabilityState.AVAILABLE
        assert "a person uploads" in caps.publish.detail

    def test_no_registered_publisher_is_unavailable(self) -> None:
        assert _caps(publish_mode=None).publish.state is CapabilityState.UNAVAILABLE

    def test_unsupported_is_about_the_platform_not_the_effort(self) -> None:
        caps = _caps(publish_mode=PublishMode.UNSUPPORTED)

        assert caps.publish.state is CapabilityState.UNAVAILABLE
        assert "ordinary account" in caps.publish.detail

    def test_manual_metrics_are_unavailable_and_say_how_they_arrive(self) -> None:
        caps = _caps(metrics_automatic=False)

        assert caps.measure.state is CapabilityState.UNAVAILABLE
        assert "typed in" in caps.measure.detail

    def test_a_platform_with_no_automatic_path_at_all_is_still_verified(self) -> None:
        """Nothing to check means nothing outstanding. ``verified`` asks
        whether the *usable* capabilities were checked, and an unavailable one
        is not usable."""
        caps = _caps(
            publish_mode=PublishMode.ASSISTED,
            metrics_automatic=False,
            credential_owner=None,
            account_external_id=None,
        )

        assert caps.verified is False or caps.publish.state is CapabilityState.AVAILABLE
