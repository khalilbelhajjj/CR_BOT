# Whop: written authorisation for automated access to public pages

Received 2026-09-18 from Whop's Legal & Trust Team, in reply to the request the
operator sent on 2026-08-27. This supersedes the `whop.com` row in
[2026-09-08-platform-survey.md](2026-09-08-platform-survey.md), which recorded
**NO - forbidden** on the strength of the Prohibited Uses clause in the ToS of
2025-12-23. That clause forbade scraping *"without our written consent"*. This
is that written consent.

## Provenance

Transcribed verbatim below from the reply as the operator received it and
pasted it on 2026-09-18. **The original email is the primary record and the
operator holds it** - this file is a transcription made so the grant's
`evidence` field points at something re-readable, which is the whole premise of
`campaign/discovery/consent.py`. If the grant is ever questioned, the email
headers - sender address, date, message id - are what answers, not this file.

## The reply, verbatim

> Hello,
>
> Thank you for your inquiry regarding automated access to publicly available
> content on Whop.
>
> Following our review of your proposed use case, we can confirm that you may
> access and collect publicly available information from the Whop website
> through automated scraping, provided that your activity remains within the
> following conditions:
>
> Only publicly accessible pages and information may be collected.
> No authentication, private communities, user accounts, dashboards, or
> restricted areas may be accessed.
> No personal or confidential user information may be collected.
> Scraping must comply with applicable rate limits and must not adversely
> affect the performance or availability of Whop services.
> Your activity must remain compliant with Whop's Terms of Service, Privacy
> Policy, robots.txt directives, and applicable laws and regulations.
> Any collected information must be used only for the purposes described in
> your request and handled responsibly.
>
> This authorization does not grant access to Whop's private APIs, protected
> endpoints, or other systems requiring authentication or special permission.
>
> If your project requirements change or you intend to access non-public
> information, please contact us again for separate authorization.
>
> Best regards,
>
> Whop
> Legal & Trust Team

## What this permits, and what it still forbids

`consent.py` says the scope binds us, not only them, so the conditions above are
transcribed into the grant rather than summarised away:

| Condition in the reply | How it is enforced |
|---|---|
| public pages only; no auth, communities, accounts, dashboards, restricted areas | grant scope is `/discover` - the public content-rewards listing and the campaign pages it links. CROS holds no Whop credentials and the fetcher sends none. |
| no personal or confidential user information | CROS ingests a campaign's brief, rate and link. It has no creator-profile step and none is to be added under this grant. |
| respect rate limits, do not degrade the service | 6 requests/minute, the same undertaking as the other two granted hosts and far under `consent.MAX_REQUESTS_PER_MINUTE`. |
| **comply with robots.txt directives** | `overrides_robots` is **not** set on this grant. Whop's robots.txt (read 2026-09-18) is `Allow: /` with `Disallow: /api/` and `Disallow: /discover/search/*`, so those two stay refused by the guard even though the email is broader. The email says robots.txt applies; the grant says so too. |
| no private APIs or protected endpoints | `/api/` is disallowed by robots.txt and out of scope here. |
| used only for the purposes described in the request | campaign discovery for the operator's own clipping work, which is what was described. |

## What would end this

The authorisation is scoped to the use case as described. `consent.py` treats
consent as withdrawable and expiring; this reply carries no end date, so the
grant is open-ended, and the honest reading is that it lasts as long as the
described use does. **If CROS starts reading anything that is not a public
campaign listing - creator profiles, member counts, anything behind a login -
the reply says to ask again, and that is a new grant, not this one.**
