"""Which tags go under a post, and which the brief will not allow (SPEC 5, 26).

Three kinds of tag, never conflated - the same discipline M7 applies to the four
view numbers, and for the same reason: they mean different things and merging
them loses the one fact anybody needs.

* **Required.** The brief obliges them. A missing ``#ad`` is an undisclosed
  advertisement, so these are contractual and are never dropped for room.
* **Forbidden.** The brief refuses them. Parsed since M1 and, until this module,
  **enforced nowhere** - a brief could say "never mention a competitor", CROS
  would record it faithfully and then post it anyway.
* **Suggested.** Proposed from what the clip actually says. Not "the best" -
  nothing has measured them. They are a proposal, recorded as one, so that when
  there are published posts behind them something can finally say which ones
  correlated with views. Calling them optimal today would be exactly the
  invented number this project refuses.

**A suggestion never outranks the brief.** Every proposed tag is checked against
the forbidden list before it can reach a post, and a suggestion that duplicates
a required tag is dropped rather than repeated. This is the whole reason tag
selection is a decision made here and not inside a publisher: a transport does
not know what a brief forbids, so a transport must not choose tags.

**A brief that requires and forbids the same tag is not resolved here.** Both
readings came from the same parse of the same prose, and picking one silently
would be a legal decision taken by a merge function. It is reported as a
conflict and the caller parks it for a human - the M2 rule, unchanged: a policy
number can be moved, a brief cannot.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

#: How many tags a post gets at most. Not a platform limit - YouTube's is a
#: character budget the adapter enforces, and hashtags in a caption have no hard
#: cap - but a post wearing forty hashtags reads as spam to a human and to a
#: ranker. Required tags are exempt: an obligation is not subject to a budget.
DEFAULT_LIMIT: Final[int] = 12


@dataclass(frozen=True, slots=True)
class RefusedTag:
    """A proposal that will not be posted, and the reason it will not be."""

    tag: str
    reason: str


@dataclass(frozen=True, slots=True)
class TagPlan:
    """What will go under the post, what will not, and what nobody can decide.

    Kept as three lists rather than one merged answer because the operator
    reviewing a card needs to see *why* a tag is there: an obligation and a
    guess look identical once they are concatenated, and only one of them is
    safe to remove.
    """

    required: tuple[str, ...] = ()
    suggested: tuple[str, ...] = ()
    refused: tuple[RefusedTag, ...] = ()
    #: Tags the brief both demands and forbids. Non-empty means the brief did
    #: not say something coherent, and a human decides - not this function.
    conflicts: tuple[str, ...] = field(default_factory=tuple)

    @property
    def all_tags(self) -> tuple[str, ...]:
        """What actually goes on the post, obligations first, each one a hashtag.

        Order matters downstream: the YouTube adapter spends a 500-character
        budget in the order it is given, so the required tags being first is
        what makes them the last to be dropped.

        **The ``#`` is added here rather than trusted from the source.** A
        brief writes ``#aixfunded`` and a model asked for tags returns
        ``aitrading``; both are tags, and a caption that renders one as a
        hashtag and the other as a bare word beside it looks like a mistake to
        every viewer and counts as one to a platform. The adapters that want
        the bare word - YouTube's ``tags`` field - strip it back off, which is
        the direction that cannot lose information.
        """
        return tuple(as_hashtag(tag) for tag in self.required + self.suggested)

    @property
    def is_postable(self) -> bool:
        """False when the brief contradicted itself and nobody has settled it."""
        return not self.conflicts


def as_hashtag(tag: str) -> str:
    """``aitrading`` and ``#aitrading`` both become ``#aitrading``.

    Presentation only. :func:`normalise` is still what comparison uses, and it
    goes the other way.
    """
    stripped = tag.strip()
    if not stripped:
        return stripped
    return stripped if stripped.startswith("#") else f"#{stripped}"


def normalise(tag: str) -> str:
    """The comparable form of a tag: no ``#``, no spaces, folded case.

    Comparison only. What gets *posted* keeps the casing it arrived with,
    because ``#MyBrand`` and ``#mybrand`` are the same tag to a platform and two
    different things to the brand whose name it is.
    """
    return tag.strip().lstrip("#").strip().casefold()


def assemble(
    *,
    required: Sequence[str] = (),
    forbidden: Sequence[str] = (),
    suggested: Sequence[str] = (),
    limit: int = DEFAULT_LIMIT,
) -> TagPlan:
    """Merge the brief's obligations with the clip's proposals.

    The order of operations is the whole content of this function:

    1. **Conflicts first.** If the brief both requires and forbids a tag,
       nothing else is decided - the plan comes back unpostable and a human
       reads the brief.
    2. **Required next**, deduplicated, in the order the brief gave them, and
       never dropped for room.
    3. **Suggestions last**, each one refused if the brief forbids it, if it
       repeats something already there, or if the limit is spent - and each
       refusal carries its reason, because "your tag vanished" is the kind of
       silence this project treats as a bug.

    Matching is exact and case-insensitive, on the normalised form. Deliberately
    not substring matching: a brief forbidding ``#crypto`` would then also
    silently drop ``#cryptography``, and a rule nobody can predict from reading
    the brief is worse than one that occasionally lets a near-miss through. The
    ethical and legal gates are what stand between a campaign and a *topic*;
    this list is for the exact strings a brief named.
    """
    forbidden_keys = {normalise(tag) for tag in forbidden if normalise(tag)}

    conflicts = tuple(tag for tag in _deduplicated(required) if normalise(tag) in forbidden_keys)
    if conflicts:
        # Nothing else is computed. A partial plan built from a brief that
        # contradicts itself is a plan someone might post.
        return TagPlan(conflicts=conflicts)

    kept_required = _deduplicated(required)
    seen = {normalise(tag) for tag in kept_required}

    kept_suggested: list[str] = []
    refused: list[RefusedTag] = []
    for tag in suggested:
        key = normalise(tag)
        if not key:
            continue
        if key in forbidden_keys:
            refused.append(RefusedTag(tag, "the brief forbids this tag"))
        elif key in seen:
            # Not a refusal worth a reason line of its own on a card, but not
            # silence either: the operator asked where their tag went.
            refused.append(RefusedTag(tag, "already carried by the brief's own tags"))
        elif len(kept_required) + len(kept_suggested) >= limit:
            refused.append(RefusedTag(tag, f"past the {limit}-tag limit for one post"))
        else:
            kept_suggested.append(tag.strip())
            seen.add(key)

    return TagPlan(
        required=kept_required,
        suggested=tuple(kept_suggested),
        refused=tuple(refused),
    )


def _deduplicated(tags: Sequence[str]) -> tuple[str, ...]:
    """First spelling wins, order preserved, empties dropped."""
    seen: set[str] = set()
    kept: list[str] = []
    for tag in tags:
        key = normalise(tag)
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(tag.strip())
    return tuple(kept)
