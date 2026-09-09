"""Reading a campaign off a screenshot.

The rule this file exists to hold in place: **the reader transcribes, it does
not decide.** A screenshot is cropped, blurry and half-scrolled, and the
readings that decide whether a campaign pays - a rate, a threshold, a deadline -
are exactly the ones a helpful model will complete from context. A transcription
with an invented number in it is worse than no transcription, because it enters
the system as something a human supplied and is trusted accordingly.

So what is tested here is mostly what the reader refuses to do: pass on a
truncated answer, pass on an empty one, or ingest a photo that is not a campaign
page at all.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from cros.campaign.discovery.screenshot import (
    MAX_IMAGES,
    NOT_A_CAMPAIGN,
    READER_VERSION,
    RESPONSE_SCHEMA,
    Reading,
    ScreenshotReader,
    is_a_campaign_page,
)
from cros.core.errors import ProviderError
from cros.core.ports.llm import IMAGE_MEDIA_TYPES, LLMDocument, LLMImage
from cros.infrastructure.drive import DriveMedia
from cros.infrastructure.fakes import FakeLLMClient

pytestmark = pytest.mark.unit

PAGE = "AiXFunded\nPays $6 per 1,000 views\nMinimum payout: 2,000 views"


def _image(data: bytes = b"\xff\xd8jpeg-bytes") -> LLMImage:
    return LLMImage(data=data, media_type="image/jpeg")


class TestTheImageItself:
    def test_an_image_with_no_bytes_is_refused(self) -> None:
        with pytest.raises(ValueError, match="not an image"):
            LLMImage(data=b"")

    def test_a_type_no_provider_accepts_is_refused_at_the_door(self) -> None:
        """Refused here, where the operator can be told. Sent to the provider
        it fails with a message they never see, and "your screenshot did
        nothing" is the worst possible answer to somebody who just sent one."""
        with pytest.raises(ValueError, match="not an image type"):
            LLMImage(data=b"x", media_type="image/heic")

    def test_the_types_telegram_produces_are_all_accepted(self) -> None:
        assert "image/jpeg" in IMAGE_MEDIA_TYPES
        assert "image/png" in IMAGE_MEDIA_TYPES


class TestTranscribing:
    def test_the_page_comes_back_as_the_brief(self) -> None:
        llm = FakeLLMClient().queue_response(PAGE)

        call = ScreenshotReader(llm).read((_image(),))

        assert call.result.text == PAGE

    def test_the_usage_comes_back_with_it(self) -> None:
        """A caller must not be able to obtain the transcription while
        forgetting to book what it cost."""
        llm = FakeLLMClient().queue_response(PAGE)

        call = ScreenshotReader(llm).read((_image(),))

        assert call.usage.cost.amount > 0

    def test_the_images_reach_the_model(self) -> None:
        llm = FakeLLMClient().queue_response(PAGE)

        ScreenshotReader(llm).read((_image(b"one"), _image(b"two")))

        assert len(llm.calls[0].images) == 2

    def test_the_instruction_forbids_inventing_a_number(self) -> None:
        """The one rule the whole design rests on, asserted so that editing it
        away is a failing test rather than a quiet change of behaviour."""
        llm = FakeLLMClient().queue_response(PAGE)

        ScreenshotReader(llm).read((_image(),))

        system = "\n".join(m.content for m in llm.calls[0].messages if m.role == "system")
        assert "illegible" in system
        assert "Never infer" in system

    def test_the_call_is_labelled_so_its_spend_is_identifiable(self) -> None:
        llm = FakeLLMClient().queue_response(PAGE)

        ScreenshotReader(llm).read((_image(),))

        assert llm.calls[0].purpose == "screenshot_transcription"
        assert llm.calls[0].metadata["reader_version"] == READER_VERSION


class TestWhatItRefuses:
    def test_a_truncated_transcription_is_refused_rather_than_trimmed(self) -> None:
        """Half a brief parses into a spec that looks complete and is not."""
        llm = FakeLLMClient().queue_response(PAGE, finish_reason="max_tokens")

        with pytest.raises(ProviderError, match="cut off"):
            ScreenshotReader(llm).read((_image(),))

    def test_an_empty_transcription_is_refused(self) -> None:
        llm = FakeLLMClient().queue_response("   ")

        with pytest.raises(ProviderError, match="empty"):
            ScreenshotReader(llm).read((_image(),))

    def test_nothing_to_read_is_not_a_read(self) -> None:
        with pytest.raises(ValueError, match="at least one screenshot or document"):
            ScreenshotReader(FakeLLMClient()).read(())

    def test_an_album_past_the_ceiling_is_refused_before_it_is_paid_for(self) -> None:
        llm = FakeLLMClient()

        with pytest.raises(ValueError, match="ceiling"):
            ScreenshotReader(llm).read(tuple(_image() for _ in range(MAX_IMAGES + 1)))

        assert llm.calls == []


class TestNotACampaignPage:
    """A photo sent by mistake is answered, not ingested.

    Ingesting it costs a second paid call to parse and leaves a nonsense
    campaign in the queue for somebody to abandon by hand.
    """

    def test_a_page_that_is_not_a_campaign_is_recognised(self) -> None:
        assert not is_a_campaign_page(NOT_A_CAMPAIGN)

    def test_a_real_page_is_recognised(self) -> None:
        assert is_a_campaign_page(PAGE)

    def test_one_wrong_tab_in_an_album_does_not_discard_the_others(self) -> None:
        """Three screenshots, one of them the wrong app. The other two are
        still the campaign."""
        assert is_a_campaign_page(f"{NOT_A_CAMPAIGN}\n\n{PAGE}")


class TestAPdfIsReadTheSameWay:
    """Campaign rules arrive as a PDF at least as often as as a picture.

    Refusing them and telling the operator to convert the file is technically
    a workaround and practically a reason the campaign never gets entered.
    """

    def test_a_pdf_reaches_the_model(self) -> None:
        llm = FakeLLMClient().queue_response(PAGE)

        ScreenshotReader(llm).read((), (LLMDocument(data=b"%PDF-1.4", name="rules.pdf"),))

        assert len(llm.calls[0].documents) == 1
        assert llm.calls[0].images == ()

    def test_a_pdf_and_a_screenshot_are_one_brief(self) -> None:
        """One campaign whose terms are split across two files is one campaign.
        Two, each holding half the rules, both look complete."""
        llm = FakeLLMClient().queue_response(PAGE)

        call = ScreenshotReader(llm).read((_image(),), (LLMDocument(data=b"%PDF-1.4"),))

        assert len(llm.calls) == 1
        assert call.result.text == PAGE

    def test_a_document_with_no_bytes_is_refused(self) -> None:
        with pytest.raises(ValueError, match="not a document"):
            LLMDocument(data=b"")

    def test_a_format_no_provider_reads_is_refused_at_the_door(self) -> None:
        with pytest.raises(ValueError, match="not a document type"):
            LLMDocument(data=b"x", media_type="application/vnd.ms-excel")

    def test_the_ceiling_counts_both_kinds(self) -> None:
        llm = FakeLLMClient()
        images = tuple(_image() for _ in range(MAX_IMAGES))

        with pytest.raises(ValueError, match="ceiling"):
            ScreenshotReader(llm).read(images, (LLMDocument(data=b"%PDF"),))

        assert llm.calls == []


class TestWhatADriveFileIs:
    """The classification `/drive` routes on.

    Getting this wrong is not a crash: a rules Doc classified as footage is
    ingested as a clip nobody can cut, and a video classified as a brief is a
    paid model call on a file with no text in it.
    """

    def test_a_video_is_footage_and_not_a_brief(self) -> None:
        item = DriveMedia(file_id="1", name="clip.mp4", mime_type="video/mp4")

        assert item.is_video
        assert not item.is_brief

    def test_a_google_doc_is_a_brief_drive_can_export(self) -> None:
        item = DriveMedia(
            file_id="2", name="Rules", mime_type="application/vnd.google-apps.document"
        )

        assert item.is_brief
        assert item.is_text

    def test_a_pdf_is_a_brief_for_the_model(self) -> None:
        item = DriveMedia(file_id="3", name="terms.pdf", mime_type="application/pdf")

        assert item.is_brief
        assert item.is_document
        assert not item.is_text

    def test_a_screenshot_in_the_folder_is_a_brief(self) -> None:
        item = DriveMedia(file_id="4", name="terms.png", mime_type="image/png")

        assert item.is_brief
        assert item.is_image

    def test_a_format_nothing_here_reads_is_neither(self) -> None:
        """Named to the operator rather than downloaded and then refused."""
        item = DriveMedia(file_id="5", name="notes.docx", mime_type="application/msword")

        assert not item.is_brief
        assert not item.is_video

    def test_a_folder_is_not_a_file_to_read(self) -> None:
        item = DriveMedia(file_id="6", name="clips", mime_type="application/vnd.google-apps.folder")

        assert item.is_folder
        assert not item.is_brief


class TestTheNumbersOffThePage:
    """The approval rate is printed on the page the operator photographed.

    Asking them to retype it into `/market` afterwards is asking them to
    transcribe a screenshot by hand. It stays transcription, not judgement:
    the model copies labelled values and the arithmetic stays in `market.py`.
    """

    def _reading(self, payload: dict[str, object]) -> Reading:
        llm = FakeLLMClient().queue_json({"transcription": PAGE, **payload})
        return ScreenshotReader(llm).read((_image(),)).result

    def test_the_page_numbers_come_back_as_a_snapshot(self) -> None:
        reading = self._reading(
            {
                "approval_rate_percent": 14,
                "top_submission_views": 205,
                "minimum_views": 30000,
                "submissions": 4,
                "pool_total": 2000,
                "pool_spent": 63,
            }
        )

        assert reading.market is not None
        assert reading.market.approval_rate == Decimal("0.14")
        assert reading.market.top_submission_views == 205
        assert reading.market.pool_remaining is not None
        assert reading.market.pool_remaining.amount == Decimal("1937")

    def test_the_transcription_still_comes_back_with_them(self) -> None:
        reading = self._reading({"approval_rate_percent": 14})

        assert reading.text == PAGE
        assert reading.is_campaign

    def test_a_page_publishing_no_numbers_is_none_not_a_row_of_zeros(self) -> None:
        """The normal case. A snapshot of zeros would be read downstream as a
        campaign nobody is clearing, which is a different claim entirely."""
        assert self._reading({}).market is None

    def test_every_field_null_is_still_none(self) -> None:
        assert (
            self._reading(
                {"approval_rate_percent": None, "top_submission_views": None, "pool_total": None}
            ).market
            is None
        )

    def test_a_number_the_model_hedged_is_dropped(self) -> None:
        """ "about 14%" is not a reading. Recording it would put a figure
        nobody can check into a decision about money."""
        assert self._reading({"approval_rate_percent": "about 14"}).market is None

    def test_an_impossible_percentage_is_dropped_rather_than_clamped(self) -> None:
        assert self._reading({"approval_rate_percent": 140}).market is None

    def test_a_negative_view_count_is_dropped(self) -> None:
        assert self._reading({"top_submission_views": -5}).market is None

    def test_the_currency_the_page_stated_is_kept(self) -> None:
        reading = self._reading({"pool_total": 2000, "currency": "eur"})

        assert reading.market is not None
        assert reading.market.pool_total is not None
        assert reading.market.pool_total.currency == "EUR"

    def test_a_nonsense_currency_falls_back_rather_than_failing(self) -> None:
        reading = self._reading({"pool_total": 2000, "currency": "dollars"})

        assert reading.market is not None
        assert reading.market.pool_total is not None
        assert reading.market.pool_total.currency == "USD"

    def test_the_instruction_forbids_calculating_a_field(self) -> None:
        """Asserted so that softening it is a failing test. A computed number
        is indistinguishable downstream from one the page stated."""
        llm = FakeLLMClient().queue_json({"transcription": PAGE})

        ScreenshotReader(llm).read((_image(),))

        system = "\n".join(m.content for m in llm.calls[0].messages if m.role == "system")
        assert "Do not calculate" in system
        assert "null" in system

    def test_the_answer_is_schema_constrained(self) -> None:
        llm = FakeLLMClient().queue_json({"transcription": PAGE})

        ScreenshotReader(llm).read((_image(),))

        assert llm.calls[0].json_schema is RESPONSE_SCHEMA
