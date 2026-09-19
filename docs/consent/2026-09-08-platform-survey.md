# Which clipping platforms may be read by machine, and which may not

Surveyed 2026-09-08. Every line below was fetched on that date; the dates in the
"terms" column are the documents' own last-updated dates, not the survey's.

This file is the `evidence` that `fetch_grants` rows point at. It exists so the
question "who said CROS could read this, and where can I read that again" has an
answer that outlives the conversation - which is the whole premise of
`campaign/discovery/consent.py`.

**The two filters are independent, and a platform has to pass both to be worth a
grant.** The first is permission. The second is whether its inventory survives
`ethical_policy.yaml` 3.0 - and that is what disqualified the most permissive
site on the list.

| Platform | robots.txt | Terms | Inventory | Verdict |
|---|---|---|---|---|
| clipping.net | `ClaudeBot`, `anthropic-ai`, `GPTBot` each `Allow: /`; disallows only `/auth/ /api/ /admin/ /client/ /dashboard/` | AUP 2026-01-01 and Clipper T&C 2026-05-27, **no automated-access clause in either** | 60+ brands: Dr Squatch, GFUEL, Onnit, Atlantic, Motown, Warner, Logan Paul, Ed Sheeran, Netflix Comedy, UFC | **GRANT** |
| contentrewards.com | `Allow: /`; disallows `/api/ /login /signup /onboarding /home /dev/`; publishes `/discover/sitemap/0.xml` | Creator ToS 2026-09-03, **no automated-access clause** | Call of Duty MW4 $1.75/1K, Double Coverage Podcast $2/1K, Backyard Breaks $2/1K, Boxabl, Lovable, ForgeGUI, Yomi Denzel | **GRANT** |
| vues.app | `Allow: /`; disallows `/clipper/ /enterprise/ /api/ /auth/ /login/` | ToS 2026-07-20, no automated-access clause (§12 bans view-inflation, which is a different thing) | `/campaigns`: roobet, duel, polymarket, betpanda, crowncoins, legendz, novig, rebet, betonline, duelbits, degencity | **NO - inventory.** Permission is not the problem. Effectively all of it is `gambling`, a terminal REJECT in `ethical_policy.yaml` 3.0, so a grant here would buy a crawler that finds nothing CROS may promote. |
| whop.com | `Allow: /`; disallows `/api/ /discover/search/*` | ToS 2025-12-23, Prohibited Uses: *"accessing or monitoring any material or information from the Service using any automated means, including robots, spiders, or scrapers; and scraping our services without our written consent."* | the largest volume in the category | **NO - forbidden.** Re-verified 2026-09-08; the clause is unchanged. Consent was sought 2026-08-27 and routed to `legal@whop.com`, which turns out to be a law-enforcement channel that states it will not answer requests outside its guidelines. Treat that route as closed. Whop reaches CROS by notification email and by the operator pasting a link - both manual, both fine. |
| vyro.com | `ClaudeBot`, `anthropic-ai`, `GPTBot` each `Allow: /`; publishes `sitemap/campaigns.xml` | Clipper Terms 2025-12-20 §5.1: *"engage in data mining, scraping, AI/LLM-training or other unauthorized data collection"* | MrBeast, Mark Rober, Unwell; $3/1K, the best flat rate found | **NO - unresolved contradiction.** The robots.txt invites the exact crawler the terms forbid. `consent.py` is explicit that two instructions from one organisation disagreeing is a thing a person resolves and writes down, not a thing code infers. Nobody has resolved it, so default-deny stands. **Note the asymmetry: the Clipper Terms bind whoever accepts them.** The operator is not bound today; opening a Vyro account accepts them and settles this permanently as NO. |
| clipaffiliates.com | **`Disallow: /`** for `ClaudeBot`, `GPTBot`, `CCBot`, `Google-Extended`, `Bytespider`, `Amazonbot`, `meta-externalagent`; `Content-Signal: ai-train=no` | not read - the refusal above is dispositive | - | **NO - explicit refusal.** The clearest "no" in the survey, and it is worth as much as the two "yes" rows: it is the same mechanism answering the other way. |

## What this does not say

It does not say these platforms consented *to CROS*. Two of them published a
general permission and CROS is reading under it, which is a weaker thing than a
signed reply and is recorded as exactly that: `granted_by` names the published
policy, not a person. If either site changes its robots.txt or adds a clause,
the grant is wrong from that day, and nothing in this system will notice on its
own. **Re-run this survey before trusting a sweep that has been running for
months.**

It also does not say the two granted sites are safe to hammer. The rate in each
grant is what CROS undertakes, and it is far under
`consent.MAX_REQUESTS_PER_MINUTE`, deliberately: a permission published to
everybody is not an invitation addressed to us.

## Addendum, 2026-09-19: the first time anybody fetched these pages

The survey above answered "may we read this", carefully, on six platforms. It
did not ask whether there is anything to read, and on 2026-09-19 - the day
after Whop's written authorisation arrived and turned its row from **NO** into
a grant - the three sites CROS may now read were fetched and their selectors
run for the first time.

**All three are client-rendered. Not one campaign is in any document a fetch
receives.**

| Host | Fetched | What came back |
|---|---|---|
| whop.com `/discover/content-rewards/` | 1,042,075 chars | Zero anchors to a campaign. Every `href` in the document is `/_web/` or `/_static/`. |
| contentrewards.com `/discover` | 665,701 chars | Five anchors: `/`, `/discover` twice, `/signup` twice. The cards' thumbnails are preloaded in the head; the cards are not in the body. |
| clipradar.io `/` | 89,859 chars | Not a board at all - a **parked GoDaddy website-builder page**. Eleven of its fourteen links are the builder's own logo. The registry entry was written from the name and has been removed. |

**The sitemap route was tried and does not work here.** `page_reader.py` allows
XML for this exact case, and both hosts name a sitemap in `robots.txt`, so it
was the obvious first answer:

- `whop.com/sitemap.xml` is 27 marketing URLs - careers, pricing, blog. The
  `newest_arrivals.rss` feed it also publishes lists Whop **stores**, not
  content-rewards campaigns.
- `contentrewards.com/discover/sitemap/0.xml` is 110 bytes: a well-formed,
  completely empty `<urlset>`.

Neither platform publishes its campaigns to crawlers in any form.

### What this changes, and what it does not

It does not change a single verdict above. Permission is still permission, the
Whop authorisation is still the thing that lifts its ToS clause, and
clipaffiliates.com is still a refusal. **The blocker moved.** For the eight
months this survey has existed the answer to "why is discovery manual" was
*nobody has said yes*. Since 2026-09-18 two platforms have, and the answer is
now *the campaigns are drawn by JavaScript and CROS has no renderer* - one
technical problem, shared by both, instead of six legal ones.

Every site here is declared with `needs_javascript = True`, which is what stops
the sweep spending a promised rate limit every night to re-learn this. See
`campaign/discovery/site_catalog.py`; the flag and the reasoning are in
`sites.py`.

**The open decision is whether to put a headless browser in the image.** It is
not a small one - a renderer is a large dependency, it is slow, and it executes
somebody else's JavaScript on the operator's machine - so it is recorded here
as a decision rather than taken quietly. Until it is taken, discovery on these
two platforms stays what it has always been: a notification email, or the
operator pasting a link.
