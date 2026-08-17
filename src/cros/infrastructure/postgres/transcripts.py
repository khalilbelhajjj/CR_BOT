"""Storage for transcripts (SPEC 23).

Keyed on ``(asset_id, model_id)`` by a unique constraint, which makes the cache
and the record the same row: an asset already transcribed by ``whisper-medium``
is not transcribed again, and the same asset transcribed later by ``large-v3``
gets a second row rather than overwriting the first. Re-transcribing at a better
model must not silently invalidate the moments that were detected from the old
one - they name their transcript.

``transcript_of`` rehydrates a stored row into the domain's
:class:`~cros.core.ports.transcription.Transcript`, mirroring
``CampaignRulesStore.spec_of`` and ``ScoreStore.score_of``, and it exists for
the same reason: the detector must read transcripts through the port type, not
through JSONB. A second reader working off the raw column is how the detector
and the CLI end up disagreeing about where a segment starts.

Nothing here commits. The caller's ``session_scope`` owns the transaction.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.errors import CrosError
from cros.core.ports.transcription import Transcript as DomainTranscript
from cros.core.ports.transcription import TranscriptSegment
from cros.infrastructure.postgres.models import Transcript


class TranscriptStore:
    def save(
        self,
        session: Session,
        *,
        asset_id: uuid.UUID,
        transcript: DomainTranscript,
    ) -> Transcript:
        """Append one transcript. Does not commit.

        Segments are stored in the order the transcriber produced them, which is
        chronological, and the moment detector indexes into that order. Sorting
        or de-duplicating them here would silently renumber every moment that
        has ever been detected from this asset.
        """
        row = Transcript(
            asset_id=asset_id,
            language=transcript.language,
            language_confidence=transcript.language_confidence,
            segments=[_segment_payload(segment) for segment in transcript.segments],
            full_text=transcript.text,
            model_id=transcript.model,
        )
        session.add(row)
        session.flush()
        return row

    def find(self, session: Session, *, asset_id: uuid.UUID, model_id: str) -> Transcript | None:
        """The transcript of this asset by this model, if it exists.

        This is the cache check. Transcription is the one step in M3 that costs
        anything - GPU minutes today, an API bill the moment the local model is
        not enough - so it is checked before the provider is called, not after.
        """
        return session.execute(
            select(Transcript).where(
                Transcript.asset_id == asset_id,
                Transcript.model_id == model_id,
            )
        ).scalar_one_or_none()

    def current(self, session: Session, asset_id: uuid.UUID) -> Transcript | None:
        """The newest transcript of an asset, whichever model produced it."""
        return session.execute(
            select(Transcript)
            .where(Transcript.asset_id == asset_id)
            .order_by(Transcript.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

    def require(self, session: Session, asset_id: uuid.UUID) -> Transcript:
        row = self.current(session, asset_id)
        if row is None:
            raise CrosError(
                "asset has no transcript",
                entity_type="asset",
                entity_id=str(asset_id),
                remediation="run transcribe_asset first",
            )
        return row

    @staticmethod
    def transcript_of(row: Transcript) -> DomainTranscript:
        """Rehydrate the stored row into the port's type.

        A stored segment missing a timing is a corrupt row rather than a segment
        at zero, and it is refused here: a moment cut from a fabricated timestamp
        is a clip of the wrong part of the video.
        """
        segments = tuple(_segment_of(payload, row.id) for payload in row.segments)
        duration = max((segment.end_s for segment in segments), default=0.0)
        return DomainTranscript(
            segments=segments,
            language=row.language,
            model=row.model_id,
            duration_s=duration,
            language_confidence=row.language_confidence,
        )


def _segment_payload(segment: TranscriptSegment) -> dict[str, Any]:
    return {
        "start_s": segment.start_s,
        "end_s": segment.end_s,
        "text": segment.text,
        "confidence": segment.confidence,
    }


def _segment_of(payload: dict[str, Any], transcript_id: uuid.UUID) -> TranscriptSegment:
    try:
        start = float(payload["start_s"])
        end = float(payload["end_s"])
        text = str(payload["text"])
    except (KeyError, TypeError, ValueError) as exc:
        raise CrosError(
            "Stored transcript segment is missing a timing or its text",
            entity_type="transcript",
            entity_id=str(transcript_id),
            segment=payload,
        ) from exc
    confidence = payload.get("confidence")
    return TranscriptSegment(
        start_s=start,
        end_s=end,
        text=text,
        confidence=None if confidence is None else float(confidence),
    )


transcript_store = TranscriptStore()
