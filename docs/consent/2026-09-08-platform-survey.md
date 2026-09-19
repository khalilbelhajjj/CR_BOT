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

**Two of the three have no campaign in any document a fetch receives. The
third does, and the first version of this addendum said otherwise - see the
correction below.**

| Host | Fetched | What came back |
|---|---|---|
| whop.com `/discover/content-rewards/` | 1,042,075 chars | Zero anchors to a campaign. Every `href` in the document is `/_web/` or `/_static/`. |
| contentrewards.com `/discover` | 665,701 chars | Five anchors: `/`, `/discover` twice, `/signup` twice - **and fifty campaigns**, streamed as server-component data inside its scripts. Readable today. |
| clipradar.io `/` | 89,859 chars | Not a board at all - a **parked GoDaddy website-builder page**. Eleven of its fourteen links are the builder's own logo. The registry entry was written from the name and has been removed. |

**The sitemap route was tried and does not work here.** `page_reader.py` allows
XML for this exact case, and both hosts name a sitemap in `robots.txt`, so it
was the obvious first answer:

- `whop.com/sitemap.xml` is 27 marketing URLs - careers, pricing, blog. The
  `newest_arrivals.rss` feed it also publishes lists Whop **stores**, not
  content-rewards campaigns.
- `contentrewards.com/discover/sitemap/0.xml` is 110 bytes: a well-formed,
  completely empty `<urlset>`.

Neither platform publishes its campaigns to crawlers in any form. On
contentrewards.com that turned out not to matter - see below - and on whop.com
it is the end of the road for a fetch.

### The correction: "no anchors" is not "no campaigns"

The paragraph above originally covered contentrewards.com too, on the strength
of its five anchors and its empty sitemap. That was wrong, and the way it was
wrong is worth more than the result: **the check looked only where a CSS
selector can see.** Its fifty campaigns are in the page a plain `curl` receives,
streamed as React server-component data inside `<script>` tags - ids, titles,
descriptions, platforms, budgets, rates from $0.05 to $10 per thousand. The
first two greps missed them because the payload is JSON-escaped, so `"title"`
is written `\"title\"` in the document.

What is read from it is ids and titles. **The rates sitting beside them are
deliberately not read**, for the reason at the top of `sites.py`: a per-site
rate extraction works the day it is written and is *wrong* the day the site
renames a field, and a wrong rate does not fail - it gets scored and
recommended. The terms come from each campaign's own page at
`/discover/<uuid>`, which is ordinary HTML: 997 characters of brief through the
existing `strip_html`, carrying the description, the per-platform rates, the
min and max payout and the budget remaining.

So **contentrewards.com is readable today, with no renderer**, under the grant
this survey already recorded. Verified 2026-09-19 against the live site: 25
candidates (the declared per-sweep ceiling of 50 available), and four of their
URLs fetched back to confirm each title belongs to its own uuid.

### What this changes, and what it does not

It does not change a single verdict above. Permission is still permission, the
Whop authorisation is still the thing that lifts its ToS clause, and
clipaffiliates.com is still a refusal. **The blocker moved, and then most of it
turned out not to be there.** For the eight months this survey has existed the
answer to "why is discovery manual" was *nobody has said yes*. Since 2026-09-18
two platforms have - and of those two, one can be swept today. What remains is
whop.com alone, and one question: whether a renderer is worth building for a
single site.

whop.com is declared with `needs_javascript = True`, which is what stops the
sweep spending a promised rate limit every night to re-learn this. See
`campaign/discovery/site_catalog.py`; the flag and the reasoning are in
`sites.py`.

**The open decision is whether to put a headless browser in the image, for
whop.com.** It is not a small one - a renderer is a large dependency, it is
slow, and it executes somebody else's JavaScript on the operator's machine - and
it now buys one platform rather than two. Recorded here as a decision rather
than taken quietly. Until it is taken, Whop discovery stays what it has always
been: a notification email, or the operator pasting a link.

**And the lesson that cost an afternoon, for the next platform added:** before
concluding a site is unreadable, look in its scripts. `--check-file` says so on
the screen now, and `flight_payload()` in `sites.py` is what looks.

## Addendum, 2026-09-19 (later the same day): the renderer decision was taken, and it was no

The open decision above - whether to put a headless browser in the image for
whop.com - **is closed.** The operator's answer was "oublie whop", and the
registry entry was removed the same day.

**Whop's authorisation is not revoked and this file's 2026-09-18 supersession
still stands.** Nothing about the grant turned out to be wrong; the reply from
their Legal & Trust Team is unchanged and still on file at
[2026-09-18-whop-authorisation.md](2026-09-18-whop-authorisation.md). What was
decided is only that CROS will not carry a renderer to reach pages that need
one. If a renderer is ever added for another reason, the entry comes back from
git and the grant is waiting for it. Until then Whop reaches CROS the way it
always has: a notification email, or the operator pasting a link.

**So the registry is two sites**, and only one of them is fetched:

| Host | State on 2026-09-19 |
|---|---|
| contentrewards.com | Swept. Fifty campaigns per sweep - the whole readable listing; page two is behind `/api/`, which its robots.txt disallows and no grant covers. |
| vyro.com | Declared in the catalogue and **never fetched**, because no grant exists. |

**And the vyro.com row above has a next step now.** Re-reading the Clipper
Terms on 2026-09-19 turned up a word the row does not quote: the clause bars
*"other **unauthorized** data collection"*, and §5.1(d) bars *"any commercial
purpose not expressly approved by Vyro in writing"*. Both contemplate the
authorized kind, which is the same shape as the Whop clause that one plain
email resolved. The request is written and waiting to be sent:
[2026-09-19-vyro-request-draft.md](2026-09-19-vyro-request-draft.md).

The asymmetry noted in the row is unchanged and is the reason the letter goes
first: **the operator must not open a Vyro account**, because the Clipper Terms
bind whoever accepts them and registering settles this permanently as NO.
