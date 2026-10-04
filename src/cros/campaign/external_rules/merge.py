"""Fold what was detected into what is on file, and keep both halves honest.

Two sources say something about the rulesets a campaign invokes and they are
authoritative about different halves of the answer:

* the **detector** is authoritative about *which* rulesets exist, and about
  their label, kind, mandatoriness and link. It re-derives all of that from the
  brief on every read, for free, so there is nothing to gain from storing it and
  one thing to lose - a stored label going stale against a re-fetched brief.
* the **table** is authoritative about *how far each one has got*. ``REFERENCED``
  is a conclusion about the brief and survives a restart because the brief does;
  ``PARSED``, ``UNREACHABLE`` and a ``spec_delta`` are work somebody paid for and
  do not.

This module is the one place those two are put together, and it is pure so the
rule can be asserted without a database.

**Nothing here can conclude "no corpus".** A ruleset is in the result if either
side has it, never only if both do - so neither a detector that stopped
recognising a label nor an empty table can take RULE COVERAGE from 0 to 100.
That direction is the one failure this subsystem may not have: absence of
evidence about a document is never permission to approve without it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from cros.core.scoring.models import ExternalRuleset

__all__ = ["merge"]


def merge(
    detected: Sequence[ExternalRuleset],
    stored: Mapping[str, ExternalRuleset],
) -> tuple[ExternalRuleset, ...]:
    """Every ruleset this campaign invokes, with the state we actually have.

    ``stored`` is keyed on ``source_id``, which is a digest of the campaign and
    the evidence that produced the row - so a brief whose reference block is
    unchanged rejoins its stored state, and one that now names a different
    document gets a new row rather than inheriting the old one's ``PARSED``.

    **The stored state wins outright** where a row exists, with no ladder and no
    comparison. A ladder would have to rank ``UNREACHABLE`` against
    ``REFERENCED``, which is a question with no answer, and the detector has
    nothing to contribute anyway: it only ever produces ``REFERENCED`` or
    ``UNSUPPORTED``, both of which mean "not read". Keeping the rule to one
    sentence is what makes it checkable. The writer
    (``ExternalRulesetStore.sync``) carries the one case that needs judgement -
    a document whose *kind* changed under a state that was never acquired.

    **Rows the detector no longer finds are kept, at the end.** A re-fetch
    rewrites ``raw_brief``, and a brief that no longer names its Google Doc has
    not stopped being governed by it. Dropping the row would raise COVERAGE on
    the strength of a scrape, which is the one thing it may never do.
    """
    out: list[ExternalRuleset] = []
    seen: set[str] = set()

    for ruleset in detected:
        seen.add(ruleset.source_id)
        row = stored.get(ruleset.source_id)
        if row is None:
            out.append(ruleset)
            continue
        # The detector's description, the table's progress. ``replace`` rather
        # than a fresh construction so that a field added to ``ExternalRuleset``
        # later travels from the detector by default - the half that is cheap to
        # recompute - instead of silently arriving as a dataclass default.
        out.append(replace(ruleset, state=row.state, spec_delta=row.spec_delta))

    out.extend(row for source_id, row in stored.items() if source_id not in seen)
    return tuple(out)
