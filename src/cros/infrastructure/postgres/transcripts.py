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
from cros.core.logging import get_logger
from cros.core.ports.transcription import Transcript as DomainTranscript
from cros.core.ports.transcription import TranscriptSegment, TranscriptWord
from cros.infrastructure.postgres.models import Transcript

logger = get_logger(__name__)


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
    """One segment as JSON, with its words nested inside it.

    Nested rather than a second column, and rather than a table of their own,
    because a word only means anything as part of the segment it was aligned
    against: it is read whenever that segment is read, never on its own, and
    never joined to. The column is JSONB, so the key is simply absent on every
    row written before this - which is what :func:`_segment_of` reads as "this
    transcript has no word timings", the same answer it gives for a decoder
    that produced none.
    """
    payload: dict[str, Any] = {
        "start_s": segment.start_s,
        "end_s": segment.end_s,
        "text": segment.text,
        "confidence": segment.confidence,
    }
    if segment.words:
        payload["words"] = [
            {
                "start_s": word.start_s,
                "end_s": word.end_s,
                "text": word.text,
                "confidence": word.confidence,
            }
            for word in segment.words
        ]
    return payload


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
        words=_words_of(payload.get("words"), transcript_id),
    )


def _words_of(raw: Any, transcript_id: uuid.UUID) -> tuple[TranscriptWord, ...]:
    """The segment's stored words, and nothing where there are none.

    **A malformed word is dropped; a malformed segment is refused.** The
    asymmetry is deliberate and is the same one the whisper adapter makes: a
    segment's timings are where the clip is cut from, so a corrupt one would cut
    the wrong part of the video and there is no safe reading of it. A word's
    timings decide where a highlight sits inside a line that is on screen
    either way, so the worst a missing one costs is that one word never lights
    up - which is not worth refusing a transcript, and therefore a whole clip,
    over.
    """
    if not isinstance(raw, list):
        return ()
    words: list[TranscriptWord] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        try:
            start = float(entry["start_s"])
            end = float(entry["end_s"])
            text = str(entry["text"])
        except (KeyError, TypeError, ValueError):
            logger.warning("transcript.word_unreadable", transcript_id=str(transcript_id))
            continue
        if not text.strip() or end < start or start < 0:
            continue
        confidence = entry.get("confidence")
        words.append(
            TranscriptWord(
                start_s=start,
                end_s=end,
                text=text,
                confidence=None if confidence is None else float(confidence),
            )
        )
    return tuple(words)


transcript_store = TranscriptStore()
