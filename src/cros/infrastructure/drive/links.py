"""Reading a Google Drive share link (SPEC 16.1).

Campaign organisers hand out source material as a Drive link — a folder of
footage, or one file — and a link is what an operator has in their hand. It is
not an id, and the id is what the API takes.

Pure: a string in, a target out. No network, no credentials, no clock. Every
form below has been seen in the wild; the ``/d/`` path form is what the share
dialog produces today and the ``?id=`` query forms are what older links and
"copy download link" still produce.

**An unrecognised link is refused, never guessed at.** Drive ids are opaque, so
a heuristic that scraped the longest path segment would eventually hand the API
a fragment of somebody's URL and ask what is in it. Refusing costs the operator
one sentence; guessing costs them a confusing 404 at best.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import parse_qs, urlsplit

from cros.core.errors import CrosError

#: Drive ids are URL-safe and opaque. Anchoring the whole match is what keeps a
#: path fragment from being read as an id.
_ID = re.compile(r"[A-Za-z0-9_-]{10,}")

_FILE_PATH = re.compile(r"/file/d/([A-Za-z0-9_-]{10,})")
_FOLDER_PATH = re.compile(r"/(?:drive/)?(?:u/\d+/)?folders/([A-Za-z0-9_-]{10,})")
_DOC_PATH = re.compile(r"/document/d/([A-Za-z0-9_-]{10,})")

_DRIVE_HOSTS = frozenset({"drive.google.com", "docs.google.com"})


class DriveTarget(StrEnum):
    FILE = "file"
    FOLDER = "folder"


@dataclass(frozen=True, slots=True)
class DriveLink:
    """What a share link points at."""

    target: DriveTarget
    id: str

    @property
    def is_folder(self) -> bool:
        return self.target is DriveTarget.FOLDER


def parse_drive_link(raw: str) -> DriveLink:
    """Read a Drive link, or a bare id, into something the API can be asked about.

    A bare id is accepted because operators paste them: the id is what is left
    after somebody strips a URL by hand, and refusing it would be pedantry. It
    is read as a *file*, which is the commoner case and, being wrong rather
    than dangerous, produces a clear "not found" instead of a wrong download.
    """
    text = raw.strip()
    if not text:
        raise CrosError(
            "No Drive link was given",
            remediation="Paste the share link, or the id from its URL.",
        )

    if "://" not in text:
        if _ID.fullmatch(text):
            return DriveLink(DriveTarget.FILE, text)
        raise CrosError(
            f"{text!r} is neither a Drive link nor a Drive id",
            remediation="Use the share link from Drive, or the id out of its URL.",
        )

    parts = urlsplit(text)
    host = parts.netloc.lower().removeprefix("www.")
    if host not in _DRIVE_HOSTS:
        raise CrosError(
            f"{host or text!r} is not a Google Drive address",
            remediation=(
                "Drive links look like drive.google.com/file/d/... or "
                "drive.google.com/drive/folders/..."
            ),
        )

    # Folders first: a folder URL also contains segments that would satisfy the
    # looser file patterns, and reading a folder as a file is the wrong answer
    # in the direction that produces a confusing error rather than no error.
    for pattern, target in (
        (_FOLDER_PATH, DriveTarget.FOLDER),
        (_FILE_PATH, DriveTarget.FILE),
        (_DOC_PATH, DriveTarget.FILE),
    ):
        found = pattern.search(parts.path)
        if found:
            return DriveLink(target, found.group(1))

    query = parse_qs(parts.query)
    for key in ("id", "ids"):
        values = query.get(key) or []
        if values and _ID.fullmatch(values[0]):
            return DriveLink(DriveTarget.FILE, values[0])

    raise CrosError(
        "That Drive link does not name a file or a folder",
        remediation=(
            "Open it in Drive and use Share > Copy link; a search or 'my drive' "
            "page has nothing to download."
        ),
    )


__all__ = ["DriveLink", "DriveTarget", "parse_drive_link"]
