"""What crosses the wire between a worker and a maker's PC.

A worker that needs a port call made on a maker's PC sends the call's
arguments; the PC runs the same local adapter a worker would and sends back
the ``ProviderCall`` it returned. Both directions are JSON, and both have to
come back as **the value that left**: a ``Decimal`` that returned as a float
would move a cut by a frame, a tuple that returned as a list would fail an
equality the planner relies on.

The values are the ports' own frozen dataclasses, so pydantic's
``TypeAdapter`` does the work - except the render plan, whose operation union
has no discriminator a TypeAdapter can use. It travels as the payload it is
already stored as on the clip, through the same ``plan_from_payload`` QC reads
it back with.

**Strict.** A field the receiving side does not know is refused rather than
dropped: an agent and a server one version apart must disagree loudly, not
render a clip without the field that said where the watermark goes.

This module is imported by the agent, so it may import ``cros.core`` and
nothing that touches a database (see ``tests/unit/test_agent_boundary.py``).
"""

from __future__ import annotations

from decimal import Decimal
from functools import cache
from typing import Any, Final

from pydantic import TypeAdapter, ValidationError

from cros.core.ports.salience import SalienceRequest, SalienceScan
from cros.core.ports.textscan import TextScan, TextScanRequest
from cros.core.ports.transcription import Transcript, TranscriptionRequest
from cros.core.ports.usage import ProviderCall
from cros.core.ports.video import RenderedClip, RenderRequest
from cros.core.render.dynamics import LoudnessEnvelope
from cros.core.render.models import CaptionCue, MediaProbe, plan_from_payload

TRANSCRIBE: Final = "transcribe"
LOUDNESS: Final = "loudness"
SALIENCE: Final = "salience"
TEXTSCAN: Final = "textscan"
RENDER: Final = "render"
PROBE: Final = "probe"
KINDS: Final = (TRANSCRIBE, LOUDNESS, SALIENCE, TEXTSCAN, RENDER, PROBE)

#: How long a PC may hold a call before the waiting worker calls it gone. A
#: render of a minute-long clip on a slow laptop is minutes; a transcription of
#: an hour of footage on a CPU is most of an hour. Everything else is seconds.
LEASE_S: Final[dict[str, int]] = {RENDER: 1800, TRANSCRIBE: 3600}
DEFAULT_LEASE_S: Final = 300

#: Each kind's arguments, by name, and the type each one is.
_ARGUMENTS: Final[dict[str, dict[str, Any]]] = {
    TRANSCRIBE: {"request": TranscriptionRequest},
    LOUDNESS: {"storage_key": str, "start_s": Decimal, "end_s": Decimal},
    SALIENCE: {"request": SalienceRequest},
    TEXTSCAN: {"request": TextScanRequest},
    RENDER: {"request": RenderRequest},
    PROBE: {"storage_key": str},
}

#: What each kind's adapter call returns.
_RESULTS: Final[dict[str, Any]] = {
    TRANSCRIBE: ProviderCall[Transcript],
    LOUDNESS: ProviderCall[LoudnessEnvelope],
    SALIENCE: ProviderCall[SalienceScan],
    TEXTSCAN: ProviderCall[TextScan],
    RENDER: ProviderCall[RenderedClip],
    PROBE: ProviderCall[MediaProbe],
}


def lease_for(kind: str) -> int:
    _known(kind)
    return LEASE_S.get(kind, DEFAULT_LEASE_S)


def _known(kind: str) -> None:
    if kind not in _ARGUMENTS:
        raise ValueError(f"unknown call kind {kind!r}")


@cache
def _adapter(tp: Any) -> TypeAdapter[Any]:
    return TypeAdapter(tp)


def _extra_keys(sent: Any, kept: Any, path: str = "") -> list[str]:
    """Every key in ``sent`` that ``kept`` - the value re-dumped - does not have.

    The ports' dataclasses cannot carry pydantic config, and pydantic ignores an
    unknown field of a plain dataclass, so strictness is checked here: what was
    sent against what the type kept of it.
    """
    if isinstance(sent, dict) and isinstance(kept, dict):
        found = [f"{path}{key}" for key in sent if key not in kept]
        for key in sent:
            if key in kept:
                found += _extra_keys(sent[key], kept[key], f"{path}{key}.")
        return found
    if isinstance(sent, list) and isinstance(kept, list | tuple):
        found = []
        for index, (left, right) in enumerate(zip(sent, kept, strict=False)):
            found += _extra_keys(left, right, f"{path}{index}.")
        return found
    return []


def _dump(tp: Any, value: Any) -> Any:
    return _adapter(tp).dump_python(value, mode="json")


def _load(tp: Any, payload: Any, *, what: str) -> Any:
    try:
        value = _adapter(tp).validate_python(payload)
    except ValidationError as error:
        raise ValueError(f"{what} is not what this version expects: {error}") from error
    extra = _extra_keys(payload, _dump(tp, value))
    if extra:
        raise ValueError(f"{what} carries fields this version does not know: {', '.join(extra)}")
    return value


# =============================================================================
# The render request, by hand: its plan has its own payload
# =============================================================================


_RENDER_FIELDS: Final = frozenset({"plan", "output_key", "captions", "metadata"})


def _dump_render(request: RenderRequest) -> dict[str, Any]:
    return {
        "plan": request.plan.payload(),
        "output_key": request.output_key,
        "captions": _dump(tuple[CaptionCue, ...], request.captions),
        "metadata": dict(request.metadata),
    }


def _load_render(payload: Any) -> RenderRequest:
    if not isinstance(payload, dict):
        raise ValueError("a render request is an object")
    extra = sorted(set(payload) - _RENDER_FIELDS)
    if extra:
        raise ValueError(f"render request carries fields this version does not know: {extra}")
    try:
        plan = plan_from_payload(payload["plan"])
        output_key = payload["output_key"]
    except KeyError as error:
        raise ValueError(f"render request is missing {error}") from error
    sent_plan = payload["plan"]
    extra_plan = _extra_keys(sent_plan, plan.payload())
    if extra_plan:
        raise ValueError(f"render plan carries fields this version does not know: {extra_plan}")
    if not isinstance(output_key, str) or not output_key:
        raise ValueError("render request has no output key")
    captions = _load(
        tuple[CaptionCue, ...], payload.get("captions", []), what="render request captions"
    )
    metadata = _load(dict[str, str], payload.get("metadata", {}), what="render request metadata")
    return RenderRequest(plan=plan, output_key=output_key, captions=captions, metadata=metadata)


# =============================================================================
# Requests and results
# =============================================================================


def encode_request(kind: str, **args: Any) -> dict[str, Any]:
    """The adapter call's keyword arguments, as JSON."""
    _known(kind)
    expected = _ARGUMENTS[kind]
    if set(args) != set(expected):
        raise ValueError(f"{kind} takes {sorted(expected)}, got {sorted(args)}")
    if kind == RENDER:
        return {"request": _dump_render(args["request"])}
    return {name: _dump(tp, args[name]) for name, tp in expected.items()}


def decode_request(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """The keyword arguments to call the adapter with."""
    _known(kind)
    expected = _ARGUMENTS[kind]
    if not isinstance(payload, dict) or set(payload) != set(expected):
        got = sorted(payload) if isinstance(payload, dict) else type(payload).__name__
        raise ValueError(f"{kind} takes {sorted(expected)}, got {got}")
    if kind == RENDER:
        return {"request": _load_render(payload["request"])}
    return {
        name: _load(tp, payload[name], what=f"{kind} argument {name!r}")
        for name, tp in expected.items()
    }


def encode_result(kind: str, call: ProviderCall[Any]) -> dict[str, Any]:
    _known(kind)
    dumped: dict[str, Any] = _dump(_RESULTS[kind], call)
    return dumped


def decode_result(kind: str, payload: dict[str, Any]) -> ProviderCall[Any]:
    _known(kind)
    call: ProviderCall[Any] = _load(_RESULTS[kind], payload, what=f"{kind} result")
    return call
