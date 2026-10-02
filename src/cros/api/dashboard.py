"""The money, on one page.

Everything CROS knows about what it costs and what it earns already existed in
five tables and three CLIs. What did not exist was the sentence an operator
actually asks: *is this making money, and if not, where is it going?* This
answers it, in a page and in JSON.

**Loopback only, like the rest of this API.** The compose file binds the API to
``127.0.0.1``; nothing here adds authentication because nothing here is
reachable from off the machine. That is the same posture ``/status`` already
takes, and it is worth restating because this page is more sensitive than that
one: it carries the advertiser names, the amounts and the spread. **If this
service is ever published beyond loopback, it needs auth before it needs
anything else.**

**Nothing is computed here.** The store reads, the ledger does the arithmetic,
and this renders. In particular the rules that make the numbers honest - an
estimate is not a receipt, an unmeasured post is not a post measured at zero -
belong to :mod:`cros.core.economics.ledger` and are only *displayed* here.

**Two representations of one answer.** ``/dashboard`` renders HTML for a person;
``/dashboard.json`` returns the same values for anything else, so the page
never becomes the only way to get at the numbers.
"""

from __future__ import annotations

import html
from datetime import datetime
from typing import Any

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from cros import __version__
from cros.api.board import _NAV_CSS, _nav
from cros.core.attention import Attention, Bucket
from cros.core.economics.ledger import CampaignLedger, Ledger
from cros.core.economics.runway import Runway
from cros.core.ports.usage import Money
from cros.infrastructure.postgres.attention import attention_store
from cros.infrastructure.postgres.ledger import ledger_store
from cros.infrastructure.postgres.session import session_scope

router = APIRouter(tags=["dashboard"])

#: How each fault is labelled, singular and plural, in the order counted.
#:
#: Both forms rather than the ``clip(s)`` the Telegram cards use, and the
#: difference is the surface: a card is a terse message read on a phone, this
#: is a page somebody looks at, and "1 clips failed" on a page reads as a bug in
#: the page. The cards keep their own convention; changing it would churn their
#: tests to make two surfaces agree about a parenthesis.
_FAULT_LABELS: tuple[tuple[str, str, str], ...] = (
    ("sources", "way in has stopped working", "ways in have stopped working"),
    ("assets", "asset failed to ingest", "assets failed to ingest"),
    ("clips", "clip failed QC or upload", "clips failed QC or upload"),
    ("posts", "post the platform refused", "posts the platform refused"),
    ("submissions", "submission rejected", "submissions rejected"),
    ("payouts", "payout missing or disputed", "payouts missing or disputed"),
    ("accounts", "channel in quarantine", "channels in quarantine"),
)

#: And the gates, same idea.
_GATE_LABELS: tuple[tuple[str, str, str], ...] = (
    ("campaigns", "campaign to decide", "campaigns to decide"),
    ("clips", "clip to watch", "clips to watch"),
    ("channels", "approved clip with no channel", "approved clips with no channel"),
    ("uploads", "post prepared, not up yet", "posts prepared, not up yet"),
    ("unreachable", "live post nobody can watch", "live posts nobody can watch"),
    ("unmeasured", "live post nobody has measured", "live posts nobody has measured"),
)


def _read() -> tuple[Ledger, Attention]:
    """One transaction for both halves, so the page describes one instant."""
    from cros.infrastructure.workers.discovery_tasks import watched_sources

    with session_scope() as session:
        return (
            ledger_store.ledger(session),
            attention_store.attention(session, watched=watched_sources()),
        )


@router.get("/dashboard.json")
def dashboard_json() -> dict[str, Any]:
    """The same numbers the page shows, for anything that is not a browser."""
    ledger, attention = _read()
    return {
        "at": ledger.at.isoformat(),
        "currency": ledger.currency,
        "totals": {
            "spent_actual": str(ledger.spend.actual.amount),
            "spent_estimated": str(ledger.spend.estimated.amount),
            "spent_total": str(ledger.spend.total.amount),
            "spend_is_measured": ledger.spend.is_measured,
            "expected": str(ledger.expected.amount),
            "received": str(ledger.received.amount),
            "outstanding": str(ledger.outstanding.amount),
            "net": str(ledger.net.amount),
            "views": ledger.views,
            "observed_views": ledger.observed_views,
            "cost_per_thousand_views": (
                str(ledger.cost_per_thousand_views)
                if ledger.cost_per_thousand_views is not None
                else None
            ),
            "cost_per_thousand_observed_views": (
                str(ledger.cost_per_thousand_observed_views)
                if ledger.cost_per_thousand_observed_views is not None
                else None
            ),
            "clips": ledger.clips,
            "posts": ledger.posts,
            "live_posts": ledger.live_posts,
        },
        "unattributed_spend": {
            "actual": str(ledger.unattributed.actual.amount),
            "estimated": str(ledger.unattributed.estimated.amount),
        },
        "campaigns": [
            {
                "campaign_id": str(line.campaign_id),
                "title": line.title,
                "state": line.state,
                "spent_actual": str(line.spend.actual.amount),
                "spent_estimated": str(line.spend.estimated.amount),
                "expected": str(line.expected.amount),
                "received": str(line.received.amount),
                "outstanding": str(line.outstanding.amount),
                "net": str(line.net.amount),
                "clips": line.clips,
                "posts": line.posts,
                "live_posts": line.live_posts,
                "views": line.views,
                "observed_views": line.observed_views,
                "is_measured": line.is_measured,
            }
            for line in ledger.campaigns
        ],
        "waiting": {
            name: _bucket_json(getattr(attention.waiting, name)) for name, *_ in _GATE_LABELS
        },
        "broken": {
            name: _bucket_json(getattr(attention.broken, name)) for name, *_ in _FAULT_LABELS
        },
        "credit": [
            {
                "provider": p.provider,
                "balance": str(p.balance.amount) if p.balance else None,
                "spent_since": str(p.spent_since.amount),
                "remaining": str(p.remaining.amount) if p.remaining else None,
                "daily_burn": str(p.daily_burn.amount) if p.daily_burn else None,
                "days_left": p.days_left,
                "needs_top_up": p.needs_top_up,
            }
            for p in (attention.runway.providers if attention.runway else ())
        ],
        "version": __version__,
    }


def _bucket_json(bucket: Bucket) -> dict[str, Any]:
    return {"count": bucket.count, "since": bucket.since.isoformat() if bucket.since else None}


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard() -> HTMLResponse:
    """The page."""
    ledger, attention = _read()
    return HTMLResponse(_page(ledger, attention))


# =============================================================================
# Rendering
#
# **A statement of account, not a dashboard.** The subject here is a ledger:
# what was spent, what is owed, what arrived, and - the thing this project
# cares about more than any of them - which of those numbers were *observed*
# and which were merely *stated*. So the page borrows from a printed statement
# rather than from a card grid: ruled lines instead of boxes, figures aligned
# on the decimal, one large number and everything else quiet.
#
# The one visual idea: **a figure that does not rest on a measurement is
# underlined with a dotted rule.** Not an asterisk with a legend at the bottom -
# the mark is on the number itself, so a reader never has to hold a footnote in
# their head while scanning a column.
#
# Hand-written HTML, no template engine: it is a dependency this project does
# not otherwise need. The typefaces come from Google Fonts with real fallbacks,
# so a phone with no signal renders the same page in Georgia and the numbers
# still line up.
# =============================================================================


def _money(value: Money) -> str:
    return f"{value.amount:,.2f}"


def _n(value: int | None) -> str:
    """A count, or an en dash. Never a zero standing in for an absence."""
    return f"{value:,}" if value is not None else "&ndash;"


def _e(text: str) -> str:
    """Escape. Campaign titles come from advertisers' own briefs."""
    return html.escape(text, quote=True)


def _figure(value: Money, *, measured: bool = True, sign: bool = False) -> str:
    """One amount, marked when it does not rest on a measurement.

    ``sign`` colours it: debit red and credit green, the way a statement does.
    Zero takes neither, because a campaign that has spent nothing and earned
    nothing is not doing well and a green zero would say it was.
    """
    classes = ["fig"]
    if sign:
        classes.append("debit" if value.amount < 0 else "credit" if value.amount > 0 else "flat")
    # Zero is never marked. The dotted rule means "this figure rests on
    # something stated rather than observed", and there is nothing to caveat
    # about nothing - a column of underlined 0.00s is decoration, and a mark
    # that appears where it means nothing stops being read where it does.
    caveat = not measured and value.amount != 0
    if caveat:
        classes.append("stated")
    title = ' title="rests on an estimate or an unmeasured post"' if caveat else ""
    return f'<span class="{" ".join(classes)}"{title}>{_money(value)}</span>'


def _age(bucket: Bucket, now: datetime) -> str:
    days = bucket.days_waiting(now)
    if days is None:
        return ""
    return "today" if days == 0 else f"{days} days"


def _queue_rows(attention: Attention, now: datetime) -> str:
    """Both queues as ruled rows, gates then faults.

    Rows rather than two panels: they are one list of things that want the
    operator, and the difference between "needs a decision" and "has failed" is
    carried by a rule colour and a word, not by a box.
    """
    rows: list[str] = []

    for name, one, many in _GATE_LABELS:
        bucket = getattr(attention.waiting, name)
        if not bucket.count:
            continue
        label = one if bucket.count == 1 else many
        rows.append(
            f'<tr class="gate"><td class="q-n">{bucket.count}</td>'
            f'<td class="q-l">{label}</td>'
            f'<td class="q-a">{_age(bucket, now)}</td></tr>'
        )

    for name, one, many in _FAULT_LABELS:
        bucket = getattr(attention.broken, name)
        if not bucket.count:
            continue
        label = one if bucket.count == 1 else many
        rows.append(
            f'<tr class="fault"><td class="q-n">{bucket.count}</td>'
            f'<td class="q-l">{label}</td>'
            f'<td class="q-a">{_age(bucket, now)}</td></tr>'
        )

    for provider in attention.runway.needing_top_up if attention.runway else ():
        days = provider.days_left
        if provider.is_exhausted:
            detail = f"{provider.provider} is out of credit"
            age = "now"
        else:
            detail = f"{provider.provider} runs out"
            age = "today" if days == 0 else f"{days} days"
        rows.append(
            f'<tr class="fault"><td class="q-n">!</td>'
            f'<td class="q-l">{_e(detail)}</td>'
            f'<td class="q-a">{age}</td></tr>'
        )

    if not rows:
        return (
            '<tr class="clear"><td class="q-n"></td>'
            '<td class="q-l" colspan="2">Nothing needs you, and nothing has failed.</td></tr>'
        )
    return "".join(rows)


def _ledger_rows(ledger: Ledger) -> str:
    if not ledger.campaigns:
        return (
            '<tr><td colspan="7" class="empty">No campaign has cost or earned anything yet. '
            "This fills the first time a brief is parsed.</td></tr>"
        )
    return "".join(_ledger_row(line) for line in ledger.campaigns)


def _ledger_row(line: CampaignLedger) -> str:
    spend_note = (
        f'<span class="est">+{_money(line.spend.estimated)} est.</span>'
        if line.spend.estimated.amount
        else ""
    )
    spent = _figure(line.spend.actual, measured=line.spend.is_measured)
    who = f'<span class="name">{_e(line.title)}</span><span class="state">{_e(line.state)}</span>'
    return f"""
      <tr>
        <th scope="row" class="who">{who}</th>
        <td class="num">{spent}{spend_note}</td>
        <td class="num">{_figure(line.expected, measured=False)}</td>
        <td class="num">{_figure(line.received)}</td>
        <td class="num">{_figure(line.net, measured=line.is_measured, sign=True)}</td>
        <td class="num">{_n(line.observed_views)}{_credited_note(line)}</td>
        <td class="num small">{line.live_posts}/{line.posts}</td>
      </tr>"""


def _credited_note(line: CampaignLedger) -> str:
    """The credited count, beside the seen one, only when somebody has typed it.

    Absent rather than a dash: a campaign that has credited nothing is the
    normal state of every campaign for its first fortnight, and a column of
    dashes saying so on every row would drown the one row where a number
    finally arrived.
    """
    if line.observed_views is None or line.views is None:
        return ""
    return f'<span class="credited">{line.views:,} credited</span>'


def _credit_line(runway: Runway | None) -> str:
    """One sentence about money left, at the foot where a statement puts it."""
    if runway is None or not runway.providers:
        return "No paid provider has cost anything yet."

    parts: list[str] = []
    for provider in runway.providers:
        left = provider.remaining
        if left is None:
            parts.append(f"{_e(provider.provider)}: no balance recorded")
            continue
        days = provider.days_left
        if provider.is_exhausted:
            tail = "out of credit"
        elif days is None:
            tail = "not enough spend yet to say how long"
        else:
            tail = f"about {days} days left"
        parts.append(f"{_e(provider.provider)}: {left.currency} {left.amount:,.2f}, {tail}")
    return ". ".join(parts) + "."


def _page(ledger: Ledger, attention: Attention) -> str:
    spend = ledger.spend
    cpm = ledger.cost_per_thousand_views
    net = ledger.net

    verdict = "down" if net.amount < 0 else "up" if net.amount > 0 else "level"
    reading = {
        "down": "It has cost more than it has returned.",
        "up": "It has returned more than it has cost.",
        "level": "Nothing has been spent and nothing has come back.",
    }[verdict]

    spend_note = (
        "every figure billed" if spend.is_measured else f"{_money(spend.estimated)} of it estimated"
    )
    # Seen first, credited second, and never added together. The publisher
    # says how many people watched; the campaign platform says how many of
    # those it will pay for, days later and through a human. A page that
    # printed only the second read "nothing measured yet" over a system holding
    # three measured posts, which is the defect this pair exists to fix.
    seen = ledger.observed_views
    credited = ledger.views
    if seen is None:
        views_note = "nobody has looked yet"
    elif credited is None:
        views_note = f"across {ledger.live_posts} live posts &middot; none credited yet"
    else:
        views_note = f"across {ledger.live_posts} live posts &middot; {credited:,} credited"

    # The credited rate when there is one, because it is the rate that says
    # what a *paid* view cost; the seen rate otherwise, because a number the
    # operator can act on beats a dash that is correct.
    rate = cpm if cpm is not None else ledger.cost_per_thousand_observed_views
    cpm_text = f"{rate:,.4f}" if rate is not None else "&ndash;"
    if cpm is not None:
        cpm_note = "per 1,000 views credited"
    elif rate is not None:
        cpm_note = "per 1,000 views seen; none credited yet"
    else:
        cpm_note = "no views yet"

    unattributed = ledger.unattributed.total
    unattributed_line = (
        f'<p class="foot">{_money(unattributed)} {ledger.currency} of spend belongs to no '
        "campaign &mdash; footage indexed before a brief claimed it, and model calls the "
        "sweeper made. It is in the total above and in no row below.</p>"
        if unattributed.amount
        else ""
    )

    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CROS &mdash; statement</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Archivo:wght@400;500;600&amp;family=Newsreader:opsz,wght@6..72,300;6..72,400;6..72,500&amp;display=swap">
<style>
  :root {{
    --paper: #09090b; --field: rgba(24, 24, 27, 0.4); 
    --ink: #f8fafc; --soft: #94a3b8; --faint: #475569;
    --rule: rgba(255, 255, 255, 0.12); --hair: rgba(255, 255, 255, 0.06);
    --debit: #fb7185; --credit: #34d399; --stated: #fbbf24;
    --accent: #38bdf8; --accentbg: rgba(56, 189, 248, 0.15);
  }}
  *{{box-sizing:border-box}}
  body{{
    margin:0;
    background:
      radial-gradient(circle at top right, #17132b, #09090b 50%),
      radial-gradient(circle at bottom left, #0d1b2a, #09090b 50%);
    background-color: var(--paper);
    background-attachment: fixed;
    color:var(--ink);
    font:400 16px/1.6 Archivo,"Segoe UI",system-ui,sans-serif;
    -webkit-font-smoothing:antialiased;
  }}
  .sheet{{
    max-width:74rem; margin:2.5rem auto; padding:3rem 3.5rem 5rem;
    background: rgba(15, 15, 20, 0.65);
    backdrop-filter: blur(24px);
    -webkit-backdrop-filter: blur(24px);
    border-radius: 24px;
    border: 1px solid rgba(255,255,255,0.06);
    box-shadow: 0 25px 50px -12px rgba(0,0,0,0.5), inset 0 1px 0 rgba(255,255,255,0.1);
  }}
{_NAV_CSS}
  /* --- The one large thing on the page ---------------------------------- */
  .verdict{{
    display:flex;flex-wrap:wrap;align-items:flex-end;gap:1rem 3rem;
    padding-bottom:1.8rem;border-bottom:2px solid rgba(255,255,255,0.1);
    margin-bottom: 2rem;
  }}
  .verdict .amount{{
    font-family:Newsreader,Georgia,"Times New Roman",serif;
    font-weight:400;font-size:clamp(4rem,14vw,7rem);line-height:1;
    letter-spacing:-.04em;font-variant-numeric:tabular-nums lining-nums;
    margin:0;
    text-shadow: 0 4px 24px rgba(0,0,0,0.3);
  }}
  .verdict.down .amount{{color:var(--debit); text-shadow: 0 0 40px rgba(251,113,133,0.3);}}
  .verdict.up .amount{{color:var(--credit); text-shadow: 0 0 40px rgba(52,211,153,0.3);}}
  .verdict .said{{flex:1 1 16rem;max-width:28rem;padding-bottom:.8rem}}
  .verdict .said p{{margin:0;color:var(--soft);font-size:1.05rem;line-height:1.6}}
  .verdict .said .cur{{
    display:block;color:var(--ink);font-weight:600;font-size:.95rem;
    letter-spacing:.04em;margin-bottom:.3rem;text-transform:uppercase;
  }}
  .stamp{{
    margin-left:auto;padding-bottom:1rem;text-align:right;
    font-size:.85rem;color:var(--faint);line-height:1.6;
    font-family: ui-monospace, "SF Mono", Menlo, monospace;
  }}

  /* --- The figures the verdict is made of -------------------------------- */
  .basis{{
    display:grid;grid-template-columns:repeat(auto-fit,minmax(12rem,1fr));
    gap: 1rem; margin:0 0 3.5rem;
  }}
  .basis div{{
    padding:1.5rem; background: var(--field); border-radius: 16px;
    border: 1px solid var(--hair);
    transition: transform 0.2s, box-shadow 0.2s;
  }}
  .basis div:hover{{
    transform: translateY(-2px);
    box-shadow: 0 8px 24px rgba(0,0,0,0.2);
    border-color: var(--rule);
  }}
  .basis dt{{
    font-size:.9rem;color:var(--soft);margin:0 0 .5rem;font-weight:500;
    text-transform:uppercase;letter-spacing:0.03em;
  }}
  .basis dd{{
    margin:0;font-family:Newsreader,Georgia,serif;font-size:2.2rem;font-weight:400;
    letter-spacing:-.02em;font-variant-numeric:tabular-nums lining-nums;
  }}
  .basis small{{display:block;color:var(--faint);font-size:.8rem;margin-top:.4rem}}

  /* --- What wants the operator ------------------------------------------- */
  h2{{
    font-family:Newsreader,Georgia,serif;font-weight:400;font-size:1.6rem;
    letter-spacing:-.01em;margin:3.5rem 0 1.2rem; color: var(--ink);
  }}
  table{{width:100%;border-collapse:collapse; text-align:left;}}
  .queue td{{padding:.8rem 1rem .8rem 0;border-bottom:1px solid var(--hair)}}
  .queue tr:last-child td{{border-bottom:none}}
  .queue tr{{transition: background-color 0.2s; border-radius: 8px;}}
  .queue tr:hover td{{background-color: rgba(255,255,255,0.02);}}
  .queue .q-n{{
    width:3.2rem;text-align:right;padding-right:1.2rem;font-weight:600;
    font-variant-numeric:tabular-nums; font-size: 1.1rem;
  }}
  .queue .q-a{{text-align:right;color:var(--soft);font-size:.9rem;white-space:nowrap}}
  .queue .fault .q-n,.queue .fault .q-l{{color:var(--debit)}}
  .queue .clear .q-l{{color:var(--soft)}}

  /* --- The ledger --------------------------------------------------------- */
  .scroll{{overflow-x:auto; margin-top: 1rem; padding-bottom: 1rem;}}
  .book{{min-width:50rem;font-size:.95rem}}
  .book thead th{{
    text-align:left;font-weight:600;font-size:.85rem;color:var(--soft);
    padding:0 1rem .8rem 0;border-bottom:1px solid var(--rule);white-space:nowrap;
    text-transform:uppercase; letter-spacing:0.04em;
  }}
  .book thead th.num{{text-align:right}}
  .book td,.book th[scope=row]{{
    padding:.9rem 1rem .9rem 0;border-bottom:1px solid var(--hair);vertical-align:baseline;
  }}
  .book tr{{transition: background-color 0.2s;}}
  .book tr:hover td, .book tr:hover th{{background-color: rgba(255,255,255,0.02);}}
  .book tr:last-child td,.book tr:last-child th{{border-bottom:none}}
  .book .who{{text-align:left;font-weight:500}}
  /* The width has to sit on a block *inside* the cell. ``max-width`` on a cell
     in an auto-layout table is advice the layout ignores, and one advertiser
     with a long title - "SEGA - Crazy Taxi: World Tour - Multiplayer Trailer
     Clipping" - stretched the table past the sheet and pushed Views and Live
     off the right edge of a desktop window. */
  .book .who .name{{display:block;max-width:22rem;overflow-wrap:anywhere; font-size:1.05rem;}}
  .book .state{{
    display:block;color:var(--soft);font-size:.8rem;font-weight:500;margin-top:.2rem;
    text-transform:uppercase; letter-spacing:0.04em;
  }}
  .book .num{{
    text-align:right;white-space:nowrap;
    font-family:Newsreader,Georgia,serif;font-size:1.1rem;
    font-variant-numeric:tabular-nums lining-nums;
  }}
  .book .num.small{{font-family:Archivo,system-ui,sans-serif;font-size:.9rem;color:var(--soft)}}
  .book .empty{{padding:2rem 0;color:var(--soft); text-align:center; font-style:italic;}}
  .fig.debit{{color:var(--debit); font-weight: 500;}}
  .fig.credit{{color:var(--credit); font-weight: 500;}}
  /* The one visual idea: a figure that does not rest on a measurement wears
     the mark itself, so nobody has to hold a footnote in their head. */
  .fig.stated{{border-bottom:1.5px dotted var(--stated);padding-bottom:1px;cursor:help}}
  .est{{
    margin-left:.5rem;color:var(--stated);font-size:.8rem;
    font-family:Archivo,system-ui,sans-serif;
  }}
  /* Not ``.est``: a credited count is the *best* attested number on the row,
     and wearing the colour that means "nobody measured this" would say the
     opposite of what it is. */
  .credited{{
    margin-left:.5rem;color:var(--soft);font-size:.8rem;
    font-family:Archivo,system-ui,sans-serif;
  }}

  .foot{{color:var(--soft);font-size:.9rem;max-width:48rem;margin:2rem 0 0; line-height:1.6;}}
  .legend{{
    margin-top:3rem;padding-top:1.5rem;border-top:1px solid var(--rule);
    color:var(--soft);font-size:.9rem;max-width:50rem; line-height:1.6;
  }}
  .legend p{{margin:0 0 .8rem}}
  .legend b{{font-weight:600;color:var(--ink)}}
  .legend .stated{{border-bottom:1.5px dotted var(--stated);padding-bottom:1px}}
  a{{
    color:var(--accent);text-decoration-color:var(--accentbg);
    text-underline-offset:3px;transition:color .2s,text-decoration-color .2s;
  }}
  a:hover{{color:var(--ink);text-decoration-color:var(--ink);}}
  a:focus-visible{{outline:2px solid var(--accent);outline-offset:3px; border-radius:4px;}}

  @media (max-width:48rem){{
    .sheet{{padding:2rem 1.5rem 3.5rem; margin:1rem; border-radius:16px;}}
    .stamp{{margin-left:0;text-align:left;padding-bottom:0}}
    .basis{{grid-template-columns:1fr;}}
  }}
</style>
</head><body>
<div class="sheet">
  {_nav("/dashboard", ("/dashboard.json", "dashboard.json"))}

  <header class="verdict {verdict}">
    <p class="amount">{_money(net)}</p>
    <div class="said">
      <span class="cur">{ledger.currency} net, all time</span>
      <p>{reading}</p>
    </div>
    <div class="stamp">{ledger.at:%d %b %Y, %H:%M} UTC<br>CROS v{__version__}</div>
  </header>

  <dl class="basis">
    <div>
      <dt>Spent</dt>
      <dd>{_figure(spend.total, measured=spend.is_measured)}</dd>
      <small>{spend_note}</small>
    </div>
    <div>
      <dt>Received</dt>
      <dd>{_figure(ledger.received)}</dd>
      <small>money that arrived</small>
    </div>
    <div>
      <dt>Claimed, unpaid</dt>
      <dd>{_figure(ledger.outstanding, measured=False)}</dd>
      <small>what the briefs owe</small>
    </div>
    <div>
      <dt>Views</dt>
      <dd>{_n(seen)}</dd>
      <small>{views_note}</small>
    </div>
    <div>
      <dt>Cost per 1,000</dt>
      <dd>{cpm_text}</dd>
      <small>{cpm_note}</small>
    </div>
  </dl>

  <h2>Wants you</h2>
  <table class="queue"><tbody>{_queue_rows(attention, ledger.at)}</tbody></table>

  <h2>By campaign</h2>
  <div class="scroll">
    <table class="book">
      <thead><tr>
        <th>Campaign</th>
        <th class="num">Spent</th>
        <th class="num">Claimed</th>
        <th class="num">Received</th>
        <th class="num">Net</th>
        <th class="num">Views</th>
        <th class="num">Live</th>
      </tr></thead>
      <tbody>{_ledger_rows(ledger)}</tbody>
    </table>
  </div>
  {unattributed_line}

  <div class="legend">
    <p><span class="stated">A figure marked like this</span> rests on an estimated cost or on
    a post nobody has measured. <b>Claimed is not income</b> &mdash; it is what a brief's own
    terms owe against the views on file, and no advertiser has agreed it. <b>Views are what
    the platform reported</b>; a figure beside one is what a campaign has agreed to pay for,
    which is a smaller number that arrives later. A dash means nobody has looked, not that the
    answer is zero.</p>
    <p>Credit: {_credit_line(attention.runway)}</p>
    <p>Same figures as data: <a href="/dashboard.json">/dashboard.json</a></p>
  </div>

</div>
</body></html>"""
