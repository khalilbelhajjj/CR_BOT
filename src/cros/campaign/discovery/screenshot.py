"""Reading a campaign off a screenshot, because that is how one is looked at.

**Why this is a discovery source and not a feature.** Everything in CROS after
the first hop is automatic, and the first hop is a person - SPEC 6 forbids
scraping and no campaign platform publishes a listing API, so the operator
supplies the campaign (see :mod:`cros.campaign.discovery.manual`). What that
module assumed is that the operator supplies it *as text*. They do not. A
campaign is looked at on a phone, in an app, and the thing that comes out of
that is a screenshot. Asking for the text instead means asking somebody to
retype a page they are looking at, and a step that annoying is a step that
stops happening - which shows up not as a complaint but as campaigns nobody
ever entered.

**What this does and does not do.** It transcribes. The image goes to a vision
model with one instruction - write down what is on this screen - and the text
that comes back becomes ``raw_brief`` and goes through parsing, the ethical,
legal and risk gates, eligibility and scoring exactly as a pasted brief does.
Nothing here decides anything about the campaign.

That boundary is the whole design. The alternative - one model call that reads
the picture *and* produces a RulesSpec - would put the reading and the judging
in the same unauditable step, and CROS would have no way to show the operator
what it thought the page said. Here it can: the transcription is stored as the
brief, which is the record of the input, and every existing rule about not
inventing what a brief does not say still applies to the parser downstream.

**It also copies down the page's own numbers**, and that is still transcription
rather than judgement. A campaign page prints its approval rate, what its best
submission reached, and how much of the pool is gone - the figures that decide
profitability more than the rate does (see :mod:`cros.core.economics.market`).
Those were enterable only by hand, so the operator photographed a page and then
retyped four numbers off the same photograph. The model copies labelled values
and is told at length not to calculate; the arithmetic on them stays in
``market.py`` where it can be argued with, and ``/market`` stays as the way to
correct a misreading or supply what the page never showed.

**The failure this is built against** is a model that helps. A screenshot is
cropped, blurry, half-scrolled; the readings that matter - a rate, a threshold,
a deadline - are exactly the ones a model will happily complete from context. A
transcription with an invented number in it is worse than no transcription,
because it enters the system as something a human supplied and is trusted
accordingly. So the instruction is transcription only, illegible is written as
illegible, and the operator gets the text back to look at before anything is
spent on parsing it.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from cros.core.economics.market import MarketSnapshot, approval_fraction
from cros.core.errors import ProviderError
from cros.core.ports.llm import LLMClient, LLMDocument, LLMImage, LLMMessage, LLMRequest
from cros.core.ports.usage import Money, ProviderCall

#: Bumped when the instruction changes. Not a cache key today - a screenshot is
#: read once - but it is recorded with the transcription so that a brief read
#: under an older instruction stays explainable.
READER_VERSION: Final[str] = "1.0"

#: Enough for a long campaign page. A truncated transcription is refused rather
#: than used: half a brief parses into a spec that looks complete and is not.
MAX_OUTPUT_TOKENS: Final[int] = 2048

#: How many images one submission may carry. A campaign page is routinely two
#: or three screenshots - terms, payout table, deadline - and stitching them
#: into one brief is the point. The ceiling is here because each image is paid
#: for and an album of forty is a mistake, not a campaign.
MAX_IMAGES: Final[int] = 8

SYSTEM_PROMPT: Final[str] = """\
You transcribe screenshots of advertising campaign pages.

You are a transcriber, not a reader. The single rule: write down what is
visibly on the screen, and nothing else.

Answer with a JSON object carrying two things: the page's text, and the
handful of numbers a campaign page publishes about how it is going.

**`transcription`** - the page's own words:

- Never infer, complete or tidy a number. A rate, a view threshold, a budget, a
  deadline or a percentage that is cut off, blurred or partly scrolled away is
  written as `[illegible]`. A plausible number is worse than a missing one,
  because the missing one is visible to the human reading this afterwards and
  the plausible one is not.
- Never add a term the screen does not show. If the page clearly continues past
  the bottom of the image, end with `[screenshot ends here]` rather than
  guessing what follows.
- Keep the page's own words. Do not summarise, do not rephrase into better
  English, do not reorder. A payout table stays a table, one row per line.
- Keep the structure that carries meaning: headings, bullet lists, and the
  labels beside values. `Minimum payout: 30,000 views` must not become
  `30,000`.
- Several images are pages of one campaign, in the order given. Transcribe them
  in that order, separated by a blank line. Do not merge or deduplicate them.
- If an image is not a campaign page at all, write exactly `[not a campaign
  page]` and nothing else for it.
- No preamble, no commentary, no closing remark.

**The numbered fields** - copied off the page, never worked out:

- Fill a field **only** when the page prints that number beside a label saying
  what it is. Everything else is null. Null is the correct answer far more
  often than not, and it is never a failure.
- Do not calculate. If the page shows a pool and a percentage spent but not the
  amount spent, `pool_spent` is null. Arithmetic is done later, by code that
  can be checked; a number you computed is indistinguishable here from one the
  page stated.
- Do not translate one field into another. `top_submission_views` is the view
  count of the single best submission the page displays. It is not the total,
  not an average, and not the largest number you can see.
- `approval_rate_percent` is a percentage as printed: 14 for "14% approved".
- A number you had to guess at, or read from a blurred region, is null. The
  same rule as `[illegible]`, and it matters more here: this one is arithmetic
  input, and a wrong value silently changes a decision about money.
"""

USER_PROMPT: Final[str] = (
    "Transcribe the campaign page(s) in these files. "
    "Anything you cannot read clearly is [illegible], and any number you are "
    "not certain of is null."
)

#: What the model is told to say when the picture is not a campaign at all.
NOT_A_CAMPAIGN: Final[str] = "[not a campaign page]"

#: The shape of the answer. Every measured field is nullable and none is
#: required, because a page that does not publish its approval rate is the
#: normal case rather than a bad answer.
#:
#: ``additionalProperties: false`` is mandatory and was missing on the first
#: real call: the API answers *400 - for 'object' type, 'additionalProperties'
#: must be explicitly set to false*, the adapter falls back to an unconstrained
#: retry, and the model returns prose. Nothing looks broken - a transcription
#: still comes back, because the reader reads ``response.text`` when there is
#: no parsed object - and every number quietly arrives as ``None``. The M4/M6
#: lesson for the fourth time: a fake client validates nothing, so the suite
#: was green against a schema no server would accept.
RESPONSE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "transcription": {"type": "string"},
        "approval_rate_percent": {"type": ["number", "null"]},
        "top_submission_views": {"type": ["integer", "null"]},
        "minimum_views": {"type": ["integer", "null"]},
        "submissions": {"type": ["integer", "null"]},
        "total_views": {"type": ["integer", "null"]},
        "pool_total": {"type": ["number", "null"]},
        "pool_spent": {"type": ["number", "null"]},
        "currency": {"type": ["string", "null"]},
    },
    "required": ["transcription"],
}


@dataclass(frozen=True, slots=True)
class Reading:
    """What one look at a campaign's page produced.

    Two things, because a campaign page carries two: the terms, which are prose
    and become the brief, and the handful of published numbers about how the
    campaign is *going*, which are arithmetic and decide whether it is worth
    entering at all.

    They were separate paths before this, and the split showed: the operator
    had to read the page, hand CROS a picture of it, and then type the four
    numbers off that same picture into ``/market`` by hand. One of those steps
    is a machine's job.
    """

    text: str
    #: ``None`` when the page published nothing measurable, which is common and
    #: is not a failure. Never a snapshot of zeros.
    market: MarketSnapshot | None = None

    @property
    def is_campaign(self) -> bool:
        """Whether any of this is a campaign page at all."""
        return bool(self.text.replace(NOT_A_CAMPAIGN, "").strip())


class ScreenshotReader:
    """Turns screenshots into the text of a brief. Nothing more.

    Holds an :class:`~cros.core.ports.llm.LLMClient` rather than naming a
    vendor, like every other model caller in CROS - the port is what the domain
    depends on, and the adapter is chosen at composition time.
    """

    def __init__(self, llm: LLMClient) -> None:
        self._llm = llm

    @property
    def reader_version(self) -> str:
        return READER_VERSION

    @property
    def model_id(self) -> str:
        return self._llm.model_id

    def read(
        self,
        images: tuple[LLMImage, ...] = (),
        documents: tuple[LLMDocument, ...] = (),
    ) -> ProviderCall[Reading]:
        """Read the screenshots and PDFs into a brief and its page numbers.

        PDFs go through the same call as pictures and under the same
        instruction, because they are the same job: a campaign's rules
        document is a page somebody is looking at, and the rule that matters -
        never invent a number that is not legible - is the same either way.

        **The numbers come out of the same call as the text**, for the reason
        the operator gave: the approval rate is printed on the page they just
        photographed, so asking them to type it into ``/market`` afterwards is
        asking them to transcribe a screenshot by hand. It stays transcription
        rather than judgement - the model copies labelled values and is told,
        at length, not to calculate - and ``/market`` remains as the way to
        correct or supply what the page did not show.

        Returns the reading with its usage attached, so the caller cannot
        obtain it while forgetting to book what it cost.

        Raises:
            ValueError: nothing to read, or more than :data:`MAX_IMAGES` files.
            ProviderError: the model answered with nothing usable, or its
                answer was cut off. A truncated transcription is refused rather
                than trimmed: half a brief parses into a spec that looks whole.
        """
        total = len(images) + len(documents)
        if not total:
            raise ValueError("a read needs at least one screenshot or document")
        if total > MAX_IMAGES:
            raise ValueError(
                f"{total} files in one submission; the ceiling is {MAX_IMAGES}. "
                "Send the campaign's pages, not an album."
            )

        call = self._llm.complete(
            LLMRequest(
                messages=(
                    LLMMessage(role="system", content=SYSTEM_PROMPT),
                    LLMMessage(role="user", content=USER_PROMPT),
                ),
                images=images,
                documents=documents,
                json_schema=RESPONSE_SCHEMA,
                max_output_tokens=MAX_OUTPUT_TOKENS,
                purpose="screenshot_transcription",
                metadata={
                    "reader_version": READER_VERSION,
                    "images": len(images),
                    "documents": len(documents),
                },
            )
        )

        response = call.result
        if response.was_truncated:
            raise ProviderError(
                "The transcription was cut off, so it is not the whole page",
                provider="llm",
                purpose="screenshot_transcription",
                remediation="send fewer images, or a screenshot of one page at a time",
            )

        payload = response.parsed if isinstance(response.parsed, dict) else {}
        text = str(payload.get("transcription") or response.text).strip()
        if not text:
            raise ProviderError(
                "The model returned an empty transcription",
                provider="llm",
                purpose="screenshot_transcription",
            )

        return ProviderCall(
            result=Reading(text=text, market=_snapshot_of(payload)),
            usage=call.usage,
            raw=call.raw,
        )


def _snapshot_of(payload: dict[str, Any]) -> MarketSnapshot | None:
    """The page's own numbers, or ``None`` when it published none.

    Every field is taken only if it is there and reads as a number. A model
    that answers ``"about 14%"`` in a numeric field has not given a reading,
    and recording that as ``None`` is the same decision the prompt asks for -
    an uncertain number is worse than an absent one, because absence is
    visible downstream and a wrong figure is not.

    Built here rather than in the caller so that no caller can construct a
    snapshot from a model's answer without going through this.
    """
    snapshot = MarketSnapshot(
        approval_rate=_approval(payload.get("approval_rate_percent")),
        top_submission_views=_count(payload.get("top_submission_views")),
        minimum_views=_count(payload.get("minimum_views")),
        submissions=_count(payload.get("submissions")),
        total_views=_count(payload.get("total_views")),
        pool_total=_money(payload.get("pool_total"), payload.get("currency")),
        pool_spent=_money(payload.get("pool_spent"), payload.get("currency")),
    )
    return None if snapshot.is_empty else snapshot


def _approval(value: object) -> Decimal | None:
    try:
        return approval_fraction(value) if isinstance(value, int | float | str) else None
    except (ValueError, ArithmeticError):
        # Out of range, or not a number at all. The page did not say.
        return None


def _count(value: object) -> int | None:
    """A view count, refused rather than coerced when it is not one."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        count = int(float(value))
    except (TypeError, ValueError):
        return None
    return count if count >= 0 else None


def _money(value: object, currency: object) -> Money | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    code = str(currency).upper() if isinstance(currency, str) and len(currency) == 3 else "USD"
    try:
        amount = Money.of(str(value), code)
    except (TypeError, ValueError, ArithmeticError, InvalidOperation):
        return None
    return amount if amount.amount >= 0 else None


def is_a_campaign_page(text: str) -> bool:
    """Whether the transcription is of a campaign at all.

    Checked so that a photo sent to the chat by mistake is answered with "that
    is not a campaign page" instead of being ingested, parsed and scored - which
    costs a second paid call and leaves a nonsense campaign in the queue for
    somebody to abandon by hand.

    An album where only *some* images are not campaign pages still counts: the
    operator sent three screenshots and one of them was the wrong tab, and the
    other two are the campaign.

    Kept beside :attr:`Reading.is_campaign`, which is what callers holding a
    reading use. This one takes bare text, for a caller that has only that.
    """
    return bool(text.replace(NOT_A_CAMPAIGN, "").strip())
