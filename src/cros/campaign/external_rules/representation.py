"""Which URL actually returns the text of a document a campaign named.

**The problem this solves, measured rather than anticipated.** The first five
mandated reads on 2026-10-04 all came back ``TOO_THIN`` - 233 to 261 characters
from a 210 kB response. A Google Docs ``/edit`` URL answers a session-less client
with an application shell; the document is fetched by the browser afterwards. The
same document id at ``/export?format=txt`` returns 1,183 bytes of plain text
beginning *"Audience: US Only, Males 18-35"* - which is a mandatory condition the
brief never stated, and exactly the kind of thing the whole subsystem exists to
find.

**Why this is not a hole in the mandate.** ``mandate.py`` matches the named URL
exactly, and that stays true: the mandate is still consulted against the URL the
row holds. What this module says is that *a mandate authorises a document, not a
character string* - ``/document/d/X/edit`` and ``/document/d/X/export`` are two
representations of the same file, and reading the second is not reading something
else. The identity that must be preserved is the **document id**, and it is
asserted here rather than trusted:

* a derived URL keeps the **same host** as the named one, and
* it keeps the **same document id**, extracted from the named URL and put back
  into the derived one.

So there is no path by which this reaches a document no campaign named: the id
can only come from a URL that already passed the mandate. A host with no rule
below is requested **exactly as named**, which is the conservative default and
what produced the ``TOO_THIN`` finding in the first place.

**Some things have no text form at all, and saying so is cheaper than finding
out.** A Drive *folder* is not a document - reading it means enumerating it,
which needs an API nothing here has - so this module returns no URL for one and
the reader spends no request. On the live base that is 47 rows that would
otherwise each buy an application shell.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

__all__ = ["Representation", "text_representation"]


#: ``docs.google.com/<kind>/d/<id>/...``. The id is captured so it can be put
#: back verbatim: a derived URL that did not carry the same id would be a
#: different document, which is the one thing this module may not produce.
_GOOGLE_DOC: Final[re.Pattern[str]] = re.compile(
    r"^/(?P<kind>document|spreadsheets|presentation)/d/(?P<id>[A-Za-z0-9_-]+)"
)

#: Export format per Google kind. ``txt`` for a document because the rules are
#: prose; ``csv`` for a sheet because a sheet's text *is* its cells, and asking
#: for ``txt`` returns nothing useful.
_GOOGLE_EXPORT: Final[dict[str, str]] = {
    "document": "txt",
    "spreadsheets": "csv",
}

#: Paths on ``drive.google.com`` that are a container rather than a file.
_DRIVE_FOLDER: Final[re.Pattern[str]] = re.compile(r"^/drive/(?:u/\d+/)?folders/")


@dataclass(frozen=True, slots=True)
class Representation:
    """How to get the text of one named document, or why it cannot be got.

    ``url`` is ``None`` when no request would help. That is not a failure and not
    a refusal - it is the answer, and it costs nothing to give.
    """

    url: str | None
    #: Why this URL rather than the named one, or why there is none. Goes into the
    #: record: a derived request that cannot explain itself is one nobody can
    #: audit against the mandate it came from.
    note: str
    #: Whether the response body *is* the text. An export endpoint answers
    #: ``text/plain``, and running an HTML extractor over plain prose would be a
    #: parser looking for tags that are not there - at best a no-op, at worst a
    #: silent mangling of a document whose rules somebody will be held to.
    already_text: bool = False

    @property
    def fetchable(self) -> bool:
        return self.url is not None


def text_representation(url: str) -> Representation:
    """The URL whose body is this document's text.

    Defaults to the named URL unchanged, so a host nobody has written a rule for
    behaves exactly as it did before this module existed.
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path

    if host == "docs.google.com":
        match = _GOOGLE_DOC.match(path)
        if match is not None:
            kind = match.group("kind")
            doc_id = match.group("id")
            fmt = _GOOGLE_EXPORT.get(kind)
            if fmt is None:
                return Representation(
                    url,
                    f"No export format is defined for a Google {kind}; requested as named.",
                )
            # The id is taken from the named URL and written back, so the derived
            # URL addresses the same document by construction. The host is
            # hard-coded to the one that was matched, never carried from input.
            return Representation(
                f"https://docs.google.com/{kind}/d/{doc_id}/export?format={fmt}",
                (
                    f"The named /{kind}/ URL returns an application shell to a "
                    f"session-less client; /export?format={fmt} returns the same "
                    f"document's text (id {doc_id})."
                ),
                already_text=True,
            )

    if host == "drive.google.com" and _DRIVE_FOLDER.search(path):
        return Representation(
            None,
            (
                "A Drive folder is a container, not a document. Reading it means "
                "enumerating it, which needs the Drive API that nothing here has - "
                "so a person opens it. Requesting it would buy an application "
                "shell and nothing else."
            ),
        )

    return Representation(url, "Requested as named; no host rule applies.")
