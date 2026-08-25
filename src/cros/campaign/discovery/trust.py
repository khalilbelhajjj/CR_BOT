"""What an ingress believes about a brief, and how much of one it will read.

Two ingresses now exist - a mailbox and a Drive folder - and they are different
in almost every respect: one polls IMAP and reads MIME, the other polls a REST
API and exports documents. What they share is not transport. It is this:

* **the same two verdicts.** A brief is either from somebody CROS expects to
  hear from, or it is not, and the second case is *quarantined and visible*
  rather than dropped. Two ingresses with two private vocabularies for that
  would mean an operator reading a card has to know which door a brief came
  through before they know what "trusted" meant.
* **the same cap.** A brief becomes an LLM prompt. The reason a 200-page
  document is refused is a property of what happens next, not of where it came
  from, so the cap belongs here rather than once per adapter.

Nothing transport-specific lives in this module, and nothing here decides *how*
a sender is authenticated - that is the part the two ingresses genuinely do
differently, and each keeps its own.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

#: A brief longer than this is not a brief. The cap exists because the body
#: becomes an LLM prompt: a newsletter with a hundred campaigns in it, or a
#: shared drive's entire style guide, should be refused rather than turned into
#: one enormous, expensive, ambiguous parse.
MAX_BRIEF_CHARS: Final[int] = 20_000


class TrustLevel:
    """Why a brief is trusted, or why it is not.

    Carried on ``RawCampaign.metadata`` rather than kept as a private decision,
    because it is the thing a human releasing a quarantined campaign needs to
    read. The *reason* travels with the verdict for the same reason: "not
    trusted" without "because the sender is not on the allowlist" is a dead end
    of exactly the kind the eligibility remedy exists to avoid.
    """

    VERIFIED: Final[str] = "verified"
    QUARANTINED: Final[str] = "quarantined"


def matches(identity: str, allowed: Sequence[str]) -> bool:
    """Exact address, or a domain written with its leading ``@``.

    An empty identity never matches. That is the case worth stating: a message
    with no ``From`` and a Drive file with no owner both arrive here as ``""``,
    and "unknown" must not fall through to "allowed" because the allowlist
    happened to contain a domain the empty string ends with - it does not, but
    the check is cheap and the failure would be silent.
    """
    if not identity:
        return False
    return any(
        identity == entry or (entry.startswith("@") and identity.endswith(entry))
        for entry in allowed
    )


def truncate(text: str) -> str:
    """Cap the brief, and say so inside the brief itself.

    The marker is part of the text on purpose: whatever reads this next - a
    parser, or a human in review - should see that it is looking at part of a
    document rather than all of one.
    """
    if len(text) <= MAX_BRIEF_CHARS:
        return text
    return text[:MAX_BRIEF_CHARS] + "\n\n[truncated by CROS: the message exceeded the brief cap]"
