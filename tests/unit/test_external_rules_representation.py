"""Which URL returns a named document's text, and the identity it must preserve.

The weight is on one property: a derived URL addresses **the same document**. The
document id comes out of the URL that passed the mandate and goes back into the
one requested, so there is no derivation that reaches a file nobody named. A rule
that got that wrong would be a hole in the mandate wearing the costume of a
convenience.
"""

from __future__ import annotations

from cros.campaign.external_rules.representation import text_representation

DOC_ID = "1tC49i8-K6MlljvMzzWFEGO2b-ShoeIX4X_YMhmPMq98"
NAMED = f"https://docs.google.com/document/d/{DOC_ID}/edit?usp=sharing"


def test_a_google_doc_is_requested_at_its_export_endpoint() -> None:
    """Measured, not guessed: /edit returned 261 characters of application shell
    and /export?format=txt returned the rules."""
    shape = text_representation(NAMED)

    assert shape.fetchable
    assert shape.url == f"https://docs.google.com/document/d/{DOC_ID}/export?format=txt"
    assert shape.already_text is True


def test_the_derived_url_carries_the_same_document_id() -> None:
    """The identity that may never change. The id is extracted from the named URL
    and written back, so a different document cannot be reached."""
    shape = text_representation(NAMED)
    assert shape.url is not None
    assert DOC_ID in shape.url


def test_the_host_is_not_carried_from_input() -> None:
    """A lookalike host must not produce a request to itself.

    The Google branch hard-codes the host it matched rather than reusing the
    input's, so a path that looks like a Google Docs path on somebody else's
    domain falls through to "as named" instead of being rewritten.
    """
    shape = text_representation(f"https://docs.google.com.evil.test/document/d/{DOC_ID}/edit")
    assert shape.url == f"https://docs.google.com.evil.test/document/d/{DOC_ID}/edit"
    assert shape.already_text is False


def test_a_spreadsheet_exports_as_csv_because_its_text_is_its_cells() -> None:
    shape = text_representation(f"https://docs.google.com/spreadsheets/d/{DOC_ID}/edit#gid=0")
    assert shape.url == f"https://docs.google.com/spreadsheets/d/{DOC_ID}/export?format=csv"


def test_a_kind_with_no_export_format_is_requested_as_named() -> None:
    """Rather than guessing a format. A presentation is in the path pattern and
    not in the format table, and inventing one would store whatever came back."""
    shape = text_representation(f"https://docs.google.com/presentation/d/{DOC_ID}/edit")
    assert shape.url == f"https://docs.google.com/presentation/d/{DOC_ID}/edit"
    assert shape.already_text is False


def test_a_drive_folder_has_no_text_form_and_costs_no_request() -> None:
    """47 rows on the live base. Each would otherwise buy an application shell.

    Enumerating a folder needs the Drive API, which nothing here has, so the
    honest answer is that a person opens it - and it is free to say so.
    """
    shape = text_representation(
        "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQ?usp=sharing"
    )
    assert shape.fetchable is False
    assert shape.url is None
    assert "person" in shape.note


def test_a_drive_folder_under_a_user_prefix_is_still_a_folder() -> None:
    shape = text_representation("https://drive.google.com/drive/u/0/folders/1AbCdEf")
    assert shape.fetchable is False


def test_a_drive_file_is_not_a_folder() -> None:
    """``/file/d/<id>`` is a document. It has no rule, so it is requested as
    named rather than declared unreadable."""
    url = "https://drive.google.com/file/d/1AbCdEf/view"
    shape = text_representation(url)
    assert shape.url == url


def test_an_unknown_host_is_requested_exactly_as_named() -> None:
    """The conservative default, and what produced the TOO_THIN finding.

    A host nobody has written a rule for behaves exactly as it did before this
    module existed.
    """
    url = "https://mediamaxxing.notion.site/some-page-abc123"
    shape = text_representation(url)
    assert shape.url == url
    assert shape.already_text is False


def test_every_representation_explains_itself() -> None:
    """A derived request that cannot say why it differs from the named one is one
    nobody can audit against the mandate it came from."""
    for url in (
        NAMED,
        "https://drive.google.com/drive/folders/1AbCdEf",
        "https://example.test/doc",
    ):
        assert text_representation(url).note.strip() != ""
