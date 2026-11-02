"""How strongly a span opens, read off its words (SPEC 23).

**The defect this exists for.** The detector ranked spans on how cleanly they
were cut and nothing else, so on the FundingPips video its first choice opened
on "And there's a lot of ways people actually get banned" - a clean pause, a
whole sentence, and a clip that begins by referring to something the viewer
never heard - while "100% win rate in one day... they banned you. Why did
Funding Pips ban you?" came second. Every human editor, and the model that cut
the published version of that video, opened on the second one.

**What is measured, stated plainly.** Not excitement and not virality: those
cannot be computed from a transcript. What can be is the short list of things
a short-form editor looks for in an opening line and the short list of things
that make one fail, all of them words that are either on the page or not:

* it **asks a question** the rest of the clip answers;
* it carries a **number** - a percentage, an amount, a count;
* it makes a **strong claim** - a mistake, a ban, a warning, a superlative;
* it **turns** - "but", "however" - which is where tension lives;
* it **speaks to the viewer** - "you", "your";
* it is **exclaimed**.

And what sinks one, whatever else it has:

* it **leans on what came before** - opening on "and", "so", "which";
* it is **about the video rather than in it** - a greeting, "in this video",
  "I'm going to walk you through", "subscribe";
* it is **an instruction to a screen** - "click", "paste", "go to".

Every rule that fired is named in the detail, so a rank can be argued with by
reading the transcript. English and French, the two languages CROS cuts.

**Why only the opening.** Viewers decide in the first seconds whether there is
a second piece to watch; a strong line forty seconds in is a strong line nobody
reached. The opening is the segments that begin inside :data:`OPENING_S`.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Final

ZERO = Decimal("0")
ONE = Decimal("1")

#: How much of a span counts as its opening. A hook card is on screen for about
#: this long, and it is how long a scroll waits before moving on.
OPENING_S: Final[Decimal] = Decimal("8")

#: What an opening scores with nothing for or against it. Not zero: a plain
#: declarative sentence is a usable opening, only not a strong one, and a floor
#: of zero would let the absence of a question outrank a greeting.
BASE: Final[Decimal] = Decimal("0.25")

_QUESTION: Final[Decimal] = Decimal("0.25")
_NUMBER: Final[Decimal] = Decimal("0.15")
_CLAIM: Final[Decimal] = Decimal("0.20")
_TURN: Final[Decimal] = Decimal("0.10")
_ADDRESS: Final[Decimal] = Decimal("0.10")
_EXCLAIMED: Final[Decimal] = Decimal("0.05")

#: Multipliers, not subtractions: a greeting that also asks a question is still
#: a greeting, and an additive penalty would let the question buy it back.
_LEANS: Final[Decimal] = Decimal("0.35")
_META: Final[Decimal] = Decimal("0.25")
_INSTRUCTION: Final[Decimal] = Decimal("0.55")

_NUMBER_RE: Final = re.compile(
    r"\d|%|\$|€|£|\b(?:hundred|thousand|million|billion|cent|mille|million|milliard)s?\b",
    re.IGNORECASE,
)

#: Words that make a claim worth stopping for. Stems, matched at a word start,
#: so "banned" and "bannir" both hit "ban".
_CLAIM_STEMS: Final[tuple[str, ...]] = (
    # English
    "mistake",
    "never",
    "nobody",
    "no one",
    "secret",
    "truth",
    "ban",
    "warning",
    "biggest",
    "worst",
    "best",
    "only",
    "why",
    "wish",
    "imagine",
    "what if",
    "lost",
    "wiped out",
    "nobody tells",
    "free",
    "scam",
    "fail",
    "wrong",
    # French
    "erreur",
    "jamais",
    "personne ne",
    "vérité",
    "verite",
    "banni",
    "attention",
    "pire",
    "meilleur",
    "seul",
    "pourquoi",
    "imagine",
    "perdu",
    "gratuit",
    "arnaque",
    "faux",
)

_TURN_WORDS: Final[tuple[str, ...]] = ("but", "however", "yet", "mais", "pourtant", "sauf que")

_ADDRESS_WORDS: Final[tuple[str, ...]] = (
    "you",
    "your",
    "you're",
    "tu",
    "toi",
    "ton",
    "ta",
    "tes",
    "vous",
    "votre",
    "vos",
)

#: First words that make a line refer back to something the clip does not
#: contain. "But" is here and also a turn: as the first word it turns away from
#: a sentence the viewer never heard.
_LEANING_OPENERS: Final[tuple[str, ...]] = (
    "and",
    "so",
    "or",
    "but",
    "because",
    "then",
    "also",
    "which",
    "et",
    "donc",
    "ou",
    "mais",
    "parce",
    "puis",
    "alors",
    "aussi",
)

_META_PHRASES: Final[tuple[str, ...]] = (
    "hey guys",
    "hi guys",
    "hello everyone",
    "hi everyone",
    "welcome",
    "in this video",
    "in today's video",
    "today i'm going to",
    "today we're going to",
    "i'm going to walk you through",
    "i'm going to show you",
    "let's get started",
    "let's get into it",
    "before we start",
    "subscribe",
    "link in bio",
    "link in the description",
    "salut",
    "bonjour",
    "bienvenue",
    "dans cette vidéo",
    "dans cette video",
    "aujourd'hui je vais",
    "aujourd'hui on va",
    "abonne",
    "lien en bio",
)

_INSTRUCTION_OPENERS: Final[tuple[str, ...]] = (
    "click",
    "open",
    "go to",
    "paste",
    "copy",
    "log into",
    "log in",
    "type",
    "select",
    "switch",
    "return to",
    "head back",
    "scroll",
    "clique",
    "ouvre",
    "va sur",
    "colle",
    "copie",
    "sélectionne",
    "connecte",
)

#: "Step 2." is a numbered instruction, not a figure the clip promises. Removed
#: before the number rule reads the line.
_STEP_RE: Final = re.compile(r"\b(?:step|part|tip|étape|etape|partie)\s+\d+\b", re.IGNORECASE)

_WORD_SPLIT: Final = re.compile(r"[^\w']+", re.UNICODE)


def opening_strength(texts: tuple[str, ...]) -> tuple[Decimal, str]:
    """``(value in [0, 1], what fired)`` for an opening's segments, in order.

    ``texts`` is the opening only - the caller decides where it ends, so this
    stays a function of words and nothing else.
    """
    joined = " ".join(text.strip() for text in texts).strip()
    if not joined:
        return ZERO, "nothing is said in the opening"

    # A typographic apostrophe, which is what a real transcriber emits.
    lowered = joined.lower().replace("’", "'")  # noqa: RUF001
    padded = f" {' '.join(_WORD_SPLIT.split(lowered)).strip()} "
    words = padded.split()

    value = BASE
    fired: list[str] = []

    if "?" in joined:
        value += _QUESTION
        fired.append("asks a question")
    if _NUMBER_RE.search(_STEP_RE.sub(" ", joined)):
        value += _NUMBER
        fired.append("carries a number")
    claims = [stem for stem in _CLAIM_STEMS if f" {stem}" in padded]
    if claims:
        value += _CLAIM
        fired.append(f"makes a claim ({', '.join(dict.fromkeys(claims))})")
    # A turn after the first word: as the first word it is a lean, below.
    if any(f" {word} " in f" {' '.join(words[1:])} " for word in _TURN_WORDS):
        value += _TURN
        fired.append("turns")
    if any(word in _ADDRESS_WORDS for word in words):
        value += _ADDRESS
        fired.append("speaks to the viewer")
    if "!" in joined:
        value += _EXCLAIMED
        fired.append("is exclaimed")

    sunk: list[str] = []
    if words and words[0] in _LEANING_OPENERS:
        value *= _LEANS
        sunk.append(f"opens on '{words[0]}', leaning on what came before")
    meta = [phrase for phrase in _META_PHRASES if f" {phrase}" in padded]
    if meta:
        value *= _META
        sunk.append(f"talks about the video ({', '.join(meta)})")
    if any(padded.startswith(f" {phrase} ") for phrase in _INSTRUCTION_OPENERS):
        value *= _INSTRUCTION
        sunk.append("opens on an instruction to a screen")

    value = min(ONE, max(ZERO, value)).quantize(Decimal("0.000001"))
    detail = "; ".join(fired) if fired else "a plain statement"
    if sunk:
        detail = f"{detail}; but {'; '.join(sunk)}"
    return value, detail
