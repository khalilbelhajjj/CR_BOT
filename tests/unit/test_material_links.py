"""Where the footage and the rules are - the one thing text extraction destroys.

A campaign page says *"Reference materials: Google Drive"* and the words survive
into the brief; the ``href`` does not, because every ingress here stores text.
Measured on the campaigns on file 2026-09-29: **80 of 168 briefs mention
reference material, 31 name Google Drive, and 3 still carry a URL.** The other
28 kept the words and lost the address - and that folder is where the brand puts
the footage to clip and the rules for clipping it, so losing it means approving
a campaign nobody can start.

These are read off the HTML before it becomes text, and they decide nothing: no
rate, no score, no gate reads them. They are shown to a person, and they are
never fetched - consent is recorded per host, and permission to read a clipping
site is not permission to read somebody's Drive folder.
"""

from __future__ import annotations

import pytest

from cros.campaign.discovery.site_source import materials_of
from cros.campaign.discovery.web_text import material_links, readable_text

pytestmark = pytest.mark.unit

BASE = "https://board.example/c/one"

PAGE = """
<html><head><title>Cheese clips</title></head>
<body>
  <nav><a href="/">Home</a> <a href="https://instagram.com/brand">Instagram</a></nav>
  <main>
    <p>Earn $2 per 1000 views.</p>
    <p>Reference materials:
      <a href="https://drive.google.com/drive/folders/ABC123">Google Drive</a>
      and the <a href="https://docs.google.com/document/d/XYZ/edit">rules doc</a>.
    </p>
    <a href="/terms">Campaign terms</a>
  </main>
  <footer><a href="https://twitter.com/brand">Twitter</a></footer>
</body></html>
"""


class TestWhatItTakes:
    def test_the_drive_folder_and_the_rules_doc_are_both_found(self) -> None:
        found = material_links(PAGE, base_url=BASE)

        assert [url for _label, url in found] == [
            "https://drive.google.com/drive/folders/ABC123",
            "https://docs.google.com/document/d/XYZ/edit",
        ]

    def test_the_anchors_own_words_are_the_label(self) -> None:
        """What the page called it beats anything this could invent."""
        found = dict((url, label) for label, url in material_links(PAGE, base_url=BASE))

        assert found["https://drive.google.com/drive/folders/ABC123"] == "Google Drive"
        assert found["https://docs.google.com/document/d/XYZ/edit"] == "rules doc"

    def test_the_sites_own_links_and_the_brands_socials_are_not_materials(self) -> None:
        """An allowlist rather than "every link that leaves the site": a page
        also links its platform, its legal pages and the brand's Instagram, and
        putting those on a card buries the one link that matters under six."""
        urls = [url for _label, url in material_links(PAGE, base_url=BASE)]

        assert not [url for url in urls if "instagram" in url or "twitter" in url]
        assert not [url for url in urls if url.endswith("/terms")]

    def test_a_relative_href_is_never_a_material(self) -> None:
        """Resolved against the page, so it lands on the page's own host - which
        is not a material host, so it is dropped rather than half-kept."""
        page = '<a href="/drive.google.com/fake">Drive</a>'

        assert material_links(page, base_url=BASE) == ()

    def test_a_lookalike_host_is_not_the_real_one(self) -> None:
        """Matched on the registrable tail: ``drive.google.com.evil.test`` ends
        in ``evil.test`` and is somebody else entirely."""
        page = '<a href="https://drive.google.com.evil.test/x">Drive</a>'

        assert material_links(page, base_url=BASE) == ()

    def test_a_subdomain_of_a_material_host_counts(self) -> None:
        page = '<a href="https://www.dropbox.com/scl/fo/abc">Assets</a>'

        assert material_links(page, base_url=BASE) == (
            ("Assets", "https://www.dropbox.com/scl/fo/abc"),
        )

    def test_one_folder_linked_twice_is_one_material(self) -> None:
        page = (
            '<a href="https://drive.google.com/drive/folders/A">Assets</a>'
            '<a href="https://drive.google.com/drive/folders/A">Assets (mirror)</a>'
        )

        assert len(material_links(page, base_url=BASE)) == 1


class TestWhatItRefuses:
    @pytest.mark.parametrize(
        "href",
        [
            "javascript:alert(1)",
            "data:text/html;base64,PHNjcmlwdD4=",
            "mailto:brand@example.com",
        ],
    )
    def test_only_http_and_https_survive(self, href: str) -> None:
        """These addresses come off a page nobody here controls and end up in an
        operator's browser as an ``href``. A ``javascript:`` one is the single
        way a scraped page could reach back."""
        page = f'<a href="{href}">Drive</a>'

        assert material_links(page, base_url=BASE) == ()

    def test_a_page_with_no_materials_says_so_plainly(self) -> None:
        assert material_links("<p>No links here.</p>", base_url=BASE) == ()


class TestThePayloadCase:
    def test_a_url_streamed_as_data_is_found_too(self) -> None:
        """React pages stream their own data as JSON inside ``<script>``. On
        contentrewards.com the campaign's asset folder is in there as a
        ``brandAsset``; a site that renders no anchor would otherwise lose it.
        There is no anchor text to take, so the host stands in as the label."""
        page = (
            "<script>self.__next_f.push([1,"
            '"{\\"type\\":\\"brandAsset\\",\\"url\\":\\"https://drive.google.com/drive/folders/Z9\\"}"'
            "])</script>"
        )

        assert material_links(page, base_url=BASE) == (
            ("drive.google.com", "https://drive.google.com/drive/folders/Z9"),
        )


class TestTheTextStillLosesIt:
    def test_the_brief_keeps_the_words_and_not_the_address(self) -> None:
        """The defect this function exists for, asserted rather than described:
        the extracted brief a parser reads says "Google Drive" and carries no
        way to reach it."""
        text = readable_text(PAGE)

        assert "Google Drive" in text
        assert "drive.google.com" not in text


class TestReadingItBackOffARow:
    def test_pairs_come_back_as_they_went_in(self) -> None:
        extra = {"materials": [["Google Drive", "https://drive.google.com/drive/folders/A"]]}

        assert materials_of(extra) == (
            ("Google Drive", "https://drive.google.com/drive/folders/A"),
        )

    def test_a_row_written_before_this_existed_is_not_an_error(self) -> None:
        assert materials_of({}) == ()
        assert materials_of(None) == ()
        assert materials_of({"materials": "not a list"}) == ()

    def test_a_stored_scheme_is_checked_again_on_the_way_out(self) -> None:
        """A row can be older than the extractor that wrote it, and this is the
        value handed to a browser."""
        extra = {"materials": [["Drive", "javascript:alert(1)"], ["ok", "https://mega.nz/f/a"]]}

        assert materials_of(extra) == (("ok", "https://mega.nz/f/a"),)
