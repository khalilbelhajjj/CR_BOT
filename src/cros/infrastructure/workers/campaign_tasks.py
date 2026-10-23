"""The campaign pipeline (SPEC 5, 7, 16, 17, 18, 46).

Seven steps carry a campaign from ingestion to a recommendation a human can
act on::

    DISCOVERED -> DEDUPED -> PARSED -> ETHICAL_REVIEW -> LEGAL_REVIEW
               -> RISK_REVIEW -> ELIGIBILITY_CHECK -> SCORING -> RECOMMENDED

The first six are M1's gates, which answer "may we?". The seventh is M2's
economic engine, which answers "is it worth it?". ``RECOMMENDED`` then waits for
a human (``HUMAN_APPROVED``); nothing here approves anything.

**An incomplete spec walks the gates instead of parking before them.** It used
to stop at ``PARSED -> REVIEW_REQUIRED``, which on the live base meant 195
campaigns of 196 and **no campaign ever reaching a gate at all**; since
2026-10-09 it walks, and the gates themselves park it - an unparsed clause is a
HIGH risk factor, which lands it at ``REVIEW_REQUIRED`` with a release a human
can name. See ``_finish_parse``.

Three shapes are used throughout and each is deliberate.

**A gate is two transitions, not one.** The task first moves the campaign *into*
the gate state, commits, then does the work, then moves it out with a verdict. A
crash in between leaves the campaign visibly parked in the gate - a state an
operator can see and re-drive - instead of silently back where it started with
money already spent.

**Concurrency is arbitrated by the row lock, not by an idempotency key.**
``transition`` takes ``SELECT ... FOR UPDATE`` and refuses when ``expected_from``
no longer holds, so of two workers racing on the same campaign exactly one gets
past the entry transition and the other stops before spending anything. An
idempotency key would be wrong here for a second reason: a campaign that a human
releases from ``REVIEW_REQUIRED`` re-enters at ``ETHICAL_REVIEW`` and *must* be
allowed to run the gates again. A key derived from the campaign would forbid
exactly that.

**No network call happens inside a transaction.** The gate state is committed
first; the provider is called with no database locks held.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.campaign.discovery.guarded_read import GuardedReader, PageReader
from cros.campaign.discovery.screenshot import ScreenshotReader
from cros.campaign.eligibility import AccountKPI, EligibilityResult
from cros.campaign.eligibility import check as check_accounts
from cros.campaign.parsing import LLMBriefParser
from cros.campaign.retirement import RETIREABLE_STATES, closed_window
from cros.core.clock import Clock, SystemClock
from cros.core.control import ControlAction, spec_for
from cros.core.domain.enums import (
    CampaignState,
    ContentType,
    RiskLevel,
    ScoreVerdict,
    Verdict,
)
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.domain.rules_spec import RulesSpec
from cros.core.economics import AccountCapacity, CampaignScore, ScoreContext, best_of
from cros.core.errors import (
    CrosError,
    ProviderCreditError,
    ProviderError,
    ProviderUnavailableError,
)
from cros.core.ethical import MODEL_JUDGEMENT, EthicalGate, EthicalVerdict
from cros.core.legal import LegalVerdict, legal_gate
from cros.core.logging import get_logger
from cros.core.measurement import ViewHistory
from cros.core.policies import EconomicPolicy, load_economic_policy
from cros.core.policies.loader import EthicalPolicy
from cros.core.ports.brief_parser import BriefParser, ParseResult
from cros.core.ports.campaign_source import RawCampaign
from cros.core.ports.llm import LLMClient, LLMDocument, LLMImage
from cros.core.ports.usage import Money
from cros.core.risk import (
    ACKNOWLEDGEABLE_FACTORS,
    RISK_CLEARANCE_SCOPE,
    RISK_PREFIX,
    RiskAssessment,
    RiskContext,
)
from cros.core.risk import assess as assess_risk
from cros.core.services.idempotency import canonical_url
from cros.core.services.idempotency import content_hash as hash_brief
from cros.infrastructure.postgres.accounts import account_kpi
from cros.infrastructure.postgres.audit import audit_log
from cros.infrastructure.postgres.campaign_market import campaign_market_store
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.costs import cost_store
from cros.infrastructure.postgres.ethical_reviews import (
    ethical_review_store,
    gate_clearance_store,
)
from cros.infrastructure.postgres.metrics import metric_store
from cros.infrastructure.postgres.models import Account, Campaign, CampaignRules, Event
from cros.infrastructure.postgres.runway import runway_store
from cros.infrastructure.postgres.scores import score_store
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.postgres.transitions import transition_service
from cros.infrastructure.workers.celery_app import celery_app
from cros.infrastructure.workers.guards import critical_task
from cros.infrastructure.workers.tasks import ingest_campaign

logger = get_logger(__name__)

_SYSTEM = Actor.system("campaign_pipeline")

#: The "policy version" a risk acknowledgement is scoped to. The risk engine
#: is code rather than a policy file, so it has no digest to key on; the empty
#: string is an honest placeholder, and it stops an unrelated edit to the
#: ethical YAML from silently revoking a risk acknowledgement.
_RISK_POLICY_VERSION = RISK_CLEARANCE_SCOPE


# =============================================================================
# Provider wiring
#
# M1 ships no vendor adapter. The pipeline is constructed with whatever
# implements the port; production wires a real client at start-up, tests wire a
# fake. Leaving these unset means the pipeline refuses to run rather than
# quietly falling back to something permissive.
# =============================================================================

_llm: LLMClient | None = None
_parser: BriefParser | None = None
_gate: EthicalGate | None = None
_reader: ScreenshotReader | None = None


def configure_providers(
    *,
    llm: LLMClient | None = None,
    parser: BriefParser | None = None,
    gate: EthicalGate | None = None,
    reader: ScreenshotReader | None = None,
) -> None:
    """Inject the providers the pipeline runs against.

    Passing an ``llm`` builds a default parser, gate and screenshot reader over
    it. Passing any of those explicitly overrides that default, which is how a
    test substitutes one layer while keeping the rest real.
    """
    global _llm, _parser, _gate, _reader
    if llm is not None:
        _llm = llm
        _parser = LLMBriefParser(llm)
        _gate = EthicalGate(llm)
        _reader = ScreenshotReader(llm)
    if parser is not None:
        _parser = parser
    if gate is not None:
        _gate = gate
    if reader is not None:
        _reader = reader


def reset_providers() -> None:
    """Unwire everything, so the pipeline refuses to run. Tests and shutdown."""
    global _llm, _parser, _gate, _reader
    _llm = _parser = _gate = _reader = None


def _require_parser() -> BriefParser:
    if _parser is None:
        raise CrosError(
            "No brief parser is configured",
            remediation="call configure_providers(llm=...) during start-up",
        )
    return _parser


def _require_gate() -> EthicalGate:
    if _gate is None:
        raise CrosError(
            "No ethical gate is configured",
            remediation="call configure_providers(llm=...) during start-up",
        )
    return _gate


def _require_reader() -> ScreenshotReader:
    if _reader is None:
        raise CrosError(
            "No screenshot reader is configured",
            remediation="call configure_providers(llm=...) during start-up",
        )
    return _reader


# =============================================================================
# 1. Dedup
# =============================================================================


def dedupe_campaign(campaign_id: uuid.UUID) -> dict[str, Any]:
    """DISCOVERED -> DEDUPED, or ABANDONED when the campaign is already known.

    Two questions, because one of them was not enough.

    ``campaigns.content_hash`` carries a unique constraint, so the *identical
    brief* branch is close to unreachable - the second insert would have failed
    at ingestion. It is checked anyway because the constraint is the guarantee
    and this is the explanation: if it ever does fire, the campaign is abandoned
    against a named winner rather than quietly processed twice.

    The second question is the one that was missing, and it cost real money.
    A brief hash only recognises a campaign arriving twice as *the same text*,
    and the routes into CROS do not produce the same text: a link the operator
    pastes and the same page read by the listing sweep are one campaign and two
    strings. Both parsed, both paid for - 1.80 USD in an hour on 2026-09-08, and
    getting worse as more ways in start working. So the page's own address is
    asked about too, canonicalised so that a tracking parameter or a trailing
    slash is not a second campaign.

    Deliberately after the text check and never instead of it. Two campaigns can
    share a listing host and path and still be different - a page that lists by
    query parameter, which is why ``canonical_url`` keeps those - and the text
    check is the one with a database constraint behind it.
    """
    with session_scope() as session:
        campaign = _load(session, campaign_id)
        recomputed = hash_brief(campaign.raw_brief)

        duplicate = session.execute(
            select(Campaign).where(
                Campaign.content_hash == recomputed,
                Campaign.id != campaign_id,
            )
        ).scalar_one_or_none()
        reason = f"Duplicate of campaign {duplicate.id} (identical brief)." if duplicate else ""

        if duplicate is None:
            duplicate = _same_page(session, campaign)
            if duplicate is not None:
                reason = (
                    f"Duplicate of campaign {duplicate.id}: a different brief for the "
                    f"same page ({canonical_url(campaign.url)}). Parsing it again would "
                    "pay to read one campaign twice."
                )

        if duplicate is not None:
            transition_service.transition(
                session,
                entity_type="campaign",
                entity_id=campaign_id,
                to_state=CampaignState.ABANDONED,
                expected_from=CampaignState.DISCOVERED,
                actor=_SYSTEM,
                reason=reason,
                event_type=EventType.CAMPAIGN_DEDUPED,
                output={"duplicate_of": str(duplicate.id)},
            )
            return {"campaign_id": str(campaign_id), "state": CampaignState.ABANDONED.value}

        if recomputed != campaign.content_hash:
            # The stored hash and the stored brief disagree. Something wrote one
            # without the other; every downstream cache keys on this value, so
            # correct it here and say so rather than let stale verdicts match.
            logger.warning(
                "dedupe.hash_mismatch",
                campaign_id=str(campaign_id),
                stored=campaign.content_hash,
                recomputed=recomputed,
            )
            campaign.content_hash = recomputed

        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=CampaignState.DEDUPED,
            expected_from=CampaignState.DISCOVERED,
            actor=_SYSTEM,
            reason="Brief is unique; no earlier campaign carries this content hash.",
            event_type=EventType.CAMPAIGN_DEDUPED,
            output={"content_hash": recomputed},
        )
        return {"campaign_id": str(campaign_id), "state": CampaignState.DEDUPED.value}


# =============================================================================
# 2. Parse
# =============================================================================


def parse_campaign(campaign_id: uuid.UUID) -> dict[str, Any]:
    """DEDUPED -> PARSED, then -> REVIEW_REQUIRED if the spec is incomplete.

    Both outcomes go through PARSED, because both of them produced a spec. A
    campaign nobody could parse is not stuck before parsing; it is parsed into a
    spec that says so.
    """
    parser = _require_parser()

    with session_scope() as session:
        campaign = _load(session, campaign_id)
        _require_state(campaign, CampaignState.DEDUPED)
        digest = campaign.content_hash
        raw = _raw_campaign(campaign)

        cached = campaign_rules_store.find(
            session,
            campaign_id=campaign_id,
            parser_version=parser.parser_version,
            content_hash=digest,
        )
        if cached is not None:
            rules = campaign_rules_store.spec_of(cached)
            logger.info("parse_campaign.cache_hit", campaign_id=str(campaign_id))
            return _finish_parse(session, campaign_id, rules, cached_hit=True)

    # Outside the transaction: this is the paid call.
    try:
        call = parser.parse(raw)
        result = call.result
        usage = call.usage
        failure: ProviderError | None = None
    except (ProviderUnavailableError, ProviderCreditError) as exc:
        # **Nothing about the brief is wrong, so nothing about the brief is
        # written.** The model was unreachable or the account was unpaid; the
        # words on the page were never read. Recording that as a spec that
        # understood nothing is not the truth - it is an outage wearing a
        # verdict's clothes, and it does lasting damage, because the row is
        # keyed on ``(campaign, parser_version, content_hash)`` and the cache
        # hit above would hand that empty spec back forever. One crashed model
        # would permanently cost the campaign its terms.
        #
        # So the walk stops here instead, at DEDUPED, with the outage as its
        # error. The campaign is exactly where a retry can pick it up.
        # ``ProviderCreditError``'s own docstring has said this since
        # 2026-09-08 - "routing it to human review as an unparseable campaign
        # would put the operator in front of the wrong question entirely" -
        # and this is the line that finally obeys it. Found 2026-09-21, when
        # Ollama's llama-server crashed on an unsupported Vulkan backend and
        # a campaign arrived at REVIEW_REQUIRED with no payout, no platforms
        # and no content types, indistinguishable from a brief that states
        # none.
        if isinstance(exc, ProviderCreditError) and exc.context.get("provider"):
            # Still written down, for the reason below: an unpaid account
            # fails every call the same way, and the only other evidence is a
            # pile of campaigns that stopped.
            with session_scope() as session:
                runway_store.record_refusal(
                    session, str(exc.context["provider"]), detail=exc.message
                )
        logger.warning(
            "parse_campaign.provider_unavailable",
            campaign_id=str(campaign_id),
            error=exc.message,
            consequence="campaign stays at DEDUPED; no rules row written",
        )
        raise
    except ProviderError as exc:
        # Not retried and not swallowed. The model answered, the answer was
        # unusable, and asking again produces another unusable answer. Recorded
        # as a spec that understood nothing, which is the truth and which
        # routes to human review on its own.
        result = ParseResult(
            rules=_unparsed_spec(raw, exc),
            parser_version=parser.parser_version,
            model_id=None,
            content_hash=digest,
        )
        usage = None
        failure = exc

    with session_scope() as session:
        campaign_rules_store.save(session, campaign_id=campaign_id, result=result)
        if usage is not None:
            cost_store.record(
                session,
                usage,
                campaign_id=campaign_id,
                fallback_identity={"campaign": campaign_id, "purpose": "brief_parsing"},
            )

        audit_log.record(
            session,
            event_type=EventType.CAMPAIGN_PARSED,
            entity_type=EntityType.CAMPAIGN,
            entity_id=campaign_id,
            actor=Actor.llm(result.model_id) if result.model_id else _SYSTEM,
            reason=(
                f"Brief parser failed: {failure.message}"
                if failure
                else "Brief parsed into a RulesSpec."
            ),
            input_={"content_hash": digest, "parser_version": result.parser_version},
            decision={"parsed": failure is None},
            output={
                "unparsed_clauses": len(result.rules.unparsed_clauses),
                "payout_quantified": result.rules.payout.is_quantified,
            },
        )
        return _finish_parse(session, campaign_id, result.rules, cached_hit=False)


def _finish_parse(
    session: Session,
    campaign_id: uuid.UUID,
    rules: RulesSpec,
    *,
    cached_hit: bool,
) -> dict[str, Any]:
    transition_service.transition(
        session,
        entity_type="campaign",
        entity_id=campaign_id,
        to_state=CampaignState.PARSED,
        expected_from=CampaignState.DEDUPED,
        actor=_SYSTEM,
        reason=(
            "Rules spec restored from cache; no model call was made."
            if cached_hit
            else "Brief parsed into a rules spec."
        ),
        event_type=EventType.CAMPAIGN_PARSED,
    )

    # **An incomplete spec walks the gates and parks after them, not before.**
    #
    # SPEC 5.3 parked it here, which was the conservative reading until the
    # whole base was measured on 2026-10-09: *every* brief carries an unmapped
    # clause - `claude-opus-5` averages 3.9 a brief and the pattern parser 2.5 -
    # so this branch fired on 195 campaigns of 196 and **not one campaign has
    # ever reached the ethical gate automatically.** `ETHICS_NOT_ASKED` on 127
    # of them was never a gate that failed; it was a gate nobody asked, because
    # the parse stopped one step short of it. And `pipeline.STEPS` has no
    # `REVIEW_REQUIRED` entry - correctly, a park waits for a human - so nothing
    # was ever going to pick them up either.
    #
    # The operator chose the other reading on 2026-10-09: walk the gates, park
    # after. The gates are local, free and deterministic-or-refusing; what they
    # answer about a brief with three unquoted figures in it is worth having,
    # and nobody has to claim to have read anything to get it.
    #
    # **It still parks, and nothing new had to be written for that.** An
    # unparsed clause is a HIGH factor in the risk engine, so `_RISK_ROUTING`
    # sends it to REVIEW_REQUIRED two gates later - and to a park that offers a
    # named release, `risk:unparsed_clauses`, which this one never did. An
    # unquantified payout is MEDIUM and travels further, to an engine that
    # refuses to price it. Measured by disabling a guard written for this and
    # finding both tests still green. The park is moved, not removed.
    return {"campaign_id": str(campaign_id), "state": CampaignState.PARSED.value}


# =============================================================================
# 3. Ethical review
# =============================================================================


def ethical_review_campaign(campaign_id: uuid.UUID) -> dict[str, Any]:
    """PARSED -> ETHICAL_REVIEW -> LEGAL_REVIEW | REJECTED_ETHICAL | REVIEW_REQUIRED."""
    gate = _require_gate()
    policy_version = gate.policy.version_tag

    with session_scope() as session:
        campaign = _load(session, campaign_id)
        _require_state(campaign, CampaignState.PARSED)

        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=CampaignState.ETHICAL_REVIEW,
            expected_from=CampaignState.PARSED,
            actor=_SYSTEM,
            reason="Entering the ethical gate.",
            policy_version=policy_version,
        )

    return resume_ethical_review(campaign_id)


def resume_ethical_review(campaign_id: uuid.UUID) -> dict[str, Any]:
    """Do the ethical gate's work for a campaign already sitting in it.

    Split out from :func:`ethical_review_campaign` for the two ways a campaign
    arrives inside the gate without having just been moved there by the entry
    transition above:

    * a crash between the two transitions, which this module's docstring
      promises leaves the campaign "visibly parked in the gate - a state an
      operator can see and re-drive". Until M5 there was nothing to re-drive it
      with, which made that promise half true;
    * a human releasing a parked campaign. ``REVIEW_REQUIRED -> ETHICAL_REVIEW``
      lands the campaign *in* the gate, so the entry transition has already
      happened and re-running it would be refused.

    Both are the same situation: the state is right, the work is not done.
    """
    gate = _require_gate()
    policy_version = gate.policy.version_tag

    with session_scope() as session:
        campaign = _load(session, campaign_id)
        _require_state(campaign, CampaignState.ETHICAL_REVIEW)
        digest = campaign.content_hash
        title, brief, advertiser = campaign.title, campaign.raw_brief, campaign.advertiser

        # Both are read here, inside the same transaction as the state check,
        # so a clearance granted between the read and the call cannot be
        # applied to a verdict taken without it.
        cleared = gate_clearance_store.categories_for(
            session,
            campaign_id=campaign_id,
            content_hash=digest,
            policy_version=policy_version,
        )
        rules = _current_rules(session, campaign_id)
        forbidden_tags = rules.content.forbidden_hashtags if rules is not None else ()

        cached = ethical_review_store.find(
            session,
            campaign_id=campaign_id,
            content_hash=digest,
            policy_version=policy_version,
            cleared=cleared,
            llm_model=gate.model_id,
        )
        cached_verdict = Verdict(cached.verdict) if cached is not None else None

    if cached_verdict is not None:
        logger.info("ethical_review.cache_hit", campaign_id=str(campaign_id))
        return _exit_ethical_gate(
            campaign_id,
            verdict=cached_verdict,
            reason=f"Cached verdict under policy {policy_version}.",
            policy_version=policy_version,
            actor=_SYSTEM,
        )

    # The paid call, with no locks held.
    call = gate.review(
        title=title,
        brief=brief,
        advertiser=advertiser,
        forbidden_tags=forbidden_tags,
        cleared_categories=cleared,
    )
    verdict: EthicalVerdict = call.result

    with session_scope() as session:
        ethical_review_store.record(
            session, campaign_id=campaign_id, content_hash=digest, verdict=verdict
        )
        if not call.usage.cost.is_zero:
            cost_store.record(
                session,
                call.usage,
                campaign_id=campaign_id,
                fallback_identity={"campaign": campaign_id, "purpose": "ethical_review"},
            )

    return _exit_ethical_gate(
        campaign_id,
        verdict=verdict.verdict,
        reason=verdict.reasoning,
        policy_version=policy_version,
        actor=Actor.llm(verdict.llm_model) if verdict.llm_model else _SYSTEM,
        detail={"categories": list(verdict.categories), "rule": verdict.deterministic_rule},
    )


def submit_brief(
    raw_brief: str,
    *,
    actor: Actor,
    title: str | None = None,
    source: str = "operator",
    url: str | None = None,
) -> dict[str, Any]:
    """Take a brief an operator typed or pasted, and start it down the pipeline.

    The gap this closes is embarrassing in hindsight: briefs could arrive from a
    mailbox or a Drive folder, and **the operator had no way to hand one over at
    all**. Every real test drove ``ingest_campaign`` from a scratch script. The
    one thing a person most obviously wants to do with this system - "here is a
    campaign, go" - was the one thing it did not accept.

    ``external_id`` is the hash of the text, which is the same rule the Drive
    source uses and it carries the same consequence: **pasting the same brief
    twice is one campaign, and editing a word makes a second one.** That is the
    honest answer for a hand-typed brief - "already known" would be wrong for
    somebody who just fixed a typo and is trying again.

    The title is the brief's own first line unless one is given. Nothing here
    parses: the brief is stored as written and the gates read it afterwards.
    """
    text = raw_brief.strip()
    if not text:
        raise CrosError(
            "An empty brief is not a campaign",
            remediation="Paste the campaign's terms - what it pays, for what, and by when.",
        )

    digest = hash_brief(text)
    return ingest_campaign(
        source=source,
        external_id=digest,
        title=(title or _first_line(text))[:200],
        raw_brief=text,
        url=url,
        extra={"submitted_by": actor.render()},
    )


def submit_screenshot(
    images: tuple[LLMImage, ...],
    *,
    actor: Actor,
    note: str = "",
    documents: tuple[LLMDocument, ...] = (),
    also_text: str = "",
    url: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Read a campaign off screenshots and start it down the pipeline.

    The route that was missing. Campaigns are looked at on a phone, in an app,
    and what comes out of that is a picture - so "the operator supplies the
    campaign" meant "the operator retypes the campaign", which is a step that
    quietly stops happening.

    Two calls, deliberately, and the split is the point (see
    :mod:`cros.campaign.discovery.screenshot`): this one transcribes, and the
    parser downstream reads. The transcription is stored as ``raw_brief``, so
    what CROS thought the page said is on the record and every existing rule
    about not inventing what a brief does not say still applies to the parse.

    The transcription is paid for whether or not a campaign comes out of it, so
    it is booked before the outcome is known. A picture the model says is not a
    campaign page stops here with the cost recorded and nothing ingested -
    which is the honest accounting of somebody sending a photo by mistake, and
    cheaper than parsing it.

    ``note`` is the message's caption, kept with the brief because the operator
    routinely writes the thing the screenshot does not show - "expires
    tonight", "this is the second batch".

    ``documents`` are PDFs, read in the same call and under the same
    instruction: a campaign's rules document is a page somebody is looking at,
    and it arrives as a PDF at least as often as as a picture.

    ``url`` is where the file came from, when it came from somewhere - a Drive
    link. It goes on the campaign so that the page-level deduplication in
    :func:`dedupe_campaign` can see that the Doc in the folder and the link
    pasted last week are one campaign.
    """
    reader = _require_reader()
    call = reader.read(images, documents)
    reading = call.result
    text = reading.text
    spent = str(call.usage.cost.amount)

    if not reading.is_campaign:
        # Not an error. Somebody sent a photo, and the useful answer is to say
        # so rather than to ingest a campaign nobody will recognise.
        #
        # **The spend cannot be booked, and that is the honest outcome rather
        # than a hole.** ``costs`` refuses a row with nothing to attribute it
        # to - a database CHECK, not a code preference - because an
        # unattributable cost distorts profit per campaign for ever. There is
        # genuinely no entity here: the picture became nothing. So it is logged
        # with its amount and reported to the operator, which is more visible
        # than a row they would never look at, and it stops the sequence that
        # actually happened on the first real screenshot: the read succeeded,
        # the booking raised, the whole update died, and the operator saw
        # "Reading 1 screenshot(s)." and then silence for ever.
        logger.warning(
            "screenshot.unattributed_spend",
            cost=spent,
            files=len(images) + len(documents),
            consequence="paid for a picture that was not a campaign page; not booked",
        )
        return {
            "campaign_id": None,
            "created": False,
            "transcription": text,
            "is_campaign": False,
            "cost": spent,
        }

    # Three sections, each labelled for what it is. ``also_text`` is a document
    # Drive exported itself - part of the campaign's terms, not a remark about
    # them - and filing it under the operator's note would tell the parser that
    # a human wrote the payout table.
    sections = [text]
    if also_text.strip():
        sections.append(also_text.strip())
    if note.strip():
        sections.append(f"Operator's note: {note.strip()}")
    body = "\n\n".join(sections)
    result = submit_brief(body, actor=actor, source="screenshot", title=title, url=url)
    campaign_id = result.get("campaign_id")

    with session_scope() as session:
        if campaign_id:
            # **Booked after the campaign exists, because it has to be.**
            # ``costs`` will not take a row with no entity on it, and at the
            # moment the model is called there is no campaign yet - reading the
            # picture is what produces one. Attributing it here is also the
            # right answer rather than merely the possible one: this call is
            # what that campaign cost to acquire.
            cost_store.record(
                session,
                call.usage,
                campaign_id=uuid.UUID(str(campaign_id)),
                fallback_identity={
                    "purpose": "screenshot_transcription",
                    "campaign": campaign_id,
                    "digest": hash_brief(text),
                },
            )

        # **Before the walk, not after.** Scoring reads the latest snapshot, and
        # a reading recorded after the campaign has been priced is a reading
        # that changes nothing until somebody asks for a re-score. Written here,
        # the first score the operator ever sees already knows what the page
        # said.
        if reading.market is not None and campaign_id:
            campaign_market_store.record(
                session,
                uuid.UUID(str(campaign_id)),
                reading.market,
                observed_at=datetime.now(UTC),
                note=f"Read off the page by {reader.model_id}",
            )

    return {
        **result,
        "transcription": text,
        "is_campaign": True,
        "market": reading.market,
        "model_id": reader.model_id,
        "cost": spent,
    }


#: The most bytes one Drive file may carry into a model call. A rules PDF is
#: hundreds of kilobytes; anything past this is somebody's deck or a scan of a
#: whole folder, and it is refused with its size named rather than sent.
MAX_BRIEF_FILE_BYTES: Final[int] = 12 * 1024 * 1024


def read_drive_brief(link: str, *, actor: Actor, note: str = "") -> dict[str, Any]:
    """Read the campaign's instructions out of a Drive link.

    **The gap this closes.** ``/drive`` pulled the *footage* behind a link and
    silently skipped everything else, because a folder of source material also
    holds thumbnails and notes and ingesting those as clips would be noise. But
    campaign organisers put the rules in that folder too - a Doc, a PDF, a
    screenshot of the terms - and skipping them meant the one file that says
    what the campaign pays was the one file CROS would not look at.

    Three shapes, one call. A Doc or a Sheet is exported to text by Google and
    used as the brief directly, costing nothing. A PDF or an image goes to the
    reader in :mod:`cros.campaign.discovery.screenshot`, under the same
    transcribe-do-not-infer instruction as a phone screenshot. Videos are not
    touched here; :func:`~cros.infrastructure.workers.asset_tasks.ingest_from_drive`
    owns those, and one file must not become both a brief and a clip.

    Every readable file in a folder is read into **one** brief, in the order
    Drive listed them. An organiser who splits the terms across a Doc and a PDF
    has one campaign, not two, and two campaigns each holding half the rules is
    the worst available outcome - both look complete.
    """
    from cros.core.config import get_settings
    from cros.infrastructure.drive import GoogleDriveMedia, parse_drive_link

    target = parse_drive_link(link)
    client_id, secret, refresh = get_settings().require_drive_grant()

    texts: list[str] = []
    images: list[LLMImage] = []
    documents: list[LLMDocument] = []
    skipped: list[dict[str, str]] = []
    names: list[str] = []

    with GoogleDriveMedia(
        client_id=client_id, client_secret=secret, refresh_token=refresh
    ) as drive:
        for item in drive.resolve_all(target):
            if item.is_video:
                # Not a skip worth reporting: the footage path takes these, and
                # naming them here would read as a failure on a folder that
                # worked exactly as intended.
                continue
            if not item.is_brief:
                skipped.append({"name": item.name, "reason": f"{item.mime_type} is not readable"})
                continue
            if item.size is not None and item.size > MAX_BRIEF_FILE_BYTES:
                skipped.append(
                    {
                        "name": item.name,
                        "reason": f"{item.size // (1024 * 1024)} MB is over the cap",
                    }
                )
                continue

            try:
                if item.is_text:
                    texts.append(f"--- {item.name} ---\n{drive.text_of(item)}")
                elif item.is_document:
                    documents.append(LLMDocument(data=drive.bytes_of(item.file_id), name=item.name))
                else:
                    images.append(
                        LLMImage(data=drive.bytes_of(item.file_id), media_type=item.mime_type)
                    )
            except (CrosError, ValueError) as exc:
                skipped.append({"name": item.name, "reason": str(exc)})
                continue
            names.append(item.name)

    if not (texts or images or documents):
        return {
            "campaign_id": None,
            "created": False,
            "is_campaign": False,
            "read": [],
            "skipped": skipped,
            "transcription": "",
        }

    transcribed = ""
    if images or documents:
        result = submit_screenshot(
            tuple(images),
            documents=tuple(documents),
            actor=actor,
            note=note,
            also_text="\n\n".join(texts),
            url=link,
            title=names[0] if names else None,
        )
        # The exported text rode along in the same brief, so returning here
        # keeps one campaign rather than two halves of one.
        return {**result, "read": names, "skipped": skipped}

    # Text only, and no model call at all - Drive exported it, which is free.
    body = "\n\n".join([*texts, f"Operator's note: {note.strip()}" if note.strip() else ""]).strip()
    transcribed = body
    outcome = submit_brief(
        body, actor=actor, source="drive", url=link, title=names[0] if names else None
    )
    return {
        **outcome,
        "is_campaign": True,
        "transcription": transcribed,
        "read": names,
        "skipped": skipped,
    }


def retire_campaigns(*, now: datetime | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Retire every campaign whose stated window has closed.

    **The producer that never existed.** ``CampaignState.EXPIRED``,
    ``EventType.CAMPAIGN_EXPIRED`` and the notification wording for a closed
    window have all been in the codebase since M0 with nothing that fires them,
    so a campaign recommended in August was still being offered as work in
    September, every day, for ever. The operator noticed before the code did:
    *"you keep repeating the same old opportunities"*.

    Acts only on ``ends_at``, which is a date somebody wrote in a brief. It
    never infers a closure from age - see :mod:`cros.campaign.retirement` for
    why that distinction is load-bearing rather than fussy - so on a database
    where no campaign has a deadline this correctly retires nothing and says
    so. That is not the rule failing; it is the rule declining to invent the
    only input it has.

    ``dry_run`` answers "what would go" without moving anything, because a
    command that retires a hundred campaigns should be one somebody has already
    seen the output of.
    """
    at = now or datetime.now(UTC)
    retired: list[dict[str, str]] = []

    with session_scope() as session:
        rows = (
            session.execute(
                select(Campaign).where(
                    Campaign.ends_at.isnot(None),
                    Campaign.ends_at < at,
                    Campaign.state.in_(RETIREABLE_STATES),
                )
            )
            .scalars()
            .all()
        )

        for campaign in rows:
            outcome = closed_window(str(campaign.state), campaign.ends_at, now=at)
            if outcome is None:
                continue
            retired.append(
                {
                    "campaign_id": str(campaign.id),
                    "title": campaign.title,
                    "from_state": str(campaign.state),
                    "to_state": outcome.to_state,
                }
            )
            if dry_run:
                continue
            transition_service.transition(
                session,
                entity_type="campaign",
                entity_id=campaign.id,
                to_state=outcome.to_state,
                expected_from=str(campaign.state),
                actor=_SYSTEM,
                reason=outcome.reason,
                event_type=EventType.CAMPAIGN_EXPIRED,
                output={"ends_at": campaign.ends_at.isoformat() if campaign.ends_at else None},
            )

    logger.info("campaigns.retired", count=len(retired), dry_run=dry_run)
    return {"retired": len(retired), "campaigns": retired, "dry_run": dry_run}


def _first_line(text: str) -> str:
    """The brief's own first non-empty line, or a stand-in.

    A title is what an operator scans a queue by, so a brief that opens with a
    blank line or a bare bullet should not produce an empty one.
    """
    for line in text.splitlines():
        stripped = line.strip(" \t#*-•")
        if stripped:
            return stripped
    return "Untitled brief"


def apply_campaign_action(
    campaign_id: uuid.UUID, action: ControlAction, *, actor: Actor
) -> dict[str, Any]:
    """Make one declared decision about a campaign, from anywhere.

    The **rules** are not restated here: the target state, the audit event and
    the recorded reason all come from the ``ActionSpec`` a Telegram button
    would have used, and a closed-vocabulary test already asserts every one of
    those transitions is legal. What this adds is the ability to take the
    decision without a token - which a terminal has to do, because there is no
    button to consume.

    ``follow_up`` is applied in the same transaction, exactly as the control
    plane applies it: approving a campaign moves it to ``HUMAN_APPROVED`` and
    then to ``MANUAL_JOIN_REQUIRED``, and a crash between them would leave a
    campaign approved but never requested.
    """
    spec = spec_for(action)
    if spec.entity_type != "campaign":
        raise CrosError(
            f"{action.value} is not a campaign decision",
            entity_type=spec.entity_type,
            entity_id=str(campaign_id),
        )

    with session_scope() as session:
        campaign = _load(session, campaign_id)
        _require_state(campaign, CampaignState(spec.expected_state))

        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=spec.target_state,
            expected_from=spec.expected_state,
            actor=actor,
            reason=spec.reason,
            event_type=spec.event_type,
            output={"action": spec.action.value},
        )
        final = spec.target_state
        if spec.follow_up is not None:
            transition_service.transition(
                session,
                entity_type="campaign",
                entity_id=campaign_id,
                to_state=spec.follow_up.target_state,
                expected_from=spec.target_state,
                actor=_SYSTEM,
                reason=spec.follow_up.reason,
                event_type=spec.follow_up.event_type,
            )
            final = spec.follow_up.target_state

    logger.info(
        "campaign.decision_applied",
        campaign_id=str(campaign_id),
        action=action.value,
        state=final,
        actor=actor.render(),
    )
    return {"campaign_id": str(campaign_id), "state": final, "action": action.value}


def rerun_gates(campaign_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
    """REVIEW_REQUIRED -> ETHICAL_REVIEW, with nothing released.

    The ordinary way out of a park, and the commonest: a spec the parser could
    not fully represent stops here, a human reads the clauses it listed, and
    decides they do not change what the campaign is worth. Nothing is
    overridden - every gate runs, on the same spec, and can park it again.

    ``ETHICAL_REVIEW`` and not further, which is SPEC 5.4 and not a
    convenience: re-entering at the eligibility gate would reach SCORING
    without passing the ethical, legal and risk gates, and the state machine
    would refuse it. Going round again is a database read, because the ethical
    review is cached on (content_hash, policy_version).

    The reason is mandatory here for the same reason it is mandatory on a
    clearance: this is a human deciding that eight unrepresented clauses are
    acceptable, and "released from the CLI" is not a record of that.
    """
    if not reason.strip():
        raise CrosError(
            "Releasing a parked campaign needs a reason",
            remediation="Say what you read and why it is acceptable.",
            entity_type="campaign",
            entity_id=str(campaign_id),
        )

    with session_scope() as session:
        campaign = _load(session, campaign_id)
        _require_state(campaign, CampaignState.REVIEW_REQUIRED)
        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=CampaignState.ETHICAL_REVIEW,
            expected_from=CampaignState.REVIEW_REQUIRED,
            actor=actor,
            reason=reason,
            event_type=EventType.STATE_TRANSITIONED,
        )

    logger.info("campaign.released_for_gates", campaign_id=str(campaign_id), actor=actor.render())
    return {"campaign_id": str(campaign_id), "state": CampaignState.ETHICAL_REVIEW.value}


def reparse_brief(campaign_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
    """REVIEW_REQUIRED -> DEDUPED, so the brief is read again from scratch.

    The only action that can produce a *different* spec. Everything else out of
    a park re-enters at ``ETHICAL_REVIEW`` and is therefore re-judged on the
    same cached parse: a campaign stuck on what the parser made of its brief
    would go round and land in the same place for ever.

    Back to before the parser and not to the first gate, which is the whole
    point - ``DEDUPED`` is the state the parse runs out of - and the parse cache
    is keyed on ``(parser_version, content_hash)``, so this produces a new spec
    only where the prompt has moved on since. That is exactly the situation on
    file today: every brief read before 2026-09-25 was parsed under ``1.2`` or
    ``s1.0``, carries no ``rate_basis_views``, and - where the page quoted a
    per-100k rate - may carry a figure a hundred times too high.

    Off the card on purpose (``ActionSpec.off_card``): a card is where a
    campaign is approved or refused, and re-reading its brief is neither. This
    is the route that keeps it reachable, and the reason is mandatory here for
    the same reason it is on :func:`rerun_gates` - a human decided the spec on
    file was not good enough, and that is worth a sentence.
    """
    if not reason.strip():
        raise CrosError(
            "Sending a brief back to the parser needs a reason",
            remediation="Say what is wrong with the spec on file.",
            entity_type="campaign",
            entity_id=str(campaign_id),
        )

    with session_scope() as session:
        campaign = _load(session, campaign_id)
        _require_state(campaign, CampaignState.REVIEW_REQUIRED)
        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=CampaignState.DEDUPED,
            expected_from=CampaignState.REVIEW_REQUIRED,
            actor=actor,
            reason=reason,
            event_type=EventType.STATE_TRANSITIONED,
        )

    logger.info("campaign.sent_for_reparse", campaign_id=str(campaign_id), actor=actor.render())
    return {"campaign_id": str(campaign_id), "state": CampaignState.DEDUPED.value}


def refetch_brief(
    campaign_id: uuid.UUID,
    *,
    reason: str,
    actor: Actor,
    write: bool = False,
    reader: PageReader | None = None,
    guard: GuardedReader | None = None,
) -> dict[str, Any]:
    """Read a parked campaign's page again and put that text on file.

    **The one thing :func:`reparse_brief` cannot do.** That action sends a
    campaign back to ``DEDUPED`` so the parser runs again - but the parser runs
    off the ``raw_brief`` already stored, and nothing re-reads the page. So an
    extraction fix reaches campaigns discovered *after* it and no others: on
    2026-09-29 the 82 clipping.net briefs on file averaged 1635 characters where
    the same pages, read through ``readable_text``, come to 355. About four
    fifths of every stored brief was the site's own navigation, and twelve hours
    of re-parsing could not remove a word of it.

    **Dry by default.** Without ``write`` nothing is stored and nothing is
    dispatched; the answer says what *would* change and by how much. This
    rewrites the record of what a platform said, which is the one input an
    operator cannot reconstruct if it goes wrong - the same reason the publisher
    spike is a script wired to nothing.

    **Parked only.** ``REVIEW_REQUIRED`` is where a campaign waits for a human,
    and the only state where replacing the brief costs nothing already decided:
    a campaign mid-walk would have its text changed under the gate reading it,
    and an approved one was approved *on* those words.

    **Consent is re-read, not assumed.** The grants are loaded now and the page
    goes through :class:`GuardedReader` exactly as a sweep would, so a
    permission withdrawn since discovery refuses this too, and the platform's
    promised rate limit is honoured. A campaign nobody may read any more keeps
    the brief it has.

    The new text is extracted the way that campaign's own ingress would extract
    it today, dispatched on the stored ``source`` - so this never becomes a third
    extraction rule drifting from the two in service.
    """
    if not reason.strip():
        raise CrosError(
            "Re-reading a campaign's page needs a reason",
            remediation="Say what is wrong with the brief on file.",
            entity_type="campaign",
            entity_id=str(campaign_id),
        )

    from cros.campaign.discovery.listing_source import MIN_PAGE_CHARS
    from cros.campaign.discovery.site_source import MATERIALS
    from cros.campaign.discovery.web_text import material_links
    from cros.infrastructure.media.http_fetcher import HttpMediaFetcher
    from cros.infrastructure.media.page_reader import HttpPageReader
    from cros.infrastructure.postgres.consent import consent_store

    with session_scope() as session:
        campaign = _load(session, campaign_id)
        _require_state(campaign, CampaignState.REVIEW_REQUIRED)
        url, source, stored = campaign.url, campaign.source, campaign.raw_brief
        grants = () if guard is not None else consent_store.grants(session)

    if not url:
        return {
            "campaign_id": str(campaign_id),
            "outcome": "no_url",
            "detail": "this campaign has no page to read - a brief that was pasted or mailed in",
        }

    # Injected in tests and built here otherwise, for the reason SPEC 36 gives:
    # the one thing a unit test cannot have is the network, and everything else
    # about this - the grants, the guard, the extraction, the floor - is real.
    #
    # ``guard`` is the other caller: :func:`refetch_parked` builds one and hands
    # it to every campaign in the pass, because the promised rate lives on the
    # instance and a per-campaign guard would keep no promise across a batch.
    reading = guard or GuardedReader(
        grants=grants,
        reader=reader or PageReader(HttpPageReader(HttpMediaFetcher())),
    )
    refusal = reading.refusal(url)
    if refusal:
        logger.info("refetch.refused", campaign_id=str(campaign_id), url=url, refusal=refusal)
        return {"campaign_id": str(campaign_id), "outcome": "refused", "detail": refusal}

    html = reading.read(url, log_prefix="refetch")
    if html is None:
        return {
            "campaign_id": str(campaign_id),
            "outcome": "unreadable",
            "detail": "the page was declined, timed out or is off the granted scope",
        }

    text = _brief_text_of(html, source=source)
    # Off the same fetch, and off the HTML rather than the text: a campaign's
    # reference folder is the brand's brief for the clip itself, and turning
    # the page into text is exactly what drops its address. 80 of the 168
    # campaigns on file mention reference material and 3 still carry a URL.
    materials = material_links(html, base_url=url)
    if len(text) < MIN_PAGE_CHARS:
        # The ingresses' own floor, read the same way: a page with nothing left
        # once its furniture is gone is an interstitial, a consent wall or a
        # campaign taken down - never a brief worth replacing a stored one with.
        return {
            "campaign_id": str(campaign_id),
            "outcome": "too_thin",
            "chars": len(text),
            "floor": MIN_PAGE_CHARS,
        }

    if text == stored:
        return {"campaign_id": str(campaign_id), "outcome": "unchanged", "chars": len(text)}

    digest = hash_brief(text)
    answer: dict[str, Any] = {
        "campaign_id": str(campaign_id),
        "url": url,
        "was_chars": len(stored),
        "now_chars": len(text),
        "removed_chars": len(stored) - len(text),
        "materials": len(materials),
    }

    with session_scope() as session:
        # ``campaigns.content_hash`` is unique, and trimming furniture is exactly
        # the operation that can make two thin pages read alike. Asked here so
        # the answer names a campaign instead of surfacing an IntegrityError.
        clash = session.execute(
            select(Campaign).where(Campaign.content_hash == digest, Campaign.id != campaign_id)
        ).scalar_one_or_none()
        clash_id = None if clash is None else str(clash.id)

    if clash_id is not None:
        return answer | {"outcome": "collides_with", "detail": clash_id}

    if not write:
        return answer | {"outcome": "would_change"}

    with session_scope() as session:
        campaign = _load(session, campaign_id)
        if campaign.raw_brief != stored:
            # Changed between the read and the write. Refusing is right: the text
            # this decision was taken about is no longer the text on file.
            return answer | {"outcome": "changed_under_us"}
        campaign.raw_brief = text
        campaign.content_hash = digest
        # Replaced rather than merged, and only the one key: this is what the
        # page says *now*, and a folder the brand has taken down is not a link
        # to keep offering. A fresh dict because assigning is what marks a
        # ``jsonb`` column dirty.
        campaign.extra = {
            **(campaign.extra or {}),
            MATERIALS: [[label, href] for label, href in materials],
        }

    logger.info("refetch.stored", **answer)
    # Only now, and by the ordinary route. Both caches miss by construction: the
    # parse cache is keyed on ``(parser_version, content_hash)``, and
    # ``ethical_reviews`` keeps the hash it judged precisely so that a past
    # verdict is never returned about different words.
    return answer | {
        "outcome": "refetched",
        "reparse": reparse_brief(campaign_id, reason=reason, actor=actor)["state"],
    }


def refetch_parked(
    *,
    reason: str,
    actor: Actor,
    write: bool = False,
    limit: int = 0,
    host: str = "",
    reader: PageReader | None = None,
) -> dict[str, Any]:
    """Re-read every parked campaign that has a page, through one shared guard.

    **One guard for the whole pass, and that is the design rather than a
    convenience.** The rate in a grant is a promise this project made in writing,
    and the budget that keeps it lives on a :class:`GuardedReader` *instance* -
    its own docstring says one per host and per instance. A shell loop around the
    single-campaign action would start a fresh process, a fresh reader and a
    fresh budget for every campaign, so eighty-two campaigns would spend
    eighty-two unpaced pairs of requests and break the promise with nothing
    anywhere reporting it. ``reparse_backlog.sh`` is a shell loop safely because
    re-parsing makes no request at all; this cannot be.

    Dry unless ``write``, and the summary counts every outcome, so the pass can
    be read before it is run. One campaign's failure does not end the pass: the
    ones behind it are not answerable for it, and a pass that stops on the first
    refusal is a pass nobody can finish.

    ``host`` narrows it to one platform - the usual case, since an extraction fix
    is usually about one site's furniture - and ``limit`` stops after that many
    campaigns, for a first look at two before committing to eighty.
    """
    if not reason.strip():
        raise CrosError(
            "Re-reading pages needs a reason",
            remediation="Say what is wrong with the briefs on file.",
            entity_type="campaign",
        )

    from cros.campaign.discovery.guarded_read import GuardedReader
    from cros.infrastructure.media.http_fetcher import HttpMediaFetcher
    from cros.infrastructure.media.page_reader import HttpPageReader
    from cros.infrastructure.postgres.consent import consent_store

    with session_scope() as session:
        # Read once for the pass, not once per campaign: consent withdrawn
        # mid-pass is the same case ``scrape_sites`` handles by building its
        # source per run, and a pass is one run.
        grants = consent_store.grants(session)
        query = select(Campaign.id).where(
            Campaign.state == CampaignState.REVIEW_REQUIRED.value,
            Campaign.url.isnot(None),
        )
        if host:
            query = query.where(Campaign.url.ilike(f"%{host}%"))
        ids = list(session.execute(query.order_by(Campaign.created_at)).scalars())

    if limit > 0:
        ids = ids[:limit]

    guard = GuardedReader(
        grants=grants,
        reader=reader or PageReader(HttpPageReader(HttpMediaFetcher())),
    )

    outcomes: dict[str, int] = {}
    removed = 0
    materials_found = 0
    for campaign_id in ids:
        try:
            result = refetch_brief(
                campaign_id, reason=reason, actor=actor, write=write, guard=guard
            )
        except CrosError as exc:
            # A campaign that moved out of REVIEW_REQUIRED while the pass ran, or
            # any other refusal about that one campaign. Counted and stepped over.
            logger.info(
                "refetch_pass.campaign_failed", campaign_id=str(campaign_id), error=str(exc)
            )
            outcomes["failed"] = outcomes.get("failed", 0) + 1
            continue
        outcome = str(result["outcome"])
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        removed += int(result.get("removed_chars", 0) or 0)
        materials_found += int(result.get("materials", 0) or 0)

    summary = {
        "considered": len(ids),
        "written": write,
        "removed_chars": removed,
        "materials": materials_found,
        "outcomes": outcomes,
    }
    logger.info("refetch_pass.done", **summary)
    return summary


def _brief_text_of(html: str, *, source: str) -> str:
    """One page as the brief its own ingress would store for it today.

    A ``site:`` campaign whose declaration has since been removed falls through
    to the generic path, which is what its platform would get anyway.
    """
    from cros.campaign.discovery.site_source import SOURCE_PREFIX as SITE_SOURCE_ID
    from cros.campaign.discovery.sites import site
    from cros.campaign.discovery.trust import truncate
    from cros.campaign.discovery.web_text import readable_text

    if source.startswith(f"{SITE_SOURCE_ID}:"):
        try:
            scraper = site(source.split(":", 1)[1])
        except CrosError:
            pass
        else:
            return truncate(scraper.brief_from(readable_text(html)))
    return truncate(readable_text(html))


def _acknowledged_factors(session: Session, campaign: Campaign) -> tuple[str, ...]:
    """Risk factor codes released for this brief, with the prefix stripped.

    The prefix is what keeps one clearance table honest across gates: an
    ethical release names ``crypto_assets`` and a risk release names
    ``risk:unparsed_clauses``, so neither can be read as the other by a gate
    that does not know about it.

    There is no risk *policy version* to scope against - the risk engine is
    code, not a YAML file with a digest - so acknowledgements are filed under
    their own constant. Filing them under the ethical policy's version would
    silently revoke every one of them whenever an unrelated ethical category
    was edited.
    """
    released = gate_clearance_store.categories_for(
        session,
        campaign_id=campaign.id,
        content_hash=campaign.content_hash,
        policy_version=_RISK_POLICY_VERSION,
    )
    return tuple(item[len(RISK_PREFIX) :] for item in released if item.startswith(RISK_PREFIX))


def _releasable_risk_factors(session: Session, campaign: Campaign) -> list[str]:
    """Risk factors on this campaign's last assessment that a human may accept.

    Read from the ``RISK_REVIEWED`` event rather than from a table, because
    there is no assessments table - the audit log is where a risk verdict
    lives. That is a read of evidence for presentation, not a query the system
    depends on: an event that cannot be found costs the operator a button, and
    the gate still refuses on its own terms.
    """
    row = session.execute(
        select(Event)
        .where(
            Event.entity_id == campaign.id,
            Event.event_type == EventType.RISK_REVIEWED.value,
        )
        .order_by(Event.occurred_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if row is None:
        return []

    output = (row.payload or {}).get("output") or {}
    already = set(_acknowledged_factors(session, campaign))
    return [
        f"{RISK_PREFIX}{code}"
        for factor in output.get("factors") or []
        if isinstance(factor, dict)
        and (code := str(factor.get("code", "")))
        and code in ACKNOWLEDGEABLE_FACTORS
        and code not in already
    ]


def clearable_findings(
    session: Session, campaign_id: uuid.UUID, *, policy: EthicalPolicy
) -> tuple[str, ...]:
    """What a human could release for this campaign, if anything.

    Empty is a common and correct answer, and the caller must treat it as a
    refusal rather than as "release everything": a campaign parked for an
    unpriceable payout or a missing channel has nothing here.

    Two kinds of thing can be in the list, and they are different in kind:

    * a **policy category** the denylist matched - a pattern, checkable by
      reading the brief and the rule;
    * ``model_judgement``, when the *model* deferred. The commonest real park,
      and the one this project got wrong twice: the first version of the
      release covered only the patterns, and the very first brief it was tried
      on parked anyway because the model said - correctly and unhelpfully -
      that it could not rule something out from the brief alone. A human who
      has looked at the material can close that; nothing else can.

    Two exclusions, both in the gate as well as here. A ``REJECT`` category is
    never releasable, and a verdict the model never gave - a timeout, a
    truncation - is not a judgement to release.
    """
    campaign = _load(session, campaign_id)
    findings: list[str] = []
    findings.extend(_releasable_risk_factors(session, campaign))

    # ``latest`` rather than ``find``: the question is what the file says about
    # this brief, not what may be served from cache. Asking the cache would
    # tell an operator who has already released one finding that there is
    # nothing left to look at, because the row on file was written under a
    # different clearance than the one they now hold.
    row = ethical_review_store.latest(
        session,
        campaign_id=campaign_id,
        content_hash=campaign.content_hash,
        policy_version=policy.version_tag,
    )
    if row is None or Verdict(row.verdict) is not Verdict.REVIEW_REQUIRED:
        return tuple(findings)

    already = set(
        gate_clearance_store.categories_for(
            session,
            campaign_id=campaign_id,
            content_hash=campaign.content_hash,
            policy_version=policy.version_tag,
        )
    )
    payload = row.categories or {}
    matched = {str(item) for item in payload.get("matched") or ()}
    findings.extend(
        category.id
        for category in policy.categories
        if category.id in matched
        and category.verdict is not Verdict.REJECT
        and category.id not in already
    )
    if payload.get("model_verdict") == Verdict.REVIEW_REQUIRED.value and (
        MODEL_JUDGEMENT not in already
    ):
        findings.append(MODEL_JUDGEMENT)
    return tuple(findings)


def clear_findings(
    campaign_id: uuid.UUID,
    *,
    reason: str,
    actor: Actor,
    categories: Sequence[str] | None = None,
) -> dict[str, Any]:
    """REVIEW_REQUIRED -> ETHICAL_REVIEW, carrying what a human released.

    This is the "I looked, it is fine" that ``REVIEW_REQUIRED`` did not have.
    What makes it safe is what it does *not* do: it moves the campaign back to
    the *first* gate, not past the gates. Every one of them runs again, the
    model is asked again about the brief as written, and the release removes
    only the findings it names. Another category, a harder model verdict, a
    tightened policy or a different risk factor still parks the campaign - so
    this is a release of named findings, never an approval of a campaign.

    Three kinds of finding can be named, and each is refused unless the gate
    that produced it says it is releasable: a policy category, the model's own
    deferral (``model_judgement``), and a risk factor (``risk:<code>``).

    ``categories`` defaults to everything releasable, which is what a card can
    offer; the CLI can name a subset. An empty result is refused rather than
    recorded, because a release of nothing would still read in the audit trail
    as a human having waved something through.
    """
    if not reason.strip():
        raise CrosError(
            "A clearance needs a reason",
            remediation="Say what you checked; in six months it is the only record of why.",
            entity_type="campaign",
            entity_id=str(campaign_id),
        )

    gate = _require_gate()
    policy = gate.policy

    with session_scope() as session:
        campaign = _load(session, campaign_id)
        _require_state(campaign, CampaignState.REVIEW_REQUIRED)

        releasable = clearable_findings(session, campaign_id, policy=policy)
        wanted = tuple(categories) if categories is not None else releasable
        unknown = [item for item in wanted if item not in releasable]
        if unknown:
            raise CrosError(
                f"Not releasable here: {', '.join(sorted(unknown))}",
                remediation=(
                    "Only a deterministic REVIEW_REQUIRED finding on this campaign's "
                    "current review can be released. A REJECT is changed by editing "
                    "the policy file and bumping its version."
                ),
                entity_type="campaign",
                entity_id=str(campaign_id),
            )
        if not wanted:
            raise CrosError(
                "This campaign is not parked on a deterministic ethical finding",
                remediation=(
                    "There is nothing here for a clearance to release. Re-run the "
                    "gates, re-parse the brief, or discard it."
                ),
                entity_type="campaign",
                entity_id=str(campaign_id),
            )

        # Split by gate, because they are scoped to different things: an
        # ethical release is void when the policy file changes, and a risk
        # acknowledgement has no policy file to be void against. Recording both
        # under one version would make an unrelated YAML edit silently revoke
        # the operator's reading of eight clauses.
        ethical = tuple(item for item in wanted if not item.startswith(RISK_PREFIX))
        risk = tuple(item for item in wanted if item.startswith(RISK_PREFIX))
        for group, version in ((ethical, policy.version_tag), (risk, _RISK_POLICY_VERSION)):
            if not group:
                continue
            gate_clearance_store.record(
                session,
                campaign_id=campaign_id,
                content_hash=campaign.content_hash,
                policy_version=version,
                categories=group,
                reason=reason,
                actor=actor,
            )
        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=CampaignState.ETHICAL_REVIEW,
            expected_from=CampaignState.REVIEW_REQUIRED,
            actor=actor,
            reason=reason,
            # The transition carries the ethical name only when something
            # ethical was released. "Somebody overrode the ethical layer" is the
            # single most important line this log can hold, and a risk
            # acceptance filed under it would dilute exactly that.
            event_type=(
                EventType.ETHICAL_FLAG_CLEARED if ethical else EventType.STATE_TRANSITIONED
            ),
            policy_version=policy.version_tag,
            output={"cleared": list(wanted)},
        )
        if risk:
            audit_log.record(
                session,
                event_type=EventType.RISK_FACTOR_ACCEPTED,
                entity_type=EntityType.CAMPAIGN,
                entity_id=campaign_id,
                actor=actor,
                reason=reason,
                output={"accepted": list(risk)},
            )

    logger.info(
        "ethical_review.flag_cleared",
        campaign_id=str(campaign_id),
        cleared=list(wanted),
        actor=actor.render(),
    )
    return {
        "campaign_id": str(campaign_id),
        "state": CampaignState.ETHICAL_REVIEW.value,
        "cleared": list(wanted),
    }


def _exit_ethical_gate(
    campaign_id: uuid.UUID,
    *,
    verdict: Verdict,
    reason: str,
    policy_version: str,
    actor: Actor,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    target = {
        Verdict.APPROVE: CampaignState.LEGAL_REVIEW,
        Verdict.REJECT: CampaignState.REJECTED_ETHICAL,
        Verdict.REVIEW_REQUIRED: CampaignState.REVIEW_REQUIRED,
    }[verdict]

    with session_scope() as session:
        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=target,
            expected_from=CampaignState.ETHICAL_REVIEW,
            actor=actor,
            reason=reason,
            event_type=EventType.ETHICAL_REVIEWED,
            policy_version=policy_version,
            output=detail or {},
        )
    return {"campaign_id": str(campaign_id), "state": target.value, "verdict": verdict.value}


# =============================================================================
# 4. Legal review
# =============================================================================


def legal_review_campaign(
    campaign_id: uuid.UUID,
    content_types: tuple[ContentType, ...] | None = None,
) -> dict[str, Any]:
    """LEGAL_REVIEW -> RISK_REVIEW | REJECTED_LEGAL | REVIEW_REQUIRED."""
    with session_scope() as session:
        campaign = _load(session, campaign_id)
        _require_state(campaign, CampaignState.LEGAL_REVIEW)
        rules = _current_rules(session, campaign_id)

        if rules is None:
            return _park(
                session,
                campaign_id,
                from_state=CampaignState.LEGAL_REVIEW,
                reason="No current rules spec is on file; the legal gate has nothing to read.",
            )

        result: LegalVerdict = legal_gate.review(rules, content_types)

        # The conclusion goes on the spec it was reached against, not only into
        # the event payload. Scoring and the risk gate both need it, and an
        # audit log is evidence rather than a query surface (M1's oldest gap).
        campaign_rules_store.record_cleared_types(
            session, campaign_id=campaign_id, cleared=result.cleared_types
        )

        target = {
            Verdict.APPROVE: CampaignState.RISK_REVIEW,
            Verdict.REJECT: CampaignState.REJECTED_LEGAL,
            Verdict.REVIEW_REQUIRED: CampaignState.REVIEW_REQUIRED,
        }[result.verdict]

        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=target,
            expected_from=CampaignState.LEGAL_REVIEW,
            actor=_SYSTEM,
            reason=result.reason,
            event_type=EventType.LEGAL_REVIEWED,
            output={**result.payload(), "clause_excerpt": result.clause_excerpt},
        )
        return {
            "campaign_id": str(campaign_id),
            "state": target.value,
            "verdict": result.verdict.value,
        }


# =============================================================================
# 5. Risk review
# =============================================================================

#: How an ordinal risk level becomes a routing decision.
#:
#: BLOCKED means no lawful execution path exists, which is terminal. HIGH is
#: routed to a human rather than auto-rejected: "a person should look at this"
#: and "this can never proceed" are different claims, and conflating them would
#: quietly kill campaigns that a human would have cleared.
_RISK_ROUTING = {
    RiskLevel.LOW: CampaignState.ELIGIBILITY_CHECK,
    RiskLevel.MEDIUM: CampaignState.ELIGIBILITY_CHECK,
    RiskLevel.HIGH: CampaignState.REVIEW_REQUIRED,
    RiskLevel.BLOCKED: CampaignState.REJECTED_RISK,
}


def risk_review_campaign(
    campaign_id: uuid.UUID,
    content_types: tuple[ContentType, ...] = (),
    context: RiskContext | None = None,
) -> dict[str, Any]:
    """RISK_REVIEW -> ELIGIBILITY_CHECK | REVIEW_REQUIRED | REJECTED_RISK."""
    with session_scope() as session:
        campaign = _load(session, campaign_id)
        _require_state(campaign, CampaignState.RISK_REVIEW)
        rules = _current_rules(session, campaign_id)

        if rules is None:
            return _park(
                session,
                campaign_id,
                from_state=CampaignState.RISK_REVIEW,
                reason="No current rules spec is on file; risk cannot be assessed.",
            )

        # What a human has already read and released for this brief. Passed
        # in rather than looked up inside the gate, which stays pure.
        assessment: RiskAssessment = assess_risk(
            rules,
            content_types,
            context,
            acknowledged=_acknowledged_factors(session, campaign),
        )
        target = _RISK_ROUTING[assessment.level]

        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=target,
            expected_from=CampaignState.RISK_REVIEW,
            actor=_SYSTEM,
            reason=assessment.explain(),
            event_type=EventType.RISK_REVIEWED,
            output=assessment.payload(),
        )
        return {
            "campaign_id": str(campaign_id),
            "state": target.value,
            "risk_level": assessment.level.value,
        }


# =============================================================================
# 6. Eligibility
# =============================================================================


def check_eligibility_campaign(
    campaign_id: uuid.UUID, clock: Clock | None = None
) -> dict[str, Any]:
    """ELIGIBILITY_CHECK -> SCORING | NOT_ELIGIBLE | REVIEW_REQUIRED.

    ``SCORING`` is where the gates stop asking "may we?". ``score_campaign``
    picks it up from there and asks whether it is worth doing.

    ``NOT_ELIGIBLE`` is terminal, so the engine reserves it for the case where
    nothing an operator could do this week would change the answer. A campaign
    that one new channel - or one refreshed follower count - would qualify for
    comes back ``REVIEW_REQUIRED`` carrying the remedy, which is written to the
    campaign row so the control plane can offer the matching button.
    """
    now = (clock or SystemClock()).now()

    with session_scope() as session:
        campaign = _load(session, campaign_id)
        _require_state(campaign, CampaignState.ELIGIBILITY_CHECK)
        rules = _current_rules(session, campaign_id)

        if rules is None:
            return _park(
                session,
                campaign_id,
                from_state=CampaignState.ELIGIBILITY_CHECK,
                reason="No current rules spec is on file; eligibility cannot be established.",
            )

        accounts = [
            account_kpi(row, now) for row in session.execute(select(Account)).scalars().all()
        ]
        result: EligibilityResult = check_accounts(rules, accounts)
        target = {
            Verdict.APPROVE: CampaignState.SCORING,
            Verdict.REJECT: CampaignState.NOT_ELIGIBLE,
            Verdict.REVIEW_REQUIRED: CampaignState.REVIEW_REQUIRED,
        }[result.verdict]

        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=target,
            expected_from=CampaignState.ELIGIBILITY_CHECK,
            actor=_SYSTEM,
            reason=result.reason,
            event_type=EventType.ELIGIBILITY_CHECKED,
            output=result.payload(),
            remedy=result.remedy_code,
        )
        return {
            "campaign_id": str(campaign_id),
            "state": target.value,
            "eligible_accounts": len(result.eligible),
            "remedy": None if result.remedy_code is None else result.remedy_code.value,
        }


# =============================================================================
# 7. Scoring
# =============================================================================

#: How an economic verdict becomes a routing decision.
#:
#: The asymmetry is the point. ``NOT_WORTHWHILE`` is terminal and is therefore
#: only ever reached from arithmetic on the brief itself - a rate below cost, a
#: deadline already past. ``UNSCOREABLE`` covers both "the numbers were not
#: there" and "they were, and they fell outside a ceiling of ours", because a
#: ceiling is ours to move and abandoning a campaign over one would be a
#: configuration choice wearing a decision's clothes.
_SCORE_ROUTING = {
    ScoreVerdict.VIABLE: CampaignState.RECOMMENDED,
    ScoreVerdict.NOT_WORTHWHILE: CampaignState.ABANDONED,
    ScoreVerdict.UNSCOREABLE: CampaignState.REVIEW_REQUIRED,
}


def score_campaign(
    campaign_id: uuid.UUID,
    content_types: tuple[ContentType, ...] = (),
    clock: Clock | None = None,
) -> dict[str, Any]:
    """SCORING -> RECOMMENDED | ABANDONED | REVIEW_REQUIRED.

    One transaction, unlike the gates that call a provider. The split into two
    transitions is owed by tasks that spend money mid-flight, so that a crash
    leaves the campaign parked where the spend happened. Scoring is
    deterministic arithmetic over a local price table - there is nothing to lose
    between two commits, and nothing to pay for twice. If it ever grows a paid
    call, it owes the split.

    ``content_types`` empty means "every type the legal gate cleared", which is
    what the operator actually wants to know: worth doing as TYPE B, not as
    TYPE E. A named list is narrowed by the clearance rather than overriding it,
    so asking to price a type the rights do not cover returns nothing rather
    than a price for work that cannot lawfully be done.

    Against a spec the legal gate has not run on, the clearance is unknown and
    the brief's own permissions are the fallback - the behaviour every score
    before this column had.
    """
    now = (clock or SystemClock()).now()
    policy = load_economic_policy()

    with session_scope() as session:
        campaign = _load(session, campaign_id)
        _require_state(campaign, CampaignState.SCORING)

        scored = _score_rules(session, campaign_id, content_types, now, policy)
        if scored is None:
            return _park(
                session,
                campaign_id,
                from_state=CampaignState.SCORING,
                reason="No current rules spec is on file; the campaign cannot be priced.",
            )
        rules_row, result = scored
        if result is None:
            return _park(
                session,
                campaign_id,
                from_state=CampaignState.SCORING,
                reason=(
                    "The legal gate cleared no production type that was asked about, "
                    "so there is nothing here that can lawfully be priced."
                ),
            )

        score_store.record(
            session,
            campaign_id=campaign_id,
            rules_content_hash=rules_row.content_hash,
            score=result,
        )

        target = _SCORE_ROUTING[result.verdict]

        # **No second predicate here, and that was checked rather than
        # assumed.** When `_finish_parse` stopped parking incomplete specs on
        # 2026-10-09, a guard went in on this line to keep one from reaching
        # RECOMMENDED. Disabled, both integration tests for it still passed: an
        # unparsed clause is a HIGH risk factor, so the risk gate parks the
        # campaign before this task runs, and an unquantified payout makes the
        # engine itself unable to price it. The state machine already owed the
        # park twice over, so the guard was removed instead of kept as
        # plausible-looking code.
        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=target,
            expected_from=CampaignState.SCORING,
            actor=_SYSTEM,
            reason=result.explain(),
            event_type=EventType.CAMPAIGN_SCORED,
            policy_version=policy.version_tag,
            output=result.payload(),
        )
        return {
            "campaign_id": str(campaign_id),
            "state": target.value,
            "content_type": result.content_type.value,
            # The exact amount, not ``Money.display()``: this dict is read by
            # code, and a figure rounded to two decimals would be a different
            # number from the one written to the score.
            "cost_per_clip": (
                None if result.cost_per_clip is None else str(result.cost_per_clip.amount)
            ),
            "currency": result.currency,
            "break_even_views": result.break_even_views,
        }


def estimate_score(
    session: Session,
    campaign_id: uuid.UUID,
    *,
    now: datetime,
    policy: EconomicPolicy,
) -> CampaignScore | None:
    """Price a campaign on a session the caller already holds.

    Same arithmetic as :func:`preview_score` and the same refusal to write
    anything; what differs is that it borrows the open session and a policy
    loaded once, because the caller is drawing a *page* of campaigns. Opening a
    connection per row to answer a question about a row already in hand is the
    kind of thing that turns a board into sixty round trips.

    ``None`` for the two things pricing cannot proceed from - no spec on file,
    or no production type left - exactly as the preview reports them.

    **And the facts every row shares are read once per session.** The account
    inventory, today's remaining budget and the view history are the same for
    every campaign on a page; read per row they were 421 queries for 60 cards
    (measured 2026-10-22). They are memoised in ``session.info``, which lives as
    long as the read-only session the page holds and no longer. The scoring
    task does not come through here and always reads them fresh.
    """
    memo = session.info.setdefault("cros.score_context_memo", {})
    scored = _score_rules(session, campaign_id, (), now, policy, memo=memo)
    return None if scored is None else scored[1]


def preview_score(
    campaign_id: uuid.UUID,
    content_types: tuple[ContentType, ...] = (),
    clock: Clock | None = None,
) -> CampaignScore | None:
    """Score a campaign without writing anything or moving it.

    ``None`` for either of the two things scoring cannot proceed from: no rules
    spec on file, or no production type left once the legal clearance has
    narrowed the request. The task distinguishes them in the reason it parks
    with; a preview has nowhere to put that, and both answers are "there is no
    price to show you". Exists because the pure engine makes a read-only
    preview trivial, and because sanity-checking the price table against real
    campaigns should not require transitioning any of them.
    """
    now = (clock or SystemClock()).now()
    policy = load_economic_policy()

    with session_scope() as session:
        scored = _score_rules(session, campaign_id, content_types, now, policy)
        return None if scored is None else scored[1]


def _score_rules(
    session: Session,
    campaign_id: uuid.UUID,
    content_types: tuple[ContentType, ...],
    now: datetime,
    policy: EconomicPolicy,
    *,
    memo: dict[Any, Any] | None = None,
) -> tuple[CampaignRules, CampaignScore | None] | None:
    """The whole of scoring, shared by the task and the read-only preview.

    Returns the rules row alongside the score because the row's content hash is
    what pins the score to the spec it judged. Three outcomes, deliberately
    distinct: ``None`` for no spec at all, ``(row, None)`` for a spec with
    nothing left to price, and ``(row, score)`` for an answer.
    """
    rules_row = campaign_rules_store.current(session, campaign_id)
    if rules_row is None:
        return None

    candidates = _candidate_types(rules_row, content_types)
    if not candidates:
        return rules_row, None

    rules = campaign_rules_store.spec_of(rules_row)
    result = best_of(
        rules,
        candidates,
        policy=policy,
        context=_score_context(session, campaign_id, rules, now, policy, memo=memo),
    )
    return rules_row, result


def _candidate_types(
    rules_row: CampaignRules, requested: tuple[ContentType, ...]
) -> tuple[ContentType, ...]:
    """The production types this campaign may be priced as.

    The legal clearance is a ceiling, not a suggestion. An operator naming a
    type the rights do not cover is narrowed to nothing rather than answered
    with a price, because a number attached to work that cannot lawfully be
    done is worse than no number: it is the input to a decision to do it.

    A spec the gate has not run on has no clearance to apply, and the request -
    or every type, filtered by the brief inside ``best_of`` - is the fallback.
    """
    cleared = campaign_rules_store.cleared_types_of(rules_row)
    if cleared is None:
        return requested or tuple(ContentType)
    if not requested:
        return cleared
    return tuple(content_type for content_type in requested if content_type in cleared)


def _score_context(
    session: Session,
    campaign_id: uuid.UUID,
    rules: RulesSpec,
    now: datetime,
    policy: EconomicPolicy,
    *,
    memo: dict[Any, Any] | None = None,
) -> ScoreContext:
    """The execution facts the brief cannot supply.

    Eligibility is re-run rather than read back from the ``ELIGIBILITY_CHECKED``
    event. The audit log is evidence, not a query surface, and re-running a pure
    function over rows we already hold is cheaper than coupling the engine to a
    payload shape that only exists for humans to read.

    The market reading is fetched here rather than passed in for the reason the
    rest of it is: a scoring path that only sees the page's numbers when a
    caller remembers to hand them over is a path that mostly does not see them.
    """
    cache: dict[Any, Any] = {} if memo is None else memo
    if "accounts" not in cache:
        cache["accounts"] = [
            account_kpi(row, now) for row in session.execute(select(Account)).scalars().all()
        ]
    eligible = check_accounts(rules, cache["accounts"]).eligible
    # The same two inputs ``_view_history`` chooses its platforms from.
    history_key = (
        "history",
        tuple(sorted({str(kpi.platform) for kpi in eligible})),
        tuple(sorted(str(p) for p in rules.publication.allowed_platforms)),
    )
    if history_key not in cache:
        cache[history_key] = _view_history(session, rules, eligible, now, policy)
    history = cache[history_key]
    if "budget" not in cache:
        cache["budget"] = _remaining_budget(session, now, policy)

    return ScoreContext(
        now=now,
        eligible_accounts=tuple(
            AccountCapacity(
                account_id=str(kpi.account_id),
                platform=kpi.platform,
                max_posts_per_day=kpi.max_posts_per_day,
            )
            for kpi in eligible
        ),
        remaining_daily_budget=cache["budget"],
        observation_count=history.count,
        median_views_per_post=history.median_views,
        market=campaign_market_store.latest(session, campaign_id),
    )


def _view_history(
    session: Session,
    rules: RulesSpec,
    eligible: Sequence[AccountKPI],
    now: datetime,
    policy: EconomicPolicy,
) -> ViewHistory:
    """What comparable posts actually got - the input EV waited on since M2.

    Two judgements, and both are deliberately coarse, because a finer one would
    be a claim about what drives views that CROS has never measured:

    * **Comparable means "same platform, published long enough ago".** The
      platforms are the ones this campaign's own eligible accounts post on,
      falling back to the platforms the brief permits. A campaign with neither
      gets the whole history rather than none of it: an unrestricted median over
      a handful of posts is weak evidence, and the score reports the sample size
      beside it so it can be read as weak.
    * **Long enough ago is policy**, not schema. ``observation_maturity_days``
      lives in ``economic_policy.yaml`` where a number that can be moved
      belongs.

    Zero observations returns ``NO_HISTORY``, which is what makes the engine
    report expected value as UNKNOWN - the same answer it gave for every score
    before M7 existed, now for a reason that can change.
    """
    platforms = sorted({kpi.platform for kpi in eligible})
    if not platforms:
        platforms = sorted(rules.publication.allowed_platforms)

    cutoff = now - timedelta(days=policy.thresholds.observation_maturity_days)
    return metric_store.view_history(session, platforms=platforms, published_before=cutoff)


def _remaining_budget(session: Session, now: datetime, policy: EconomicPolicy) -> Money:
    """Today's infrastructure ceiling minus what today has already spent.

    The day is UTC, matching every other timestamp in the system. A negative
    result is left negative rather than clamped: "we are already over" is a
    different fact from "there is nothing left", and the engine bounds capacity
    at zero either way.
    """
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    spent = cost_store.spend_since(session, midnight, currency=policy.currency)
    return Money(policy.budgets.max_daily_infrastructure_cost, policy.currency) - spent


# =============================================================================
# Shared helpers
# =============================================================================


def _load(session: Session, campaign_id: uuid.UUID) -> Campaign:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise CrosError("campaign not found", entity_type="campaign", entity_id=str(campaign_id))
    return campaign


def _same_page(session: Session, campaign: Campaign) -> Campaign | None:
    """An earlier campaign pointing at the same page, or ``None``.

    The comparison is done in Python rather than in SQL because the canonical
    form is not a column: the database holds the URL exactly as it arrived, and
    rewriting stored input to make a query easier is the one thing this system
    does not do to the record of what it was given. The host narrows the scan to
    a handful of rows first, which is the whole of the cost at one operator's
    volume.

    Campaigns already abandoned are not candidates. Matching against one would
    point the operator at a dead end, and it would mean a campaign that was
    dropped could never be handed over again - re-sending one is a deliberate
    act, and it is allowed to cost a parse.
    """
    canonical = canonical_url(campaign.url)
    if canonical is None:
        return None

    host = canonical.split("/", 1)[0]
    candidates = session.execute(
        select(Campaign).where(
            Campaign.id != campaign.id,
            Campaign.url.isnot(None),
            Campaign.url.ilike(f"%{host}%"),
            Campaign.state != CampaignState.ABANDONED,
        )
    ).scalars()

    return next((row for row in candidates if canonical_url(row.url) == canonical), None)


def _require_state(campaign: Campaign, expected: CampaignState) -> None:
    """Fail before doing work when the campaign is not where we expect.

    ``transition`` would catch this too, but only after the work was done and
    paid for. This is the cheap check.
    """
    if campaign.state != expected.value:
        raise CrosError(
            "campaign is not in the expected state",
            entity_id=str(campaign.id),
            expected=expected.value,
            actual=campaign.state,
        )


def _current_rules(session: Session, campaign_id: uuid.UUID) -> RulesSpec | None:
    row = campaign_rules_store.current(session, campaign_id)
    return campaign_rules_store.spec_of(row) if row is not None else None


def _park(
    session: Session,
    campaign_id: uuid.UUID,
    *,
    from_state: CampaignState,
    reason: str,
) -> dict[str, Any]:
    """Send a campaign to REVIEW_REQUIRED because a precondition is missing."""
    transition_service.transition(
        session,
        entity_type="campaign",
        entity_id=campaign_id,
        to_state=CampaignState.REVIEW_REQUIRED,
        expected_from=from_state,
        actor=_SYSTEM,
        reason=reason,
    )
    return {"campaign_id": str(campaign_id), "state": CampaignState.REVIEW_REQUIRED.value}


def _raw_campaign(campaign: Campaign) -> RawCampaign:
    return RawCampaign(
        source=campaign.source,
        external_id=campaign.external_id,
        url=campaign.url,
        title=campaign.title,
        raw_brief=campaign.raw_brief,
        discovered_at=campaign.discovered_at,
        advertiser=campaign.advertiser,
    )


def _unparsed_spec(raw: RawCampaign, error: ProviderError) -> RulesSpec:
    """The spec for a brief the model could not turn into one.

    Everything lands in ``unparsed_clauses``. That is not a placeholder - it is
    the accurate statement that none of the brief was understood, and it is the
    least permissive spec expressible: no payout, no permitted content types, no
    rights grant. ``requires_human_review()`` is true by construction.
    """
    return RulesSpec(
        advertiser=raw.advertiser,
        summary=None,
        unparsed_clauses=(raw.raw_brief,),
        parser_warnings=(f"The parser could not produce a valid spec: {error.message}",),
    )


# =============================================================================
# Guarded callables and Celery tasks
#
# The guard wraps the plain function, and the Celery task calls the guarded one.
# Tests import the guarded callables directly and still exercise the kill
# switch; nothing has to run a broker to prove the switch works.
# =============================================================================

dedupe_campaign_guarded = critical_task("advance_campaign_gate")(dedupe_campaign)
parse_campaign_guarded = critical_task("call_llm")(parse_campaign)
ethical_review_campaign_guarded = critical_task("call_llm")(ethical_review_campaign)
resume_ethical_review_guarded = critical_task("call_llm")(resume_ethical_review)
legal_review_campaign_guarded = critical_task("advance_campaign_gate")(legal_review_campaign)
risk_review_campaign_guarded = critical_task("advance_campaign_gate")(risk_review_campaign)
check_eligibility_campaign_guarded = critical_task("advance_campaign_gate")(
    check_eligibility_campaign
)
score_campaign_guarded = critical_task("advance_campaign_gate")(score_campaign)


@celery_app.task(name="cros.critical.dedupe_campaign")
def dedupe_campaign_task(campaign_id: str) -> dict[str, Any]:
    return dedupe_campaign_guarded(uuid.UUID(campaign_id))


@celery_app.task(name="cros.critical.parse_campaign")
def parse_campaign_task(campaign_id: str) -> dict[str, Any]:
    return parse_campaign_guarded(uuid.UUID(campaign_id))


@celery_app.task(name="cros.critical.ethical_review_campaign")
def ethical_review_campaign_task(campaign_id: str) -> dict[str, Any]:
    return ethical_review_campaign_guarded(uuid.UUID(campaign_id))


@celery_app.task(name="cros.critical.resume_ethical_review")
def resume_ethical_review_task(campaign_id: str) -> dict[str, Any]:
    return resume_ethical_review_guarded(uuid.UUID(campaign_id))


@celery_app.task(name="cros.critical.legal_review_campaign")
def legal_review_campaign_task(
    campaign_id: str, content_types: list[str] | None = None
) -> dict[str, Any]:
    types = tuple(ContentType(value) for value in content_types) if content_types else None
    return legal_review_campaign_guarded(uuid.UUID(campaign_id), types)


@celery_app.task(name="cros.critical.risk_review_campaign")
def risk_review_campaign_task(
    campaign_id: str, content_types: list[str] | None = None
) -> dict[str, Any]:
    types = tuple(ContentType(value) for value in content_types or ())
    return risk_review_campaign_guarded(uuid.UUID(campaign_id), types)


@celery_app.task(name="cros.critical.check_eligibility_campaign")
def check_eligibility_campaign_task(campaign_id: str) -> dict[str, Any]:
    return check_eligibility_campaign_guarded(uuid.UUID(campaign_id))


@celery_app.task(name="cros.critical.score_campaign")
def score_campaign_task(campaign_id: str, content_types: list[str] | None = None) -> dict[str, Any]:
    types = tuple(ContentType(value) for value in content_types or ())
    return score_campaign_guarded(uuid.UUID(campaign_id), types)
