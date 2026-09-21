# Vyro: the request to send, and why it is a letter and not a renderer

**Status: SENT 2026-09-21** to `team@vyro.com` from the operator's own
address, signed *Khalil Belhadj*, subject *Permission for automated access to
public campaign pages*. Gmail thread `1a0c64e5a84b8f59`. The text below is what
went out, verbatim apart from the section signs (`5.1(g)` rather than `§5.1(g)`,
because the outgoing mail is plain text). No reply yet.

Nothing in CROS reads `vyro.com` yet, and nothing will until a reply is on file.
The catalogue entry in `campaign/discovery/site_catalog.py` is declared and
never fetched, because no grant exists and `site_source.py` skips a site with no
live grant. A reply is what changes that - see the last section.

It is kept here for a second reason: **the letter that won Whop's authorisation
was never saved.** Only the reply was
([2026-09-18-whop-authorisation.md](2026-09-18-whop-authorisation.md)). That
worked once and we cannot re-read what we said. This time the outgoing text is
on file before it is sent.

## Two things done before sending, and one still not to do

1. **Sent from the operator's own address**, as a person describing their own
   work. The Whop request was sent that way on 2026-08-27 and answered in three
   weeks.
2. **Sent to `team@vyro.com`.** It is the address Vyro publishes in the footer
   of their own Terms page, read 2026-09-19. `privacy@vyro.com` is the *dispute*
   notice address under §9 and `copyright@vyro.com` is for DMCA - neither is
   this.
3. **Do not open a Vyro account, before or after.** The Clipper Terms bind
   whoever accepts them; with no account the operator is not bound today, and
   registering accepts them and settles this permanently as NO. Ask first,
   register never. This is the one step in the whole file that cannot be undone.

## Why the answer can be yes

The survey of 2026-09-08 recorded **NO - unresolved contradiction**, on the
strength of `robots.txt` inviting `ClaudeBot`, `anthropic-ai` and `GPTBot` with
`Allow: /` while the Clipper Terms forbid scraping. That reading stands, and
re-reading the Terms on 2026-09-19 adds a word the survey row did not quote:

> (g) engage in data mining, scraping, AI/LLM-training or other **unauthorized**
> data collection

The clause forbids *unauthorized* collection. It therefore contemplates the
authorized kind, and an authorisation from Vyro resolves it without anyone
having to argue that `robots.txt` outranks a contract. This is the same shape as
Whop's *"without our written consent"* clause, which one plain email turned into
a written consent. Clause (d) has it too - *"any commercial purpose not
expressly approved by Vyro in writing"* - so the request below asks for both in
one breath.

## The letter

> Subject: Permission for automated access to public campaign pages
>
> Hello,
>
> I run a small one-person clipping operation and I am asking for written
> permission before doing anything automated on your site.
>
> I would like to read your public campaign listing at vyro.com/campaigns and
> the public campaign pages it links to, automatically, so that I can see which
> campaigns are worth applying to without refreshing the page by hand. Your
> Terms allow data collection that is authorized (§5.1(g)) and commercial use
> that Vyro approves in writing (§5.1(d)), which is why I am writing rather than
> assuming.
>
> Concretely, this is what I would do, and I am happy for any permission to be
> conditional on it:
>
> - Public pages only. No login, no dashboard, no account area, no private API.
>   I do not have a Vyro account and would not use one for this.
> - No personal information about creators or brands. What I store is the
>   campaign's title, its link, and the brief the campaign page itself publishes.
> - At most 6 requests per minute, which is roughly one page every ten seconds.
>   Your listing is about ten campaigns, so a full read is under two minutes.
> - robots.txt respected as written, including anything you disallow later.
> - Used only for deciding which of your campaigns to apply to as a clipper.
>   Nothing is republished, resold, or used to train a model.
>
> I noticed your robots.txt allows ClaudeBot, GPTBot and CCBot, and that you
> publish sitemap/campaigns.xml, so I may be asking for something you already
> consider open. If so, a line saying that is all I need.
>
> If any of the above is not acceptable, I would rather hear the limits than
> guess at them. And if the answer is no, that is a clear answer and I will
> leave the site alone.
>
> Thank you for your time,
>
> Khalil Belhadj

## What to do with a reply

- **A yes**: transcribe it verbatim into
  `docs/consent/<date>-vyro-authorisation.md`, the way Whop's was, then record
  the grant with `python -m cros.cli.discover --grant`, host `vyro.com`, scope
  `/campaigns`, 6 requests/minute, `overrides_robots` **not** set, `evidence`
  pointing at that file. The catalogue entry then starts being swept with no
  code change at all - that is what declaring it early bought.
- **A yes with narrower conditions**: the conditions go in the grant, not in a
  summary. `consent.py` says the scope binds us, not only them.
- **A no, or silence**: nothing changes. The entry stays declared and unfetched,
  which is already the state it ships in, and the sweep keeps saying *why* it
  finds nothing there rather than reporting a quiet market.
