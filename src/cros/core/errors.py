"""Typed domain exceptions.

Every failure mode that the system is allowed to have gets a named exception.
An illegal transition, a blocked action or a replayed callback must never be a
silent log line - it raises, and the caller decides (SPEC 14, SPEC 49).
"""

from __future__ import annotations

from typing import Any


class CrosError(Exception):
    """Base class for every CROS domain error."""

    #: Stable machine-readable code, safe to expose in APIs and audit events.
    code: str = "CROS_ERROR"

    def __init__(self, message: str, **context: Any) -> None:
        super().__init__(message)
        self.message = message
        self.context: dict[str, Any] = context

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "context": self.context}

    def __str__(self) -> str:
        if not self.context:
            return self.message
        rendered = ", ".join(f"{k}={v!r}" for k, v in sorted(self.context.items()))
        return f"{self.message} ({rendered})"


# --- State machine ----------------------------------------------------------


class StateMachineError(CrosError):
    code = "STATE_MACHINE_ERROR"


class IllegalTransitionError(StateMachineError):
    """A transition that the state machine does not declare as legal."""

    code = "ILLEGAL_TRANSITION"

    def __init__(self, entity_type: str, from_state: str, to_state: str) -> None:
        super().__init__(
            f"Illegal transition for {entity_type}: {from_state} -> {to_state}",
            entity_type=entity_type,
            from_state=from_state,
            to_state=to_state,
        )
        self.entity_type = entity_type
        self.from_state = from_state
        self.to_state = to_state


class TerminalStateError(StateMachineError):
    """An attempt to move an entity out of a terminal state.

    This is what makes SPEC 25 mechanical: a HUMAN_REJECTED or QC_FAILED clip
    cannot be resurrected into PUBLISHED by a retry.
    """

    code = "TERMINAL_STATE"

    def __init__(self, entity_type: str, state: str) -> None:
        super().__init__(
            f"{entity_type} is in terminal state {state} and cannot transition",
            entity_type=entity_type,
            state=state,
        )
        self.entity_type = entity_type
        self.state = state


class UnknownStateError(StateMachineError):
    code = "UNKNOWN_STATE"


# --- Safety gates -----------------------------------------------------------


class KillSwitchActiveError(CrosError):
    """The global kill switch is engaged; no critical work may proceed (SPEC 31)."""

    code = "KILL_SWITCH_ACTIVE"

    def __init__(self, reason: str | None = None) -> None:
        super().__init__("Kill switch is active; critical operations are blocked", reason=reason)
        self.reason = reason


class BlockedActionError(CrosError):
    """A guard refused an action. Fail closed (SPEC 49)."""

    code = "BLOCKED_ACTION"


class UnsafeUrlError(BlockedActionError):
    """A URL failed the SSRF guard."""

    code = "UNSAFE_URL"


# --- Idempotency / control plane -------------------------------------------


class IdempotencyError(CrosError):
    code = "IDEMPOTENCY_ERROR"


class DuplicateOperationError(IdempotencyError):
    """The same logical operation was submitted twice (SPEC 15)."""

    code = "DUPLICATE_OPERATION"


class ActionAlreadyConsumedError(CrosError):
    """A Telegram callback (or equivalent one-shot token) was replayed."""

    code = "ACTION_ALREADY_CONSUMED"


class ActionExpiredError(CrosError):
    code = "ACTION_EXPIRED"


class ActionStateMismatchError(CrosError):
    """The entity moved on since the button was rendered (SPEC 4)."""

    code = "ACTION_STATE_MISMATCH"


class UnauthorisedError(CrosError):
    code = "UNAUTHORISED"


# --- Configuration / providers ---------------------------------------------


class ConfigurationError(CrosError):
    code = "CONFIGURATION_ERROR"


class ProviderError(CrosError):
    code = "PROVIDER_ERROR"


class ProviderUnavailableError(ProviderError):
    code = "PROVIDER_UNAVAILABLE"


class AgentOfflineError(ProviderUnavailableError):
    """The maker's PC that should make this call is not there (2026-11-27).

    Nobody took the call in time, the PC took it and went quiet past its lease,
    or its key was revoked. Unavailable, not failed: nothing is wrong with the
    media, so the asset or clip keeps its state and carries on when the PC
    comes back. A step that would otherwise fall back to a lesser measurement
    must re-raise this rather than quietly make a worse video.
    """

    code = "AGENT_OFFLINE"


class ProviderCreditError(ProviderError):
    """The provider refused because the account is out of money (SPEC 30).

    A subclass rather than a flag, because the caller does something different
    with it: every other ``ProviderError`` means "this request was bad and
    asking again will not help", and this one means "every request will fail
    until somebody pays". Nothing about the brief is wrong, and routing it to
    human review as an unparseable campaign would put the operator in front of
    the wrong question entirely.

    Found on 2026-09-08, from the other end: an account sat 0.17 USD unpaid and
    the only thing that would have said so was a campaign stuck at a gate.
    """

    code = "PROVIDER_CREDIT_EXHAUSTED"


class UnsupportedCapabilityError(ProviderError):
    """The authorised path for this action does not exist (SPEC 6.1).

    Raised instead of falling back to any form of circumvention.
    """

    code = "UNSUPPORTED_CAPABILITY"
