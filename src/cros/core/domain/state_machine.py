"""Declarative state machines (SPEC 14).

A state machine here is pure data plus pure functions: no database, no clock,
no I/O. That is what allows the transition tables to be exhaustively tested -
every (from, to) pair in the cartesian product is checked, not just the ones a
developer thought to write a test for.

The transactional applier that persists a transition and writes its audit event
lives in ``cros.infrastructure.postgres.transitions``. The rule of what is
legal lives here, and only here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from cros.core.domain.enums import (
    AssetState,
    CampaignState,
    ClipState,
    PayoutState,
    PostState,
    SubmissionState,
)
from cros.core.errors import IllegalTransitionError, TerminalStateError, UnknownStateError


@dataclass(frozen=True, slots=True)
class StateMachine:
    """An immutable transition table for one entity type."""

    entity_type: str
    initial: str
    transitions: Mapping[str, frozenset[str]]
    terminal: frozenset[str]

    # --- Queries ------------------------------------------------------------

    @property
    def states(self) -> frozenset[str]:
        """Every state named anywhere in the table."""
        known = set(self.transitions) | set(self.terminal) | {self.initial}
        for targets in self.transitions.values():
            known |= targets
        return frozenset(known)

    def is_terminal(self, state: str) -> bool:
        self._require_known(state)
        return state in self.terminal

    def allowed_from(self, state: str) -> frozenset[str]:
        """States reachable in one step. Terminal states reach nothing."""
        self._require_known(state)
        return self.transitions.get(state, frozenset())

    def can_transition(self, from_state: str, to_state: str) -> bool:
        self._require_known(from_state)
        self._require_known(to_state)
        return to_state in self.transitions.get(from_state, frozenset())

    # --- Enforcement --------------------------------------------------------

    def validate(self, from_state: str, to_state: str) -> None:
        """Raise unless the transition is declared legal.

        ``TerminalStateError`` is raised in preference to
        ``IllegalTransitionError`` when the source is terminal, because the two
        mean different things to an operator: one is a bug in the caller, the
        other is the system correctly refusing to resurrect a dead entity.
        """
        self._require_known(from_state)
        self._require_known(to_state)

        if from_state in self.terminal:
            raise TerminalStateError(self.entity_type, from_state)

        if to_state not in self.transitions.get(from_state, frozenset()):
            raise IllegalTransitionError(self.entity_type, from_state, to_state)

    def _require_known(self, state: str) -> None:
        if state not in self.states:
            raise UnknownStateError(
                f"Unknown state for {self.entity_type}: {state!r}",
                entity_type=self.entity_type,
                state=state,
            )

    # --- Analysis (used by tests and by the docs generator) -----------------

    def reachable_from(self, state: str) -> frozenset[str]:
        """Transitive closure of states reachable from ``state``."""
        self._require_known(state)
        seen: set[str] = set()
        frontier = [state]
        while frontier:
            current = frontier.pop()
            for target in self.transitions.get(current, frozenset()):
                if target not in seen:
                    seen.add(target)
                    frontier.append(target)
        return frozenset(seen)

    def unreachable_states(self) -> frozenset[str]:
        """States that cannot be reached from ``initial``.

        A non-empty result means the table has dead vocabulary - either a typo
        or a state we forgot to wire up.
        """
        return frozenset(self.states - self.reachable_from(self.initial) - {self.initial})


def _table(pairs: Iterable[tuple[str, Iterable[str]]]) -> Mapping[str, frozenset[str]]:
    return {source: frozenset(str(t) for t in targets) for source, targets in pairs}


# =============================================================================
# Campaign
# =============================================================================

_C = CampaignState

#: Every non-terminal campaign state can be forced to KILLED by the global kill
#: switch or by an explicit human abort (SPEC 31).
CAMPAIGN_MACHINE: Final[StateMachine] = StateMachine(
    entity_type="campaign",
    initial=_C.DISCOVERED,
    transitions=_table(
        [
            (_C.DISCOVERED, [_C.DEDUPED, _C.ABANDONED, _C.KILLED]),
            (_C.DEDUPED, [_C.PARSED, _C.ABANDONED, _C.EXPIRED, _C.KILLED]),
            (_C.PARSED, [_C.ETHICAL_REVIEW, _C.REVIEW_REQUIRED, _C.KILLED]),
            (
                _C.ETHICAL_REVIEW,
                [_C.LEGAL_REVIEW, _C.REJECTED_ETHICAL, _C.REVIEW_REQUIRED, _C.KILLED],
            ),
            (
                _C.LEGAL_REVIEW,
                [_C.RISK_REVIEW, _C.REJECTED_LEGAL, _C.REVIEW_REQUIRED, _C.KILLED],
            ),
            (
                _C.RISK_REVIEW,
                [_C.ELIGIBILITY_CHECK, _C.REJECTED_RISK, _C.REVIEW_REQUIRED, _C.KILLED],
            ),
            (
                _C.ELIGIBILITY_CHECK,
                [_C.SCORING, _C.NOT_ELIGIBLE, _C.REVIEW_REQUIRED, _C.KILLED],
            ),
            # Three exits, and the difference between them is the difference
            # between three different claims:
            #
            #   RECOMMENDED      scored, and worth putting to a human.
            #   ABANDONED        scored, and deliberately not worth doing. Only
            #                    ever reached from arithmetic that is certain -
            #                    a flat rate below the cost of a clip, or a
            #                    deadline that has already passed.
            #   REVIEW_REQUIRED  could not be scored. An unquantified payout, a
            #                    payout model the schema cannot express, or a
            #                    gap in our own price table.
            #
            # The last one exists because ABANDONED is terminal. A campaign that
            # is fine but that CROS could not price must not be permanently lost
            # to a missing row in economic_policy.yaml, and "not worth doing" and
            # "could not be assessed" must not render as the same outcome.
            (_C.SCORING, [_C.RECOMMENDED, _C.REVIEW_REQUIRED, _C.ABANDONED, _C.KILLED]),
            (
                _C.RECOMMENDED,
                [_C.HUMAN_APPROVED, _C.HUMAN_REJECTED, _C.EXPIRED, _C.KILLED],
            ),
            (_C.HUMAN_APPROVED, [_C.MANUAL_JOIN_REQUIRED, _C.KILLED]),
            (
                _C.MANUAL_JOIN_REQUIRED,
                [_C.ACTIVE, _C.ABANDONED, _C.EXPIRED, _C.KILLED],
            ),
            (_C.ACTIVE, [_C.COMPLETED, _C.EXPIRED, _C.ABANDONED, _C.KILLED]),
            # Holding state: a human resolves it back into the pipeline or out
            # of it. It is never auto-upgraded to APPROVE (SPEC 5.3).
            #
            # Re-entry is only ever at or BEFORE the first gate, never after it.
            # Allowing re-entry further down would open the path
            #     PARSED -> REVIEW_REQUIRED -> ELIGIBILITY_CHECK -> SCORING
            # which reaches the economic engine without ever passing the
            # ethical gate, breaking the mandatory ordering of SPEC 5.4. An
            # exhaustive reachability test caught exactly that.
            #
            # Two re-entry points, and the difference between them is what the
            # human fixed:
            #
            #   ETHICAL_REVIEW  the spec is right, run the gates again. The
            #                   cheap case, and the common one.
            #   DEDUPED         the spec itself is wrong, re-parse the brief
            #                   first. Earlier than ETHICAL_REVIEW rather than
            #                   later, so every gate still runs in order and
            #                   the SPEC 5.4 bypass stays closed - DEDUPED
            #                   reaches SCORING only by way of PARSED and all
            #                   four gates.
            #
            # M5 added the second one. Without it a campaign parked for an
            # unquantified payout re-runs every gate against the same spec and
            # parks again, for ever: the parse is cached on
            # (parser_version, content_hash), so nothing re-reads a corrected
            # brief unless the campaign goes back through parsing.
            #
            # The cost is re-running earlier gates. It is small: an ethical
            # review is cached on (content_hash, policy_version), so a re-run
            # on an unchanged brief is a database read, not another LLM call.
            # Ordering is a safety property and safety outranks efficiency
            # (SPEC 56).
            (
                _C.REVIEW_REQUIRED,
                [
                    _C.DEDUPED,
                    _C.ETHICAL_REVIEW,
                    _C.HUMAN_REJECTED,
                    _C.ABANDONED,
                    _C.KILLED,
                ],
            ),
        ]
    ),
    terminal=frozenset(
        {
            _C.COMPLETED,
            _C.REJECTED_ETHICAL,
            _C.REJECTED_LEGAL,
            _C.REJECTED_RISK,
            _C.NOT_ELIGIBLE,
            _C.HUMAN_REJECTED,
            _C.EXPIRED,
            _C.ABANDONED,
            _C.KILLED,
        }
    ),
)


# =============================================================================
# Clip / content
# =============================================================================

_K = ClipState

#: SPEC 25 is enforced structurally: QC_FAILED and HUMAN_REJECTED are terminal,
#: so no retry, replay or race can walk a rejected clip into PUBLISHED.
#: "Regenerate variant" creates a *new* clip; it never revives the old one.
CLIP_MACHINE: Final[StateMachine] = StateMachine(
    entity_type="clip",
    initial=_K.ASSET_INGESTED,
    transitions=_table(
        [
            (_K.ASSET_INGESTED, [_K.TRANSCRIBED, _K.KILLED]),
            (_K.TRANSCRIBED, [_K.MOMENT_DETECTED, _K.KILLED]),
            (_K.MOMENT_DETECTED, [_K.CLIP_GENERATED, _K.KILLED]),
            (_K.CLIP_GENERATED, [_K.QC_PENDING, _K.KILLED]),
            (_K.QC_PENDING, [_K.VIDEO_REVIEW_REQUIRED, _K.QC_FAILED, _K.KILLED]),
            (
                _K.VIDEO_REVIEW_REQUIRED,
                [_K.HUMAN_APPROVED, _K.HUMAN_REJECTED, _K.KILLED],
            ),
            (_K.HUMAN_APPROVED, [_K.PUBLISH_PENDING, _K.KILLED]),
            (_K.PUBLISH_PENDING, [_K.PUBLISHED, _K.PUBLISH_FAILED, _K.KILLED]),
        ]
    ),
    terminal=frozenset(
        {
            _K.PUBLISHED,
            _K.QC_FAILED,
            _K.HUMAN_REJECTED,
            _K.PUBLISH_FAILED,
            _K.KILLED,
        }
    ),
)


# =============================================================================
# Post (one publication attempt on one account)
# =============================================================================

_P = PostState

POST_MACHINE: Final[StateMachine] = StateMachine(
    entity_type="post",
    initial=_P.PENDING,
    transitions=_table(
        [
            (_P.PENDING, [_P.SUBMITTED, _P.FAILED]),
            (_P.SUBMITTED, [_P.LIVE, _P.FAILED]),
            # LIVE is not terminal: a platform can take a post down later, and
            # that fact must be recordable.
            (_P.LIVE, [_P.REMOVED]),
        ]
    ),
    terminal=frozenset({_P.FAILED, _P.REMOVED}),
)


# =============================================================================
# Asset
# =============================================================================

_A = AssetState

#: **``FAILED`` is a dead end for the machine and not for the operator**, and
#: that distinction is the only thing that changed here.
#:
#: It was terminal, on the rule that nothing should resurrect a dead entity,
#: and the rule was right about the *pipeline*: an automatic retry of a step
#: that already failed is a loop that spends money. What it was wrong about is
#: the person. A transcription that failed because the model was not installed
#: left twenty-four megabytes of downloaded video in object storage and no way
#: on earth to run the step again - the media had to be fetched a second time,
#: and for footage that came from a Drive folder somebody has since emptied,
#: not at all. Meanwhile every such row counted for ever on the Broken card,
#: whose whole value is that it is normally empty.
#:
#: Nothing automatic can take either of these edges: ``ASSET_STEPS`` has no
#: entry keyed on ``FAILED``, which a test in ``test_asset_pipeline_steps``
#: pins, so the walk still stops there exactly as it did. They exist for
#: ``cros.cli.assets --retry`` and ``--discard``, both of which record a human
#: actor and a reason.
ASSET_MACHINE: Final[StateMachine] = StateMachine(
    entity_type="asset",
    initial=_A.REGISTERED,
    transitions=_table(
        [
            (_A.REGISTERED, [_A.DOWNLOADING, _A.FAILED]),
            (_A.DOWNLOADING, [_A.STORED, _A.FAILED]),
            (_A.STORED, [_A.TRANSCRIBED, _A.FAILED, _A.PURGED]),
            (_A.TRANSCRIBED, [_A.INDEXED, _A.PURGED]),
            (_A.INDEXED, [_A.PURGED]),
            # Back to STORED only where the bytes are still in the bucket -
            # a condition the machine cannot see and the command checks - and
            # to PURGED for a row whose media is gone and will not come back.
            (_A.FAILED, [_A.STORED, _A.PURGED]),
        ]
    ),
    terminal=frozenset({_A.PURGED}),
)


# =============================================================================
# Submission (one post offered to a campaign platform for payment)
# =============================================================================

_S = SubmissionState

#: **Nothing here is terminal, and that is the point.** Every other machine in
#: this module describes something CROS does; this one describes what a
#: counterparty says about work already done, and a counterparty can change its
#: mind. An acceptance that is later paid short becomes a dispute; a rejection
#: can be contested and overturned. Closing either outcome would mean the
#: system's picture of a campaign could not be corrected by the truth.
SUBMISSION_MACHINE: Final[StateMachine] = StateMachine(
    entity_type="submission",
    initial=_S.PENDING,
    transitions=_table(
        [
            # PENDING is "we intend to submit this". It cannot be accepted or
            # rejected from here: nobody has been asked yet.
            (_S.PENDING, [_S.SUBMITTED]),
            (_S.SUBMITTED, [_S.ACCEPTED, _S.REJECTED, _S.DISPUTED]),
            (_S.ACCEPTED, [_S.DISPUTED]),
            (_S.REJECTED, [_S.DISPUTED]),
            (_S.DISPUTED, [_S.ACCEPTED, _S.REJECTED]),
        ]
    ),
    terminal=frozenset(),
)


# =============================================================================
# Payout (money expected, and then money that did or did not arrive)
# =============================================================================

_Y = PayoutState

#: ``EXPECTED`` is a CROS-computed claim about what the brief owes; every other
#: state is a fact about money. The claim is written first so that "they paid
#: nothing" is recordable at all - a table that only ever held receipts could
#: not represent the most important case in a payout dispute.
#:
#: Not terminal either, for the same reason as submissions plus one more:
#: money moves backwards. A reversal after a full payment is a real event, and
#: ``RECEIVED -> DISPUTED`` is how it gets written down.
PAYOUT_MACHINE: Final[StateMachine] = StateMachine(
    entity_type="payout",
    initial=_Y.EXPECTED,
    transitions=_table(
        [
            (_Y.EXPECTED, [_Y.RECEIVED, _Y.PARTIAL, _Y.MISSING, _Y.DISPUTED]),
            (_Y.PARTIAL, [_Y.RECEIVED, _Y.DISPUTED]),
            (_Y.MISSING, [_Y.RECEIVED, _Y.PARTIAL, _Y.DISPUTED]),
            (_Y.RECEIVED, [_Y.DISPUTED]),
            (_Y.DISPUTED, [_Y.RECEIVED, _Y.PARTIAL, _Y.MISSING]),
        ]
    ),
    terminal=frozenset(),
)


MACHINES: Final[Mapping[str, StateMachine]] = {
    machine.entity_type: machine
    for machine in (
        CAMPAIGN_MACHINE,
        CLIP_MACHINE,
        POST_MACHINE,
        ASSET_MACHINE,
        SUBMISSION_MACHINE,
        PAYOUT_MACHINE,
    )
}


def get_machine(entity_type: str) -> StateMachine:
    """Look up a machine by entity type."""
    try:
        return MACHINES[entity_type]
    except KeyError as exc:
        raise UnknownStateError(
            f"No state machine registered for entity type {entity_type!r}",
            entity_type=entity_type,
            known=sorted(MACHINES),
        ) from exc
