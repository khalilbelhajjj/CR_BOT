"""What one account can actually do, before anything decides to do it.

**The question CROS could not answer.** Capability was a property of the
*platform on this machine*: a registry said "youtube publishes through the
official API", and every account whose ``platform`` column read ``youtube``
inherited that answer. With one channel linked, that is indistinguishable from
the truth. With two, it is wrong in the worst way available - CROS would upload
to whichever channel the grant belongs to while telling the operator, the audit
log and the campaign platform that it published as the other one.

So capability is computed per account here, and it carries **why**. A refusal
an operator cannot read is a refusal they will work around.

Three states, and the middle one is the point:

* **``AVAILABLE``** - CROS holds a credential *and* has verified it belongs to
  this account.
* **``UNVERIFIED``** - a credential exists for the platform and nobody has
  checked which account it opens. Not a refusal: it is today's state for every
  account CROS has, and turning it into one overnight would stop a system that
  works. It is a warning that becomes a refusal the moment a second account on
  the same platform appears.
* **``UNAVAILABLE``** - no authorised path exists. TikTok upload is here, and it
  is a statement about what the platform offers an ordinary account rather than
  about effort.

Pure: no database, no network, no registry lookup. The caller passes what it
found and this decides what it means.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from cros.core.domain.enums import PublishMode


class CapabilityState(StrEnum):
    """Whether an action is open to this account, and how confidently."""

    AVAILABLE = "AVAILABLE"
    #: A credential exists for the platform; nobody has confirmed it is this
    #: account's. See the module docstring for why this is not a refusal.
    UNVERIFIED = "UNVERIFIED"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class Capability:
    """One thing an account can or cannot do, and the reason."""

    name: str
    state: CapabilityState
    detail: str

    @property
    def usable(self) -> bool:
        """Whether an automatic path may be taken.

        ``UNVERIFIED`` counts as usable and that is the deliberate part: it is
        the state every account is in until somebody verifies one, and
        refusing it would stop a working system to fix a risk that has not
        materialised.
        """
        return self.state is not CapabilityState.UNAVAILABLE

    def payload(self) -> dict[str, str]:
        return {"name": self.name, "state": self.state.value, "detail": self.detail}


@dataclass(frozen=True, slots=True)
class AccountCapabilities:
    """Everything CROS believes one account can do."""

    platform: str
    publish: Capability
    measure: Capability

    @property
    def all(self) -> tuple[Capability, ...]:
        return (self.publish, self.measure)

    @property
    def verified(self) -> bool:
        """Whether every available capability has been checked against reality."""
        return all(
            capability.state is not CapabilityState.UNVERIFIED
            for capability in self.all
            if capability.usable
        )

    def payload(self) -> dict[str, object]:
        return {
            "platform": self.platform,
            "capabilities": [capability.payload() for capability in self.all],
            "verified": self.verified,
        }

    def describe(self) -> str:
        parts = [f"{c.name}={c.state.value.lower()}" for c in self.all]
        return "  ".join(parts)


#: Said when a platform offers no authorised automatic path at all. Named
#: because it is the honest answer for two of the three platforms CROS posts
#: to, and it should read the same way every time it is given.
NO_AUTHORISED_PATH: Final[str] = (
    "no authorised automatic path exists for this platform on an ordinary account"
)


def capabilities_of(
    *,
    platform: str,
    publish_mode: PublishMode | None,
    metrics_automatic: bool,
    credential_owner: str | None,
    account_external_id: str | None,
) -> AccountCapabilities:
    """Decide what this account can do, from what the caller found.

    Args:
        platform: the account's platform.
        publish_mode: what the registered publisher for this platform declares,
            or ``None`` when no publisher is registered at all.
        metrics_automatic: whether a metrics provider for this platform can
            read numbers without a human.
        credential_owner: the platform's own id for the account the credential
            opens - a YouTube channel id, say - or ``None`` when nothing has
            asked.
        account_external_id: the platform's own id recorded against this
            account, or ``None`` when it was never filled in.

    The two ids are the whole verification. When both are known they must
    match, and a mismatch is the one case that produces ``UNAVAILABLE`` for a
    platform that otherwise works: publishing as the wrong channel is worse
    than not publishing.
    """
    return AccountCapabilities(
        platform=platform,
        publish=_publish_capability(publish_mode, credential_owner, account_external_id),
        measure=_measure_capability(metrics_automatic, credential_owner, account_external_id),
    )


def _ownership(
    credential_owner: str | None, account_external_id: str | None
) -> tuple[CapabilityState, str] | None:
    """The verification verdict, or ``None`` when it does not apply."""
    if credential_owner is None or account_external_id is None:
        return (
            CapabilityState.UNVERIFIED,
            "no check has confirmed the stored credential belongs to this account",
        )
    if credential_owner != account_external_id:
        return (
            CapabilityState.UNAVAILABLE,
            (
                f"the credential opens {credential_owner!r} and this account is "
                f"{account_external_id!r}; acting would publish as the wrong one"
            ),
        )
    return None


def _publish_capability(
    publish_mode: PublishMode | None,
    credential_owner: str | None,
    account_external_id: str | None,
) -> Capability:
    if publish_mode is None:
        return Capability("publish", CapabilityState.UNAVAILABLE, "no publisher is registered")
    if publish_mode is PublishMode.UNSUPPORTED:
        return Capability("publish", CapabilityState.UNAVAILABLE, NO_AUTHORISED_PATH)
    if publish_mode is PublishMode.ASSISTED:
        # Available, and deliberately: a human uploading the file CROS prepared
        # is a working path, not a missing one. What it is not is *automatic*,
        # and the detail says so rather than the state pretending otherwise.
        return Capability(
            "publish",
            CapabilityState.AVAILABLE,
            "assisted: CROS prepares the file and caption, a person uploads",
        )

    verdict = _ownership(credential_owner, account_external_id)
    if verdict is not None:
        state, detail = verdict
        return Capability("publish", state, detail)
    return Capability("publish", CapabilityState.AVAILABLE, f"automatic via {publish_mode.value}")


def _measure_capability(
    metrics_automatic: bool,
    credential_owner: str | None,
    account_external_id: str | None,
) -> Capability:
    if not metrics_automatic:
        return Capability(
            "measure",
            CapabilityState.UNAVAILABLE,
            "numbers are read off the screen and typed in",
        )

    verdict = _ownership(credential_owner, account_external_id)
    if verdict is not None:
        state, detail = verdict
        return Capability("measure", state, detail)
    return Capability("measure", CapabilityState.AVAILABLE, "read from the platform's own API")


__all__ = [
    "NO_AUTHORISED_PATH",
    "AccountCapabilities",
    "Capability",
    "CapabilityState",
    "capabilities_of",
]
