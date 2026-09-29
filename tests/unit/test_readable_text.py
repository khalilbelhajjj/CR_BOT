"""What of a page reaches the parser, and what is the site talking about itself.

Measured on clipping.net, 2026-09-27: a campaign page strips to 1589-1813
characters of which about 1340 are the same on every page - a navigation, a
mega-menu repeating it, and a footer of guides and legal links - while the offer
is 246-474. The model summarised the navigation, and that summary is the line an
operator reads under the title.

The fixtures here are that page's shape, not a contrived one: a `<main>` holding
the offer, a `<header>` that *is* the navigation, and a `<footer>` of links.
"""

from __future__ import annotations

import pytest

from cros.campaign.discovery.web_text import readable_text, strip_html

pytestmark = pytest.mark.unit

OFFER = "Verified Campaign Join Stake Clips Create viral clips and earn $80 per 100k views."

PAGE = f"""
<html><head><title>Join Stake Clips Campaign | CLIPPING</title></head>
<body>
  <header><nav><a href="/">Beta</a> <a href="/blog">Blog</a> <a href="/c">Contact</a></nav></header>
  <main><h1>{OFFER}</h1><p>Min Views 100,000 Payment usdt</p></main>
  <footer><a href="/legal">Terms of Service</a> (c) 2026 CLIPPING. All rights reserved.</footer>
</body></html>
"""


class TestTakingTheContent:
    def test_one_main_is_the_page_and_the_furniture_is_not(self) -> None:
        text = readable_text(PAGE)

        assert OFFER in text
        assert "Min Views 100,000" in text
        assert "Blog" not in text
        assert "All rights reserved" not in text

    def test_the_whole_page_would_have_carried_both(self) -> None:
        """The comparison that says why this function exists rather than
        ``strip_html``, which is still what a mailbox uses."""
        whole = strip_html(PAGE)

        assert "Blog" in whole
        assert "All rights reserved" in whole
        assert len(whole) > len(readable_text(PAGE))


class TestWithoutAMain:
    def test_the_furniture_goes_anyway(self) -> None:
        page = PAGE.replace("<main>", "<section>").replace("</main>", "</section>")

        text = readable_text(page)

        assert OFFER in text
        assert "Blog" not in text
        assert "All rights reserved" not in text

    def test_two_mains_are_not_guessed_between(self) -> None:
        """Ambiguity falls through to removing the furniture, which is the
        answer that cannot drop the half a site meant."""
        page = PAGE.replace(
            "</main>", "</main><main><p>Bounty terms: 100,000 views minimum.</p></main>"
        )

        text = readable_text(page)

        assert OFFER in text
        assert "Bounty terms" in text
        assert "Blog" not in text

    def test_an_empty_main_is_not_the_answer_about_the_page(self) -> None:
        """An application shell marks a main it never fills. Returning nothing
        there would be this function reporting an empty page about a page that
        is not empty."""
        page = PAGE.replace(f"<h1>{OFFER}</h1>", "").replace(
            "<p>Min Views 100,000 Payment usdt</p>", ""
        )
        page = page.replace("<body>", f"<body><section><h1>{OFFER}</h1></section>")

        text = readable_text(page)

        assert OFFER in text
        assert "Blog" not in text


class TestTheCrudeThingsItStillDoes:
    def test_script_and_style_never_reach_the_text(self) -> None:
        page = PAGE.replace("<main>", "<main><script>var a=1;</script><style>.x{color:red}</style>")

        text = readable_text(page)

        assert "var a=1" not in text
        assert "color:red" not in text
        assert OFFER in text

    def test_a_page_with_no_markup_at_all_is_its_own_text(self) -> None:
        assert readable_text("Earn $2 per 1000 views.") == "Earn $2 per 1000 views."

    def test_nothing_in_means_nothing_out(self) -> None:
        assert readable_text("") == ""


class TestTheDocumentTitleIsNotTheBrief:
    """The two rules used to disagree about ``<title>``, and one of them leaked.

    Rule 1 takes the inside of ``<main>``, which cannot contain a title. Rule 2
    dropped only the visible furniture, so the *same page* read by the other
    branch began with its own ``<title>`` - on a real Content Rewards campaign
    on 2026-09-29, 89 characters ending "| Content Rewards", which is the
    boilerplate three September commits were spent trimming off titles arriving
    through the other door. Nothing is lost by dropping it: ``page_title``
    reads the title from the raw document, and that is what the title is built
    from.
    """

    def test_the_title_reaches_neither_branch(self) -> None:
        with_main = readable_text(PAGE)
        without_main = readable_text(
            PAGE.replace("<main>", "<section>").replace("</main>", "</section>")
        )

        assert "Join Stake Clips Campaign" not in with_main
        assert "Join Stake Clips Campaign" not in without_main
        assert OFFER in with_main
        assert OFFER in without_main

    def test_the_site_name_does_not_arrive_with_it(self) -> None:
        """The specific thing that made this worth fixing: the title carries
        the site's own name, and the parser summarised it as the offer."""
        page = PAGE.replace("<main>", "<section>").replace("</main>", "</section>")

        assert "| CLIPPING" not in readable_text(page)

    def test_a_header_is_still_furniture_and_not_a_head(self) -> None:
        """``head`` and ``header`` share five letters, and the pattern lists
        both. Were the shorter one to claim ``<header>``, the backreference
        would hunt for a ``</head>`` that closes nothing and the navigation
        would survive - so this asserts the navigation still goes."""
        page = PAGE.replace("<main>", "<section>").replace("</main>", "</section>")

        text = readable_text(page)

        assert "Blog" not in text
        assert "Beta" not in text
        assert OFFER in text

    def test_a_page_that_omits_its_closing_head_tag_keeps_its_title(self) -> None:
        """``</head>`` is optional in HTML. Unclosed, the pattern matches
        nothing and the title stays - noise returning, never content lost,
        which is the failure direction the whole module chooses.
        """
        page = PAGE.replace("</head>", "")

        text = readable_text(page.replace("<main>", "<section>").replace("</main>", "</section>"))

        assert OFFER in text
