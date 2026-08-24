"""What an answer is allowed to be (SPEC 4, V7 #6, M7).

The reply flow's whole safety story is that the operator supplies a *value* and
never a decision: the token names the action, the entity and the state, and this
module decides whether what arrived is a value of the declared kind. So these
tests are about refusals, and the most important one is a number that looks
perfectly reasonable.
"""

from __future__ import annotations

import pytest

from cros.core.control import ReplyKind, parse_reply
from cros.core.control.prompts import MAX_COUNT, MAX_REASON, MAX_URL
from cros.core.errors import CrosError

pytestmark = pytest.mark.unit


# =============================================================================
# A view count
# =============================================================================


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("12345", 12345),
        ("12,345", 12345),
        ("12 345", 12345),
        ("12.345", 12345),
        ("12_345", 12345),
        ("  900  ", 900),
        ("0", 0),
    ],
)
def test_a_count_is_read_through_whatever_grouping_was_typed(
    typed: str, expected: int
) -> None:
    """Thumbs type separators, and which one depends on the phone's locale.

    Zero is accepted and is not the same fact as no observation at all: a post
    an operator opened and found at zero views *has* been measured, and refusing
    to record that would be the same conflation of silence with a value in the
    other direction.
    """
    assert parse_reply(ReplyKind.COUNT, typed) == expected


@pytest.mark.parametrize("typed", ["12.3K", "12,3k", "4M", "1 M", "7B", "3.2 Mio"])
def test_a_rounded_figure_is_refused_rather_than_expanded(typed: str) -> None:
    """The refusal this whole module exists for.

    Every platform shows a rounded count on the post itself. Expanding ``12.3K``
    to 12300 would put up to fifty views nobody measured into the exact table M7
    exists to keep honest, and the median every later forecast is computed from
    would inherit them. The exact figure is one tap away in the analytics view.
    """
    with pytest.raises(CrosError) as raised:
        parse_reply(ReplyKind.COUNT, typed)

    assert "rounded" in str(raised.value)
    assert "analytics" in raised.value.context["remediation"]


@pytest.mark.parametrize("typed", ["about 500", "-5", "five", "1e6", "?", "12/345"])
def test_anything_that_is_not_a_whole_number_is_refused(typed: str) -> None:
    with pytest.raises(CrosError):
        parse_reply(ReplyKind.COUNT, typed)


def test_an_implausibly_large_count_is_treated_as_a_typo() -> None:
    """A mis-keyed extra digit is silent otherwise.

    Nothing downstream would notice: it is a whole number, it parses, and it
    poisons every median computed from it afterwards.
    """
    with pytest.raises(CrosError):
        parse_reply(ReplyKind.COUNT, str(MAX_COUNT + 1))


# =============================================================================
# A URL
# =============================================================================


@pytest.mark.parametrize(
    "typed",
    [
        "https://www.tiktok.com/@me/video/7412345678901234567",
        "https://youtube.com/shorts/abc123",
        "http://example.com/p/1",
        "https://example.com/p/1?utm_source=share&utm_medium=ios",
    ],
)
def test_a_post_url_is_taken_as_typed(typed: str) -> None:
    """Kept exactly as sent, tracking parameters and all.

    It is the handle CROS has on something it did not publish. Tidying it is a
    way to produce a link that no longer resolves to the post being argued about.
    """
    assert parse_reply(ReplyKind.URL, typed) == typed


@pytest.mark.parametrize(
    "typed",
    [
        "tiktok.com/@me/video/1",
        "www.example.com",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "https://",
        "here it is: https://example.com/p/1",
    ],
)
def test_something_that_is_not_a_locatable_web_address_is_refused(typed: str) -> None:
    """"Posted somewhere" is the one confirmation the publisher refuses.

    The last case matters most in practice: a paste with words around it is a
    string that looks like a link to a person and resolves to nothing at all.
    """
    with pytest.raises(CrosError):
        parse_reply(ReplyKind.URL, typed)


def test_an_absurdly_long_url_is_refused() -> None:
    with pytest.raises(CrosError):
        parse_reply(ReplyKind.URL, "https://example.com/" + "x" * MAX_URL)


# =============================================================================
# A reason
# =============================================================================


def test_a_reason_is_kept_as_prose() -> None:
    """The thing the four canned clip rejections cannot be.

    A publication failure has no categories - the app crashed, the file was
    rejected, the account was logged out - so the sentence is the record.
    """
    typed = "the app rejected the file for being 61 seconds"
    assert parse_reply(ReplyKind.REASON, typed) == typed


def test_an_over_long_reason_is_refused() -> None:
    with pytest.raises(CrosError):
        parse_reply(ReplyKind.REASON, "x" * (MAX_REASON + 1))


@pytest.mark.parametrize("kind", list(ReplyKind))
def test_an_empty_answer_is_refused_whatever_was_asked(kind: ReplyKind) -> None:
    """A person opened the keyboard and sent nothing.

    Recording that as a measurement, a URL or a reason would each be a different
    kind of lie, so none of the three accepts it.
    """
    with pytest.raises(CrosError):
        parse_reply(kind, "   ")


@pytest.mark.parametrize("typed", ["12.5", "1.23", "12,50", "1,2345", "0.5"])
def test_a_decimal_point_is_refused_rather_than_read_as_grouping(typed: str) -> None:
    """``12.5`` is not 125, and CROS may not decide which it meant.

    A ``.`` or ``,`` is read as grouping only where it groups in threes. The
    alternative is the rounded case wearing different clothes: silently dropping
    the separator would write down a number nobody typed, and views are whole,
    so a decimal point is a mistake to report rather than a reading to pick.
    """
    with pytest.raises(CrosError):
        parse_reply(ReplyKind.COUNT, typed)
