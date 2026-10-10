# Resume here

## A closed lid froze 188 campaigns behind one advisory lock - 2026-10-10

**Nothing is in flight that needs watching. The queue is moving again and the
fix is committed.** The sweeper is walking the 188 campaigns released last night
at ~9.6 minutes each.

### What happened overnight

The host slept three times, all `Button or Lid`, the last from 00:26 to 10:56.
At 22:08 it froze a gate walk four minutes into its lock, and **that one wedged
task held the entire queue for thirteen hours**:

- the containers froze with the host, so celery's 3600s soft limit **never
  elapsed in container time** - `inspect active` still listed the task at
  12h54m, `acknowledged: False`;
- its connection stayed open and idle holding `pg_try_advisory_lock`, because an
  advisory lock lives on its session and the session was alive;
- so every tick after the wake answered *another worker is already advancing
  this campaign*, `moved: 0`, `failed: 1`.

Five verdicts were written before the lid closed and none after 22:03:33.

⚠️ **This looked exactly like a slow pass.** `ETHICAL_REVIEW=188` with
`REVIEW_REQUIRED=5` is what "it is working through them" looks like; the tell
was the **worker container at 0.16% CPU**, and then one query:

```sql
select l.pid, a.client_addr, a.backend_start, now()-a.state_change as idle_for
from pg_locks l join pg_stat_activity a using (pid) where l.locktype='advisory';
```

An advisory lock whose session has been idle for hours is the whole diagnosis.
**Immediate recovery: `docker compose restart worker`** - the session goes, the
lock with it, and the next tick takes a fresh one. Verified at 11:07:05.

### The fix, and the number that makes it safe

`SET idle_session_timeout` on every connection, 80 minutes, so a session frozen
overnight is reaped on the first tick after a wake. **Committed and deployed**,
and those are two facts here: verified from inside both services on a real
connection from the app's own engine - `api` and `worker` each answer
`idle_session_timeout = 80min`, alongside the `statement_timeout = 30s` that was
already there. **The number is the point:**
`walk_lock` holds its session idle for the length of an entire walk, so anything
below the sweep task's 3900s hard limit would take the lock away from a campaign
still being walked. A unit test asserts that ordering against
`_SWEEP_HARD_LIMIT_SECONDS`.

⚠️ **It fixes the lock, not the slot.** The wedged task still occupies one of
two worker slots, and whether celery's limit kills it after a wake is **not
known** - the task was still listed one minute after the wake, and the restart
destroyed the evidence. Two sleeps mid-walk could in principle leave both slots
dead with no lock to point at. If the queue stops with `locks=0`, restart the
worker and record what `inspect active` said first.

### Measured: the queue is ~30 hours of *uptime*, not of wall clock

Five verdicts, gaps of 6:33, 9:49, 9:12, 12:49 - **~9.6 minutes a campaign**,
which is the ten-minute tick rather than the walk itself (the walk is ~7). So
188 campaigns is **~30 hours with the lid open**, and several days at the rate a
laptop is actually awake. `scripts/_keep_awake.ps1` cannot help: it suppresses
the idle path, and all three sleeps were `Button or Lid`.

⚠️ **And the gate is running on the CPU while the GPU sits idle.** Measured
today:

```
ollama/api/ps   llama3.1  size=5.58GB  vram=0.00GB  ctx=4096
nvidia-smi      GTX 1660 Ti  153 MiB / 6144 MiB used, 0% utilisation
host            1.00 GB free of 31.82
```

The model is 5.58 GB against 6 GB of VRAM, so with a KV cache it does not fit
whole and ollama fell back to CPU **entirely** rather than offloading part of
it. A partial offload (`options.num_gpu`, for which `ollama_num_ctx` is the
precedent in `config.py`) is the one lever that could turn 30 hours into a
handful. **Not measured, because measuring it reloads 5.5 GB and steals the
model from a queue that has just been unstuck** - see `cros-llm` on deciding
with numbers, and decide whether to pause the queue for it.

## The backlog is parsed for nothing, and the clause count that parks all of it was six times too big - 2026-10-09

**189 campaigns are walking the gates right now, and the sweeper is doing it.**
The operator decided this evening that a brief with unmapped clauses should walk
the gates and park *after* them rather than before - so `_finish_parse` no longer
parks, and `scripts/_release_pass_20261009.sh` released every campaign already
parked under the old rule into `ETHICAL_REVIEW`. 187 released, 0 refused, in
five minutes. The sweeper walks them from there, inside the stack, free, at
~10 minutes of local model each; it survives a host shell dying and a reboot
(⚠️ **but not a sleep taken mid-walk** - corrected 2026-10-10, see the section
above: the frozen task kept its advisory lock and blocked every tick for
thirteen hours),
which a foreground pass over 187 campaigns would not.

```bash
docker compose exec -T postgres psql -U cros -d cros -c   "select state, count(*) from campaigns group by state order by 2 desc;"
docker compose logs worker --since 30m | grep sweeper.tick | tail -3
```

**The new rule is confirmed on live data, not only in tests.** At 21:14:45 the
sweeper took `01a12239-fc45-7375-be45-f540f04f53ef` from `DISCOVERED` through
`DEDUPED` and `PARSED` to **`ETHICAL_REVIEW`**, carrying 3 unmapped clauses,
unattended. Under the old rule that campaign stopped at the parse. Watch for the
count going *up* while this happens: new campaigns enter the gate faster than a
ten-minute walk leaves it, so `ETHICAL_REVIEW=190` is progress, not a queue.

**What a walked campaign looks like, measured on the first one out.** At 21:35
`01a12239-fc45` came out of the gate with an authoritative verdict and parked
again. Its card went from four blockers including `ETHICS_NOT_ASKED` to four
*without* it:

```
SCORE 42/100   CONFIDENCE 65/100   RULE COVERAGE 0%   RECOMMENDATION REVIEW
OPERATOR_CONFIRMATION · EXTERNAL_RULES_UNREAD · UNKNOWN_MANDATORY_CONDITION · SPEC_INCOMPLETE
clearable_findings -> ('model_judgement',)
```

No ethics blocker replaced it: `ETHICS_OPEN` fires only on
`REVIEW_REQUIRED and findings_open`, and this deferral flagged no category. So
the trade the decision bought is exactly this - one blocker gone, the confidence
part for ethics earned, and **a release the operator can press**: the model
saying *I cannot rule this out from the brief alone* is a question only somebody
who looks at the material can close, and `clear_findings` offers it by name.

⚠️ **Do not identify these campaigns by their prefix.** `01a12239` is the prefix
of at least four of them - UUIDv7 keys are time-ordered and a single sweep's
campaigns share their leading hex - and three of those four moved within two
seconds of each other. Query on `state_changed_at`, print whole ids. The
re-parse log learned this on 2026-10-04 and it cost two minutes again tonight.

**How fast, from the knobs rather than from hope.** `CROS_SWEEPER_STALE_AFTER_MINUTES=15`,
so nothing released at 21:08 is eligible before 21:23 - a state distribution
that has not moved in the first quarter hour is the guard working, not a stall.
Then `CROS_SWEEPER_BATCH_SIZE=1` and `CROS_SWEEPER_INTERVAL_MINUTES=10`: **one
campaign per ten-minute tick**, which is roughly what the model sustains anyway
at ~10 minutes a walk, so raising the batch would buy little - ollama holds one
model at a time. **189 campaigns is therefore on the order of 32 hours**, in the
background, at no cost, and it resumes by itself after a reboot - **though not
after a sleep taken mid-walk, which is what happened that night.** The measured
rate is 9.6 minutes a campaign, so ~30 hours of *uptime*.

⚠️ **I released 187 where the decision covered 128, and the reason I wrote is
wrong for the other 59.** The pass selected *everything* at `REVIEW_REQUIRED`,
not everything parked by the parse, and its reason says "this campaign was
parked by the parse before any gate saw it" - untrue for the 61 that already had
an ethical review. Those transitions cannot be unwritten; `events` is
append-only by trigger, which is the point of it. **This note is the correction.**

What it cost is smaller than it first looked, and that is measured rather than
hoped: of those 61, **56 carried a verdict about text that no longer exists** -
their `ethical_reviews.content_hash` does not match the campaign's, because the
October refetch rewrote their briefs - so re-asking the gate is the right thing
for them and not waste. 5 match on hash and policy, so those hit the review
cache and cost nothing. The residue is 59 audit reasons that overstate why.

**The lesson is the one about release reasons, from the other end.** A reason is
the audit trail's only record of why a gate was re-run; a pass that writes the
same sentence 187 times has to be sure the sentence is true of all 187, and the
way to be sure is to select on the thing the sentence claims. The right query
here was "parked with no ethical review on file", not "parked".

**One campaign is parked mid-pipeline on purpose:**
`01a0dd0d-a8a5-7a5c-ab2c-150fdfa74e50` sits at `ETHICAL_REVIEW` with no
`ethical_reviews` row, because the walk measuring the gate was **killed by the
host for low memory** after 12 of its 17 categories. That is a state the machine
knows and can resume from; nothing is corrupted and nothing was written.
Everything else below ran to completion. The money problem in the section under this one is **gone, and not
by paying** - the pattern parser cleared the whole backlog on 2026-10-05 at
17:23, 84 campaigns in four minutes at no cost, which that section predates and
nothing recorded.

### Start here tomorrow

```bash
# Nothing is blocked on the operator's wallet. The stack is up and on HEAD.
docker compose ps
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8000/health

# What the engine says about the whole base, free, writes nothing:
docker compose exec -T api python scripts/score_dryrun.py --cards 0
```

### The decision engine runs over the whole base, and says REVIEW to all of it

196 campaigns scored at the stop, measured today:

```
score       min 25  median 50  max 79       confidence  min 30  median 53  max 93
APPROVE 0   REVIEW 193   REJECT 3           coverage    0% 145   100% 51
```

The total drifts upward while `beat` runs - it was 193 four hours earlier - so
compare distributions, not totals, across two runs of this script.

⚠️ **`APPROVE` is unreachable today and that is the operator's own rule
working.** `recommend()` returns `REVIEW` if *any* blocker stands, and
`SPEC_INCOMPLETE` fires on `unparsed_clauses > 0`, which is **195 of 196**
campaigns - every parser, not just the free one: `claude-opus-5` averages 3.9
unmapped clauses a brief and `llama3.1` 5.5. No campaign has ever been able to
reach `APPROVE`, and nothing is broken; the eight conditions were stated on
2026-10-03 and this is the first measurement of what they cost. **Whether a
brief with unmapped prose may ever be `APPROVE` is a decision only the operator
can take.**

### The clause count the card states was an artefact of how it was quoted

`unclaimed_quantity_spans` opened a 40-character window on every unclaimed
figure. A rate table prints one every dozen characters, adjacent windows
overlap, overlapping windows are not equal - so the dedupe never fired.
`01a0bbdc` listed **18 clauses for three facts**: a per-platform table, a budget
line and a title. And every quote was sliced at raw character offsets, which put
`ampaign TikTok Per 1K views $1.00 Min p` in front of the operator -
`Blocker.detail` is operator-facing text.

Neighbouring figures are now merged into one passage before anything is quoted,
and quotes are snapped to whole words. Measured over 204 briefs with
`scripts/_clause_census.py` before and after: **1129 clauses listed -> 472**,
worst brief 21 -> 7, and **the same 8 briefs read as fully read** - which is the
check that matters, because a fix that made one more brief look fully read would
have hidden a quantity rather than counted it better.

**And it does not over-collapse into one blob.** The worst brief, `01a0b9f6-48fa`,
went 21 -> **4**, and the four are four different things nobody read: a
creator-stats line, a status line, the rate table (declaring its 15 figures) and
a leaderboard. The distribution after is 2 and 3 clauses for 164 of 204 briefs,
which is the shape of "a listing page carries two or three unread passages".

⚠️ **Nothing is suppressed, and the 13 passages too long to quote say so.** A
capped quote ends `... (15 figures in this passage)` rather than a bare
ellipsis: the ellipsis says there is more *text*, and the count says there are
more *numbers*, which is the half a person has to go and look at.

On the rows, after the pass: pattern-parsed clauses **614 -> 236**, average
6.6 -> 2.5, worst 18 -> 7. That makes this parser's clause count **the lowest of
the six parser versions on file, where it had been the highest.** The figure
measured how it quoted, not how much it read.

### The pass, and why its list was narrow

`scripts/_run_reparse_20261009.sh` over `scripts/_reparse_pass_20261009.sh`,
frozen copy as always, both gitignored: **94 reparsed, 0 stalled, 0 failed, five
minutes, no cost.**

The list is `parser_version='rules-1.0'` **exactly**, not "behind the current
parser version": the wider list also holds the 94 specs a model produced, and
re-reading those with the pattern parser would replace a spec carrying prose,
rights and platforms with one that deliberately does not.

⚠️ **The parse cache would have handed the inflated list straight back.** It is
keyed on `(campaign, parser_version, content_hash)`, and the fix changes what
the parser produces for text that has not moved - so `rules-1.0` -> **`rules-1.1`**,
the same trap `SECTIONED_PARSER_VERSION` documents for the per-100k rate at
`s1.1`. Bump the version with the behaviour, or a pass reaches nothing on file.

**The pass changed exactly one thing, and that is checked rather than assumed.**
The `rules-1.0` rows are still on file at `is_current = false`, so the two specs
can be compared directly:

```sql
with old as (select campaign_id, rules_spec - 'unparsed_clauses' spec
             from campaign_rules where parser_version='rules-1.0'),
     new as (select campaign_id, rules_spec - 'unparsed_clauses' spec
             from campaign_rules where parser_version='rules-1.1')
select count(*) filter (where o.spec <> n.spec) from old o join new n using (campaign_id);
```

**94 pairs, 94 identical, 0 differing.** No rate, platform, currency or minimum
moved; only the clause list did. A deterministic parser makes that checkable,
and a version bump is the right moment to check it.

Two things the smoke run cost, both now closed in the launcher rather than in a
shell somebody has to remember:

- **`.env` holds `@postgres:5432`, which resolves only inside the stack.** All
  three smoke campaigns failed on the host at `failed to resolve host
  'postgres'`. The launcher derives the host URL itself, as `check.ps1` does.
  Trap 4 of `cros-check`, re-derived because the pass ran the CLI on the host.
- **`--reparse` prints no clause count, only `--show` does.** A count scraped
  from its output is always the default, so the log read `0 clause(s)` for all
  94 campaigns while the rows held 1, 2 and 2. The field is gone. **A log line
  that cannot be wrong about nothing is better than one that is confidently
  zero.**

### The stack was three days cold and its images were six minutes stale

Everything had exited on 2026-10-06. The images were built at 18:22 on the 5th
and `c8d9266`, which deletes the paid provider, landed at **18:28** - so the
running code was never HEAD. Rebuilt and verified from inside: `anthropic_llm`
absent as a *module* (asked by import, not `find_spec`), `LLM_PROVIDERS` is
`['ollama']` alone, `rules-1.1` live, board 200 in 0.63s over 51 cards.

### What is left, in the order the blockers rank

```
195  SPEC_INCOMPLETE            every brief; needs the operator's word, above
145  EXTERNAL_RULES_UNREAD      the consent model working - 121 are a label with no href
145  UNKNOWN_MANDATORY_CONDITION
127  ETHICS_NOT_ASKED           free, local, and ours to clear
 58  OPERATOR_CONFIRMATION
 37  CONDITION_UNSATISFIED
```

### One cause, two blockers, and the sweeper cannot help with either

`RulesSpec.requires_human_review()` is `bool(unparsed_clauses) or not
payout.is_quantified` - SPEC 5.3, deliberate and conservative. Every brief has
an unmapped clause, so **every campaign parks at `REVIEW_REQUIRED` straight out
of the parser and never reaches `PARSED -> ETHICAL_REVIEW`.** That is why 127
campaigns have no ethical review: not a gate that failed, a gate that was never
asked, because the parse stopped one step short of it.

And `pipeline.STEPS` has no entry for `REVIEW_REQUIRED` - correctly: a park
waits for a human. So **the sweeper will never work through those 127.** It
chews through anything mid-pipeline (measured today: it finished the ethical
gate on `01a0dd0d` at 20:38, four minutes after the host killed my walk at
category 12, unattended and free, verdict `REVIEW_REQUIRED` on
`ollama:llama3.1`), and it will not touch a parked campaign at all. Its batch is
2 an entity-kind per ten-minute tick, shared with assets.

So "clear `ETHICS_NOT_ASKED` on 127 campaigns" is **not** a question of letting
the machine run overnight. Each one needs a release that writes a reason into
the audit trail. The question underneath it is one decision:

> **Should a brief with unmapped clauses park *before* the gates, or walk them
> and park *after*?** Walking first costs ~10 minutes of free local model each
> and would answer the ethics question for all 127 with nobody claiming to have
> read anything. Parking first is what SPEC 5.3 says today.

⚠️ **The clause release exists in the gate path and the card cannot see it.**
`clear_findings` files `risk:unparsed_clauses` in `gate_clearances` - three
campaigns carry one, from August and September - and the risk gate honours it
through `_acknowledged_factors`. But `decisions.card_for` passes
`unparsed_clauses=len(spec.unparsed_clauses)` unconditionally and consults the
clearance table **not once** (`grep -c gate_clearance decisions.py` -> 0). So a
campaign whose clauses the operator has read and released still prints
`SPEC_INCOMPLETE` and *not approvable yet*, for ever, on the one surface the
operator uses. Whether a released clause should clear that blocker is a decision
about when CROS is allowed to say `APPROVE`, so it is **not** taken here.

`ETHICS_NOT_ASKED` is the biggest blocker that is **ours to clear** - no credit,
no permission, just the machine's own time. Measured today on one campaign,
inside the stack, on `llama3.1`:

```
12 calls, 406s of model time, mean 33.9s (min 27.9, max 44.8), cost 0
```

**17 categories in `ethical_policy.yaml` 3.0, so ~10 minutes for the ethical
gate alone**, before legal, risk, eligibility and scoring. The note's old
"~25 min a walk" stands; 127 campaigns is tens of hours, not an afternoon.

⚠️ **The walk was killed by the host, not by the code: 1.96 GB free of 32 GB,
with ollama holding llama3.1 and Docker holding the stack.** Check free memory
before starting a long walk - this is a fourth way a pass dies, beside the three
sleeps `cros-reparse` records, and it leaves no `Exited (137)` on the stack to
point at it.

**The gate writes its verdict once, at the end.** Killed at category 12 of 17,
it left zero `ethical_reviews` rows - the same property the provider outage
showed an hour earlier, from the other direction. A partial gate is not a
partial verdict.

⚠️ **A gate walk cannot be driven from the host CLI with this `.env`, and it
fails as eight warnings rather than one error.** `CROS_OLLAMA_BASE_URL` is
`http://host.docker.internal:11434`, which answers 200 from inside a container
and **does not resolve from the host at all** - measured both ways today. The
first walk released the campaign to `ETHICAL_REVIEW` and then failed
`minors_sexualisation`, `adult_content`, `illegal_drugs`, `hate_and_harassment`,
`fraud_and_intrusion`, `platform_circumvention`... each with
`PROVIDER_UNAVAILABLE`, 21 seconds apart, and it held a `pg_try_advisory_lock`
the whole time, so a second walk started inside the stack answered *another
worker is already advancing this campaign*. **Run the walk inside the stack**:

```bash
docker compose exec -T api python -c "
import uuid
from cros.infrastructure.providers.wiring import configure_providers_from_settings
from cros.infrastructure.workers import pipeline
configure_providers_from_settings()
print(pipeline.advance(uuid.UUID('<id>')).summary())"
```

The one good thing in that failure: **no `ethical_reviews` row was written** -
checked, zero for that campaign. The outage left no verdict on file, which is
the port contract holding. A failure is never an approval.

⚠️ **And the release reason is the audit trail's only record of a human having
read something.** The reason written today says in it that nothing was claimed
about the three unmapped clauses, because no person has read them. A campaign
released with a reason that says otherwise is a lie in the one place there is no
second copy of.

⚠️ **`rerun_gates` writes a reason into the audit trail, and the reason is the
record of a human having read something.** The walk started today says in it
that nothing was claimed about the three unmapped clauses, because no person has
read them. Do not release a campaign with a reason that says otherwise.

### Gate

`.\scripts\check.ps1`: **3406 passed, 1 skipped**, ruff, format and mypy clean.
Three regression tests cover the clause list - one passage is one clause, a
quote is whole words, a capped quote declares its figures.


## The credit ran out at 47 of 133, and the parser that needs no credit is built and measured - 2026-10-05

> ⚠️ **Superseded on 2026-10-09, and the money never arrived.** The free
> pattern parser cleared these 85 on 2026-10-05 at 17:23 - 84 campaigns, four
> minutes, no cost - and `c8d9266` deleted the paid provider an hour later. The
> top-up command below cannot work and must not be run: there is no
> `anthropic` adapter to call. Kept for the measurements in it.

**Nothing is in flight. One thing is blocked on the operator and it is money:
the Anthropic account is out of credit.** Everything else below ran to
completion.

### Start here tomorrow

```bash
# 1. After topping up at console.anthropic.com - 85 campaigns, ~$3.80, ~15 min
export CROS_DATABASE_URL="postgresql+psycopg://cros:<pw>@127.0.0.1:5432/cros"
export REPARSE_LOG=reparse_rewritten_20261006.log
bash scripts/_reparse_rewritten_briefs_20261004.sh

# 2. Or, with no credit at all: the deterministic parser, measured below.
#    One line in .env - CROS_LLM_PARSE_STRATEGY=rules - then recreate.
#    No rebuild: docker-compose.yml reads env_file.
docker compose up -d --no-deps --force-recreate api worker beat
```

### The pass stopped itself, correctly

`reparse: 47 reparsed, 85 stalled, 0 failed`. The 85 are **refusals, not
failures**: `PROVIDER_CREDIT_EXHAUSTED`, `campaign stays at DEDUPED; no rules row
written`. Nothing was corrupted and the backlog is exactly where it was.

Measured today: **48 calls, $2.1573, so $0.0449 a brief** - yesterday's $0.0509
estimate held. Ledger total $5.2473.

⚠️ **A "STALLED" line in that log can be an empty wallet.** The script logs the
output tail only when `rc != 0`, and a refused provider exits 0, so 85 identical
4-second stalls printed nothing about why. The first stall is at 11:27:12 and
`read_rulesets.py` started at 11:26:58, which made concurrency look like the
cause for ten minutes. **Reproduce one campaign by hand before believing a
correlation** - the answer was in the walk's own output all along.

### The documents are read

`read_rulesets.py --all`, no model cost: **38 FETCHED, 23 TOO_THIN, 18
NEEDS_A_PERSON, 3 NEEDS_AN_ACCOUNT, 1 FAILED** of 83. Rows carrying text went
89 -> 127, **408,000 characters**. All 18 `NEEDS_A_PERSON` are
`drive.google.com` - folders, not documents. RULE COVERAGE has not moved and
that is still correct: `FETCHED` is outside `COVERING_STATES`.

⚠️ **The script said 83 documents where this note promised 57.** Not chased. Its
selection is wider than "REFERENCED with a URL".

### Our own parser, with no model behind it

`cros.campaign.parsing.rule_parser` over `grammar.py`, selectable as
`CROS_LLM_PARSE_STRATEGY=rules`, and **`auto` never resolves to it** - a parser
that reads half a brief by design is chosen, not fallen into.

Measured by `scripts/measure_rule_parser.py`, **held out by source**, because 100
of the 191 briefs are contentrewards and share a layout, so a random split
measures memorisation rather than reading:

| field | vs `claude-opus-5` (n=55) | vs `llama3.1` (n=129) | coverage, held-out clipping.net |
|---|---|---|---|
| `payout.rate` | **48/49** | 78/110 | 80/85 |
| `rate_basis_views` | **47/47** | 22/23 | 80/85 |
| `currency` | **55/55** | 125/129 | 85/85 |
| `minimum_views` | **50/50** | 33/33 | 83/85 |
| `allowed_platforms` | 3/4 | 82/100 | 7/85 |
| `platform_rates` | - | 48/70 | 0/85 |

⚠️ **The one rate disagreement with opus is deliberate, not an error.** On
`01a0d976` the bounties are `$190/100k` and `$180/100k`; opus took 1.9, the
headline, and this parser takes 1.8, the lowest. `PayoutTerms._rate_from_platforms`
states that rule in its own docstring - *"the lowest of them, deliberately"* -
because a campaign that clears break-even at its worst rate clears it everywhere.
Do not "fix" it towards the model.

**Where the disagreements with `llama3.1` were adjudicated by hand, the local
model was the wrong one**: for a single shape, `earn up to $X per 100k`, it
answered `40`, `0.025` and `0.0125` across three briefs - not even consistent
with itself about the basis.

⚠️ **The first "1/4 agreement on platforms" was my own measurement bug.**
`PublicationRules.allowed_platforms` is the one platform field the schema does
*not* canonicalise - only `PlatformRate.platform` has a validator - so the
reference stores `YouTube Shorts` where this parser stores `youtube`, and the
harness was comparing raw strings. Canonicalising both sides took it from 1/4 to
3/4 without touching the parser. **Check the yardstick before changing the
thing being measured.**

⚠️ **`allowed_platforms` is unreliable on a full-page scrape and no pattern fixes
it.** One clipping.net campaign carries 25 platform occurrences and **every one
is site chrome**: a menu reading `TikTok Guide YouTube Shorts Guide` and
marketing copy reading `...to TikTok, YouTube Shorts, Instagram Reels, and X`.
The reference model read the same chrome and returned three platforms for a
campaign that grants none. **The fix is upstream** - scope the scrape to the
campaign's own region of the page. Worth 80/93 where a rate table anchors it,
roughly a coin-flip where only prose does.

Two things were tried and one was kept:

- **Rejected, because it measured worse.** Requiring a platform to sit within 80
  characters of a rate or behind an explicit `Platforms:` label dropped
  contentrewards from 80/93 to 78/93 and left clipping.net at 1/6. Removed rather
  than kept as plausible-looking code.
- **Kept, because it measured better.** Excluding occurrences inside a URL,
  labelling one (`Facebook:https://...`), or followed by a navigation word
  (`X/Twitter Guide`), *and* giving both readers one shared definition of where a
  platform is named. The rate table had its own copy and priced `twitter` from a
  menu on a campaign whose platform list did not contain it - **a spec that
  grants no platform and prices one**, incoherent in a way no single field shows.
  contentrewards `platform_rates` went 45/69 -> 48/69 and clipping.net's four
  chrome-derived rates went to zero.

⚠️ **The short alias defeats a one-pass exclusion.** `YouTube Shorts Guide` is
skipped as chrome, and then the bare `youtube` pattern matches the same words,
sees `Shorts` after it and lets the platform back in. Chrome spans are collected
in a first pass and any overlapping occurrence is excluded in the second,
whatever pattern found it.

**Two defects the measurement found that no test and no error would have.** Both
are cases where the parser *answered* instead of failing:

- Matching rates per platform segment put `up to` on the far side of the segment
  boundary, so **80 of 85 clipping.net ceilings were read as rates.** Spans are
  now matched on the whole text and partitioned afterwards, because a span's
  meaning depends on the text to its left.
- A capped rate is **not** `per_creator_cap` - that field is total earnings, and
  a ceiling on the rate is a quantity the schema has no box for. Filling it
  anyway agreed with the reference on 2 of 11 briefs. Now left unclaimed, which
  took clipping.net from 191 unread quantities to 299. **A number in the wrong
  field is worse than a number flagged as unread.**

What it deliberately cannot do: the ethical gate, prose clauses, rights grants,
modification policy. Those are judgements and still need a model.

### Why training one from scratch is not on the table

408,000 characters of documents and 191 briefs, against the ~10^12 tokens a
language model needs - seven orders of magnitude - on a **GTX 1660 Ti, 6 GB,
TU116, with no tensor cores**. Written down so it is not re-proposed.

### The stack was broken this morning and is not now

`api` was in a restart loop from the moment the machine woke: its image predated
migration `c7e2b85d13a9_ruleset_fetched_text`, which the database already
carried, so alembic could not locate the revision and the entrypoint died in a
loop. **The dashboard was down and nothing announced it.**

`api`, `worker` and `beat` are all rebuilt and **verified from inside** -
`fetched_text` present, `rules-1.0` importable. `worker` and `beat` had been
running the 15:29 image, four commits behind, the scoring engine among them.

⚠️ **I rebuilt `api` before writing the parser, so it shipped without it**, from
a clean build log. `docker compose exec` caught it; a build log never would.

### Two Windows traps that produced a plausible, broken file

The snapshot is `cros-before-readrulesets-20261005T112556Z.dump`, 3,732,333
bytes, **27 tables**, SHA-256 identical inside the container and out. The *first*
attempt was 3.7 MB of garbage - `pg_restore: did not find magic string in file
header`:

- **`docker compose exec` injects CR into a binary stream on Windows.** Dump
  *inside* the container, then `docker compose cp` it out. Same cause as the
  carriage-return strip already in the re-parse script.
- **`docker compose cp` suffers MSYS path conversion.** A container path becomes
  a Windows temp path, and a `/c/Users/...` destination gains a literal `c`
  directory. Needs `MSYS_NO_PATHCONV=1` *and* a destination written `C:/...`.

Which is exactly what "verified by `pg_restore -l`, not by the file existing"
exists to catch.

### State at the stop

```
campaigns   REVIEW_REQUIRED 89   DEDUPED 85   DISCOVERED 6   ABANDONED 4
            RECOMMENDED 3   REJECTED_ETHICAL 3   ACTIVE 1
rulesets    FETCHED 127   REFERENCED 131   UNSUPPORTED 44   UNREACHABLE 33
documents   408,000 characters of rules text on the rows
approvable  0
spend       $5.2473 total, $2.1573 of it today
```

Gate: **3440 passed, 1 skipped**, via `.\scripts\check.ps1`, which is the
documented path and the one that prints the summary line. Running `pytest` by
hand re-derived three of the four traps `cros-check` already documents: an unset
`CROS_TEST_DATABASE_URL` turned 493 integration tests into silent skips at exit
0, and a piped `pytest` reported `grep`'s exit status instead of its own. **Load
the skill before the command.**

⚠️ **The suite refuses a test URL pointing at the live `cros` database** and
exits 4. That is a guard working, not a failure.


## The model stopped being the constraint, and 133 campaigns are waiting on a forty-minute pass - 2026-10-04, late

**Stopped on the operator's word with the pass written, tested on three
campaigns and not run. Start tomorrow by running it.** Nothing is in flight; no
background task is alive.

### Start here tomorrow

```bash
export CROS_DATABASE_URL="postgresql+psycopg://cros:<pw>@127.0.0.1:5432/cros"
export REPARSE_LOG=reparse_rewritten_20261005.log
bash scripts/_reparse_rewritten_briefs_20261004.sh        # all 133, ~40 min, ~$7
```

Resumable: kill it and run it again. A campaign that reaches `REVIEW_REQUIRED`
drops out of its list by itself. Tested on 3; `DEDUPED` went 136 -> 133.

Then `scripts/read_rulesets.py --all` to finish the document reads: **57
anchored rows left**, paced at 4/min/host, so ~15 minutes and no model cost. The
other 121 REFERENCED rows are a label with no href and no reader can help them.

### The provider is hosted now, and I did not switch it

`.env` reads `CROS_LLM_PROVIDER=anthropic` with no `CROS_LLM_MODEL`, so
`config.py`'s default `claude-opus-5` applies. **It said `ollama` when this
session first looked and `anthropic` an hour later**, one line, no duplicate, and
nothing this session ran edits `.env`. Most likely the operator flipped it after
the provider analysis. Recorded as unexplained rather than claimed.

⚠️ **What was actually wrong was that the containers still held `ollama`** - the
"committed is not running" rule, in its env-var form. All 17 sweeper parses
before 22:07 were local. `api`, `worker` and `beat` were recreated and verified
from inside: `docker compose exec -T worker printenv CROS_LLM_PROVIDER` answers
`anthropic`, and the walk logs `providers.llm_configured model=claude-opus-5`.

⚠️ **`.env` is gitignored, so none of that is in a commit.** A clone does not
get it. If the provider matters tomorrow, check the container, not the file.

⚠️ **The `cros-llm` skill says a provider change needs a rebuild. It does not.**
`docker-compose.yml` has `env_file: [.env]`, so `docker compose up -d --no-deps
--force-recreate api worker beat` is enough and takes seconds. A rebuild is for
code.

### Measured, hosted against local

| | local `llama3.1` | hosted `claude-opus-5` |
|---|---|---|
| one brief | ~465s median | **8.5s** |
| one full walk, end to end | - | **18s** (3.5s of it process wiring) |
| cost per brief | 0 | **$0.0509** measured |

The dry run estimated $0.0305; the real figure is two thirds higher, because the
estimate counts output tokens from the spec on file rather than from what the
model writes. An order of magnitude, as it says of itself - not a quote.

So the whole remaining backlog is **about $7 for the 133 re-parses** and well
under $20 including the ethical gates and the document parses, against ~80 hours
of local model time and three passes already killed by machine sleep.

### Three defects found by running, not by reading

**`ab_parse.py` read the key from the process environment.** Line 100 was
`os.environ.get("CROS_ANTHROPIC_API_KEY")`, and on this machine the key lives in
`.env`, which pydantic settings reads. So the script whose entire job is to
decide whether to switch provider **refused to measure the hosted side on a
correctly configured machine and told the operator to set a key that had been set
for six weeks.** Now reads `settings.anthropic_api_key`. Same family as piping
pytest through `tail`: the check did not fail, it lied.

**`reparse_backlog.sh` cannot see this backlog.** Its list is "campaigns behind
the current parser version" and it answers `0 campaigns behind` against 133 that
need re-parsing. Nothing is behind - the parser version did not move. What moved
is `raw_brief`, which the refetch passes rewrote under the spec.
`_reparse_rewritten_briefs_20261004.sh` keys on state (`DEDUPED`) instead.

**`read_rulesets.py --all` held one transaction across the whole pass.** 170
paced requests, forty-five minutes, one commit at the end - so a machine sleep
would have discarded every document already paid for, and nothing was visible in
the table while it ran. This machine slept four times on the 4th. Now one
transaction per document, printed as it goes.

⚠️ **And a log that could not tell two campaigns apart.** `reparse_backlog.sh`
abbreviates ids to eight characters; the keys are UUIDv7, so campaigns found in
one sweep share their leading hex - `01a0d976` prefixes **25** of them. A
three-campaign test printed the same label three times and looked exactly like a
loop re-processing one row. The new pass prints the whole id.

### Two corrections to what the earlier sections of this note claim

- **A re-parse does not ask the ethical gate.** The walk goes `DEDUPED ->
  REVIEW_REQUIRED` and stops; `ETHICS_NOT_ASKED` is still 117 and is a different
  path. An earlier claim that one pass clears two blockers was wrong.
- **The hosted switch does not break platform matching, and that was worth
  checking.** `claude-opus-5` writes `TikTok` where `llama3.1` wrote `tiktok`,
  and `PublicationRules.allowed_platforms` is **not** canonicalised - only
  `PlatformRate.platform` has a validator. But eligibility compares through
  `platforms.permits_platform`, which matches `TikTok` to `tiktok` and
  `YouTube Shorts` to `youtube`. Verified directly.

⚠️ **The latent gap that check exposed.** On one campaign the hosted model
extracted **no** platforms where the local one extracted three, and an empty
`allowed_platforms` means *no restriction* - every platform allowed. Nothing
publishes automatically only because `requires_human_review()` parks anything
with an unparsed clause, and both campaigns had four to six. **That safety is a
side effect of being parked for another reason**, not a check on platforms. A
brief that ever parsed with zero clauses and no platforms would be automatically
publishable anywhere.

### What the hosted model is better at, on two real briefs

`payout.currency`: local said `USD`, hosted said `USDT`, and the brief says
*Payment usdt*. The hosted side also parks more clauses (4 vs 2) and raises
`parser_warnings` the local side did not - *"'Max payout $100.00' ..."*, *"'38
CPM' appears in t..."* - which is a model declaring what it is unsure of rather
than filling a field. That is the direction this project wants.

### State at the stop

```
campaigns   DEDUPED 133   REVIEW_REQUIRED 41   DISCOVERED 6
            ABANDONED 4   REJECTED_ETHICAL 3   RECOMMENDED 3   ACTIVE 1
rulesets    320 rows: REFERENCED 178   FETCHED 89   UNSUPPORTED 27   UNREACHABLE 26
            of the 178 REFERENCED: 57 have a URL, 121 are a label only
documents   89 fetched, 275,311 characters of real rules text on the rows
approvable  0
spend       $3.09 total, of which ~$0.19 is today's hosted calls
```

**89 documents are in the database and RULE COVERAGE has not moved, which is
correct.** `FETCHED` is outside `COVERING_STATES` by design: having the bytes is
not having read them. Coverage goes to 100 for a campaign only when something
turns that text into a `RulesSpec` and the row reaches `PARSED` - one model call
per document, and the third pass still owed.

The text is real. Sampled: *"NO BOTTING"*, *"KAMPAGNENBEDINGUNGEN / Deutscher
Markt"* with account requirements, *"Watermark with @johnmalek"*, *"Audience: US
Only, Males 18-35"* - country, demographic and account conditions that no brief
on file states.

Gate: **3422 passed, 1 skipped**, exit 0; `mypy src scripts` clean on 267 files;
ruff and ruff format clean on 427. Ten commits unpushed; nothing has been pushed
this session.


## 194 documents are named, nothing may read one, and that is a consent question rather than a bug - 2026-10-04, night

**Thirty-fifth session, third stretch. contentrewards was re-read as well, the
ruleset table is populated, `worker` and `beat` are running and the sweeper is
chewing the backlog. Step 3 is blocked on a decision only the operator can take,
and it is written out below.**

### The second re-read

`pg_dump` first again, verified by `pg_restore -l` rather than by existing:
`cros-before-refetch-contentrewards-20261004T160515Z.dump`, 27 tables.

```
88 parked campaign(s) with a page:
  refetched 83    too_thin 1    unchanged 4
  removed 20131 characters      captured 132 reference material link(s)
```

**`too_thin` is a guard working**, not a failure: `site.brief_trim_refused` fired
twice and the pass declined to replace a brief with something suspiciously short.

Not step 2 as the note had written it - that named clipping.net - but the same
operation on the same grant shape, taken because all 94 contentrewards pages are
under `/discover`, which is exactly what its grant scopes, and because doing it
*after* a re-parse would have re-parked every campaign and wasted the pass.

### What the two passes bought

| | before both | after both |
|---|---|---|
| rulesets detected | 141 | **317** |
| with a URL a fetcher could try | 76 | **194** |
| label only, a person must find it | 116 | 121 |
| campaigns with a fetchable document | ~60 | **117** |

Hosts: `docs.google.com` 131, `drive.google.com` 47, `www.dropbox.com` 9, five
`notion.site`/`notion.so`, `next.frame.io` 1.

### Rule 2 fired on live data, and it mattered

The sync after the second pass: **123 inserted, 194 refreshed - of 197 stored.**
Three rows the detector no longer finds, kept, `last_seen_at` frozen at 15:57
while every other row moved to 17:50.

One of the two campaigns involved (`01a0b9f6`) had its reference block change
from Google Docs + Google Drive to Notion. **Without rule 2 its Doc and its
Drive would have left the record silently and its RULE COVERAGE would have gone
to 100 on the strength of a scrape.** This is the exact failure the rule was
written for and it took four days of page drift to produce.

⚠️ **The consequence to own: a stale mandatory row blocks for ever.** The store
has no delete, by design, and there is no way for a person to retire a reference
they have established is gone. Those two campaigns can never reach coverage 100
until something lets a human say "that document no longer exists". That is a gap,
not a bug, and it belongs on the same surface as the one below.

### The stack is running again, and the sweeper's real rate is measured

`worker` and `beat` rebuilt - `models.py` had gained `CampaignExternalRuleset` -
and **verified from inside the image** (25 models, the table, all three new
modules), not from the build log. ollama answers from inside a container on
`host.docker.internal`.

They were built **but not started** until the refetch finished: a sweeper running
during the pass would have spent 4-10 minutes parsing a brief that was about to
be rewritten.

First tick, measured: `swept 2, moved 1, failed 0, skipped 5`, the campaign kind
`swept 1, moved 1`, whole tick 185s. So a parse here is **~3 minutes**, faster
than the 4-10 the `cros-reparse` skill quotes.

⚠️ **The previous section called the sweeper "the cheaper alternative" to a
dedicated pass. That was wrong.** `CROS_SWEEPER_BATCH_SIZE=1` with
`CROS_SWEEPER_INTERVAL_MINUTES=10` is **one campaign every ten minutes** - so 158
at `DEDUPED` is **26 hours of pickup**, slower than the dedicated pass, and the
sweeper's pacing rather than the model is what binds. Raising the batch is the
only thing that makes the model the constraint; it is the operator's tuning and
has been left alone. The sweeper is chewing: 159 -> 158 within the first tick.

**The re-parse is not on step 3's critical path.** The reader works off
`campaign_external_rulesets`, which is populated. The specs improving is worth
having and blocks nothing.

### The decision step 3 cannot start without

**Nine hosts are named by the 194 fetchable rulesets. There is a live grant for
none of them.** `fetch_grants` holds `clipping.net`, `contentrewards.com`,
`whop.com` - the three platforms - and `GuardedReader` fetches only what a live
grant for the host covers. So **the external-document reader cannot read one
single document today**, and that is the consent model doing its job rather than
failing.

**And `fetch_grants` is the wrong shape for this, which is the real finding.**
That table records *what somebody at a platform agreed to in writing* and exists
to be evidence in a dispute. Writing a row for `docs.google.com` would be
recording a grant nobody at Google gave, which would make the table a lie and
destroy the only thing it is for. The project's own rule says it plainly:
*permission to read a clipping site is not permission to read somebody's Drive.*

But reading these documents is **a different act from crawling a site.** The
brief says *Reference materials: Google Docs <link>*, and that link is the
campaign's own instruction to go and read it. The mandate comes from the
advertiser, not from the host.

So the three ways forward, and the first is the recommendation:

1. **A per-URL mandate, not a per-host grant.** The
   `campaign_external_rulesets` row *is* the authority: the brief named this
   exact URL as governing. A reader that fetches only URLs already present in
   that table - no crawling, no link-following, no discovery - is doing what the
   campaign asked and nothing else. This needs a new, small mechanism beside
   `may_fetch`, and it must never widen into a host allowlist.

   ✅ **Built, `8c90791`, and it reads nothing.**
   `campaign/external_rules/mandate.py` answers *were we told to* -
   `may_read(url, mandates)` against an index keyed on **scheme + host + path +
   query**, fragment dropped, matched exactly. Six verdicts, because the reasons
   are fixed by different people: `NOT_MANDATED` (a redirect target, a link
   harvested from inside a document, a typo), `NOT_MANDATORY`,
   `NOT_A_DOCUMENT` (a chat - a person's errand, and a retry cannot help),
   `ALREADY_READ`, `UNFETCHABLE`. An `UNREACHABLE` row stays `ALLOWED`, because a
   403 yesterday is not an instruction to stop. 15 tests, the heaviest being that
   a **sibling URL on a mandated host is refused** - proven against the live
   table, not a fixture: `https://docs.google.com/this-was-never-named` reads
   `NOT_MANDATED`.

   ⚠️ **Dropping the query would have been the quiet widening.** Plenty of hosts
   carry the document id there, so `?id=A` and `?id=B` would have become one key.
   The path is not case-folded either - a Google document id is case-sensitive.
   There is no prefix mode and no host mode, and neither is to be added: a second
   document on the same host needs its own row, which is what the detector
   produces anyway.

   ⚠️ **Whether `robots.txt` applies to a document handed over in a brief is
   deliberately unanswered.** The argument that an exclusion file addresses
   discovery and this was not discovered may well be right, and it is still not a
   call to make silently. A reader must take it explicitly and record which way it
   went, exactly as `FetchGrant.overrides_robots` is recorded rather than
   inferred.

   `scripts/ruleset_mandates.py` reports the decision over the real table and is
   **incapable of fetching**: it imports no HTTP client, no `PageReader`, no
   `GuardedReader`, so no flag turns it into one - the posture this file already
   sets for the publisher spike. Live: 320 rows, 193 distinct mandated URLs, all
   194 anchored rows `ALLOWED`, 126 with a label and no href.

   **The read is still unauthorised.** What is missing is a sentence from the
   operator, not a flag. When it comes, the reader fetches a mandated URL, parses
   it, and calls `external_ruleset_store.record_state(..., PARSED, spec_delta=...)`
   - the door is already there and already tested.
2. **Stretch `fetch_grants` to cover Google.** Cheapest to write and it makes the
   evidence table dishonest. Named here to be refused on purpose.
3. **A person reads them.** Already possible - `record_state` is the door - but
   there is no dashboard surface for *"I read this document, here is what it
   says"*, which the standing instruction says is where it belongs. This also
   fixes the stale-row gap above.

1 and 3 are complementary: 1 handles the 194 with an anchor, 3 handles the 121
with only a label and the rows whose documents have gone.

### Where things stand

```
DEDUPED 158   REVIEW_REQUIRED 16   ABANDONED 4   REJECTED_ETHICAL 3
RECOMMENDED 3   ACTIVE 1
coverage 0% on 134      100% on 51
317 ruleset rows, 320 in the table, spec_delta NULL on all of them
```

Nothing has been read. Nothing is approvable. Both are correct.

Six commits are unpushed; nothing has been pushed this session.


## clipping.net has been re-read, 133 campaigns now invoke a corpus nobody has read, and 76 are waiting on a re-parse - 2026-10-04, evening

**Thirty-fifth session continued. Step 2 of the order ran: `refetch_brief
--write` over the 83 parked clipping.net campaigns. Nothing was committed to the
codebase this round - this is a data change, and the note is the record of it.**

### What ran, and what it cost

`pg_dump` first, as the step demanded:
`OneDrive/cros-backups/daily/cros-before-refetch-clippingnet-20261004T154042Z.dump`,
3.5 MB. **Verified by `pg_restore -l`**, not by the file existing - 27 tables of
data, `campaigns`, `campaign_rules`, `ethical_reviews` and
`campaign_external_rulesets` all present.

The grant was read before anything touched the network: `clipping.net`, 6
requests/minute, no expiry, not revoked, scope `/c/`, `/campaigns`,
`/sitemap.xml`.

```
83 parked campaign(s) with a page:
  refetched   76      unchanged   3      unreadable  4
  removed 100928 characters      captured 56 reference material link(s)
```

The 2026-09-30 dry run predicted 77 / 102,214 / 59. Four days of page drift
accounts for the difference, and the **4 `unreadable` are pages that have gone**
(`page_reader.absent`) - campaigns whose source no longer exists, which is a
finding rather than an error.

⚠️ **The full dry pass was deliberately skipped.** It would have been 83 more
requests to a platform that gave written consent, to re-confirm a measurement
already on file and just confirmed on a 2-row sample. The write pass reports the
same counters.

### `refetch_brief` is a state transition, and that is the part to know

It moves the campaign `REVIEW_REQUIRED -> DEDUPED`. **Not a queue** - nothing is
piling up in Redis. But:

- **76 campaigns have left the board's "waiting" bucket.** The live board is now
  **76 `DEDUPED`**, 98 `REVIEW_REQUIRED`, 4 `ABANDONED`, 3 `REJECTED_ETHICAL`, 3
  `RECOMMENDED`, 1 `ACTIVE`.
- **Their spec was derived from the old brief.** The detector reads `raw_brief`
  and `extra.materials` directly and improved immediately; the *spec* has not,
  and will not until something re-parses them. `SPEC_INCOMPLETE` is still 179.
- **Nothing will re-parse them**: `worker` and `beat` are not running, so the
  sweeper is not running either.

### The board is honestly worse now, and that is the correct direction

| | before | after |
|---|---|---|
| campaigns invoking a ruleset | 93 | **133** |
| rulesets detected | 141 | **197** |
| RULE COVERAGE 0% | 93 | **133** |
| RULE COVERAGE 100% | 92 | **52** |
| `EXTERNAL_RULES_UNREAD` | 93 | **133** |
| SCORE median / min | 49 / 26 | 48 / 24 |

`141 + 56 = 197` exactly - the arithmetic closes against the captured links.

**clipping.net never matched the "Reference materials" heading (0 of 85), so its
only possible evidence of a corpus is a captured link.** Capturing 56 of them
therefore *reveals* 40 more campaigns governed by documents nobody has read. It
clears nothing. A step that makes the dashboard look worse by finding out what we
did not know is working.

### The table is populated, and the idempotence rule is proven in production

`scripts/sync_external_rulesets.py --write`: **197 inserted**. A second pass:
**0 inserted, 197 refreshed** - rule 1 holding on real data, not only in a test.
197 rows, 197 distinct `(campaign_id, source_id)`, `spec_delta` NULL on all 197
because nothing has read anything.

Provenance: 114 `reference_materials_block`, **76 `materials_link`**, 7
`reference_materials_block_unrecognised`.

⚠️ **The 8 `UNKNOWN` rulesets did not shrink**, against the prediction written
into the previous section of this note. They are contentrewards block-text rows,
not clipping.net ones, so this pass could not have touched them. The prediction
was wrong about which site owned them.

### What step 3 actually has to work with

```
has a URL - a fetcher can try        66 DOC   10 FOLDER        = 76
label only - a person must find it   75 DOC   33 FOLDER   8 UNKNOWN = 116
hosts:  docs.google.com 63    drive.google.com 10    www.dropbox.com 3
```

**76 rulesets are fetchable today.** The other 116 are contentrewards briefs
where the *label* was read out of the text and the `href` was never captured -
the same defect this pass just fixed for clipping.net.

**And the same fix is permitted there**: all 94 contentrewards campaigns are
under `/discover`, which is exactly what its grant scopes, and only 15 of 94 have
materials captured. That is not step 2, which named clipping.net; it is a
proposal, and it is below.

### Two decisions waiting, and they are coupled

1. **The re-parse pass for the 76 at `DEDUPED`.** `CROS_LLM_PROVIDER=ollama`, and
   `cros-reparse` measures 4-10 minutes each against a contended ollama - so
   **6-14 hours**, with the documented trap that machine sleep has killed three
   passes. Not started. The cheaper alternative is to bring `worker` and `beat`
   up and let the sweeper take them ten minutes at a time.
2. **Whether to refetch contentrewards' 94 as well.** It would convert most of
   the 116 label-only references into fetchable URLs, which is precisely what
   step 3 needs - and it would move ~88 more campaigns to `DEDUPED`, leaving
   ~164 of 185 there.

They are coupled because **doing contentrewards first means one re-parse pass
covers everything** instead of two. Re-parsing now and refetching after would
re-park every campaign a second time and waste the pass.

⚠️ `worker` and `beat` have not been rebuilt since `models.py` gained
`CampaignExternalRuleset`. Rebuild them before either option.

### Unchanged

The score layer, the card and the table are as the previous section describes -
3375 passed, `api` deployed and verified against the served page. 80 campaigns
still sit above `break_even_views_ceiling: 50000`; the ethical gate is still 18
local model calls against 1 hosted; the montage page's own list is still owed.


## The three numbers are on the card, and a read document now has somewhere to be remembered - 2026-10-04, later

**Thirty-fifth session, one item: step 1 of the order the last session settled -
persist `ExternalRuleset`, and put SCORE / CONFIDENCE / RULE COVERAGE on the
board card. Both done, deployed, and read back off the served page. Two commits,
`1458e14` and `51c4951`.**

### What exists now

| file | what it is |
|---|---|
| `migrations/.../a1d7f36b8e04` | `campaign_external_rulesets`, the 25th table |
| `infrastructure/postgres/models.py` | `CampaignExternalRuleset` |
| `infrastructure/postgres/external_rulesets.py` | the store - `sync`, `overlay`, `unread`, `record_state` |
| `campaign/external_rules/merge.py` | the pure fold, 10 tests |
| `infrastructure/postgres/decisions.py` | **the one assembly** of a `ScoreCard` from the database |
| `api/board.py` | `_decision_cell`, `_decision_json`, the CSS |
| `scripts/sync_external_rulesets.py` | dry by default, `--write`, `--unread` |

**The division of labour is the design, and it is the opposite of a cache.** The
detector re-derives every `REFERENCED` row from the brief on every read, for
free - so the table stores nothing it could recompute. What it stores is the one
thing nothing can recompute: that somebody *read* the document. The detector is
authoritative about which rulesets exist and how to describe them (a stored
label goes stale against a re-fetched brief); the table is authoritative about
how far each one has got. `merge` is where they meet and it is pure, so the
direction it may never move coverage in is asserted without a database.

**Two rules the store may not break**, both the detector's own rule carried into
storage:

1. **A re-detect never regresses a state.** The detector only produces
   `REFERENCED` or `UNSUPPORTED`; writing either over `PARSED` would un-read a
   document already load-bearing in a score. Expressed as membership of
   `DETECTABLE_STATES`, not `if not PARSED`, so a sixth state cannot inherit the
   wrong half by being neither.
2. **A re-detect never deletes.** A re-fetch rewrites `raw_brief`, and a brief
   that no longer names its Google Doc has not stopped being governed by it.
   Dropping the row would take RULE COVERAGE from 0 to 100 - *"we know the
   corpus and it is empty"* - on the strength of a scrape. `last_seen_at` stops
   moving instead, and that gap is what a person reads.

`spec_delta` is NULL until something reads the document and a **payload even
when the document imposed nothing**: "we read it and it said nothing" raises
coverage, "nobody has read it" does not, and the column has to tell them apart.

### On the card

Three figures, each labelled, in a bordered block above the materials link, then
the recommendation in words and the blocker's own sentence.

- **Coverage prints as a figure *and* a sentence.** The percentage stays - it is
  what the dry run, `board.json` and the operator all name it by - and
  *a governing document has not been read* stops a bare `0%` implying a third
  value exists. It has only two.
- **"not approvable yet", not `REVIEW`**, which would repeat the pill beside it.
  Every `Recommendation` is asserted against `_ADVICE_WORDS`, the same shape as
  the pill's four looks.
- **A verdict with no reason after it is the shape of a dead button**, so one
  blocker's sentence is printed - REJECT ahead of REVIEW, a veto not being a
  longer wait - and the rest counted. 179 campaigns carry `SPEC_INCOMPLETE` as
  well as everything else.
- `None` for a campaign with no spec: nothing drawn, because a block of anchors
  would read as a verdict on a brief nobody opened.
- **No write on a GET.** The board merges detector and table on read, so an
  empty table is harmless and correct - which is why there is no backfill.

### Measured on the live 185, after the change

```
93 campaigns invoke a ruleset     141 rulesets: 89 DOC, 39 FOLDER, 8 UNKNOWN, 5 CHAT
coverage   0% on 93    100% on 92
APPROVE 0   REVIEW 182   REJECT 3
SCORE      min 26  median 49  max 79
CONFIDENCE min 26  median 62  max 93
```

Identical to the 3rd. **`EXTERNAL_RULES_UNREAD` was 93 then and the detector
finds 93 now**, independently, which is the cross-check worth having.

Served page, read off `curl`, not off a build log: **60 cards, 60 decision
blocks, 60 labelled coverage figures, 60 reason sentences**; all 15 cards that
have a materials link draw the decision above it. 49 at 0%, 11 at 100%.
**~340ms** for the page; `/board/pulse` unchanged at ~6ms, because it scores
nothing - which is the whole reason it is a separate endpoint.

### Two defects found by looking, not by a test

**The dry run and the board disagreed.** `AiXFunded RULES` read 79/85 in the
terminal and 75/73 on the board. Not a bug in either number: five of the 185
campaigns have a stored economic score, the board consults it and the dry run
estimated unconditionally. An audited artefact beats arithmetic on the spec as it
stands, so the dry run now follows `BoardStore.row`. **The shared `decisions.py`
is what made this findable at all** - with two assemblies it would have been two
defensible numbers.

**`Blocker.detail` became operator-facing the moment the card drew it**, and the
served page read *Economic factor no_eligible_accounts fired.* - an identifier
wearing a full stop. Every `ScoreFactor` already has a label; `blocking_factors`
simply was not passing it out. It is a four-tuple now and the code stays after
the sentence, because that is what gets grepped. Every reason on the live board
now reads as a sentence: *The brief does not quantify what it pays
(payout_unquantified)*, *The pool can pay at most 8 creator(s) in full*.

⚠️ A third, smaller: the CSS comment above `.decide .why` quoted the card's own
wording, so a grep for "not approvable yet" over the served page counted 61 for
60 cards. **A phrase that appears twice on this page is a verification that
lies** - the same family as the `tail`-swallows-the-exit-status note below.

### Still not done, deliberately

- **No reader.** Nothing fetches a Google Doc, so nothing reaches `PARSED` on
  the live base and coverage is still 0 on 93. `record_state` is the door that
  was missing; step 3 walks through it.
- **`sync_external_rulesets.py --write` has never been run.** It does not need
  to be for the board, and the dry pass is above.
- **Nothing on the panel.** The dimensions, the confidence parts and the full
  blocker list are in `board.json` and not drawn anywhere.

### Next, and the order is unchanged from here

1. **`refetch_brief --write` on the 82 parked clipping.net campaigns.** Written,
   dry-run measured 2026-09-30 (77 would change, 102,214 characters removed,
   **59 material links captured**), never run. ⚠️ It rewrites the record of what
   a platform said - `pg_dump` first. It is also what gives the detector real
   anchors instead of text labels, so the 8 `UNKNOWN` rulesets should shrink.
2. **The external-document reader.** What turns a `REVIEW` into an `APPROVE`;
   the score only ranks. Google Docs and Drive first - 89 DOC and 39 FOLDER
   references are waiting. **Discord is `kind=CHAT` and has no HTTP document
   behind it**: a person reads it, and it must never be added to the fetch
   allowlist to look solved.
3. Then the `ACTIVE` trigger and phase 2.

Still true: 80 campaigns sit above `break_even_views_ceiling: 50000`, which is a
line of YAML and the operator's own consultation threshold; the ethical gate is
18 model calls on `ollama`/`sectioned` against 1 on a hosted `single`; and the
montage page's own list is owed - a second cut on an already-cut asset (needs a
moment picker), the file drop, the scraping half.

Gate: **3375 passed, 1 skipped**, exit 0; `mypy src scripts` clean on 262 files;
`ruff check` and `ruff format --check` clean on 418. The table-count test refused
the 25th table until somebody chose it, which is what it is for. `api` rebuilt
and verified inside the container and against the served page; `worker` and
`beat` are **not** running and were not rebuilt - nothing in this change is
theirs, but `models.py` moved, so rebuild them before the next walk.


## The score exists, nothing is approvable, and that is the right answer - 2026-10-04

**Thirty-fourth session. Two audits and one build. The decision engine is the
priority now, ahead of the montage list - the operator said so in as many
words: *"Commence par le SCORE 0-100. C'est maintenant la priorité numéro 1."*
Pushed: `3d952e9..f975582`, eight commits, branch level with `origin/main`.**

### What was built - `f975582`, read-only

A new pure layer and a dry-run script. **No migration, no fetch, no model call,
no transition, no Approve.** The backlog is untouched.

| file | what it holds |
|---|---|
| `core/scoring/models.py` | `ScoreCard`, `ExternalRuleset`, `EffectiveRules`, `Condition`, `Conflict`, `Blocker`, the two snapshots |
| `core/scoring/factors.py` | the **31** economic factor codes to a dimension and an effect, one rule per name |
| `core/scoring/dimensions.py` | six integer ladders, the anchors, 10 condition families |
| `core/scoring/engine.py` | CONFIDENCE, shrinkage, blockers, recommendation |
| `campaign/external_rules/detector.py` | the conservative V1 ruleset detector |
| `scripts/score_dryrun.py` | the dry run |
| 2 test files | **73 tests** |

**Three outputs, never one.** SCORE is how good the campaign is *if* its
conditions are executable; CONFIDENCE is how much of the evidence base existed;
COVERAGE is whether the applicable ruleset is known at all. `79 / 85 / 100%`
and `73 / 73 / 0%` are two different situations and one number cannot say both.

**Weights** D1 profitability 28, D2 reachability 22, D3 pool 14, D4
executability 16, D5 compliance 10, D6 clarity 10. **Anchors** 20/25/30/30/25/0,
every one below the midpoint. **Shrinkage** `35 + (raw-35) * (40+60*conf/100) /
100`, so `raw 90 @ conf 30` gives 66 and loses to `raw 75 @ conf 90` giving 72.
Chosen over a cap because a cap ties every sparsely-known campaign at one value
and destroys the ranking the score exists for. **APPROVE** needs score >= 70,
confidence >= 60, coverage 100, no blocker, every applicable condition
satisfied, an authoritative ethical APPROVE, no unread mandatory ruleset, no
unresolved conflict.

### The dry run over all 185

```
SCORE       min 26   median 49   max 79
CONFIDENCE  min 26   median 62   max 93
APPROVE 0   REVIEW 182   REJECT 3
COVERAGE    0% on 93      100% on 92

179 SPEC_INCOMPLETE     117 ETHICS_NOT_ASKED    93 EXTERNAL_RULES_UNREAD
 93 UNKNOWN_MANDATORY_CONDITION                 80 OPERATOR_CONFIRMATION
 79 SATURATION_HIGH      46 CONDITION_UNSATISFIED  31 PAYOUT_UNQUANTIFIED
  5 EXTERNAL_RULES_UNSUPPORTED   3 ETHICS_OPEN    3 ETHICS_REJECT
  0 EXTERNAL_RULES_CONFLICT
```

**Nothing is approvable and that is correct**, not a bug to tune away: 117
campaigns have no authoritative ethical verdict and 93 invoke rules nobody has
read. `EXTERNAL_RULES_CONFLICT` is zero because no external document has been
read yet, so no contradiction can exist - the code and the test are there and
the number arrives with the reader. **Do not lower `APPROVE_SCORE` to make
something pass**; the operator refused that explicitly.

Ranked top of the base: `AiXFunded RULES` 79/85/100%, `Persona 4 Revival`
79/93/100%, `Daimon X Syndicate` 78, `FundingPips` 77, `World Athletics x
Roblox` 76, `Money Basics` 74, `ROBIN` 74/73/0%, `REN.Y.C Music` 73/73/0%.
Bottom: `Clip MegaMcqueen` 26/38/0%. Every card is in `~/cards.json`.

### Three defects the dry run found, none by reading code

**A `StrEnum` compared with `is` against a plain string.**
`EthicsSnapshot(verdict=row.verdict)` passed the column's `str` where a
`Verdict` was typed, and `"REJECT" is Verdict.REJECT` is False. The first run
reported **0 REJECT against three campaigns sitting in `REJECTED_ETHICAL`**.
Coerced at the boundary. The lesson is to run `check.ps1` before trusting a
number, not after.

**A card printed `NOT_ASSESSED` beside `remedy NEW_CHANNEL is a bounded job`**,
which cannot both be true of one campaign. `no_eligible_accounts` means
*assessed and none qualified*; it had been mapped to `NOT_ASSESSED` on the
strength of its own detail calling an empty account list a discrepancy. It now
raises `CONDITION_UNSATISFIED`, and `NOT_ASSESSED` comes only from an account
inventory nothing examined.

**The detector missed 7 real reference blocks** whose labels were not in the
table - `reachclipping.com`, `trendstory.io`, `content.clipalphafutures.com`,
`clipback.fun`, `MP4 file`. A named block holding something unrecognised is
still an unread corpus, so there is now a fallback that keeps the block's own
words as the label with `kind=UNKNOWN`. Concluding "no corpus" from "no
recognised label" is the one failure this module may not have.
`EXTERNAL_RULES_UNREAD` went from 86 to 93.

⚠️ **`tests/architecture/test_dependency_direction.py` refused the first
draft**: it imported `EligibilityResult` into `cros.core`, which SPEC 23
forbids. Both inputs are projections now (`EthicsSnapshot`,
`EligibilitySnapshot`), the way `economics` takes an `AccountCapacity` rather
than an ORM row. The test said it, not a review.

### The detector's calibration, and why a bare word is never evidence

```
source                   n   "Reference materials"   "discord"
site:contentrewards     94            94                 5
listing:clipping.net    85             0                79
drive                    4             0                 1
manual                   2             0                 0
```

The 79 clipping.net Discords are the footer `LinkedIn X (Twitter) Discord
Instagram`, and that source states no reference materials at all. The 5 inside
a contentrewards block are real and become `kind=CHAT, state=UNSUPPORTED`.
**Only a named block or a link we hold counts.** Two briefs say `No reference
materials provided` and correctly produce nothing - and that negative can never
cancel a ruleset a link already proved.

⚠️ `AiXFunded RULES` scores coverage **100%**, not 0: its brief mentions
"google drive" and "discord" but **not inside a named block**, so the detector
declines. That is the requested conservatism working. Treating a `drive`-sourced
brief as invoking its own folder is a rule to add on purpose, not by accident.

### What is deliberately not done

- **No persistence.** `ExternalRuleset` is derived by the detector at read
  time; there is no table and no migration. That is what let the whole thing be
  measured over 185 campaigns before costing anything.
- **Nothing on the board.** No card draws a score yet.
- **The clause penalty ships at weight 0**, the operator's arbitrage: on the
  live base `unparsed_clauses` is 58 copies of `Payment paypal`, 35 of
  `Min Views 100,000` and a quantity of navigation, so charging for it would
  score a bad scrape as a vague brief. The **blocker** is not gated on that
  switch - a non-empty clause list really does park the campaign today.
- **No refetch, no Google Docs reader, no Drive reader, no Discord reader, no
  ACTIVE trigger, no mass LLM pass.** All named off by the operator for this
  step.

### Next, and the order is now settled

1. **Persist `ExternalRuleset`** (table + migration) and put SCORE / CONFIDENCE
   / RULE COVERAGE on the board card - the operator wants that distinction
   "extrêmement claire" on screen.
2. **`refetch_brief --write` on the 82 parked clipping.net campaigns.** Written,
   dry-run measured on 2026-09-30 (77 would change, 102,214 characters removed,
   **59 material links captured**), never run. ⚠️ It rewrites the record of what
   a platform said - `pg_dump` first.
3. **The external-document reader.** This is what turns a `REVIEW` into an
   `APPROVE`; the score only ranks. Google Docs and Drive first;
   **Discord is `kind=CHAT` and has no HTTP document behind it** - a person
   reads it, and it must never be added to the fetch allowlist to look solved.
4. Then the `ACTIVE` trigger and phase 2.

Still true and unchanged: 80 campaigns sit above `break_even_views_ceiling:
50000`, which is the operator's own consultation threshold and a line of YAML;
the ethical gate is 18 model calls on `ollama`/`sectioned` against 1 on a
hosted `single`; and the montage page's own list is still owed - a second cut
on an already-cut asset (needs a moment picker), the file drop, the scraping
half.

Gate at the end: **3334 passed, 1 skipped**, exit 0; `mypy src scripts` clean
on 258 files; `ruff check` and `ruff format --check` clean.


## The twenty-five minutes behind Approve are on the card - 21:50 on the 3rd

**Thirty-third session, one item: the feedback half of "approve et rejected ne
font rien", which the previous session measured and deliberately left. The
board now says a gate walk is running, which step, and since when.**

The press was never broken - that was proven on a real campaign on the 2nd:
applied, dispatched, 37 local `llama3.1` calls, twenty-five minutes of gates.
What was broken is that for all twenty-five minutes the card drew a **neutral
pill, an empty button row and no other word**, which on screen is a dead
button. `ETHICAL_REVIEW` was in neither `_WAITING_LOOK` nor `_DEAD_LOOK`, so it
took the same colour as a campaign nobody had opened.

### What is on the page now

- **`_GATE_STEPS`** - the five walking states with what each one is doing,
  **read twice rather than listed twice**: it feeds `STATE_WORDS`, so the pill
  reads `checking the ethics` instead of falling back to the enum, and it feeds
  `_walk`.
- **`_RUNNING_LOOK`**, the pill class that was missing. The comment above
  `_WAITING_LOOK` claimed three classes and meant four.
- **`_walk`** - the one answer to "is work running here, which step, since
  when". `_walk_cell` draws it in the card body above the materials, with a
  `<time class="updated">` that **inherits the existing `paintUpdated`
  painter**, so a tab nobody touches says "4m ago" after four minutes.
- **The sentence that was actually missing**: *Nothing to press until it
  finishes - a walk is minutes, not seconds.* No figure in it on purpose.
  Twenty-five minutes was one walk on one machine; a number on the page would
  outlive its measurement and "minutes, not seconds" cannot go stale.
- **`running` on every row of `board.json`**, `None` when nothing is in flight.
  A script reading the whole board is the reader most likely to mistake a walk
  for a stall.
- **The panel prints the server's `says`** and composes nothing. Every figure
  on this page is server-rendered for one reason - a client that re-derived any
  of it would be the second renderer the board has never had - and the walk is
  not where that starts.
- **An applied press polls eagerly for half an hour.** It is the one press on
  this page that takes that long.

### The open card re-asks for itself, and that needed a guard

`busy()` refuses to reload the board while a panel is open, on purpose: one of
those panels holds a clearance reason, the only record of why a flag was
released. **That refusal is also exactly the position a press creates** - panel
open, gates running, a page that has promised not to reload. So the open card
re-asks for itself every 20s while `row.running` is set, and the step and its
clock advance under the cursor.

⚠️ **The timer must not be armed over a closed panel.** `draw` sets
`panel.hidden = false` at the top and the timer is armed at the bottom of the
`render` that same call reaches, so a Close pressed *while the fetch was in
flight* got undone twenty seconds later - the card back on screen, button still
reading "Decide". The close handler clears the timers that exist; it cannot
clear one that does not exist yet. Found by reading the commit back, not by a
failure. Fixed, and the ordering is asserted against the served markup.

### What holds it down

- **`test_every_state_is_classified_so_a_new_gate_cannot_be_silently_neutral`**
  asserts every `CampaignState` by name against the four looks. A sixth gate
  state fails it until somebody chooses the look - which is the whole defect,
  prevented rather than re-found.
- Placement and escaping in `tests/unit/test_board_page.py` (no database), the
  payload contract in `tests/integration/test_board.py` (PostgreSQL). A test
  cannot see the panel's DOM; what is pinned there is the payload it draws from.

### Proven, and on what

**On a real row**, not a fixture: campaign `01a0fe63-a7b1-707d-b1c2-59881044fd6b`
(*Geezerbomb - All I Got*, with a Google Docs materials link) pulled out of the
live database, its state swapped **in memory only** and the card re-rendered at
each of three gates - right word, right timestamp, materials still drawn, and
no walk line at `REVIEW_REQUIRED`.

**On the served page**, not the build log: `api` rebuilt, `_RUNNING_LOOK` found
inside the container, and `.pill.run`, `walkTimers`, the guard-before-arm
ordering and `role="status"` all read back off
`curl http://127.0.0.1:8000/board`.

**On the live JSON**: all **185 real rows carry `running`**, every one `null` -
correct, because nothing is mid-walk right now. The live board is 174
`REVIEW_REQUIRED`, 4 `ABANDONED`, 3 `REJECTED_ETHICAL`, 3 `RECOMMENDED`, 1
`ACTIVE`.

⚠️ **Not seen with eyes.** The Chrome extension was not connected, so the
spinner, the breathing pill dot and the line's layout are asserted in markup
and **not looked at**. A page rendered from real rows with three walks in
flight is at
`…/scratchpad/walk.html` (session scratchpad) if it is worth opening. The
`prefers-reduced-motion` branch is likewise written and unobserved.

Gate: **3245 passed, 1 skipped**, exit 0; `mypy src scripts` clean on 250
files; `ruff check` and `ruff format --check` clean on 401.

### Still open, unchanged by this

- **169 of 173 campaigns are parked on an incomplete spec**, every one *N
  clause(s) could not be parsed*. At twenty-five minutes of gates per Approve
  that is ~20 hours of press-and-wait. The feedback above makes the wait
  legible; it does not shorten it. **That backlog, not the button, is the next
  real problem.**
- **The montage page's own list**, in order: a second cut on an already-cut
  asset (needs a moment picker - the planner's refusal says *another one is a
  command somebody types*); then the file drop; then the scraping half.
- **Transcription is out of the image on purpose** and that split is the
  operator's call to close. Test asset `01a0fe8b-49d2-7802-a747-6f17c1dfefdd`
  is still at `STORED` with its bytes in MinIO.


## The montage has a page, and "Approve does nothing" was measured - 22:45 on the 2nd

**Same session, later: the operator reported that Approve and Reject do nothing
and create nothing, and that they want the whole pipeline - scraping, montage,
everything - driven from the dashboard. The first was reproduced on a real
campaign and is not a broken button; the second now has its montage half.**

### Approve: pressed on real data, start to finish

Pressed on `01a0f9d4-2cab-7c01-9fad-affb91e0a3bc` through the same route the
page uses. `{"applied": true, "dispatched": true, "from_state":
"REVIEW_REQUIRED", "to_state": "ETHICAL_REVIEW"}` - token, authorisation, state
machine, audit row, dispatch, all real.

**Then twenty-five minutes and 37 local LLM calls**, `llama3.1` 8B through
ollama at 38-78s a call, and the campaign came back to **`REVIEW_REQUIRED`**
with `(leftover): The brief raises a specific concern about the advertiser's
business model...`. The ethical gate deferred, and a deferral parks it where it
started.

**What the operator sees for those twenty-five minutes is nothing.** 400ms after
the press the panel redraws, `/board/campaign/{id}` answers `buttons: []`, the
card says `State: ETHICAL_REVIEW` and no more - and `ETHICAL_REVIEW` is in
neither `_WAITING_LOOK` nor `_DEAD_LOOK`, so the row's pill stays neutral too.
Nothing on the board says work is in flight, or that it takes minutes.

**And the second press is the one that moves it.** Now that a finding is on
file, the card's Approve has become `clear_ethical_flag`, not `rerun_gates` -
confirmed in `telegram_actions`, two rows at 21:31 against `rerun_gates` at
21:06. The clearance superseding the bare release is working exactly as
`_clearance_prompts` says it should; the design is a two-press path whose first
press is silent for half an hour. **Not pressed a second time on purpose**:
releasing an ethical finding is the operator's judgement and the reason written
on it is the only record of what was checked.

So "Approve ne fait rien" is a feedback defect, not a logic one, and the
feedback is the thing to build: a card that says a gate walk is running, which
step, since when.

⚠️ **`docker compose exec api python -c` is the wrong instrument for asking
whether providers are wired.** It raised "No ethical gate is configured" and
proved nothing - a fresh process never runs the FastAPI lifespan that calls
`configure_providers_from_settings`. Ask the serving process, or read what it
wrote: the `clear_ethical_flag` row is what proved the gate was configured.

### Also measured: 169 of 173 campaigns are parked on an incomplete spec

All of them `The parsed spec is incomplete: N clause(s) could not be parsed`. At
twenty-five minutes of gates per Approve, clearing that backlog by hand is about
twenty hours of press-and-wait.

### The montage page

`/montage`, `src/cros/api/montage.py`, in the nav between Board and Clips. Paste
an https URL or a Drive link; every asset shows its state, its facts, its moment
count and its clips, and each one offers the next step the pipeline would take.
Four reads and three writes: `GET /montage`, `GET /montage.json`,
`POST /montage/ingest`, `POST /montage/step`.

**It dispatches and does not do.** Every button sends a Celery task by name -
`advance_asset`, `generate_clip`, `qc_clip`, plus two new ones,
`cros.critical.retry_asset` and `cros.critical.ingest_from_drive`. No pipeline
step is reimplemented or re-ordered.

**The one design decision worth keeping.** An asset stays at `INDEXED` after its
first clip - there is no "indexed and cut" state - so a table keyed on state
would offer "Cut it into clips" for ever on an asset the planner answers
*already cut into 4 clip(s)*. That is a dead button, which is the complaint this
page exists to answer. So `cut_asset`'s row-reading half was extracted as
`cut_plan_for(session, asset)` and the page asks it: the button draws only when
the planner would cut, and otherwise the planner's own refusal is printed. On
this machine that means **both `INDEXED` assets correctly show no button** -
they are the two the sweeper has been re-asking at `attempt: 3` since the 30th.

### The model's editor is on the page, and it is the half that works

Asked whether the montage is "intelligent like OpusClip and reads Google Docs
and does it all by itself", and the honest answer turned out to be *yes, and the
page shipped an hour earlier exposed the wrong half*.

**What exists.** `edit_campaign` hands every transcript of a campaign to a model
in **one call** - the interesting decisions are comparative, which of eleven
videos opens, what follows it, what repeats - and gets back cuts as **segment
indices**, so a cut cannot land inside a word. Each piece carries a role and a
sentence. `edit_batch` asks for an *angle* per clip first, so eight clips are
eight takes rather than eight variants.

**Measured on the seven clips here: two were cut by the model, four by the
arithmetic, one is a single moment - and the two model cuts are the two that got
published.** Their roles: `HOOK, SUBSTANCE, PAYOFF` and
`HOOK, SUBSTANCE, TURN, PAYOFF`. The telling detail is that the two shapes of
`assembled_from` differ by one key: the arithmetic writes
`{moment_id, start_s, end_s}`, the model adds `role`, `why`, `text`. That key is
what `edited_by_model` rests on.

**What was added.** `POST /montage/edit` (one clip → `edit_campaign`, more →
`edit_batch`), a form per campaign above the asset list, and the model's own
account of each edit drawn on the clip - closed by default, because it is for
reading before a render rather than scanning. A campaign the editor would refuse
carries `_transcripts_of`'s own sentence instead of a form.

Also true and not fixed: nothing automatically attaches new footage to the
campaign whose brief should govern it, and `cut_asset` - the arithmetic - is
still what the sweeper runs. The model's editor is a press, never a timer.

⚠️ **`ruff format` can emit Python 3.12 f-strings on a 3.11 venv.** It collapsed
a nested f-string into one reusing the outer quote (PEP 701) and `montage.py`
stopped parsing - with `target-version = "py311"` set in `pyproject.toml`, which
does not cover the formatter's quote handling. `mypy` caught it; `ruff check`
did not. Build HTML with locals, not with expressions inside the braces.

### ⚠️ The montage cannot make a clip from new footage at all, and the page found it

Proving the ingest path on the live stack found the thing that matters most this
session. A 1 MB public test video through `POST /montage/ingest`:
**`REGISTERED -> DOWNLOADING -> STORED`**, 991,017 bytes in MinIO, asset
`01a0fe8b-49d2-7802-a747-6f17c1dfefdd` - the route, the SSRF-checked fetch, the
upload and the dispatch all real. Then:

```
pipeline.step_refused  state=STORED
  faster-whisper is not installed, so nothing can be transcribed
  (provider='faster-whisper', remediation="pip install 'cros[transcription]'")
```

**`faster_whisper` is absent from both the `api` and the `worker` container and
present in the host venv** - `api` and `worker` share `*app-base`, so it is one
image and one absence.

**And it is absent on purpose.** `docker/Dockerfile` says so in as many words:
faster-whisper carries the CTranslate2 runtime and downloads weights on first
use, "and on this deployment transcription runs on the host where the GPU is".
So this is a deliberate split, not a defect - the first read of it here called
it a broken pipeline and was wrong.

What it *does* mean for "everything from the dashboard" is concrete: **the stack
can drive every montage step except one.** An asset taken in from the page
reaches `STORED` and has to be carried past transcription from the host venv.
The page says that now, with the command and the id in it, rather than drawing a
"Transcribe it" the worker would refuse:
`python -m cros.cli.assets --advance <asset-id>`.

Closing that split is a real choice and the operator's: put the extra in the
image and lose the GPU, or give the page something host-side it can reach.
`_can_transcribe()` and `_refusal()` are where the answer would land.

The test asset from the proof is `01a0fe8b-49d2-7802-a747-6f17c1dfefdd`, sitting
at `STORED` with its bytes in MinIO - advance it from the host to watch the rest
of the chain, or discard it with
`python -m cros.cli.assets --discard 01a0fe8b-49d2-7802-a747-6f17c1dfefdd --reason "..."`.

**What it deliberately does not do.** No file drop: `ingest_asset` reads a path
in the *worker's* filesystem and no media volume is shared with `api`, so a drop
zone would need either that volume or a staged-key branch in `ingest_asset`.
Named, not faked. No discard either - it demands a written reason and a page
must not invent one.

**Next on this page, in order:** a second cut on an already-cut asset (the
planner's refusal says it outright: *another one is a command somebody types*) -
which needs a moment picker, since the question is which moments and which
template; then the file drop; then the scraping half.

Gate after all of it: **3211 passed, 1 skipped**, exit 0, mypy clean on 250
files, ruff and format clean.

## Where it stands, 22:10 on the 2nd of October

**Thirty-first session: a restyle had been applied to the four operator pages by
throwaway regex scripts, and it was sitting uncommitted while the running `api`
served it. Three things it had broken are repaired, the gate is green again, and
the one instruction the previous block left at the top had already been carried
out before it was written.**

- **The gate reads `3181 passed, 1 skipped`, exit 0**, `mypy src scripts` clean
  on 249 files, `ruff check` and `ruff format --check` clean on 398. Measured
  with `CROS_TEST_DATABASE_URL` set, i.e. the stores, the routes and the state
  machine actually ran.
- **The restyle is now committed.** New palette (`--accent:#38bdf8`), a glass
  `.sheet`, a radial-gradient ground, and the wordmark `LILK'S CLIPPING` at the
  left of every navigation bar, now a single constant `_WORDMARK` in `board.py`
  beside `NAV_PAGES`.
- **The build context is the working tree, so the live `api` had been serving
  this restyle for a day with none of it in git.** That is the trap `cros-stack`
  records, from the side nobody checks: not "committed but not rebuilt" but
  "rebuilt and never committed". `git status --short` before a build is the whole
  defence.

### What the regex scripts had broken, and what each cost

**The navigation lost every JSON link.** `_nav` was rewritten to draw the
wordmark and dropped `status.json` and the per-page `board.json` /
`clips.json` / `dashboard.json` / `accounts.json` on the way out - while keeping
the `*raw` parameter all four pages still pass.
`test_the_raw_endpoints_are_named_for_the_documents_they_answer` is exactly the
test that caught it, and it was the only red one in the suite. Wordmark kept, links back, `a.raw` pushed to
the far end again by `nav.cros a:not(.raw) + a.raw{margin-left:auto}`.

**The clips page lost its only responsive rule.** `@media (max-width:52rem){
.clip{grid-template-columns:1fr} }` had been replaced by a verbatim copy of the
desktop rule - `minmax(12rem,20rem) 1fr`, at phone width, which is the single
thing the query exists to undo. No test covers it; nothing but reading the diff
would have found it. Restored.

**`button.open:hover` was written twice in `board.py`**, the second copy
repeating only the border-colour the first already set. Folded into one.

**29 lines over 100 columns**, all of them one-line CSS rules in the four
touched files, all `E501`. Folded under the limit by hand, with the shared
blocks (`.sheet`, `header.top`, `.grid`, `.card`) kept identical across the
pages that draw them.

⚠️ **The four scripts that did this are deleted and must not be rebuilt.**
`update_nav.py` was syntactically invalid (`return fg''…`, a stray `"rr'`, and
`[s\S]` where `[\s\S]` was meant) - it could never have run as written, which is
why the file it was meant to edit ended up half-edited. A stylesheet is edited by
reading it, not by `re.sub` over a Python source file holding doubled braces.

**2026-09-26 into the 27th, twenty-sixth session: the re-parse pass that three
sessions had deferred is running, and getting it to run turned up four things
that were quietly not true - a worker image a day behind the fix it was supposed
to carry, seventy-nine titles no fix would ever reach, seventeen integration
tests asserting a vocabulary shipped away that morning, and a summary line
re-acquiring the boilerplate as fast as the trim removed it.**

## Where it stood, 11:30 on the 30th

**Thirtieth session: the three-step list below is done, and two of its three
steps turned out to be shorter than written.** The twelve-hour pass finished
cleanly; the second pass it asked for has nothing to walk; and the re-fetch it
deferred is measured but deliberately not written, for a reason the plan did not
name.

- **The pass finished at 02:23:01**: `35 reparsed, 0 stalled, 0 failed, of 41
  considered`, `reparse_20260929c.log`. **It left nothing behind** - the version
  query returns 9 rows and every one is at `REJECTED_ETHICAL`, `RECOMMENDED`,
  `ACTIVE` or `ABANDONED`, states this pass does not move. `3d12d0c` worked: the
  five DEDUPED skips were taken later in the same walk rather than shed onto the
  sweeper.
- **Step 2's re-run is a no-op and does not need running.** The script's own
  selection, run against the database, returns **0** - nothing sits at
  `REVIEW_REQUIRED` or stale-`DEDUPED` behind `('1.3','s1.1')`. The paragraph
  saying "run it again, the second run picks up what the first stalls on" was
  written before `3d12d0c` made the first run do that itself. **Do not start a
  twelve-hour pass to confirm a zero** - run the count.
- **The 12 campaigns from 2026-09-26 cleared on their own**, as predicted. Two
  `DEDUPED` remain and both moved today (01:21 and 10:11), i.e. the sweeper
  working, not a backlog.
- **`worker`, `beat` and `api` are rebuilt and verified from inside**, not from a
  build log. Which is how the ghost below was found.
- **The marker outlived a pass that had succeeded.** `.reparse_running` was still
  there this morning; the machine slept at **02:23:56**, fifty-five seconds after
  the summary line, so the `EXIT` trap never ran. A leftover marker is a lock, not
  a verdict. Deleted. Written into `cros-reparse`.

### Three defects, each one step short of a change that had already shipped

**The board's 503 named a variable nobody reads** (`17e8457`). `_authorise`
refuses with "Nobody is authorised to decide anything: `CROS_TELEGRAM_ALLOWED_USER_IDS`
is empty" - and that setting was renamed `control_operator_ids` on the 29th when
the transport went. The one instruction the refusal exists to give named nothing.
The test asserts every `CROS_*` word in the detail against `Settings.model_fields`
rather than a literal, so the message cannot outlive the next rename; it fails on
the old name.

**`cros.infrastructure.telegram` was still importable in every image.** The
package's files went in `c4b8b9e`; **the directory did not**, git does not track
an empty one, and Python imports any directory as a namespace package - so
`find_spec` answered *present* in `worker` while `cros.cli.control` and
`cros.core.notify` answered gone. `COPY` had been carrying the ghost into every
build for a day. `rmdir`, rebuild all three services, verified gone. Written into
`cros-stack`: **a `find_spec` is not evidence of a deletion either**, and
`find src tests -type d -empty` is the check.

**`check.ps1` was suppressing the count it exists to print** (`17e8457`). Both
pytest steps passed `-q`, and `pyproject.toml`'s `addopts` already carries one, so
every gated run was `-qq` and ended at `[100%]` with no summary line - the exact
trap `cros-check` documents, committed in the script that documents it. Removed,
with a comment saying why. The gate now reads **3179 passed, 1 skipped** (3178 plus
the new test), `mypy src scripts` clean on 248 files, `ruff` and `ruff format`
clean on 397.

### Power: measured again rather than repeated

AC standby is `0`, as the 30th's entry claimed - that half holds. **The DC index
is `0x0e10`, sixty minutes**, so the idle path is still armed on battery whatever
AC says. Left alone because nothing has asked for a walk on battery;
`powercfg /change standby-timeout-dc 0` is the close. Neither setting touches the
two `Application API` sleeps in the log (12:00:13 on the 29th, 02:23:56 on the
30th) - something asked, and only the lid and the idle timer are ours to refuse.

### The montage pipeline: the exact point it stopped, found and fixed

**Asked to stop the re-fetch and stabilise the local edit instead. The
blockage is one missing branch in the planner, and it is fixed and proven
against real footage.**

**What was verified before touching anything.** Every subprocess in
`infrastructure/video/` is bounded (ffmpeg 900s, the three scanners 120-300s,
loudness 300s); the worker consumes all three queues
(`cros.default,cros.critical,cros.media` in `docker/entrypoint.sh`), so nothing
was stranded in an unread queue; celery carries `task_soft_time_limit=1800`.
None of those was the fault. The sweeper is on with all three kinds
(`campaign,asset,clip`), so the automatic path exists.

**The symptom in the data.** `SWEEP_STALLED` on assets, 24 of them, the last at
**10:11 on the 30th**, both `INDEXED` assets, `attempt: 3`, forever. That part is
by design - `cut_asset` answers *"already cut into 1 clip(s)"* and `INDEXED` has
no exit - and it is what hid the real fault underneath it.

**Reproduced on real footage, no fake anything.** Real moment
`01a08caa-de5d…` (20.2-26.2s) of real asset `01a08ca3…`, real template
`aixfunded-vertical`, real FFmpeg. `generate_clip` raised at **63s**:

```
ffmpeg_renderer.py:689  ProviderError:
  The plan burns captions and no cues were supplied
```

and the clip was left at `MOMENT_DETECTED` **with nothing written on it** - not
even the `state_reason` that `_refuse` writes - so the sweeper re-ran the same
exception every tick and the operator saw a clip that simply never moved.

**The cause, exactly.** The transcript of that asset has a gap: a segment ends
at **19.97s** and the next begins at **26.56s**. The moment sits inside it, so
`_cues` correctly returns nothing - a moment is ranked on loudness and faces, so
a silent cut is something the detector picks *on purpose*. The plan asked for
captions anyway. `_operations` in `core/render/planner.py` already had the twin
branch - footage that carries its own subtitles gets the caption op **left off
with a DISCLOSURE factor, not refused** - and the "nothing is said over this
cut" case was missing from it. `_disclose_still_captions` does not cover it
either: it returns early on `not cues`.

**The fix.** A `has_speech` argument on `plan_clip`, `plan_assembly` and
`_operations`, defaulted `True` so no existing caller changes, and passed as
`bool(inputs.captions)` from all three production call sites in `clip_tasks.py`
(`generate_clip`'s two shapes and `preview_plan`). The new branch emits
`no_speech_to_caption` and leaves the op off. Nothing was replaced; one branch
was added beside the one it belongs with.

**Proven end to end, on the same clip that failed.**
`01a0f1e5-620d-7834-be1b-71b2da25c538`: `MOMENT_DETECTED -> CLIP_GENERATED ->
VIDEO_REVIEW_REQUIRED`, QC `passed: True, failed: []`, 94s, 1080x1920, 6.006s
for a 6.0s span, 9.7 MB, `ffmpeg-1.3`, `burn_caption_ops = 0` and
`no_speech_to_caption` on the record. A second silent moment (36.4-42.4s) does
the same. Logs: `e2e_montage_20260930{,b,c}.log`; the driver is
`scripts/_e2e_montage_probe.py`, which prints a phase timeline so the next hang
has a location.

**The non-regression half is proven too, and it was proven the same morning -
this paragraph asked for work that had already been done.** It read "do that
first next session"; the run it asked for is `e2e_montage_20260930d.log`, at
10:49 on the 30th, twenty minutes after the two silent ones. The moment is the
one named here, `01a08caa-de5e-7107-8f87-b588ebc22006` (149.2-155.2s, over
speech), clip `01a0f1ee-b9d6-77e7-a269-7423ebfaed7a`: the stored `render_plan`
carries **one `burn_captions` op** (`style: WORD`), FFmpeg logged
`ops: [trim, reframe, burn_captions, draw_text, normalise_audio]`, QC
`passed: true`, `VIDEO_REVIEW_REQUIRED`, 170s, `ffmpeg-1.3`. Read out of the
database on 2026-10-02, not out of the log alone.

So `has_speech` is closed on both sides: a silent cut leaves the caption op off
with `no_speech_to_caption`, a spoken cut still burns it, each shown on real
footage through real FFmpeg.

Also true and unfixed, deliberately: an `INDEXED` asset that has been cut is
swept forever at `attempt: 3` for a no-op. It costs one sweeper slot per tick
out of a `batch_size` of 1. Noted, not touched - the operator asked for the
montage and nothing else.

## Where it stood at 00:30 on the 30th

**Twenty-ninth session, past midnight into the 30th: the third pass is the
first one to survive a sleep, and the card is down to two buttons.** Two
things, and the first is the one to check on waking.

- **The pass is alive at `[24/41]`**, 00:24, and has not lost a campaign:
  eighteen `ok`, five skipped at DEDUPED as possibly-in-flight, nothing
  `FAILED`. `reparse_20260929c.log` as before.
- **`[21/41]` reads `ok in 22611s`** - six and a quarter hours for a campaign
  that normally takes four to ten minutes. That is a sleep, and the campaign
  finished across it instead of dying in it: the walk resumed against
  containers that came back and the pass never noticed. **This is the first
  evidence that a sleep now costs time rather than the run.** It does not
  retire the paragraph below - the machine should still be left open - but it
  lowers what a sleep costs from a pass to an hour.
- **The third button is gone from the card**, with its route and with tests
  either side of it. See the section below.

Everything below §1 is the twenty-sixth session's entry and still worth
reading; it explains most of the traps named here.

### The 29th's afternoon, and why the machine is the suspect and not the code

The 11:45 block below described a pass that was running. **It died at `10/41`
when the machine slept at 12:00:13**, and this time the sleep took Docker
Desktop with it: `Exited (137)` and `(143)` across the stack, `service
"postgres" is not running` in the stderr, and finally the engine's own named
pipe gone. Campaign `[4/39]` reads `FAILED in 373s` and was not a failure -
four `llm.completed` lines land normally, the last at 11:59:57, and the kill
is two seconds later.

**The sleeps are deliberate, which is why `_keep_awake.ps1` did not stop
them.** `Get-WinEvent` Id 42 gives the reason: 12:00:13 was `Application API`
and 13:28:25 was `Button or Lid`. `SetThreadExecutionState` suppresses an
*idle* timeout and nothing else, so it was never the thing that would have
helped against either of those two. **The clause that used to sit here - "AC
standby here is already `never`, so the idle path was closed before the script
existed" - was wrong, and stood for several sessions.** Measured 00:30 on the
30th: `STANDBYIDLE` on AC read `0x0e10`, sixty minutes. An idle path was armed
the whole time and the only thing closing it was a userland script. Set to `0`
at 01:48 on the 30th; `powercfg /change standby-timeout-ac 60` restores it. The
**lid** setting is hidden on this machine and was left alone rather than
blind-written, so closing the lid is still a live way to kill a pass. **If a
pass is to finish, leave the machine open.** The alternative, not
built, is to move the loop inside the stack as a `restart: unless-stopped`
service, because the containers *do* come back on wake and a host shell does
not.

- **The pass is running again**, from 15:55, 41 campaigns behind
  `('1.3','s1.1')`: `reparse_20260929c.log`, launcher
  `scripts/_run_reparse_20260929c.sh`, frozen copy
  `scripts/_reparse_pass_20260929c.sh` (do not edit the copy - bash re-reads a
  script as it runs it, which is how `reparse_backlog.sh` stayed unfixed for
  three sessions). About 4-10 minutes each against a warm ollama, so expect it
  somewhere between 18:30 and 22:00.
  `grep -E '^[0-9]{2}:' reparse_20260929c.log` is the progress.
- **This is the first run with the DEDUPED fix underneath it**, so a sleep
  mid-campaign now costs that campaign and not its place in every future run.
  `01a0bbdc-aa63...`, which the 11:33 pass reported as `FAILED in 0s` against a
  worker that was already gone, is `[5/41]` of this one. That is the fix
  working.
- **The rebuild that `3d12d0c` owed is done** - `api`, `worker`, `beat` and
  `control`, containers recreated, and checked by importing *inside* the worker
  rather than trusting the build log (§1's lesson): `_reparse`'s DEDUPED
  docstring, `--refetch-all`, the `httpx.HTTPError` wrap in `http_fetcher`,
  `readable_text` in **both** `site_source` and `listing_source`, and
  `web_text.material_links`. All six present.
- **The pre-outage backlog is clearing on its own**, which is what the section
  below predicted. Four campaigns had moved to `DEDUPED` within thirty minutes
  of the stack coming back, so this pass skipped them as possibly-in-flight -
  correctly. They are the sweeper's, and a later run of the pass will take
  whatever it leaves.
- **`scripts/_keep_awake.ps1` is running** against `.reparse_running` again. It
  costs nothing and closes the one path it closes; read the paragraph above
  before trusting it with a twelve-hour walk.
- **There is no `cros-control` any more, and no phone.** Telegram was deleted
  this afternoon - see the section below. Do not offer to start it, do not list
  it as an open decision; the dashboard is the whole operator interface.
- **The suite was run after all, and it ran rather than skipping.** `ruff`,
  `mypy` on 247 files, and **3169 passed, 1 skipped** with
  `CROS_TEST_DATABASE_URL` exported - counted, not trusted, per §2 below. It
  cost the pass nothing measurable: it is postgres-bound and the pass is
  ollama-bound, and the campaign walking during it finished in its usual range.
  Two pre-existing `ruff` errors remain, in `test_board_page.py` and
  `test_material_links.py`, neither touched here.

### Telegram is gone, and the dashboard is the whole interface

**Asked for again on the 29th's afternoon, after having been asked for
repeatedly before:** "je t ai dit 100 fois oublie le telephone je veux tout ce
passe dans le dashboard ... supprime telegram definitivement, le role de
telegram sera fait par le dashboard." The previous entry in this file had it
standing as an *open decision* - "starting `cros-control` is the operator's
call" - which is what made asking a hundred and first time necessary. It is
not a decision. It is done, and it does not come back.

**Deleted, not disabled**: `infrastructure/telegram/` (the Bot API client, the
provider, the offsets, the 1822-line poll loop), `cli/control.py`, the
`control` service and its `telegram` profile, the entrypoint's `control` case,
and the three push channels that only that process drove -
`control/alert.py`, `control/announce.py`, `control/nudge.py`, with
`core/notify.py` and the two stores under them. Settings, `.env` keys and
tests with them. **The bot token is out of `.env`** (backup at
`.env.bak.20260929_telegram_removal`, gitignored) - revoke it at BotFather,
because nothing here does that for you.

**It was a small change because the architecture test was right.** A transport
decides nothing, so every gate, token, audit row and refusal is the code the
phone ran, unchanged. `docker compose config` stayed valid throughout, which
mattered: the pass was walking through `docker compose exec` the whole time.

#### Three things it would have broken quietly, found by looking

1. **The board's authorisation was the Telegram allowlist.**
   `board_user_id()` read `settings.telegram_allowed_user_ids`, so deleting the
   setting would have left `/board` raising `AttributeError` on every press -
   and it would not have shown up until somebody pressed something, because it
   is a runtime attribute read and every module still imported fine. The list
   outlived the transport as `control_operator_ids`, **with the same id**
   (`5166068132`), so audit history stays continuous. `/status` now reports
   `"control_plane": "board"`.
2. **The kill switch had no other way to be thrown.** `/kill` and `/resume`
   were chat commands; the board could read the switch on `/status` and not
   touch it. A switch nothing can throw is not an emergency stop, so
   `POST /board/switch` was added - it calls the same `ControlPlane.kill()`,
   requires a reason in both directions, and reports "already thrown" rather
   than writing a second event. Four integration tests on it.
3. **The card told operators to type `/link`**, a command at a bot that no
   longer exists. Now "Accounts -> Add channel". The audit actor prefix
   `telegram:<id>` became `operator:<id>` for the same reason.

#### What the removal actually cost: push

The board is pull. **Nothing now tells the operator that something is
waiting** - `/board` and `/dashboard` answer on demand and answer completely,
and until somebody opens them nobody is told. That is the one property the
phone had that the board does not.

It is a feature to build, not a thing to restore. The logic survives where it
always lived: `cros.core.attention` answers "what is true now and who needs to
know", and `/dashboard` already reads it. What was deleted was the delivery and
the three appetites around it, and README's "Telling you something is waiting"
section is kept precisely because the rules there - never repeat a sentence,
escalate by ageing rather than by repeating - are the hard part and survive any
transport.

**Verified**: `ruff` (2 pre-existing errors in `test_board_page.py` and
`test_material_links.py`, neither touched here), `mypy` clean on 247 files,
and the full suite **3169 passed, 1 skipped** with `CROS_TEST_DATABASE_URL`
exported - counted, not trusted, per §2 below. The `api` container was rebuilt
and restarted alone (`up -d --no-deps api`) so the pass's worker was not
touched; **`worker` and `beat` are still on the pre-removal image** and owe a
rebuild once the pass finishes.

### Two buttons on the card, and the materials above them

**Asked for on the 25th - "je veux seulement ces deux la pas d'autre chose" -
and the card still had three on the 29th.** The third was "Read the brief",
drawn by the page whenever `row.parsed` was false, and it dispatched
`POST /board/campaign/{id}/parse`. Both are gone: the button, the route, and
`parse_now` with them. The panel now draws `data.buttons` and nothing it
invents itself, which at `REVIEW_REQUIRED` and `RECOMMENDED` is Approve and
Reject.

**Nothing is stranded by its going.** `campaign` is one of the sweeper's
kinds, so an unread brief is read on a timer rather than by being asked for -
which is how the campaigns the twelve-hour outage left unread cleared without
anybody pressing anything.

**The materials are printed once, in the card body**, above "What the site
said" and reachable without opening the card. A first attempt also drew them
in the panel directly over the buttons, on the reasoning that approving is a
claim to have read what the campaign asks for; that put the same link on
screen twice and was removed. The operator chose the card-body copy: the link
is worth seeing while scanning the grid, not only after pressing Decide.

**Tests**, and they are split by what each layer can actually see:

- `tests/unit/test_board_page.py` holds the *placement*, because it can read
  the markup: the link is there with nothing opened, it comes before the
  listing figures and before `<footer>`, it carries `target="_blank"` and
  `rel="noopener noreferrer"`, a hostile URL cannot leave the attribute, and a
  campaign with nothing attached prints no `materials` heading over the void.
- `tests/integration/test_board.py` holds the *contract*: the labels are
  exactly `["Approve", "Reject"]`, materials survive the trip to JSON as a
  label and a URL, an empty set is `[]` rather than a missing key, and
  `/board/campaign/{id}/parse` is a 404.

**Verified**: full suite **3178 passed, 1 skipped**, exit 0; `mypy` clean on
247 files; `ruff check src tests migrations` down to **one** pre-existing error
(`test_material_links.py`) - the other one, an import order in
`test_board_page.py`, was fixed because this change edits that file and the
error would otherwise have read as this change's.

**What `api` is actually serving, checked inside the container rather than
read off a build log** (§2's lesson): `parse_now` is already gone from it -
the 29th's rebuild for the Telegram removal took its build context from the
working tree, and the button's removal was sitting uncommitted in that tree at
the time, so it shipped early by accident. **The two-buttons half is live.**
That same image still carried the panel copy of the materials, so the served
board printed the link twice; **`up -d --build --no-deps api` at 00:36 fixed
it** and the served page now reads 60 cards, five `class="mats"` rows, and no
`const mats` in the script. The pass walked `[24/41]` to `ok` straight through
the rebuild and `worker` and `beat` are still nine hours up - they are
untouched by any of this and still owe the rebuild named above.

### The provider decision, with the numbers it needs

**The "2026 upgrade" is already built in this repo and switched off in `.env`.**
`ports/llm.py` + `providers/anthropic_llm.py` is a finished adapter: current
model ids, `llm_effort`, thinking headroom, temperature-0 by contract, a price
table that refuses to construct a client for a model it cannot price. The
default in `config.py` is `anthropic` / `claude-opus-5`. What overrides it:

```
CROS_LLM_PROVIDER=ollama
CROS_OLLAMA_MODEL=llama3.1
# CROS_ANTHROPIC_API_KEY=...   <- commented out
```

`llm_parse_strategy=auto` already resolves `sectioned` for local and `single`
for hosted, so flipping the provider also drops the five-questions-per-brief
workaround. No code change is involved in the switch at all.

**What local costs, measured on this pass:** median 465s per brief, mean
1,529s, 535 minutes for the 21 briefs done by 00:30. The three passes the
machine killed are a consequence of a twelve-hour walk, not of a code defect -
in hosted the same walk is minutes and the sleep problem stops mattering.

**What hosted costs, measured rather than guessed** - run
`python scripts/ab_parse.py --sample 5 --dry-run`:

| | per brief | the 41 of this pass | all 167 on file |
|---|---|---|---|
| `claude-opus-5` | ~$0.029 | ~$1.20 | ~$4.90 |
| `claude-sonnet-5` | ~$0.018 | ~$0.72 | ~$2.90 |
| `claude-haiku-4-5` | ~$0.006 | ~$0.24 | ~$1.00 |

Input is counted (system prompt 3,106 chars, schema 11,800, brief median 1,618);
output is taken from the specs already on file. An order of magnitude.

**`scripts/ab_parse.py` is the way to decide without guessing.** It compares
the spec on file against what Claude makes of the same brief, field by field,
and prints the real latency and the real cost off the `ProviderCall`. It
writes nothing to the database, and it does **not** re-parse the local side -
ollama holds one model at a time, so a second request would queue behind
whatever the pass is walking. `--dry-run` spends nothing.

**Prompt caching was investigated and does not apply here.** The adapter
prices `cache_read_input_tokens` but never sends `cache_control`, which looks
like an easy 90% off the input - it is not. The big stable artefact is the
11,800-char schema, and it travels in `output_config.format`, which is not one
of the three places a cache breakpoint can sit (`system`, `messages`, `tools`).
The system prompt, which *is* cacheable, is ~776 tokens - under the ~1,024 a
prefix must reach to be cached at all. Moving the schema into the system prompt
to make it cacheable would mean giving up schema-constrained output, which is a
much worse trade. `--dry-run` prints both numbers so this does not have to be
re-derived.

**The price table and Fable 5.1 - checked, and not a defect.** The table is
dated 2026-08-18 and carries `claude-fable-5`, not `claude-fable-5-1`, and an
earlier note here called that a silent dead end. It is not silent: the
constructor raises `ConfigurationError` naming the model, listing every priced
model in `known=`, and telling the operator to use a listed one or pass
`price=` explicitly. That is the designed behaviour, and the right behaviour -
**the entry is deliberately not added here, because nobody in this session had
Fable 5.1's published price and inventing one is the exact failure the table
exists to prevent.** Add it from an invoice or the pricing page when the
operator wants that model.

**Not a defect, though it reads as one**: the pass log prints `(assumed)` on
every parsed brief, and `rate_basis_views` is null on 127 of the 131 s1.1 rows
that carry a rate. Checked: all 127 derive their top-level rate from the
per-platform entries, and **340 of 340 platform entries carry their basis**.
Nothing is lost; the word is the shell script's label for "this came from the
platform rows". Left alone.

### The project has skills now, in `.claude/skills/`

Five, each written from something in this file or in the code that has already
cost a session. They are the project's, not a session's, so a new conversation
gets them without being told.

| skill | what it stops happening again |
|---|---|
| `cros-check` | reporting a green suite that ran nothing - 2728/451 skipped and 3178/1 are both exit 0 |
| `cros-stack` | trusting a build log, and rebuilding `worker` into a running pass |
| `cros-reparse` | editing a script bash is reading, and reading a `FAILED` that was a machine kill |
| `cros-llm` | inventing a price, hardcoding a parse strategy, re-deriving the caching dead end |
| `cros-board` | offering the phone back, and the third button |

`scripts/check.ps1` already encoded most of what `cros-check` says, and was
better than what this session did by hand for four attempts. It now runs
**four** steps rather than three, because two things were escaping it:

- **`ruff format` was only ever a `make fmt` target, so nothing failed when the
  tree drifted.** Four files were unformatted on the 30th, three of them added
  that day. `ruff format --check` is now a gate in both entry points, and the
  tree is formatted for the first time that anything has verified.
- **`mypy` was `src` only**, and its config names `packages = ["cros"]`, so a
  file under `scripts/` is checked only when passed explicitly. Now `mypy src
  scripts`, 248 files clean. `ruff check` gained `scripts` too.

**`pytest -q` hides the count, and the reason is in `pyproject.toml`.**
`addopts` already carries `-q`, so a second one makes it `-qq` and suppresses
the summary line - which is why this session kept grepping for a "3178 passed"
that was never printed. Drop the `-q` and pytest says
`3178 passed, 1 skipped in 86.22s`. Written into `cros-check`.

**`mypy tests` is 284 errors in 52 files, and that is a boundary, not a
backlog.** `pyproject.toml` types the `cros` package strictly and leaves the
suite to pytest. The errors are what strict mode always says about test code:
75 `arg-type` (pydantic coerces `rate="1.00"` at runtime), 46 `no-untyped-def`,
45 `union-attr` (`session.get()` is Optional and the test wants to fail loudly),
42 `no-untyped-call`. Closing them would mean 284 edits that make the tests
noisier and some that weaken assertions. **Not attempted. Do not treat the
number as debt** unless the operator asks for typed tests.

### What to run when it finishes

1. **Check by version, not by the pass's own count** - the query in the section
   below. At 15:55 it read 35 `REVIEW_REQUIRED` + 6 `DEDUPED` at `s1.0`, which
   is the 41; the rows at `REJECTED_ETHICAL`, `ACTIVE`, `ABANDONED` and
   `RECOMMENDED` are behind the bump too and this pass does not move them.
2. **Rebuild `worker` and `beat` first.** They are still on the pre-removal
   image, deliberately - recreating the worker would have killed the pass - and
   that is the easiest thing in this file to forget. Then **run
   `reparse_backlog.sh` again**, the real file this time and not the copy: the
   second run is what picks up whatever the sweeper was holding and whatever
   this run stalls on.
3. **Then the re-fetch pass**, unchanged and still the only thing that reaches
   the furniture in the 82 stored briefs: `--refetch-all --host clipping.net
   --limit 2` first, read the summary, then widen. It walks the same campaigns
   the re-parse walks, so not beside it.

### The three things that were not true

1. **The `readable_text` fix had reached one of the two ingresses.** It was in
   `listing_source.py` and not in `site_source.py`, so a declared site still
   handed the parser the furniture. Fixed in `719e606`, with the `<title>` leak
   it exposed. Same shape as three earlier entries in this file, and the reason
   the comment at each of those two lines now names the other.

2. **`pytest tests/integration` exits 0 having run nothing.** Without
   `CROS_TEST_DATABASE_URL` exported, all 456 skip and the summary is green. The
   first "full suite" of this session was exactly that, and it was believed for
   several minutes. It belongs with the `tail` trap and the `.env` drifts: the
   verification did not fail, it lied. Documented in `.env.example`; **count what
   ran, not whether it passed.**

3. **A dropped connection ended the pass that was reading the page** (`3d0e92f`).
   `GuardedReader.read` promises `None` for "every refusal and every failure" and
   keeps it with `except CrosError` - but the *transport* does not raise in that
   vocabulary, so a reset, a refused connection or a DNS failure came out as a
   raw `httpx` exception and surfaced wherever the pages were being walked. One
   page a platform dropped did not cost one page; it ended the walk. The hole sat
   under `scrape_sites` and `poll_listings` too, which walk far more pages than
   they have ever had resets - presumably why nobody had met it. Wrapped at the
   port boundary so all three callers get it.

   **It was found by running the thing, not by reading it.** The re-fetch pass
   was written, reviewed, unit-tested and committed, and the first real page it
   asked for was reset by clipping.net. Neither the seventeen tests nor mypy
   could have found it, because both were speaking the vocabulary the code
   already agreed on. Worth remembering the next time a feature looks finished
   because the suite is green.
### When the pass says 72/72, that is not the same as "none left behind"

`scripts/reparse_backlog.sh` selects `state = 'REVIEW_REQUIRED'`, and
`--reparse` refuses anything else - so a campaign a stall leaves sitting in
`DEDUPED` is not in the next run's list either. The script's "resumable: kill it
and run it again" is true of the campaigns that *succeeded* and not of the ones
that did not, which is the wrong way round.

One stalled this way at 02:11 on the 29th: ollama was unreachable for one campaign
(`Temporary failure in name resolution` on `host.docker.internal` - transient, the
next campaign was fine), and it stayed at `DEDUPED`/`s1.0`. So **check by version
and not by the pass's own count** when it finishes:

```sql
select c.state, r.parser_version, count(*)
from campaigns c join campaign_rules r on r.campaign_id = c.id and r.is_current
where r.parser_version not in ('1.3','s1.1')
group by 1, 2 order by 3 desc;
```

**They are not lost, and the recovery is the sweeper rather than the pass.**
`DEDUPED` is a key of the pipeline's own `STEPS` table, so it is a machine state
and therefore sweepable, and advancing one re-parses it at the current version.
It is just slow: the sweeper's candidate window is `batch_size * 4` = 4 rows,
oldest `state_changed_at` first, one swept per tick.

Which is also why there is a backlog in front of them that is nothing to do with
this pass: 6 campaigns at `DISCOVERED` and 6 at `DEDUPED`, all from **2026-09-26
21:38-23:27**, i.e. from before the twelve-hour outage. They have not moved
because the stack was down for two days and, since it came back, ollama has been
saturated by the re-parse. Expect them to clear on their own once it finishes -
and if they have not, that is the thing to look at, not a re-run of the pass.

**Done, in `3d12d0c`.** `reparse_backlog.sh` now takes `REVIEW_REQUIRED` *and*
`DEDUPED` behind the version, and `--reparse` is idempotent at `DEDUPED` rather
than refusing there, so the pass retries its own casualties instead of shedding
them onto the sweeper. A `DEDUPED` campaign is only taken once it has sat
`STALE_MINUTES` (30), checked in the selection and again per campaign, so a walk
in flight this minute is left alone. Shipped in the worker image on the 29th's
afternoon and running under the 15:55 pass. The paragraphs above are kept
because they are the reasoning, and because the version query is still how you
check.

### The next thing, and it is now built rather than a decision

**Tonight's pass cleans the specs and cannot clean the briefs.** `--reparse`
sends a campaign to `DEDUPED` and the parse runs off the *stored* `raw_brief`
(`campaign_tasks.py`); nothing re-fetches. So `readable_text` reaches only
campaigns discovered after the rebuild, and the 82 clipping.net briefs on file
still average 1635 characters where the same page now reads as 355 - about 78% of
every stored brief is navigation. The pass is still worth its twelve hours: it is
what fixes `rate_basis_views` and the per-100k rate. It just does not fix this.

`cros.cli.review --refetch ID` and `--refetch-all` (`8c7827f`) are what does.
Dry unless `--write`, parked campaigns only, consent read again rather than
inherited from discovery. **`--refetch-all` is one process on purpose**: the rate
a grant promises is kept by a budget living on one `GuardedReader` *instance*, so
a shell loop around the single-campaign form would start a fresh budget per
campaign and keep no promise at all across 82 of them. `reparse_backlog.sh` is a
shell loop safely because re-parsing makes no request; this cannot be.

Nothing has been run against the real campaigns. Start with
`--refetch-all --host clipping.net --limit 2` and read the summary before
widening it, and run it **after** tonight's re-parse finishes rather than beside
it - both walk the same campaigns.

#### A correction, because this file said the opposite last night

The entry here claimed that declaring clipping.net in `site_catalog.py` would
re-discover the platform's whole inventory as new campaigns, on the grounds that
`content_hash` could not dedupe text `readable_text` had made different. **The
content-hash half is true and the conclusion is wrong**, and the thing that makes
it wrong is the check written for exactly this case: `_same_page` matches on the
*canonical URL*, across sources, and abandons the newcomer before it is parsed -
"a different brief for the same page", the defect that burned 1.80 USD in an hour
on 2026-09-08. `test_a_second_route_to_one_page_is_abandoned_before_it_is_parsed`
pins it.

So declaring clipping.net would duplicate nothing - and, for the same reason,
would clean nothing either: every fresh read would be abandoned against the
campaign already on file. It is inert for the furniture problem, which is why
`--refetch` exists and is not an alternative to it. The research still stands and
is still worth doing on its own merits, for discovery rather than repair:

- **The board is the sitemap, not `/campaigns`.** `/campaigns` is a marketing
  page - its streamed payload is `(marketing)/campaigns` and `CampaignsHero`,
  with no slug in it. `https://clipping.net/sitemap.xml` is 122 URLs of which
  **81 are `/c/<slug>` campaigns**, and `/sitemap.xml` is already inside the
  recorded grant's scope. `locations_in()` already reads that shape.
- **No facts and no title from the listing.** A sitemap carries neither. Leaving
  `SiteEntry.title` empty is correct rather than lazy: `site_source.py` falls
  back to the detail page's own `<title>`, so nothing needs inventing from a slug.
- **What it would actually buy** is the 81st campaign and every one after it
  arriving on a timer instead of by hand, which is what `poll_listings` does for
  the platform today at a generic quality. Worth doing, and not urgent.
## 1. The pass could not have worked, and the reason was the image

`--reparse` did not exist inside the container: `cros-worker` and `cros-beat`
were **29 hours old**, built before the parser version bump (`62e6332`). Only
`cros-api` had been rebuilt. So the worker was still parsing as `s1.0` and a
re-parse would have been handed the cached spec straight back - exactly what the
bump was written to prevent. `cros-control` was three days old, which is why the
phone was still printing `per_thousand_views` after that was fixed on the board.

**The lesson is not "rebuild more".** It is that a version number in the tree and
a version number in the running image are different facts, and only one of them
decides what happens. `docker compose exec worker python -c "from
cros.campaign.parsing.sections import SECTIONED_PARSER_VERSION; print(...)"` is
the question worth asking before any pass that depends on a parser change.

## 2. The pass itself (`8dea21d`, `528d434`)

`scripts/reparse_backlog.sh`, one campaign at a time, clipping.net first and
highest rate first - the specs that are *wrong* before the ones merely
incomplete. Measured on the worst on file before writing the loop: **CSGORoll
went from `150` per thousand views to `1.5`**, which is what `$150 per 100k`
means, in 10m26s. The old row stays with `is_current=false`, so the correction is
auditable rather than a number that changed.

**Five calls per campaign, not nineteen**: the ethical review is a cache hit on
`(content_hash, policy_version)`, so only the parse re-runs. At ~10-12 minutes
each the 93 campaigns are an overnight job, and it is resumable by re-checking
each campaign's version and state immediately before sending it.

Two things the first hours taught it:

- **Exit code 0 is not "the spec moved".** A refused step - ollama timing out, a
  rate the plausibility check will not take at face value - is handled rather
  than raised, so the walk returns cleanly with the row untouched. One campaign
  reported `ok -> s1.0 rate=50`. Stalls are counted and named separately now, and
  a stalled campaign is usually left at **DEDUPED**, which is outside this pass's
  own filter: the sweeper picks those up, a re-run will not.
- **`CROS_OLLAMA_TIMEOUT_SECONDS` was not in `.env` at all** (the missing-block
  trap again - it is in `.env.example` only), so the default 300s applied. A
  sectioned parse is five calls at 60-220s each and one went past 300 while a
  test suite competed for the CPU, throwing away a twelve-minute walk. Local
  `.env` now sets 900.
- Two campaigns failed because *this session* rebuilt and restarted the worker
  underneath the pass. Harmless - resumable - but worth knowing that a rebuild
  kills whatever walk is in flight.

## 3. Seventy-nine titles no fix was ever going to reach (`eda13a8`)

`994c2f9` trimmed the site's name off titles arriving from a listing. Campaigns
already stored kept theirs, and nothing was going to rewrite them: dedupe is on
`content_hash`, so the next sweep recognises the page and moves on. **A re-parse
does not do it either** - the title is taken by discovery, before `DEDUPED`.

`python -m cros.cli.discover --retitle` shows, `--write` keeps, and the page's own
title goes to `Campaign.extra.title_as_given` so the trim is reversible without a
fetch. 77 trimmed, and then **the pass found a defect in the trim itself**: two
titles came back unchanged because a spaced hyphen in the middle of a title
matched before the trailing pipe did - the scan runs left to right - and offered
everything after it as the "trailing segment". `Join Clix & Lacy - TapCap x
Clipping Campaign | CLIPPING | CLIPPING` asked whether `TapCap x Clipping
Campaign | CLIPPING | CLIPPING` was the site's name. Fixed, 2 more trimmed, and
no clipping.net campaign on file still carries the word.

## 4. The line under the title was growing it back (`3cf92a5`)

Reading the board afterwards: two rows had a clean heading and, directly beneath,
`Join CSGORoll x Clipping Campaign | CLIPPING | CLIPPING`. That is the *parser's
summary*, and a clipping page's text opens with its own `<title>`, so on a thin
page the model's summary is that title verbatim. **Every campaign the re-parse
reaches would have grown one.**

Trimmed where it is shown, not where it is stored: the prompt's version is the
cache key for every spec on file, so touching the parser to fix a line of
presentation would re-read 93 briefs at ten minutes each. `presentation.py` now
holds both `site_name_of` and `summary_for_a_person`, and the board and the phone
call the same two - the board store's own docstring claimed `site_name_of` lived
there "so the board and the phone cannot disagree" while `campaign_alerts` kept a
private twin of it.

One case is left and it is not this one: a summary that reads `... | CLIPPING |
CLIPPING Beta Clipping Product Blog Contact ...` - the site's navigation, scraped
into the page text and summarised as if it were the brief. That is a scraping
question, not a presentation one.

## 5. Seventeen integration tests were asserting words that shipped away (`34a0d8d`)

`c794a27` collapsed the card to Approve and Reject that morning and claimed a
green suite. That was the **unit** suite, which runs in eighteen seconds; the
integration suite takes fourteen minutes here and had not been run. Seventeen
failures, and they were real: tests looking their buttons up by `RE-EVALUATE`,
`Re-run gates`, `Re-parse the brief`, `Discard`.

The fix is not renaming strings. A label no longer identifies a transition - that
is the *point* of the change - so a test about which transition a press makes now
reads the action off `telegram_actions`, the same row the press reads. Re-parsing
is asserted as "not on the card, and still works when called". And
`test_every_action_is_offered_from_the_state_it_declares` walks an `off_card`
action as *must not be minted* rather than skipping it.

**Four of the seventeen were leftover rows in `cros_test`** from a run that died
that morning - one campaign, one account - so the channel tests counted three
buttons where they seeded two, and `test_campaign_pipeline` failed 37 times on a
duplicate `content_hash`. `tests/conftest.py` warns about this in writing: the
integration fixtures are not read-only. **An aborted integration run leaves a
mine behind**, and the symptom is a `UniqueViolation` far from the cause.

**And one was a fixture that had stopped being true.**
`test_the_parsed_spec_is_stored_and_current` asserted the stored spec is the
model's answer verbatim. Since the per-100k fix it is the answer *plus the unit
the rate was understood in*: an answer stating no unit is read as per-thousand and
`rate_basis_views=1000` is written down. The test says that now, explicitly,
because the other way to make it green is to stop recording the unit.

## Still open

- **The pass is running and wants checking, not watching.** Restarted at 00:31 on
  the 27th with the raised timeout and the stall reporting, **84 campaigns still
  behind** (nine had moved: seven by the first run, the rest by the sweeper).
  `grep -E '^[0-9]{2}:' reparse_20260927.log` is the progress; `STALLED` lines are
  the ones to read, and campaigns left at `DEDUPED` are the sweeper's now. A
  `docker compose build` or a reboot kills the run - it is resumable, so relaunch
  it rather than reasoning about where it stopped.
- `rate_basis_views` is `None` at the top level whenever the rate came from
  `platform_rates` - documented in `rules_spec.py`, and the per-platform entries
  each carry their own. Worth knowing before reading a spec and concluding the
  unit was not recorded.
- The clipping.net summaries are page chrome on the thin pages. A scraper that
  drops navigation before the parser sees it would fix the cause; the trim only
  fixes the tail.
- `site_catalog.py` still declares two sites where three domains are permitted;
  clipping.net and whop still go through the generic `poll_listings`.
- Everything the twenty-fifth session left open that is not above.

---

**Verified at the end of the session, not claimed**: 2377 unit tests and 455
integration tests green against a real Postgres, with nothing else running
against the machine - and that last clause is load-bearing. An earlier reading of
"green" came from `pytest ... | tail`, whose exit status is `tail`'s and therefore
always 0. This file has warned about that pipe for a month; it caught this session
anyway. Redirect to a file, then read `$?`.

---

**2026-09-26, twenty-fifth session: seven commits, all of them about what a
person actually reads. A rate printed as a constant's name, a title that said
the site's name twice, a score on one parked campaign out of eighty-two, four
verbs on a card where the operator wanted two - and then the board was given a
button that goes and looks, and eyes to notice what it found.**

## 1. The card's own words (`8db4c0d`, `994c2f9`)

`_rate_cell` knew one phrase - "per 1k" for anything ending in CPM - and fell
back to `payout_model.lower()` for every other model the enum holds, so the
clipping campaigns printed **`per_thousand_views`** at the operator, beside the
figure that gives it meaning. `_PAYOUT_UNITS` now names each model in the words
a person would use; an unmapped model reads as its own name with the underscores
removed, deliberately awkward rather than quietly borrowing a neighbour's unit.
`payout_unit_phrase` sits beside `PayoutModel` rather than in the board, because
the first version of this fix landed on the board only and left the phone
printing the constant for the same number (`c794a27` moved it).

Titles: every clipping.net campaign read `... | CLIPPING | CLIPPING`, the site's
boilerplate twice, on the line read first, next to a card that already names the
site. `without_site_name` drops a *trailing* segment only when it matches the
host's own name ignoring case, spacing and punctuation - "CLIPPING" goes, "Dear
Van Gogh Clip" stays, nothing in the middle is touched, a title that is only the
site's name is left alone because a poor title is still the one the page gave,
and a hyphen without spaces is not a separator.

## 2. One navigation bar on four pages (`ea28378`)

The clip queue offered "Campaigns / Money / JSON" - its own names for two of the
four pages, no route to Accounts at all - while the board and accounts page drew
four links in a sticky header and the ledger drew four somewhere else. A link
was replacing the navigation instead of moving within it. `NAV_PAGES` is the
list, `_nav` draws it, `_NAV_CSS` styles it, four pages call the one function,
and adding a page is adding a line. Raw endpoints sit at the far end in a
monospace face, and "Status" is `status.json` now, because it read like the pages
beside it and dropped whoever pressed it into JSON on a white background.

## 3. The parse cache had to be told the fix existed (`62e6332`)

The per-100k division from `1979018` reached **nothing already on file**: the
cache is keyed on the parser version string, so any brief read before it was
handed its old spec straight back - the rate a hundred times too high included,
and a `rate_basis_views` that could not have been there. `1.2` -> `1.3`
monolithic, `s1.0` -> `s1.1` sectioned, bumped independently because they answer
different questions and must not collide in that cache.

## 4. "y a pas tous des scores sur eux" - 81 of 82 (`58ba180`)

True, and not the engine's fault: `_view` and `board.row()` both read the row the
*scoring gate* writes, and a campaign parked before that gate has none. All 82 at
`REVIEW_REQUIRED` had a parsed spec the whole time, and `preview_score` - pure,
writing nothing - had existed since the CLI needed it. The board was never
asking. It asks now on both surfaces: **5 scores became 92 of 122 rows**, the
remaining 30 being campaigns nobody has read, which have no spec to price and
say so where the rate would be. `estimate_score` is the session-sharing half, so
sixty rows are sixty computations on one connection. `score_is_estimate` travels
on the view, because a stored score is an audited artefact pinned to the content
hash it judged and an estimate is arithmetic on the spec as it stands - the same
when reading a rate, not the same when arguing about a decision six months later.

## 5. "je veux seulement ces deux la" (`c794a27`)

Approve and Reject existed only at `RECOMMENDED` - 3 campaigns of 124 - and the
82 parked ones were offered "Re-run gates", "RE-EVALUATE", "Send back for
re-parsing" and "Discard". **The one that looked like approval also did
nothing**: the ethical review is cached on (content_hash, policy_version), so a
release naming no finding re-ran the gate, met the identical verdict and parked
the campaign again. It was not broken, it was looping.

The vocabulary is two words now. From `REVIEW_REQUIRED`, "Approve" is the
clearance where a finding is on file and the bare release where there is none -
the clearance supersedes, so the word appears once - and "Reject" is what
"Discard" was. What it must never have become is a third path past the gates:
every minted token still names a transition whose target is a gate or an
abandonment, asserted by `test_no_card_offers_a_way_past_the_gates`. The
clearance still asks its question, because `clear_findings` refuses an empty
reason on purpose - in six months that sentence is the only record of what was
checked - so the sentence arrives prefilled in the box rather than applied behind
the button, and what reaches the audit trail is something the operator saw and
sent. `suggested_reply` is offered for exactly that one question; every other
reply is a *fact*, and a prefilled fact is a guess wearing the operator's
authority. Re-parsing left the card and stayed reachable: `ActionSpec.off_card`
marks a transition that is legal but is not a decision about the campaign, and
`cros.cli.review --reparse` is how it is reached.

## 6. Refresh, and noticing (`7d8b6da`)

The scraping has run by itself since `79e1fe8`, once a day - right for a machine,
wrong for a person who has just heard of a platform. Bringing a sweep forward
meant somebody else's shell, and learning what it found meant pressing F5 on the
chance that it had.

- **`POST /board/refresh` runs what beat runs.** `discovery_runs` is the single
  table of sources: beat derives its schedule from it and a press dispatches the
  enabled ones, so "what the timer does" and "what the button does" cannot drift
  into two answers. A switched-off source is *reported*, not silently skipped -
  "found nothing" and "nothing was looked at, because the mailbox is off" are
  different facts. Dispatch is by name and the names are asserted against the
  registry, because an unregistered name is a message the worker discards: a
  button that says "looking now" and looks at nothing. It decides nothing -
  ingest, dedupe, parse, stop where a human is owed a decision.
- **`GET /board/pulse` is one group-by and two aggregates** against a fingerprint
  baked into the page at render time. Deliberately not `/board.json`, which is
  sixty rows each carrying a spec lookup, a score lookup and an estimate priced
  on the spot - asking that every fifteen seconds to learn whether a sixty-first
  campaign arrived would price the whole board to answer yes/no. The tab reloads
  rather than patching rows in, because every row is rendered on the server and a
  client re-deriving any of it would be a second renderer. It waits while a card
  is open or a field is half-typed: one of those inputs is a clearance reason.
- The bug that fell out of reading the page: the board interpolated its own
  `<nav>` *inside* the `<style>` block, mid-rule, so the page that matters most
  drew no navigation while the other three drew theirs. Every existing test
  called `_nav` directly and so saw nothing; the new one asserts the bar is in
  the body of all four rendered pages.

Verified live: a press named both sources read and the one that is not, the
worker took all three tasks with no "unregistered", `poll_listings` ingested 25
and `scrape_sites` 2 with 48 duplicates and 0 failures, and the board went
126 -> 153 with the fingerprint moving - an open tab reloading itself. 3308
tests, 29 of them the board against a real Postgres; ruff and mypy clean.

## 7. Then the stack sat dark for twelve hours, and this is the trap

Picked up the evening of the 26th and found **one container running: `control`.**
`api`, `worker`, `beat`, `postgres`, `redis` and `minio` had all exited around
10:40 - the minute of the last commit - and had not come back, through a reboot
that brought Docker Desktop and `control` up by themselves.

The twenty-fourth session's note says the containers "come back by themselves
once the engine is up". That is true of a crash and of an engine restart, and
**false after a session-end `docker compose stop`**: a manual stop marks the
container stopped, and `unless-stopped` means exactly what it says. `control` was
the one left running on purpose, so `control` is the one that returned - the
evidence looked like a restart policy working while the automation it exists to
watch over was switched off.

So the discovery that runs on a timer did not run today after 10:40. Nothing was
lost - the schedule is on the `beat-schedule` volume and the next window is
tomorrow morning - but the shape is the project's recurring one: no error
anywhere, and the thing simply did not happen. **End a session with
`docker compose up -d`, or with nothing at all; never with `stop`**, and when a
session opens read `docker compose ps -a` rather than `ps`, because the services
that matter are the ones `ps` does not list.

Brought the stack back up this evening and confirmed it from outside: all nine
services up, the four health checks green, `/ready` 200 with postgres, redis and
storage all ok, `/board` 200, `/board/pulse` serving a fingerprint over 153
campaigns - 96 waiting, 149 open, 51 unread - and `ollama` answering on the host
with `llama3.1` loaded.

## Still open

- **The re-parse pass is the biggest concrete loose end, and the one blocking
  honest numbers.** Every spec parsed before `1979018` carries no
  `rate_basis_views` and, where the page quoted per-100k, a rate that may be a
  hundred times too high; the version bump in `62e6332` means a re-parse will now
  actually produce a new spec rather than the cached one. `cros.cli.review
  --reparse` is the route. It is ~19 model calls per campaign at roughly a minute
  each against the local 8B, so 150 campaigns is not an afternoon - it wants
  batching and a decision about which campaigns are worth the hours.
- Older campaigns' `raw_brief`/`unparsed_clauses` still hold scraper leftovers
  from before `ContentRewards.brief_from()` worked; the same pass would clear it.
- The catch-all's calibration on an 8B model remains a soft, ongoing question,
  and the twenty-third session's residual stands: it can land on
  `REVIEW_REQUIRED` grounded in a real fact from the brief, which is what that
  state is for.
- `DEPLOY.md` still predates the local model - 2 ARM cores cannot run
  `llama3.1:8b`, so moving to the Hetzner box means paying per brief again. The
  laptop being on is what the automation costs instead.
- Whop and clipping.net are still read through `poll_listings` rather than a
  declared scraper; `site_catalog.py` has two entries and three domains are
  permitted.
- Vyro: still no reply (sent 2026-09-21). `cros_test` still holds ~3.5k leftover
  clips; the Drive token is still dead.
- Email ingestion (see "The three upgrades") is still the next thing to build,
  and `discovery_runs` now has the row shape for it - the mailbox is the source
  `/board/refresh` already reports as switched off.

---

**2026-09-25, twenty-fourth session: the rate was being read in the wrong unit,
and then the operator said the scraping still was not happening by itself. It
was not. Nothing had ever scraped on a timer.**

## 1. "$80 per 100k views" was reaching the board as 80 per thousand

Every clipping.net page prints its rate that way. Asked to convert it itself,
`llama3.1:8b` answered 0.80 on six real campaigns out of eleven and left 80, 60
and 50 standing on the other five - a hundred times the true rate, on the figure
every downstream number is built from and the one the operator's eye lands on
first.

Not a prompt that needed sharpening. The schema now asks for the two facts the
page actually prints - the amount, and the views it is printed against - and
`sections.per_thousand()` does the division once, the same way for every brief,
on both parser paths (`_converted_rates` is the monolithic path's half).
`PayoutTerms.rate_basis_views` keeps the printed unit on the spec so a figure
can be traced back to the words on the page; it is provenance, never arithmetic,
because converting in a validator would divide again every time a stored spec
was loaded back. A rate coming out above 25 per thousand is refused rather than
kept at face value - an unquantified payout parks the campaign for a human,
which is what CROS already does with a brief that states no rate.

Committed as `1979018`. 2809 tests green, ruff and mypy clean.

## 2. "je veux que le scrapping sera fait auto sans ton intervention"

Said mid-session, and it was right. **`scrape_sites` had fired zero times since
it was put on a timer on 2026-09-21.** Four separate reasons, each hiding the
next, and all four are fixed:

1. **Beat's schedule file lived in the container.** `PersistentScheduler`
   remembers when each entry last ran; forgetting, it starts the 24 hours again
   from boot. On a laptop rebuilt most days that is a daily job that never once
   runs. It is on a named volume now (`beat-schedule`), created in the Dockerfile
   so the volume inherits `cros` ownership - a directory the entrypoint makes at
   start-up gets a root-owned volume and beat dies with `Permission denied` on
   its own schedule file, which is exactly what happened on the first attempt.
2. **Docker Desktop did not start at login** (`AutoStart: false`), so a reboot
   ended everything. A logon scheduled task starts it now - "CROS - start Docker
   Desktop at logon"; the containers already carried `restart: unless-stopped`
   and come back by themselves once the engine is up. Remove it with
   `Unregister-ScheduledTask` if it is ever unwanted.
3. **Discovered campaigns then sat at DISCOVERED for ever**, because
   `CROS_SWEEPER_ENABLED=false` and `sweeper_kinds` excluded `campaign`. Both
   changed - and the exclusion's *reason* was replaced rather than overridden.
   Campaigns were left out because the parser and the ethical gate call a model
   that bills; a timer doing that burned 1.80 USD in an hour on 2026-09-08. That
   is a fact about the **provider**, not about a list somebody has to remember,
   so `sweep_tasks.kinds_from` now drops campaigns whenever the configured model
   bills, whatever `CROS_SWEEPER_KINDS` says. With `ollama` wired the whole
   pipeline runs free and unattended; pointing `CROS_LLM_PROVIDER` back at
   Anthropic stops campaign sweeping by itself, with a log line saying so.
4. **Two platforms with written consent were read by nothing.** Three grants and
   three crawl plans are on file - clipping.net, contentrewards.com, whop.com -
   but the *site registry* (`site_catalog.py`) declares only contentrewards and
   vyro, and the other path that covers the rest, `poll_listings`, was switched
   off. So the 25 clipping.net campaigns on file had all been put there by hand.
   `CROS_LISTING_DISCOVERY_ENABLED=true`, daily, to match the site sweep and the
   operator's own words ("scrape every 24h, new campaigns only").

Two smaller things the arithmetic forced: `CROS_SWEEPER_BATCH_SIZE=1`, because a
campaign walk against the local 8B is nineteen model calls at roughly a minute
each, and the sweep task carries its own 60-minute limit - the app-wide 30 is
right for a render that has hung and wrong for a walk that is merely long.

**Verified live, not from a plan.** One `scrape_sites` by hand: 11 new campaigns,
39 duplicates recognised, 0 failures. One `poll_listings`: 25 ingested, 0
failures - the first time anything automatic read clipping.net. Then beat
dispatched `sweep` on its own at 16:40:35 and again at 16:50:35, the worker took
each one and went straight into a model call. 90 campaigns on file before the
sweep, 78 of them at `REVIEW_REQUIRED` waiting on a person.

## 3. "pq y a encore des message vers le telegram bot???"

Three senders, and the campaign alert everyone remembered turning off was not
the one talking. `CROS_NUDGE_ENABLED` (backlog digest, every 30 minutes) and
`CROS_ANNOUNCE_ENABLED` (says "a campaign was found", among other things) were
both still true, and announcements are per campaign found - so turning the
scraping on above would have meant thirty-six messages about work nobody has to
do anything about yet. Both off.

**The `control` container is deliberately still running.** It no longer sends
anything, but the phone still answers `/queue`, `/waiting` and every command,
and it still carries the kill switch - which is a safety surface, not a
notification channel.

## Still open

- **The board is the only place the work is now visible.** Nothing pushes any
  more, on purpose. If that turns out to be too quiet, the half worth
  interrupting for - a payout landing, a post going live - is inside
  `CROS_ANNOUNCE_ENABLED` with no separate switch of its own.
- **`DEPLOY.md` predates the local model.** It describes a 4 EUR/month Hetzner
  box and assumes Anthropic; on 2 ARM cores `llama3.1:8b` is not a runnable
  option, so moving CROS to that box today means paying per brief again. The
  laptop being on is what the automation costs instead. Worth a decision, not a
  default.
- **Whop and clipping.net are read through `poll_listings`, not the site
  registry**, so they get generic listing treatment rather than a declared
  scraper. `site_catalog.py` has two entries; three domains are permitted.
- Older campaigns' `raw_brief`/`unparsed_clauses` still hold scraper leftovers
  from before `ContentRewards.brief_from()` worked; cleaning them needs a
  deliberate re-parse pass. **Every spec parsed before today also carries no
  `rate_basis_views` and, for any page quoting per-100k, a rate that may be a
  hundred times too high** - the same re-parse would fix both.
- Catch-all calibration on an 8B model is a soft, ongoing tuning question.
- Vyro: still waiting on a reply (sent 2026-09-21).
- `cros_test` still holds ~3.5k leftover clips. The Drive token is still dead.
- **`beat` is up.** That sentence has read "down, deliberately" for three
  sessions; it is the thing this session changed.

---

**2026-09-24, twenty-third session: the ethical gate's "defers on almost
everything" item, open since at least the twenty-second session, took two
passes - the first landed on unit tests alone and did not actually work.**

`EthicalGate`'s `single` strategy hands a local model every policy category
in one question and tells it to prefer `REVIEW_REQUIRED` whenever unsure - a
local 8B model given a dozen categories at once is unsure of *something* on
almost every brief. Confirmed against a music-clipping campaign that came
back flagged for "may involve promoting speculative assets, such as
cryptocurrency", which its brief never mentions anywhere. Same wall
`sections.py` already documents for brief parsing: the size of the question,
not the size of the model.

**First pass** (`67e7053`): a new `sectioned` strategy, asking one closed
yes/no/unsure question per policy category - each call seeing only that
category's own name and rationale, never the other twelve - plus a catch-all
question for whatever none of them cover. Severity for a `YES` read off the
category's own verdict, never invented by the model. Routed the same way
`CROS_LLM_PARSE_STRATEGY` is: `CROS_LLM_ETHICAL_STRATEGY=auto` gives
`sectioned` to a local model, `single` to a hosted one. 29 tests, full suite
green, ruff/mypy clean. Committed on that alone, same as parsing's own
`sectioned` strategy was - except parsing's had been shipping in production
for a while already; this had never touched a real model.

**It didn't work.** Docker Desktop was down at the start of this session;
brought it up specifically to check this before calling it done. Rebuilt
`cros-worker`, confirmed it wired to the real `ollama:llama3.1` already
running on the host, then read a real `REVIEW_REQUIRED` campaign's actual
brief straight out of the database - "MUSIC $$$ - Late Checkout by Passive",
the same one from the original bug report - and ran
`EthicalGate.review(strategy="sectioned")` against it directly, read-only, no
campaign state touched. `single` reproduced the bug exactly, live:
`speculative_assets` REJECT-flagged on a brief with no mention of crypto
anywhere. `sectioned` was no better, just differently bad: every one of the
13 categories came back UNSURE rather than one bogus YES, landing on
`REVIEW_REQUIRED` all the same. The category prompt's own rule said
"vagueness about this category is UNSURE, not NO" - and a brief that never
brings a category's subject up at all is not vague about it, it is silent,
but the model couldn't tell the difference either way.

**Second pass** (`65a4a91`), three prompt fixes, each caught by re-running
live against real briefs after the last one stopped being enough:

1. Category prompt: NO is now the default; UNSURE only when the brief
   actually raises the category's own subject without enough detail to
   resolve it. Fixed all 13 per-category calls - confirmed by rerun, no
   category answered UNSURE or YES on the ordinary brief afterward.
2. That just moved the hedging to the catch-all call, which reused the same
   "prefer REVIEW_REQUIRED whenever unsure" phrasing and started inventing
   new generic reasons ("advertiser not named", "product not spelled out").
   Rewritten to scope it to problems of the *same serious shape* as the named
   categories, with an explicit list of what a terse brief being terse is
   never itself a reason to flag.
3. Caught testing a second campaign ("Social Commerce News (Podcast)"):
   `conventional_insurance` came back YES with reasoning "confirming the
   deterministic layer's verdict" - except no deterministic layer had
   flagged anything for this brief (it contains the word "insurance"
   nowhere). The category prompt's rule 5 asserted "a deterministic layer has
   already run and its verdict is final" unconditionally on every call,
   which the model read as license to claim a finding that didn't exist.
   Reworded to name the actual tell - the "DETERMINISTIC LAYER ALREADY
   FLAGGED" section in the user message - and say its absence means nothing
   to confirm.

Re-verified after all three: both real campaigns' category calls come back
clean (no bogus match, no phantom deterministic agreement). One soft residual
remains, and it is not a bug the way the above were: the catch-all can still
land on `REVIEW_REQUIRED` grounded in an actual, specific fact from the brief
(a real payout gap between top and average clippers, on one of the two test
campaigns) rather than invented or vacuous vagueness. Whether that particular
judgment is right is a policy call for whoever releases the finding, not a
prompt defect - it is what `REVIEW_REQUIRED` is for. Not chased further this
session; five live rebuild-and-rerun cycles (each ~10-25 minutes on this 8B
model) is a reasonable stopping point, not a claim that catch-all calibration
is finished.

Five `cros-worker` rebuilds this session, all against the real stack, no
shortcuts through a fake. Full suite green throughout, ruff and mypy clean
after every prompt edit. `CROS_LLM_ETHICAL_STRATEGY` is still unset in `.env`
(defaults to `auto`, which resolves to `sectioned` against `ollama` here) -
left that way rather than pinning it, since `auto` is the intended steady
state.

**Same session, three more asks: the board's design, an earnings entry, a
connected-accounts page** (`8e18930`, `a375c25`, `a441746`).

First pass added `last_update` (off `Campaign.state_changed_at`) and
client-side platform-filter chips to the board, plus a CSS refresh - shipped,
then told directly it still looked wrong, specifically a grid of separately
shadowed boxes ("les box sont en parallele"), and to look at a named
reference: ClipRadar, the operator's own account, already signed in.
Screenshotted both its marketing site and its real authenticated app (the
campaign feed, `/dashboard/accounts`, `/dashboard/profit`) rather than
guessing from "dark and green". Rebuilt the board around that: `.grid` went
from a CSS grid of bordered/shadowed cards to one panel holding every row,
hairline-separated - the direct fix for "en parallele" - near-black palette,
one mint accent used only for the active state and the rate figure, small
coloured dots per platform, title and rate sharing a line via CSS Grid
placement with no markup change (`_card`, `_rate_cell`, `_pill`, `_chips`
kept their exact output shape; all 24 existing tests never needed touching).

"Earnings" turned out to already exist - `/dashboard` is CROS's ledger:
renamed in every nav bar rather than built again, so there is one truth about
the money, not two. "Connected accounts" did not exist: new `/accounts`,
deliberately read-only (`cros.cli.accounts --add` and `--set-health` are how
an account is actually linked and its health actually asserted, per SPEC 29 -
a page with a "Connect YouTube" button that called nothing real would be
exactly the "control that draws but does nothing" defect the README has a
section about). Caught one live-only bug testing it against the one real
account on file: the handle rendered `@@joker-e6t9b` because the stored
handle already carries its own `@`; fixed, reverified.

Then told the copy itself was still wrong, in the same message as a real
data question ("earnings shows zero"). Checked both rather than assuming:
the zero is real (`spent_actual` $2.90, `received` $0.00, 3 live posts,
nothing credited by any platform yet - confirmed nothing in the CSS pass
touched ledger computation). The flag was the real defect: 61 of 65 currently
parsed campaigns carry `needs_review`, and the collapsed-card text said "the
brief was not fully understood" for all of them. Traced it rather than just
rewording: most of the time the parser is working exactly as designed
(AiXFunded's 15 "unparsed clauses" are real brief-specific obligations - a
bio link, an overlay, a pinned-comment format - while its `minimum_views` and
`rate` came through correctly; `rules_spec.py` says outright that this is
what `unparsed_clauses` is *for*, and `risk:unparsed_clauses` was already
acknowledgeable with a board button - "I looked - this flag is a false
positive" - already wired). On some older campaigns it is genuine scraper
leakage - `raw_brief` holding page furniture, "Sign in", entire leaderboard
tables - but simulating `ContentRewards.brief_from()` (`sites.py`) against
the actual stored text showed the scrape-time fix already works; those rows
just predate it, and fixing them needs a re-scrape or a re-parse, both a real
cost this session did not spend without being asked. Either way the label was
wrong, so it changed: `board.py`'s flag now reads "N extra clause(s) to read"
off the real count, and the matching risk factor's label in `risk/engine.py`
changed the same way - severity stays HIGH on purpose, only the sentence was
dishonest.

**Still open:**

- Catch-all calibration on an 8B model is a soft, ongoing tuning question,
  not a fixed bug - revisit if it keeps landing on REVIEW_REQUIRED for
  reasons a human reviewer would wave through.
- Older campaigns' `raw_brief`/`unparsed_clauses` still hold scraper
  leftovers from before `ContentRewards.brief_from()` worked - the fix is
  live for everything ingested from now on; cleaning the existing rows needs
  a deliberate re-scrape or re-parse pass, not attempted this session because
  it costs real money (hosted) or real hours (local model) per campaign.
- Vyro: still waiting on a reply (sent 2026-09-21).
- `cros_test` still holds ~3.5k leftover clips. The Drive token is still dead.
- `beat` is still down, deliberately.

---

**2026-09-23, twenty-second session: `/board.json` was 500ing on every campaign
with a computed expected value, and had been since the board shipped.**

Picked up mid-audit: a prior pass through `_score_json` had already found and
fixed the `confidence` defect (committed as `57a9a81`) and left an uncommitted
fix for a second one - `expected_value` is a `Money` on the domain
`CampaignScore`, not the bare `Decimal` every other field here is by the time
`board_store` hands it over, and `_num()` was calling `float()` on it directly.
Verified against the running `api` container before doing anything else: the
traceback was live, `float() argument must be a string or a real number, not
'Money'`, on the first campaign in the queue with a score. Not a theoretical
bug - the endpoint was down for anyone past the first unscored row.

Finishing that audit rather than just landing the one fix found a third
defect in the same function, same shape, no test catching it either:
`"decision": str(getattr(score, "decision", ""))` reads an attribute that has
never existed on `CampaignScore` - the field is `verdict`. `getattr` with a
default doesn't raise on a typo, it just answers `""`, so every card's
decision has silently been the empty string since the board shipped. Fixed to
read `verdict`, with its own regression test - `_score_json` now has full
coverage on all four of its fields where it had one before.

Both fixes are one commit (`5e546a1`): 3207 tests green, ruff and mypy clean,
`api`/`control`/`worker` rebuilt and recreated. Confirmed live:
`/board.json?bucket=all` now returns real verdicts (`VIABLE`, `UNSCOREABLE`)
and numeric expected values instead of a 500.

**The shape to remember, again:** `getattr(obj, name, default)` on a known
dataclass is never the right tool - it turns a typo into a silent wrong
answer instead of an `AttributeError` at the call site. Every field in
`_score_json` should read the attribute directly now; if a fifth one needs
adding, resist reaching for `getattr` with a default to do it.

**Still open, unchanged from last session:**

- The ethical gate still defers on every campaign; each needs one tap. Policy
  decision, not a bug.
- Vyro: still waiting on a reply (sent 2026-09-21).
- `cros_test` still holds ~3.5k leftover clips. The Drive token is still dead.
- `beat` is still down, deliberately.

---

**2026-09-22, twenty-first session: the operator said the phone was sending the
same campaigns twice and asked for a board instead. It was not a bug, and the
board is the right answer anyway.**

The complaint first, because it is the one that was true. Nothing was sending
duplicate *campaigns*: the database holds 65 campaigns with 65 distinct content
hashes and no repeated URL. What the phone was sending was **two cards per
campaign** - one when a sweep finds it, one when somebody pays to read its
brief - which `campaign_alerts.py` documents as "the intended shape, not a
duplicate". The intent is defensible and the experience is not: with 57
campaigns queued to parse, the second card is fifty-seven more buzzes for
campaigns the operator has already seen once.

So `CROS_CAMPAIGN_ALERT_ENABLED=false`. The channel is off, not deleted; the
phone still answers `/queue`, still takes every decision, and still carries the
kill switch. **What replaced it is a page.**

## The board

`/board`, served by the same API as `/dashboard`, on `127.0.0.1:8000`.

- Every campaign at once, as cards: the rate where the eye lands, the payout
  model, the platforms, the pool, the minimum views, the site it came from, the
  state as one of three colours, and what the *listing* claimed under a
  disclosure.
- Six buckets - open, needs you, unread, live, closed, all - counted at one
  instant, and a title/advertiser search.
- **Decide** on any card opens the campaign's real control-plane card and its
  real buttons.
- `/clips` is the same idea one page on: the clip queue with each video
  **playable in place**.
- `/board.json`, `/board/clips` for anything that is not a browser.

**It decides nothing.** That is the whole design and it is worth restating:
`cros/control/web.py` is a third transport in front of `ControlPlane` - the
phone and the CLI are the others - and every button the page draws was minted
by `present()`, is spent by the same one-shot token, refused by the same kill
switch, recorded in the same audit table. There is no rule in `api/board.py`;
it asks the control plane to present a campaign and renders what came back.
Which is why the page's text and the phone's card are the same string.

Three pieces make that work, and each is small:

- **`WebNotifier` collects instead of sending.** A page is not a chat: the
  answer to a press is the HTTP response. It mints real `(chat_id, message_id)`
  pairs, so a question the control plane asks - a clearance reason, a post URL -
  is routed back exactly as the phone's replies are.
- **`fetches_media_urls` on the notification port.** A clip card uploads bytes
  because *Telegram* cannot fetch a bucket on loopback. A browser on this
  machine can, so it is handed the presigned link and plays it. Declared on the
  port rather than sniffed, because the alternative is a caller asking "is this
  the Telegram one".
- **An anti-CSRF header, not a login.** Loopback stops a stranger; it does not
  stop somebody else's tab aiming *your* browser at this port, and this page
  changes state. Every mutating route wants `X-CROS-Board`, which the page is
  served with and no cross-origin script can read or set. Unset in the
  environment it is minted per process, so there is nothing to configure and a
  tab open across a restart just needs reloading.

Who the board acts as is `CROS_CONTROL_OPERATOR_IDS`' lowest id - the same
allowlist, deliberately, so there is one answer to "who may decide things".
(Named `CROS_TELEGRAM_ALLOWED_USER_IDS` when this entry was written; renamed
on the 29th with the transport, and the board's own 503 was still printing the
dead name until the 30th.)

## Two defects the board found, both older than it

**1. A press against a dead broker said nothing.** `_advance` logged the
failure and returned. So the card said the campaign had moved - true - and
nothing was ever queued to carry it on, which nobody was told. That is this
project's oldest defect shape (*on file, never shown*) and it is worse here
than usual, because the operator's next move is to wait for a result that is
not coming. The refusal is now appended to the message the press hands back, so
it reaches the phone's toast and the board's status line without either
learning what a broker is. `PressOutcome.dispatched` carries the fact for
anything that wants it. The answered-question path got the same sentence, for
the same reason.

**2. That press took 64 seconds to fail.** Measured, from the board: Celery's
redis *result backend* retries twenty times at a second each, and one `.delay()`
from a process that could not reach Redis sat there for over a minute. An HTTP
request taking a human decision is not the place for that. `celery_app.py` now
bounds the connect (3 s) and the backend's retry policy (3 attempts) and the
publish policy (2). **The worker's own broker read is deliberately left
unbounded** - a worker blocks on the broker by design, and a `socket_timeout`
there would cut the long poll it lives in.

## Three things about this machine that were wrong

- **Redis was not published to the host.** `docker-compose.override.yml`
  published Postgres and MinIO for host-venv runs and not the broker, so any
  decision taken from the host queued nothing. It is published now, same
  loopback binding, same reasoning as the other two.
- **The containers could not reach Ollama.** `ollama_base_url` defaults to
  `localhost:11434`, which inside a container is the container. So the worker's
  every parse would have failed with a connection refused nobody sees - because
  the walk that fails is one nobody ran by hand. `.env` now names
  `http://host.docker.internal:11434` (verified from inside a container), and
  host runs override it back to `127.0.0.1`.
- **`api` and `worker` were on stale images**, as the last session left them.
  Both rebuilt and up; `control` restarted to pick the alert switch up.

## Where the 57 campaigns are

Queued to the worker, two at a time, parsing against the local 8B on CPU at
roughly four to six minutes each. That is hours, and it is free. The board
fills as they land - no card, no buzz, nothing to dismiss. Check
`docker logs cros-worker-1` and the `unread` bucket's count.

The overnight batch the last session left running had managed **three**
campaigns before it died with the terminal that started it; that is why 55 were
still `DISCOVERED` this morning. Nothing on this machine runs walks on a timer,
so the right home for a long parse is the worker, which is where it is now.

## Still open

- **The ethical gate still defers on every campaign** and each needs one tap.
  Unchanged, and still a policy decision rather than a bug - see the note in the
  session below. It is one button on the board now instead of one on the phone.
- **Vyro: still waiting on a reply** (sent 2026-09-21). Nothing reads vyro.com
  until one arrives and a grant is recorded.
- `cros_test` still holds ~3.5k leftover clips. The Drive token is still dead.
- `beat` is still down, deliberately: nothing on a timer may spend money.

---

**2026-09-21, twentieth session: nothing had been able to move for days, and the
reason the local model "could not parse a brief" was that it was being asked one
question with forty answers.**

Three failures, stacked, each hiding the one under it. All three are fixed, and
every fix was verified against the live database and a real campaign page rather
than against a plan.

## 1. No walk could start at all

`walk_lock.claim_walk` asks for `isolation_level="AUTOCOMMIT"`, and psycopg
refused it every time: *can't change 'autocommit' now: connection in transaction
status INTRANS*. The cause is in `session.py`, three lines older than the lock -
the `connect` listener sets `statement_timeout`, `lock_timeout` and the time zone
through a raw cursor, which **starts a transaction**, and a brand-new connection
goes straight from that listener to its caller without the pool's reset ever
running.

The lock is claimed before any step runs, so this stopped **every** campaign,
asset and clip walk in the process. It is why 59 campaigns sat at `DISCOVERED`.
The listener now commits before handing the connection back.

**The shape to remember:** the walk reported an error, but only to whoever ran a
walk. Nothing runs walks on a timer here, so nothing said so for days.

## 2. Ollama was answering 500 to everything, and the reason is not in the error

`The local Ollama server failed` on every call. The log
(`%LOCALAPPDATA%\Ollama\server.log`, never the HTTP response) says why:

```
ggml_vulkan: device Vulkan0 does not support 16-bit storage.
llama-server process has terminated: exit status 0xe06d7363
```

**The GPU driver on this machine is 442.23, from early 2020** - far below what
Ollama's `cuda_v12`/`cuda_v13` runners need. So Ollama never saw the card through
CUDA at all, discovered it through **Vulkan**, and ggml-vulkan aborts on a Turing
card whose Vulkan driver reports no 16-bit storage.

`OLLAMA_VULKAN=0` and a restart. With no GPU backend it runs on CPU: ~12 tok/s on
the i7-10750H, about 4-5 minutes per campaign across the five calls below, still
free. Updating the driver would get the GPU back and is an overnight download on
this link. It is not required.

## 3. And a failed parse was being written down as a campaign with no terms

`parse_campaign` recorded every `ProviderError` as "a spec that understood
nothing". For an unusable *answer* that is the truth. For an unreachable server it
is an outage wearing a verdict's clothes - and it does permanent damage, because
the row is keyed on `(campaign, parser_version, content_hash)` and the cache hit
at the top of the same function hands that empty spec back for ever. **One
crashed model permanently cost a campaign its terms**, and on the phone the
result is indistinguishable from a brief that states none.

`ProviderUnavailableError` and `ProviderCreditError` now raise. The walk stops at
`DEDUPED` with the outage as its error, exactly where a retry picks it up.
`ProviderCreditError`'s own docstring has said this since 2026-09-08; this is the
line that obeys it.

---

## The parse: the wall was the size of the question

With the server up, `llama3.1:8b` handed the whole 12,000-character `RulesSpec`
schema returned **every field null** and copied the page's own sentences into
`unparsed_clauses` - which is what `config.py` warned about and why it documents
`qwen2.5:14b` as the floor. The same model, same page, same temperature, asked
*one narrow question per topic* returned every figure correctly.

So the 14B-vs-6GB arithmetic decides nothing. `SectionedBriefParser` asks five
questions - payout, content, publication, audience, what was left over - and
assembles the answers. Two schema rules are load-bearing rather than stylistic:

- **No `$ref`, no `pattern`, no nested `anyOf`.** Ollama compiles `format` into a
  constrained-decoding grammar and rejects those shapes; `ollama_llm` recovers by
  **dropping the grammar**, which is the worst case - an unconstrained small
  model.
- **Every property `required` and explicitly nullable.** With nothing required the
  model answers `{}` and satisfies the grammar. It did exactly that.

Routed, not switched: `CROS_LLM_PARSE_STRATEGY=auto` gives a local model the five
questions and a hosted one the single call, which needs none of the help and would
pay five times the input tokens for it.

### The four inventions, and why each is refused structurally

The pattern is the point: **an instruction telling a small model not to do
something is not a defence.** The schema or the merge has to make it impossible.

| What it invented | Refused by |
| --- | --- |
| Nine ladder bands at powers of ten, all at the flat rate, on a one-CPM page | tiers kept only under a `TIERED` payout - `PayoutTerms`' own invariant |
| `@ren.y.c` answered as a required hashtag as well as a mention | a hashtag begins with `#`; a wrong-sigil entry is dropped, never repaired |
| A chart axis reading "Sep 13 Sep 15" became `starts_at: 2023-09-13` | a date survives only if its year appears in the page |
| `facebook $0.75` filed under `instagram` | `other` added to the enum; a foreign platform's rate is dropped **and named** |

The last one is the one worth re-reading. The page prints four platforms and the
enum offered three, so **the grammar left the model no way to say "facebook"** and
it picked the nearest name. The spec then claimed Instagram pays both $1.00 and
$0.75, and `PayoutTerms` took the lower as the campaign's rate.
`domain.platforms` has said the rule since the first real brief - *a platform that
is nearly the right one is the wrong one* - and a closed enum with no escape hatch
forces exactly that mistake. A platform named twice now keeps the lower rate and
says so.

And one routing defect the tests found before production did: a section that fails
leaves a whole topic unread, but `requires_human_review()` does not read
`parser_warnings`, so such a spec went through the **automatic** pipeline. An
unanswered question is now recorded in `unparsed_clauses` too, whose documented
meaning is exactly that.

### Verified, not asserted

`DEDUPED -> PARSED -> REVIEW_REQUIRED` in 4m06s on CPU at no cost, with the rate,
both payout bounds, the budget, three platforms, the required mention, the CTA and
the audio instruction all correct and nothing invented. 2617 tests green.

---

## What is still open, and one of them is not a bug

- **The 8B model defers on the ethical gate.** On a music clipping campaign it
  wrote that the brief "may involve promoting speculative assets, such as
  cryptocurrency". The gate correctly refused to read a deferral as a pass and
  parked the campaign with a releasable `model_judgement` finding. The prompt says
  *prefer REVIEW_REQUIRED whenever you are unsure*, and a weak model is unsure of
  everything - so this happens on every campaign. `clear_ethical_flag` is already
  a button on the phone, so the loop is closed at one tap each. Asking the gate
  one closed question per policy category - the same fix that unblocked parsing -
  would move it in the **permissive** direction, which is a policy decision a
  person takes and writes down, not one to take on the way past.
- **Vyro: the letter is sent** (2026-09-21, `team@vyro.com`, Gmail thread
  `1a0c64e5a84b8f59`), and `docs/consent/2026-09-19-vyro-request-draft.md` now
  holds the outgoing text marked SENT. Nothing reads vyro.com until a reply is
  transcribed and a grant recorded. Whop's took three weeks.
- **A batch is parsing the remaining 58 campaigns overnight**, one at a time, from
  the host venv. Check the log first thing and read three specs by hand against
  their pages before believing the set.
- Only `postgres`, `redis` and `minio` are up; `api`, `worker`, `beat` and
  `control` are down with stale images. Rebuild per service before believing
  anything a container says about the catalogue.
- `cros_test` still holds ~3.5k leftover clips. The Drive token is still dead.

---

**2026-09-04, nineteenth session: the clip now reads like one somebody edited -
the caption follows the voice, the silence is gone, and the crop is where the
picture is.**

The ask was that the montage be at least as good as Opus Clip. Three things
separated a CROS clip from one of theirs. Two of them were the same omission
underneath - **the transcript knew where the sentences were and not where the
words were** - and the third was that **nothing had ever looked at the
picture**.

Whisper is now asked for words, FFmpeg is now asked where the frame is busy,
and all three are built:

- **the caption lights the word being spoken**, timed from the decoder's own
  word boundaries rather than from a duration divided by a word count;
- **the silence comes out** - off the ends of every cut, and out of the middle
  of one where the pause is long enough to be a pause;
- **the crop is placed where the picture is** instead of always in the middle,
  and moves like a camera operator rather than like a tracking box.

Every one was verified on rendered files rather than on a plan. There are
frames, there is an `ffmpeg silencedetect` run over a finished clip, and there
are two side-by-side renders of the same source.

---

## 1. Words, and where they had to reach

`word_timestamps=True` on every transcription call - not a request option, and
that is the decision. A caller who could turn them off would be a caller who
silently produces clips with still captions and untrimmed pauses, which is worse
than being about a fifth slower on a step that is cached forever.

They are carried the whole way down:

| Layer | What holds a word |
| --- | --- |
| `ports/transcription.py` | `TranscriptWord`, and `TranscriptSegment.words` |
| `postgres/transcripts.py` | nested inside the segment's JSONB, no migration |
| `content/editor.py` | `Word`, read by `segments_of` |
| `render/models.py` | `CueWord`, on `CaptionCue.words` |

**`words` is empty rather than absent, everywhere.** A transcript decoded before
this existed carries none, and every consumer says what it does instead: the
caption falls back to the still one, the pacing declines to trim. Nothing
anywhere estimates a word boundary from a duration and a word count - an
estimated boundary moves a real cut by a guessed amount.

**A transcript already cached does not gain words.** The cache key is
`(asset, model_id)` and `model_id` is the weights, which have not changed. So
every asset transcribed before today renders exactly as it did, and
`ffmpeg.captions_not_timed_to_words` is logged with a count when that happens.
Re-transcribe an asset to get the new behaviour on it.

---

## 2. The caption that follows the voice

`CaptionStyle.WORD` is the default on `CaptionSpec` - a template written without
thinking about it should get the caption that is watched.

**How it is emitted.** ASS has no "recolour this word now", so a page of words
is written as *one Dialogue per word*, each carrying the identical page text
with a different word wrapped in a colour override. The text being identical is
load-bearing: it is why the line does not re-wrap, re-centre or jump as the
highlight travels. Verified on a rendered frame - the box is the same box in
every state.

Four rules, each of which was a defect before it was a rule:

- **A state ends where the next word starts**, not where its own word stops
  being spoken. A word's measured end is where the *sound* stops, and leaving
  the page unlit through the pause after it makes the caption blink between
  every word.
- **Pages break on measured word starts.** The still caption shares a cue's
  window between screenfuls by character count, because nothing knows when
  anything was said. Here something does.
- **The word that loses its highlight is the short one, not the one after it.**
  Found by a test. The first version skipped the boundary that arrived too soon,
  which left "a" lit while "lot" was being spoken - the same defect the rule was
  written to prevent, one word along.
- **A page is capped at 18 characters over 2 lines**, from the render policy, and
  a template asking for more is **narrowed rather than refused**. Every template
  in production says 42 over 2, because until now every caption was a subtitle,
  and those templates are not wrong - they are answering the other question.
  Refusing them would have stopped the pipeline over a number that was correct
  when it was written. The adjustment names the fix
  (`caption_page_narrowed_for_word_style`), so an operator who edits a template
  once stops being told.

**Colour only, and no scale pop.** `{\fscx}` on the lit word changes the line's
measured width, which moves every word after it. The jitter is the thing the
identical-text rule exists to prevent.

---

## 3. The silence

`cros/core/content/pacing.py`, pure, and it does two separate things.

**Off the ends.** A transcript segment is not a sentence's bounds - it is what
the decoder emitted between two of its own boundaries, and those sit in the
pause either side of the speech. So every piece of a montage began with a
fraction of a second of nothing and ended with more of it, invisibly: the span
was right, the plan was right, QC passed. The boundaries move to the words and
only inward, with `lead_in_s: 0.12` and `tail_out_s: 0.22` left around them.
The tail is the larger because a trailing consonant and the room tone under it
both fall after the decoder's boundary.

**Out of the middle.** A gap over `min_pause_s: 0.60` between two words is a
pause rather than the rhythm of a sentence, and it comes out leaving
`keep_pause_s: 0.18` - the beat a human editor leaves. Two sentences butted
directly together sound like one with a word missing.

**The cap that a test found.** `max_trim_s: 2.0`: above it the boundary is left
alone, **not clamped to it**. A single word mistimed near the end of a
four-second cut asked for 3.87s off the front, which left a 0.13s piece that the
floor downstream would have refused - one bad word timing costing a whole edit.

### What this cost structurally

A piece is no longer a span. `AssemblyPiece` holds a source and *one or more*
spans, because the floor `min_piece_duration_s: 4` exists so a cut does not land
inside a spoken word - and a continuation resumed after a removed pause lands in
silence by construction. So the floor is checked against the piece and the spans
are what gets rendered. `plan_assembly` takes `Sequence[AssemblyPiece]`;
`AssemblyPiece.whole(source, span)` is the old shape and still the common one.

Cues are re-timed **per span**, not per piece, or every caption after a removed
pause would be late by the length of it.

Clip rows carry `spans` and `trimmed_s` per piece. `spans` is written even when
there is one, so an absent key unambiguously means an older row.

---

## 4. The crop goes where the picture is

**Every crop CROS has ever made was centred.** 16:9 into 9:16 keeps the middle
32% of the width; a blurred fill at `fill_zoom` 1.8 keeps 56% and throws away
the left and right edges - always the same edges, whatever is in them. When the
speaker stands off-centre, or a screen recording's content sits in a column, the
crop removes the thing the clip is about, and **QC cannot see it**: the frame is
exactly the size that was planned.

### What was not built, and why

A face detector. OpenCV 5 no longer ships the Haar cascades, its successor wants
an ONNX file fetched at runtime, and the alternatives are a 44MB wheel plus a
model licence somebody has to read - all of it into a render container that
today holds FFmpeg and nothing else that looks at pixels. Vendoring a model into
the repo is a decision to take deliberately, not on the way past.

### What was built

`FfmpegSalienceScanner` decodes the span to **64-pixel-wide greyscale frames,
two a second**, and adds up per column: motion against the previous frame
(weight 3) plus detail against the neighbouring column (weight 1). Then it asks
the question that is actually being asked - *which window of the crop's own
width holds the most of that?*

- **A sliding window, not a centroid.** The centroid of two speakers at opposite
  edges is the gap between them, which is the one place a crop must not go.
- **The centre reported is the energy inside the winning window, not the window
  itself.** A subject narrower than the crop leaves the window under-determined,
  and taking the first of the tied placements pins the subject against the
  frame edge. Measured on a synthetic shot: the window answered 0.734 where the
  subject was at 0.800.
- **`share` can say "I do not know".** It is the winning window's energy *above
  an even spread*, so a uniformly busy frame scores zero rather than scoring its
  own width - and the planner reads zero as "leave the crop alone".

**No new dependency.** numpy arrives only with the transcription extra, which
the container deliberately does not install; at 2,304 bytes a frame, pure Python
reads a twelve-second cut in microseconds. Whole scan: **156ms for a 12s span**,
against a 7.8s render.

`cros.core.render.framing` turns that into a path, and almost all of it is about
*not moving*: a dead zone of 8% of the width, a settling time of 0.8s before a
drift counts as a move, and a 0.5s linear ease when it does. A move begins when
the drift began, not when it was confirmed - confirming takes `settle_s`, and
starting then would leave the crop behind the subject by exactly that long.

### The trap that would have shipped silently

`crop`'s `x` is an expression in `t`, and **whether it re-evaluates per frame
differs between the container's FFmpeg 5.1 and the host's 9.0**:

- on **5.1** the option `eval=frame` exists and is required; without it the path
  collapses to its value at `t=0` - a still crop, in the right place, that never
  moves, renders fine and passes QC;
- on **9.0** the option was *removed* (expressions are per-frame now) and
  passing it fails the whole render: `Error applying option 'eval' to filter
  'crop': Option not found`.

Found by rendering, on the host, where the second half of it failed loudly. Both
halves are handled by asking the binary once (`ffmpeg -h filter=crop`) and
caching the answer - `_crop_eval_suffix`.

### Where it applies

`TemplateSpec.follow_picture` defaults **True**, and is safe by default because
the measurement declines: no clear opinion means no path means the centred crop
CROS always produced. It is skipped entirely - not run and discarded - when the
template crops nothing horizontally (`PAD`, an unzoomed `BLUR`, a portrait
source into a portrait frame). The path lives on the **`Cut`**, because an
edit's pieces come from different files with the subject in different places.
`plan_assembly` takes one per span via `AssemblyPiece.crop_paths`.

The scanner is wired in `providers/wiring.py` and asserted in
`test_provider_wiring.py`, because it is the one provider whose absence nothing
downstream would ever complain about.

---

## 5. What was measured, not asserted

A 24s file: speech, 2.0s of silence, speech, 3.0s of silence, speech, built with
a tone under the words so the pauses are real audio.

```
source silences over 0.3s:  1.02s, 2.00s, 3.00s, 2.99s
finished clip:              none
```

The plan: `19.920s at 1080x1920 from 4 cuts across 1 source; adjusted: 2
silence(s) cut out of the middle of a piece`. The render came out at 20.000s,
inside the 0.250s QC tolerance. The frame 4.4s in - just past the first removed
pause - shows "and then proof" with "and" lit, which is the right words in the
right place on the far side of a join.

**The crop.** A 16:9 shot whose subject crosses from 18% to 78% of the width,
rendered twice through the live blurred-fill template (`fill_zoom` 1.8):

```
centred:  the column is sliced at the left edge, then at the right edge
follows:  the whole column is in frame at both moments
```

and again as a plain `CROP`, sampled at three moments: **subject in frame 1 of
3 centred, 3 of 3 following.** The measured path was
`0.195 -> 0.508 -> 0.789`, two eased moves.

Frames and the ASS script are reproducible from the scripts in this session's
scratchpad; they are not in the repo because they render synthetic footage
rather than anything CROS owns.

---

## 6. And the phone now says what the edit did

**The card an operator approves on carried the file and nothing about how it was
made.** Size, shape, duration, the hook - and no way to tell that silence had
been cut out of the middle of a sentence, that the crop had moved, or that the
captions were timed to the voice. All three are visible in the video and were
visible nowhere else, which is the shape of defect this project has now met
four times: decided, written to the row, never shown.

`edit_notes_of` reads it back off the stored plan - never recomputed, because a
template edited since would make a recomputed answer a description of a clip
nobody rendered - and the card gains:

```
How it was cut:
- Cut from 3 pieces across 2 sources; every join is audible.
- 3.5s of silence removed, 1 of them mid-sentence.
- Captions follow the spoken word.
- The crop is placed where the picture is, and moves once.
- Caption pages cut to 18 characters over 2 lines
```

Four content lines and then the **adjustments only** - not the disclosures. A
disclosure is CROS saying what it did; an adjustment is CROS saying the clip is
not the one the template asked for, which is the half that names an action. A
card listing both is a log, and a card nobody reads to the end hides its own
last line.

Two things it deliberately does not do. It never repeats a fact the lines above
already state, even though the plan's factor and the note are not strictly
duplicates - the factor counts what the plan did to the spans, the note counts
what the decision took out of the footage - because a card printing both asks
the reader to reconcile two numbers about one thing. And it never raises: every
input is a JSONB column written by a version of this code that no longer exists,
so a card that cannot describe the edit is still sent, and eleven parametrised
cases hold that.

## 7. The wiring nothing was testing

`_spans_of`, `_cue_words`, `_crop_path_for` and `_followed` sit between a JSONB
column and a render plan, and they are the ones nothing downstream can catch: a
bad planner is refused by its own factors, a bad renderer fails QC, and these
quietly produce a *valid* plan for the wrong thing. Eighteen tests now cover
them, including every shape of unreadable row.

`FakeSalienceScanner` joins the fakes package, with the three answers a real
scan gives - held off-centre, crossing, and **no opinion**. The last one is why
it is a fake rather than a stub returning a fixed list: the measurement
declining is the ordinary case for footage it does not suit, and a test that
never exercises it never checks the fallback everything is built on.

## 8. Also done, because a second colour reached libass

Every colour a template can state is now `#RRGGBB` and nothing else
(`HexColour`). These end up spliced into an ASS override block by byte-reversed
slices of themselves, and a template is a hand-edited JSONB document: six hex
digits cannot close that block, `}{\fs99` can. Every colour in the codebase was
already six hex digits, so nothing in production changes.

---

## 9. What is still not Opus Clip

**The measurement is not a face detector, and says so.** It finds where the
picture is busy and moving, which on a talking head and on a screen recording is
the same answer a face detector would give. Where it would differ - a busy
background behind a still speaker - `share` collapses and the crop stays
centred, so the failure mode is "no better than before" rather than "worse". If
a campaign's footage turns out to need real faces, the port is there
(`SalienceScanner`) and a second adapter is the only new thing needed.

**A real clip was cut, and it changed one default.** 100s of the operator's own
ACE interview, transcribed by the real adapter (333 words, 71s on CPU), three
passages chosen by hand, rendered through the real planner and renderer.

* **The captions are right.** The highlight lands on the word being said, over
  real speech, at a readable size. Nothing to change.
* **The pause cutting fired**: 0.96s taken out of the middle of one piece, and
  the plan disclosed it. The head/tail trimming took nothing, correctly — this
  is continuous conversation and whisper's boundaries sit tight against it.
* **The crop was wrong, and worse than centred.** The footage is produced -
  screen-shared newspaper articles, b-roll of falling money, cutaways - so the
  busiest part of the frame was a headline, a pot plant, a moving arm. On one
  cut the crop held a blank wall while the centred crop of the same instant held
  a face. `follow_picture` is now **off by default**; see the reasoning on
  `TemplateSpec`, which is the argument that failed rather than a note that it
  did.

The two numbers still unexercised by a real render are `framing.min_share` -
which never had to decline, because the measurement was confident and wrong -
and `pacing.min_pause_s`, which fired once.

**No B-roll, no emoji, no keyword emphasis beyond the highlight.** Deliberate:
each is a claim the campaign publishes on somebody's behalf.

**Policy is `1.3`, renderer `ffmpeg-1.3`.** The bytes changed, so both moved.

---


**2026-09-01, eighteenth session: the clip finally says something in its first
two seconds, and discovery has a door - locked, with the lock's key described.**

Two things, and they are unrelated except that both were the same complaint:
CROS makes the operator do the part that decides whether any of this earns.

---

## 1. The hook card

**The brief has always demanded a hook in the first seconds and CROS only ever
did half of it.** The editor opens on a `HOOK` piece and refuses an edit that
opens on a greeting - that is the *footage*. What a viewer scrolling with the
sound off actually reads was missing entirely, and that is the half that decides
whether the other half is watched.

So a clip now carries one line, burned over its opening, and the whole feature
is arranged around four decisions:

**The words belong to the clip, not the template.** A fixed hook is the same
promise on every clip, which is the one thing a hook may not be. `HookCardSpec`
therefore carries how the card is *set* and deliberately not what it says; the
words come from the model that chose the cuts - the only thing in the system
that has read the footage - and live in a new `clips.hook_card` column
(migration `d4f8b1a63c50`). The prompt is told the card may only say something
the chosen segments already say: it is burned into the video, so a claim
invented for it is a claim the campaign publishes on somebody's behalf.

**A card is given the time its words take to read, not a duration.** The policy
states `characters_per_second: 12` - below the ~17 a broadcast subtitle standard
allows, because a subtitle is read by somebody watching the words and a card is
read by somebody watching the picture underneath it - and the longest writable
hook is **computed** from it (`max_seconds × characters_per_second` = 36), never
stated beside it. Two numbers that have to agree are a defect waiting for the
day somebody edits one.

**An over-long hook is refused, in three places, and never shortened.** The
limit is a reading time expressed in characters, so trimming produces a card
that ends mid-word and the renderer burns it faithfully. `parse_decision`
refuses it, the planner refuses it, and both say to write a shorter hook.

**The card does not paginate, and that is why it is not a caption.** This was
found by a test rather than reasoned out: routed through the caption path, a
19-character hook came out as `$9,650 in\Nfour days` and a 36-character one
would have been split across two successive *screenfuls* sharing the cue's
window. For speech that behaviour is right - phase 16 exists because the
renderer used to throw away 65% of a transcript - and for a hook it is the wrong
shape entirely: the viewer decides during the first screenful and never sees the
second. So `_hook_ass` writes one cue, libass wraps it to the frame, and no
character heuristic stands between the words and the picture.

Two smaller things fell out. A template whose card shares a band with its
captions or an overlay is refused **where it is written**, because two pieces of
burned text aligned to one edge are drawn on top of each other - the third time
this codebase has met "text present in the file, unreadable to the viewer", and
the first time it was decidable from the template alone. And the card is a
modification, so a TYPE D template carrying one is refused on its own terms.

`policy_version` -> 1.2, `renderer_version` -> `ffmpeg-1.2`: the bytes change.

---

## 2. Discovery has a consent layer

The operator reported that the platform had replied and authorised it. **Their
mailbox was searched and holds no such correspondence**, and when asked, the
answer was that it is a *different* platform - which one is still not named. So
nothing is switched on, and what was built is the thing that is useful either
way: the mechanism that turns "somebody said yes" into something checkable.

**The 2026-08-27 research is not overturned; it is what this is built on.** That
finding said there is no discovery endpoint, that the terms forbid automated
reading *"without our written consent"*, and - the sentence this session acted
on - that **the clause names the thing that lifts it**. Written consent is a
fact about the world: somebody at a platform said yes, in writing, on a date, to
a described scope. `CROS_DISCOVERY_ENABLED=true` would be a person's memory of a
conversation encoded where nobody can check it.

`fetch_grants` is therefore correspondence, transcribed: who granted it, when,
**where the written reply can be read again**, which paths it covers, what rate
CROS undertook, and under what user-agent the platform will see us. Recording
one is a keyboard job (`python -m cros.cli.discover --grant`) and it refuses a
grant with no evidence, no scope, or a rate above our own ceiling.

Four properties, each a refusal somewhere:

* **Default deny.** No grant, no request. That is the state of every platform
  today, including the one that supposedly said yes.
* **The scope binds *us*.** The rate limit and the user-agent are what the
  operator offered in order to obtain the consent, so they are enforced from the
  record. A permission system usually gets this backwards - it checks what we
  are allowed and forgets what we undertook.
* **`robots.txt` still applies** unless the grant says in so many words that it
  supersedes it. Two instructions from one organisation disagreeing is something
  a person resolves and writes down. An **unreadable** `robots.txt` disallows: a
  timeout is evidence of nothing, and the crawler convention that a missing file
  means "no restrictions" is wrong for a system reading under a specific
  permission.
* **Consent expires and can be withdrawn**, and a withdrawn grant says so rather
  than looking absent - "consent ran out on the 30th" is the answer to "why is
  nothing arriving", where an empty list says the opposite of the truth.

What runs under it: `ListingIngestSource` reads a listing page, follows only the
links a `CrawlPlan` names, and hands each campaign page's text to the same brief
parser every other ingress feeds. It logs in to nothing, solves nothing, and
parses nothing itself - a bespoke extractor per platform would rot into *wrong*
rates rather than into no rates. Every request goes through the existing
SSRF-pinned fetcher, which now sends a `User-Agent` because consent is granted
to an identifiable reader. A campaign read this way is `VERIFIED`: a mailbox can
be spoofed and a Drive folder can be shared with a stranger, an origin cannot.

`--check` reads the listing pages only and prints which links a sweep would
follow, so a pattern that matches the site's footer is found against a real page
and not against a bill. On the phone, `/sources` says what CROS may read and
`/stopreading <domain> <reason>` withdraws it - the half of consent that belongs
on a phone, because a platform asking you to stop should not wait until you are
at a desk.

---

**Counts: 2018 tests, exit 0** (1978 + 40), ruff and mypy clean on 205 source
files. **The integration suite did not run**: Docker Desktop is not running on
this machine, so PostgreSQL is unreachable.

**Three things are therefore done in code and not in the world**, and they are
the first three things to do next:

1. `alembic upgrade head` against `cros` and `cros_test` - two migrations,
   `d4f8b1a63c50` (the clip's hook line) and `e1c73b95d802` (grants and plans).
2. Add `"hook_card": {}` to the `aixfunded-edit` template spec and bump it.
   **Until that happens no clip gets a card**, because a template that does not
   ask for one burns none - which is correct and is also why nothing visibly
   changed.
3. Rebuild the images. The renderer changed, and a command is not live until the
   container carrying it is rebuilt (phase 9's lesson).

Then: cut one clip and **look at the frames**, per the standing rule. The card's
`CENTER` default has never been seen over real footage, and the two things only
a frame will settle are whether 7.5% is legible at arm's length and whether a
36-character hook wraps to two lines or three.

**Still open, unchanged.** Word-level caption timing, which needs
`word_timestamps` out of faster-whisper and is the only item that costs a
re-transcription. And the calibrated EV: **the two public posts mature
2026-09-02**, which is tomorrow.

**And the one question this session could not answer:** which platform
authorised what. Until that is named and its reply transcribed with
`--grant`, discovery reads nothing - by design, and by default.

---

**2026-08-28, seventeenth session: phase 17 - the 70-second render was not the
zoom and not the plan. Two `trim` filters fed from one input do not both hold
their end.**

Phase 15 left a five-cut edit that rendered **70.167s against a planned
39.660s** and parked at `QC_FAILED`, with the zoom "not exonerated and not
convicted". It is exonerated. So is the plan, the captions, the fixed text and
the loudness pass. Clip `01a04540`, its own plan, its own two files:

    host   ffmpeg 9.0    39.667s    correct
    worker ffmpeg 5.1    70.167s    the failure, every time

**Same code, same files, same plan.** The suite never saw it and could not: it
runs on the host, and the render runs in the container. The one-line version is
that **an adapter over an external binary is not verified by the version of
that binary you happen to have** - the M4 lesson with a second edge.

Isolated to two branches of one input, it is exact:

    [0:v]trim=start=161.580:end=168.080,setpts=PTS-STARTPTS,fps=30  ->  6.500s
    [0:v]trim=start=123.580:end=137.580,setpts=PTS-STARTPTS,fps=30  -> 44.500s

The second piece runs from **its own start to the other branch's end**. 44.500 =
168.080 - 123.580, and 30.507 of overshoot is exactly what the finished clip
carried. An explicit `split=2` does not help - it is not the auto-split. One
input per branch does.

So **each cut is now its own `-i`, and the span is taken on the input**:
`-ss <start> -t <duration>` per input, and the graph does no cutting at all.
Four cuts out of one file are four opens of one staged path - staging is still
once per *distinct* file, so nothing is downloaded twice.

**The pre-input seek was checked rather than assumed**, because the docstring
that is now gone had refused it: a keyframe seek is harmless for one clip and
wrong for pieces that must butt up exactly. That is not what this FFmpeg does -
it decodes from the keyframe and discards. The same span taken both ways is the
same 420 frames at `psnr=inf`, every frame, on the real footage.

**It is also 3.4x faster** - 120s to 35s for the five cuts - because a decoder
that seeks does not decode 226 seconds of 4K HEVC to reach the last piece.
Four branches sharing one input meant four passes of everything.

**Nothing in the suite had ever built an assembled plan for the renderer.**
`Assemble` appeared in the planner's tests and in no renderer test at all, which
is how a graph shipped in phase 14 that no version of FFmpeg was ever asked
about. Four tests now cover it, and two of them fail on the old code: one input
per cut with its span on the input, and `trim=` appearing nowhere in an
assembled graph - the invariant, because a `trim` back in the graph is silent.
The clip renders; only the duration says anything.

**Nothing else needs re-cutting, and that was checked rather than hoped.**
Twenty-one assembled clips exist and nineteen of them share an input between
two cuts, so the reflex is to assume they are all wrong. Every one is within
**0.1s of its own plan** - only `01a04540` is out, by 30.507. Two others have
the exact failing shape (a later-declared cut whose window ends before an
earlier-declared one's begins, same file) and rendered correctly, because they
were cut before the worker had a renderer at all and so ran on the host's 9.0.
Ordering is what arms it; the version is what fires it.

**Clip `01a04540` stays `QC_FAILED`.** That state is terminal by design and this
is not a reason to make it less so. Its plan was re-rendered read-only with its
*real* transcript cues to prove the fix on the thing that failed: 39.667s,
captions in sync with the slide they describe on every piece, the code overlay
readable, the join clean. Frames pulled and looked at, per the standing rule.

**What the frames also show, and it is not this bug:** at `zoom 1.8` the slide's
figures are cut at both edges - `ens at a current account value of $9,650` on
one side, `$9,650 < $` on the other. Phase 15 already moved `aixfunded-edit` to
1.35 for exactly this; the stored plan predates the change. Nothing to fix, and
a reason not to re-cut this clip at 1.8.

Counts: **2281 tests, exit 0** (2277 + 4), no skips with `CROS_TEST_DATABASE_URL`
set; ruff and mypy clean on 198 source files. Images rebuilt and containers
recreated - the render path in the worker is the fixed one.

**Next, unchanged.** A hook card in the first 1-3 seconds, which the brief
demands and nothing does. Word-level caption timing, which needs
`word_timestamps` from faster-whisper and is the only item that costs a
re-transcription.

---

**2026-08-27, sixteenth session: phase 16 - the transcript was not losing the
words, the renderer was throwing away 65% of them.**

The operator reported that captions carry half of what is said - "il entend une
phrase et laisse l'autre" - and blamed the transcription. Measured against a
real transcript, that is not where it was happening.

**The transcript is fine.** Asset `01a03e69`: 143.8s of audio, 27 segments
covering 133.5s - **93%**, with no gap over 1.5 seconds anywhere. faster-whisper
`medium` is hearing the material. What it gets wrong is *accuracy*, not
coverage: "AIXfunded is Annex generation" for "a next generation" is a
mishearing, a different problem with a different fix, and not this one.

**`_wrap` dropped everything past the template's line limit.** Its docstring
argued the case - a caption overflowing its box covers the speaker's face - and
the argument was about the box while the cost was paid by the words. At the
template's 6.2% font the frame heuristic allows 16 characters a line, so two
lines hold **32 characters**; the segments above average 71 and run to 123. Over
six real segments:

    before   167 of 472 characters on screen   35%
    after    472 of 472                       100%

`_pages` turns a segment too long for one screen into successive screens that
share **the segment's own time window**, split by character count rather than
evenly - speech is roughly uniform in characters per second, so a page carrying
twice the text earns twice the time. Boundaries accumulate as exact fractions,
so the last page ends precisely where the cue does and nothing is on screen
while the next sentence plays. The line limit is a limit on what is visible at
once, which was never the same thing as a limit on what is said.

**And footage that already carries subtitles no longer gets a second set.**
Some source material arrives with its words in the picture. Burning ours over it
puts two captions on one frame, and the second *disagrees* with the first,
because it comes from a transcript of the same speech rather than from the same
person - the frame that showed this had "AIXfunded is Annex generation" sitting
on top of "AIXfunded is a next generation".

Nothing can detect it: burned subtitles are pixels and no probe tells them from
any other pixels. So it is `assets.carries_subtitles`, recorded by a person
once, respected by every clip cut afterwards:

    python -m cros.cli.assets --subtitled <asset-id>
    python -m cros.cli.assets --not-subtitled <asset-id>

* **A property of the file, not of the template.** A template is used across
  many assets and is right about most of them.
* **Left off, never refused.** The clip is publishable with the words the
  footage already has, and everything else the template does is unaffected. The
  plan says so: `source_carries_subtitles`, a disclosure.
* **Per piece on an edit.** Captions come off only when *every* piece carries
  its own; a montage mixing subtitled and clean footage keeps them, and the cue
  builder leaves the subtitled pieces out - so the words appear exactly where
  they are missing and nowhere else.

Counts: **2277 tests, exit 0**; ruff and mypy clean on 198 source files.
Migration `c8d3a1f60e27`, applied to `cros` and `cros_test`. **No clip was
rendered and no model was called this session** - the operator asked for the
code and not for another demonstration.

**Next, unchanged and now cheaper to say.** The 70-second five-cut render from
phase 15. A hook card in the first 1-3 seconds. Word-level caption timing, which
needs `word_timestamps` from faster-whisper and is the only item here that costs
a re-transcription.

---

**2026-08-27, fifteenth session: phase 15 - "50% of the video I don't see" was
arithmetic, not an opinion, and BLUR had never worked on a single cut at all.**

A 16:9 recording drawn edge to edge in a 1080x1920 frame is **607 pixels of
1920**. Two thirds of a phone screen was the blurred copy of the third that
mattered, and `fit=BLUR` was correct about losing nothing while being wrong
about using the screen. QC cannot see it - the frame is exactly the size that
was planned.

**`Reframe.zoom` / `TemplateSpec.fill_zoom`.** The picture is drawn wider than
the frame and cropped back, which is the only operation that makes it bigger:
*fitting* can only ever fill the narrower dimension, however the filter is
written. The trade is fixed by geometry and is now on the card -
`fill_leaves_blur` reports both halves, because they move against each other:

    zoom 1.0   fills 32%   keeps 100% of the source width
    zoom 1.35  fills 43%   keeps  74%
    zoom 1.8   fills 57%   keeps  56%

Which one is right depends on the footage, and nothing in CROS knows that. On
AiXFunded's slides 1.8 cut the numbers off the sides - `$9,650 < $...` - so the
template is at **1.35**, where the figures survive and only the heading loses a
word. Talking-head footage would take 2.0 happily. A zoom on `CROP` or `PAD` is
refused by the spec rather than ignored: one already fills the frame, the other
exists to lose nothing.

**And the mode had never worked on a trimmed clip.** `BLUR` needs the stream in
two places at once, so it is a graph; the `-vf` path calls `_reframe_filter`,
which *raises* on `BLUR`. The assembly path builds its own graph and worked, so
the mode was live on every edit and would have failed on the first
`--from-moment` that used one of these templates. `_single_source_graph` now
builds it for one cut, and the watermark case composes with it there rather than
in a second place that would have to agree.

**QC caught something real and it is not fixed.** A five-cut edit at 1.8
rendered **70.167s against a planned 39.660s** and parked at `QC_FAILED`. Three-
and four-cut edits at the same zoom pass, and no five-cut edit has ever been
rendered without zoom, so **the zoom is not exonerated and is not convicted**.
The spans sum to 39.660 in the plan and both sources are long enough; the
suspect is the assembly graph where one source feeds four separate `trim`
branches. Clip `01a04540`. Nothing shipped - which is the whole reason
`duration_within_tolerance` exists.

Counts: **2270 tests, exit 0**; ruff and mypy clean on 198 source files.
Templates: `aixfunded-edit` v6 at zoom 1.35. `aix-nozoom-probe` was a
five-minute experiment and is deactivated, not deleted - a clip references it.

**Next, on this thread.** The 70-second render. Then a hook card in the first
1-3 seconds, which the brief demands and nothing does; word-level caption
timing, which needs `word_timestamps` out of faster-whisper; and the one no
render op fixes - the source footage carries its own burned subtitles, so ours
sit above a smaller duplicate.

---

**2026-08-27, fourteenth session: phase 14 - the montage was the format the
campaign pays for, and CROS shipped it with no words, an unreadable background
and a discount code missing two digits.**

The operator said the editing was still bad. Rather than argue about taste,
three frames were pulled out of real clips and looked at. Every fault below was
visible in them and invisible to QC, which checks that a file is the file that
was planned and has never claimed to check whether it is any good.

**1. An edit could not carry captions, by design, and the design was wrong.**
`plan_assembly` refused `burn_captions` outright: cues are timed against one
source's clock and an assembly has none. True, and the conclusion did not
follow. What it produced was a montage with no words on platforms that autoplay
muted - and the montage is the only shape that satisfies AiXFunded's *"MUST Edit
Actively: clean cuts, rearranged shots, constant scene changes"*. Every clip cut
for the campaign that pays the most came out that way.

`cros.core.render.captions.retime` does the arithmetic, which is arithmetic and
not a guess: a piece plays for exactly as long as its span, so anything inside
piece *i* lands at its offset into that span plus the duration of every piece
before it. Cues are **clipped at a join rather than dropped**, because a piece
keeps its own audio - half a sentence is genuinely what the viewer hears, and
captioning the other half would subtitle a file that does not contain it.
Slivers under 0.4s are dropped: there is one at every cut and they read as a
rendering fault.

**2. The background was legible, so the frame carried the same words twice.**
`blur_fill_sigma` 24 -> 48. The number had only ever been checked against
footage of a face, where 24 is plenty; a page of text ghosts straight through
it.

**3. Captions sat under the platform's own interface.** `drawtext` was moved
into the policy's safe bands months ago. libass never was - `MarginV` was a
sixteenth of the frame, computed in the renderer, which on a 1920 frame is 120px
against a `safe_bottom_ratio` of 0.22. The two disagreed about where the bottom
of a frame is, and the caption CROS was most confident about was the one under
TikTok's caption stack.

**4. White text on a white background.** The required code was in the file, at
the right size, in the safe band, and invisible against a blurred screen
recording. `drawtext` had neither box nor border; captions never had the bug
because they draw an opaque box. Every burned string now gets an outline whose
colour is **derived from the text's own luminance** - black behind light text,
white behind dark - because the thing an outline must contrast with is the
footage, which no template knows in advance.

**5. And the code was still missing two digits.** `drawtext` draws one
unwrapped centred line and clips both ends. "Get 20% off use Code: 07968189" at
the template's 3.8% of 1920 is 72 points and about 1,300px wide on a 1,080px
clip: `Ge` off the front, `89` off the back. **A code missing two digits is
worse than no code, because it looks usable.** `_fitted_points` shrinks to fit -
and the first version of it was *still wrong*, because it borrowed the
textbook half-the-point-size advance that `_characters_per_line` uses. That
figure describes a regular face. The overlay is set in a bold one. The constant
is now **measured**: the real string was rendered in the container's own
DejaVu Sans Bold at 40/44/48/52/56pt on a 1080 frame, and it reached the edges
at 56 - 0.64 of the point size, not 0.5.

**6. Every containerised render that burned text was failing.**
`CROS_FFMPEG_FONT_PATH` in `.env` is `C:/Windows/Fonts/arial.ttf`, which is
right for the host CLIs and absent from a Linux image, so the render refused and
the clip parked with a Windows path in the message. Compose now sets the
container path on the base *and again on the worker* - a service that declares
its own `environment` replaces the anchor's rather than merging with it - and
the Dockerfile installs `fonts-dejavu-core` by name instead of inheriting it
from ffmpeg.

**What actually came out.** `aixfunded-edit` v4 - BLUR fill, captions on at
6.2% of the height, 26 characters a line, overlay moved to TOP so it does not
fight them. One clip cut end to end afterwards: 35.7s, 4 cuts across 2 sources,
HOOK / SUBSTANCE / TURN / PAYOFF, captions readable, code complete. The
model-driven edit was never the weak part - the *rendering* was.

Counts: **2264 tests, exit 0**; ruff and mypy clean on 198 source files.
`renderer_version` -> `ffmpeg-1.1`, `policy_version` -> 1.1: the bytes changed.

**What is still not built, in the order it is worth building.** A hook card in
the first 1-3 seconds, which the brief demands and nothing does. Word-level
caption timing, which needs `word_timestamps` out of faster-whisper. A punch-in
or slow zoom, so a 16:9 slide is not static for eight seconds. And the one no
render op fixes: the source footage already carries its own burned subtitles, so
CROS's caption sits above a smaller duplicate of itself.

**Next.** Unchanged: the calibrated EV. Correction to the date this file has
carried since phase 9 - the oldest post is **private and will never count**, so
maturity is **2026-09-02**, when the two public posts turn seven days old.

---

**2026-08-27, thirteenth session: phase 13 - an obligation read on Tuesday is
not an obligation met on Thursday, and the command that showed them died on the
second brief it met.**

Phase 12 put the unmapped clauses in front of the person approving a campaign.
Two things were wrong with stopping there, and the second one was live for an
hour.

**1. The clauses now travel with the publication package.** AiXFunded - the
campaign with twenty-one rendered clips waiting - has fifteen of them, and they
include *"Required overlay text on reel: CODE: 07968189"*, *"MUST add link in
bio"*, *"Maximum Cap: $100 per eligible video"* and a pinned comment that is
**required for payout** above 100K views. The approval card that showed those
clauses was read two days ago; the minute several of them can actually be
honoured is the minute after a post goes up.

*(Corrected 2026-08-27: this entry first claimed none of the twenty-one clips
carried the code overlay. All twenty-one do - `aixfunded-vertical` and
`aixfunded-edit` both burn a `draw_text` op, checked against every render plan.
The overlay clause is one an operator already answered by building a template;
the bio link and the pinned comment are the ones nothing answers.)*

* **Part of the package, not a second lookup at each surface.**
  `_unenforced_clauses` sits beside `_constraints` in `publish_tasks` and is
  re-derived on every read, for the reason the caption is: the brief can have
  been re-parsed since, and what must accompany a post is what must accompany
  it now. `prepare_publication`, the idempotent re-return and
  `publication_package` all carry it, so the phone and the terminal describe one
  publication with one set of obligations.
* **Not filtered down to the publication-shaped ones.** CROS could not map these
  onto its own schema, so it is in no position to sort them into the ones that
  matter here and the ones that do not. A filter that got it wrong would drop an
  obligation while looking thorough.
* **The prepared card is the one surface that drops content, and it says so.**
  `press()` answers a button with a single message - there is no second message
  to split into, unlike phase 12's campaign card. So `_obligation_lines` fits
  what it can, counts what it cannot, and names `cli.publish --package <id>`,
  which prints all of them unclipped. Ending early in silence would be this
  work's own failure mode committed by the code closing it. The real fifteen
  render to 2,136 characters, so nothing is dropped today.

**2. `cli.review --show` crashed on the second real brief it met.** A Windows
console is cp1252. AiXFunded's brief has en dashes in "1-3 seconds" and "Global
- creators from all regions", and a warning-sign emoji on the pinned-comment
clause. The command printed eleven clauses of fifteen and died with a
`UnicodeEncodeError` - and on a terminal that is indistinguishable from a brief
with eleven clauses. The two it never reached were the pinned comment and the
2,000-organic-view payout threshold: the two most expensive sentences in the
document.

`cros/cli/__init__.py` now reconfigures stdout and stderr to UTF-8 with
`errors="replace"` **on import**, which is the only place every `python -m
cros.cli.<name>` passes through. Three tests pin it, and the middle one asserts
the *unfixed* behaviour in a subprocess - without it, a change that quietly drops
the reconfiguration leaves the other two green.

**A finding worth acting on, which is the operator's call and not a session's.**
AiXFunded pays a $12 minimum at 2,000 organic views, caps a video at $100, and
requires an on-screen code the twenty-one waiting clips do not carry. Deciding
whether to re-cut them with the overlay or publish them as they are is the
afternoon that is actually in front of this project.

Counts: **2244 tests, exit 0**; ruff and mypy clean on 197 source files.
`control`, `worker` and `api` rebuilt.

**Next.** Unchanged: the calibrated EV, waiting on matured observations - oldest
post matures 2026-09-01, still private on YouTube. The open thread on this line
is enforcement, and it is genuinely larger: the schema would need somewhere to
put a requirement it could not parse, and the render planner and publisher would
each have to refuse rather than proceed.

---

**2026-08-27, twelfth session: phase 12 - the campaigns waiting on a decision
were waiting on a number, and the words were on file the whole time.**

Eight campaigns have been sitting at a human gate since 2026-08-25. Seven of
them are parked for the same reason, and it reads like parser noise:

    The parsed spec is incomplete: 16 clause(s) could not be parsed.

That sentence is everything the operator was ever shown - on the card and at the
terminal. The clauses themselves have been in `rules_spec.unparsed_clauses`
since the parse, verbatim, because `prompt.py` asks for them verbatim and says
why: *"that list is how a human learns there was something the schema had no
field for."* Nothing printed one. `cli.review`'s own module docstring has said
"a human reads the ones it listed" since M1, describing a surface that did not
exist.

**What FundingPips' sixteen actually were.** A link that MUST be in the channel
bio. An overlay text the video MUST carry - `20% OFF CODE: AF527550`. A minimum
of 20 seconds per post. A pinned comment carrying the referral code, *required
for payout* above 100K views. These are not clauses the parser fumbled; they
are the conditions the money is paid under, and CROS enforces none of them. The
operator was being asked to approve them by their cardinality.

* **Verbatim and un-clipped.** Every other long string in `render.py` goes
  through `_clip`, because elsewhere the detail is a nicety beside a decision
  already taken. Here the detail *is* the decision, and half an obligation
  still reads like a whole one.
* **Above the card, never on it.** A card is read at the top and pressed at the
  bottom; sixteen clauses in between push every button off the screen - the
  same reason `_MAX_REASON` exists. So `present()` sends the clauses first and
  the card after, and there is no window in which the buttons are live and the
  obligations have not arrived.
* **Split, not shortened, when a brief is long.** Telegram *rejects* a message
  over 4096 rather than truncating it, so the failure being guarded against is
  not an unreadable card - it is a card that never arrives, and an operator
  deciding on the clauses they were shown, which would be none of them.
  `_paginate` keeps each bullet whole; a single clause longer than a page gets
  a page to itself and goes over budget on purpose.
* **The terminal gets the parser warnings too, the phone does not.** Not an
  oversight and not laziness. `ACKNOWLEDGEABLE_FACTORS` is `{"unparsed_clauses"}`
  - a warning is the parser's footnote on a decision it *did* make, it parks
  nothing and no button releases it. It is context at a terminal and length on
  a phone.
* **`_view` reads the stored spec once.** It was already fetching it inside
  `_spec_deadline`; a second lookup for the clauses would be the same row read
  twice per card and ten times per `/queue`. `_spec_deadline` now takes the
  spec instead of finding it.

Counts: **2235 tests, exit 0**; ruff and mypy clean on 197 source files.
`docker compose build control && up -d control` done - a Telegram-visible change
is not live until the image is rebuilt, which this file has said since phase 6.

**What this does not do.** It does not enforce a single one of those clauses. A
campaign released with `--rerun` still produces clips with no overlay text, and
publishes to a channel whose bio CROS has never read. That is the honest next
thing on this thread, and it is larger than a display change: the schema would
need somewhere to *put* an obligation it cannot model, and the render planner
and the publisher would each need to be told to refuse rather than proceed.
Showing them is what makes the decision real; enforcing them is what would make
it unnecessary.

**Next.** Unchanged: the calibrated EV, waiting on matured observations. The
oldest post matures 2026-09-01 and is still private on YouTube. Before that:
`/waiting` still says 8 campaigns, 21 clips, 1 unwatchable post - the constraint
is an afternoon of the operator's, not a missing feature.

---

**2026-08-27, eleventh session: phase 11 - the phone could answer every
question and never asked one.**

`cli.sweep --dry-run` says nothing is sitting in a state a machine advances.
That is the automation working. What it does not say is that thirty things are
sitting in a state only a person advances:

    30 thing(s) waiting for you:
    - 8 campaign(s) to decide  (oldest 2d)  /queue
    - 21 clip(s) to watch  (oldest 1d)  /clips
    - 1 live post(s) nobody can watch  (oldest 1d)  /posts

Twenty-one finished clips had been waiting a day and a half. "Every decision
from a phone" has been an invariant since M5 and it was true the whole time -
of every decision the operator *thought to ask about*, which is a weaker
property than it sounds.

**`/waiting`, and `CROS_NUDGE_ENABLED` to make it arrive unasked.**

* **Causal order, not priority order.** A campaign nobody approved produces no
  clips; a clip nobody watched reaches no channel. Ranking them would be CROS
  having an opinion about which of the operator's afternoons is worth more,
  which is the one judgement it has no data for.
* **It never repeats itself.** `Waiting.fingerprint` is what the digest *says*,
  the last one sent is in `system_flags`, and an identical one is dropped. A
  reminder that arrives every half hour saying the same twenty-one clips is a
  reminder that gets muted - and a muted channel is worse than no channel,
  because the operator believes they would have been told.
* **The days waited are part of what it says, and that is what stops "never
  repeat" becoming "said once, then silence".** An untouched backlog changes
  when `2d` becomes `3d`, so the reminder escalates by itself at most once a
  day without ever repeating a sentence. Whole days rather than hours,
  deliberately: an hourly figure makes the fingerprint change hourly, which is
  the muting problem wearing a different hat.
* **Two throttles, answering different questions.** The interval bounds how
  often the *database* is asked; the fingerprint bounds how often the
  *operator* is. Collapsing them means either querying on every poll or leaving
  a real change unsaid for half an hour.
* **The recipients are `telegram_allowed_user_ids`.** No new setting: in a
  private chat the chat id *is* the user id, so the people who may command it
  are exactly the people it may talk to. A second list of destinations is a
  list that drifts from the first.
* **It runs in the poll loop, not on the Celery beat**, where the sweeper and
  the collector live. The reason is the destination: this is the only scheduled
  thing whose output is a Telegram message, and putting it on the beat means
  handing the worker a bot token and an allowlist so it can do from over there
  what this loop is already holding the connection open for.
* **A first digest that is quiet is not sent.** The first thing CROS ever says
  to somebody should not be that it has nothing to say. A quiet digest is the
  all-clear and is worth sending *after* a busy one.
* **Off by default announces itself.** `cli.control` prints that nudges are off
  at start-up, beside the object-store note and for the same reason: an
  operator who expects to be told and is not would conclude there is nothing to
  be told about.

`waiting()` counts in one transaction, and counts rather than lists - the
`queue` / `clip_queue` methods cap at a `limit` because a card has to fit on a
phone, and a digest saying "10 clips" when there are twenty-one would understate
the backlog with the same number every time. `unmeasured` means *no view count
on file*, not "no observations": since phase 10 a post records its audience at
publication, so observations exist before anybody has counted a view.

`system_flags` got a generic `flag_store` beside the kill switch's. No
migration - it has been a key/JSONB table since M0.

Counts: **2227 tests, exit 0**; ruff and mypy clean on 197 source files.

**Not switched on.** `CROS_NUDGE_ENABLED=false` in this machine's `.env`.
Turning it on starts sending a person messages, which is the operator's call and
not a session's.

**Next.** Unchanged: the calibrated EV, waiting on matured observations. The
oldest post matures 2026-09-01 and is still private on YouTube.

---

**2026-08-27, tenth session: phase 10 - the answer had been in the upload
response the whole time.**

Phase 9 made a private post visible to the operator on the next *sweep*. This
takes the same reading at the moment of publication, from the platform's own
answer to the upload, which is where it was available all along.

    requested   CROS_YOUTUBE_PRIVACY_STATUS=public     a setting in a file
    granted     video["status"]["privacyStatus"]        what YouTube did with it

**They can differ, and the difference is the expensive one.** An unaudited API
client's uploads are locked to private whatever the request said - YouTube's
unappealably, and it is written down in this file two milestones back. The
publisher was recording `self._privacy_status`: what it *asked for*, as though
it were an outcome. Same family as every "wired nothing" defect - shipped,
correct, unit-tested, and answering a question nobody had put to the world.

* **`PublishResult.visibility`** is read from the response, never from the
  config, and `raw` keeps both under `requested_privacy_status` and
  `privacy_status` so a disagreement is legible afterwards.
* **A response that says nothing claims nothing.** No `status` in the body is
  not a licence to fall back on the configured value - that fallback *is* the
  assumption being replaced.
* **The reading goes in through `record_observation`**, the same door a typed
  number uses, so it gets the same checks and fires the same
  `POST_NOT_REACHABLE`. The operator learns in seconds instead of days.
* **An audience on its own is now a measurement**, and that is not a loosening
  of "an empty observation is refused". That rule is about a person who opened
  the app and typed nothing. "The platform says this is private" is a fact read
  off the platform, it decides whether any later counter on this post means
  anything, and at publication it is the only thing there is to report.
* **`read_privacy_status` is shared** by the publisher and the collector, in
  `infrastructure/google/privacy.py`. Two copies of one vocabulary is one copy
  that gets a value added to it and one that does not - and these two adapters
  answering the same question differently is precisely the bug.
* **`cli.publish` stopped explaining the setting.** It used to print a
  paragraph about what `CROS_YOUTUBE_PRIVACY_STATUS` defaults to, which is a
  statement about a file. It now prints what happened.

Counts: **2198 tests, exit 0**; ruff and mypy clean on 194 source files. No
migration - phase 9's column is the one this writes to.

**Not verified against a real upload, and deliberately not.** Publishing a
video to prove a code path is real work on the real world; the read path was
re-checked against the live API instead (`private`, `public`, `public`, still
parsed correctly through the shared mapping). The next genuine publication is
the verification, and it will now say what YouTube did with it on the line
after the URL.

**Next.** Still the calibrated EV, still waiting on matured observations. The
oldest post matures 2026-09-01 and is still private on YouTube - the one thing
in this whole chain CROS cannot do for itself.

---

**2026-08-27, ninth session: phase 9 - the first post CROS ever published had
been private on YouTube for three days, and nothing had asked.**

Phase 8 left one buildable thing in the ranking - a real expected value to
replace the break-even proxy - and said it needs observations rather than code.
Looking at the observations first found this:

    01a03aa4  2LNBnd6Y8jI   LIVE in CROS   private on YouTube   5 views since 08-25
    01a03eda  KWmoMpZbbkA   LIVE           public               33
    01a04033  z9fHWyJbEG8   LIVE           public               54

Five views on a post nobody but its owner can open are the owner's own replays,
and all five were on their way into the median that prices the next campaign.
**The fact was never missing.** The collector has written `privacy_status` into
`raw` since the first automatic sweep, and the comment in `record_observation`
says in as many words that this is how a reader finds out later that a post with
five views was private. Nothing read it back. A fact recorded and a fact used
are two different things, and the gap between them was a column.

**`metrics.visibility` (`a3f79c25d1b8`), and the reader treats it three ways.**
`PUBLIC`, `UNLISTED`, `PRIVATE`, `NULL`.

* **Only `PRIVATE` is excluded from the view history.** An unlisted video is
  watchable by anyone holding the link - which is exactly how a campaign's
  reviewer opens one - so it earns less because nothing distributes it, not
  nothing. Folding it in would throw away real posts to fix a different problem.
* **`NULL` is not an accusation.** Every observation taken before this column
  existed carries none, and reading absence as "private" would drop the whole
  back catalogue out of the median on the strength of a field that had not been
  filled in yet. The mirror image of the bug, and the same mistake.
* **A word YouTube has not used before is unknown, not private.** `_visibility`
  maps three strings and logs anything else; `raw` keeps the word. Guessing
  pessimistically is still guessing.
* **Excluded, never floored to zero.** A private post is not a post that did
  badly. It is not a published post.

**The exclusion is a reading, so the remedy is a measurement.** Nothing is
marked and nothing needs un-marking: `view_history` looks at the newest reading
that carries an audience, so making the video public and measuring it again
brings the post back by itself. Verified: `count=2, median=33` against the live
database, where without the rule it is `count=3` over a 5 nobody saw.

**The count and the audience come from different rows on purpose.** A human
typing a view count asserts nothing about who can watch it, and letting that
silence overwrite what the platform said an hour earlier would put an
unwatchable post straight back into the median. `view_history` and
`latest_visibility` take the same reading deliberately - one refuses a claim and
the other prices the next campaign, and two answers to one question is how they
drift.

**`--submit` refuses, and that is the only new refusal.** A submission is a
claim made to somebody who is about to open the link and find nothing; a
rejected claim is on file against the channel. It names `--observe` in the
remedy, because the operator may have fixed it on the platform a minute ago and
CROS would not know until the next sweep.

**`POST_NOT_REACHABLE` is written when the answer changes, not when it is
true.** An hourly event repeating itself is how the one that matters gets
missed. `public -> unlisted` is silent (both watchable, nothing downstream
decides differently); a *first* reading that is private is not, because "it has
always been like this" is exactly what happened here for three days.

**The card keeps the number and says what it is a number of.**

    - 01a03aa4  youtube:@joker-e6t9b  1d old  5 views  (private)

    1 nobody can watch. Change that on the platform, not here - CROS reads the
    audience, it cannot set it. The next reading puts the post back in the
    history by itself.

Verified against the real API and the real database, not a fixture: a sweep
recorded `was=null now=PRIVATE` for the live post, `measure --live` names it,
the audit log holds one `POST_NOT_REACHABLE`, and `/posts` renders the two
lines above. Containers rebuilt - the second step is still a rebuild.

Counts: **2191 tests, exit 0**; ruff and mypy clean on 193 source files.
Migration `a3f79c25d1b8` on both databases.

**Next.** Unchanged, and now on evidence that is worth calibrating from: the
break-even proxy is still the ranking's own docstring's complaint, and it needs
matured observations. The oldest post matures 2026-09-01 - *if* somebody makes
it public, which is the one thing here CROS cannot do.

---

**2026-08-27, eighth session: phase 8 - the sweeper's ordering became something
that can be wrong.**

Phase 7 made the sweeper claim that one campaign is the best use of the next
hour. Nothing checked that claim against anything. `cli.sweep --report` is where
it meets what happened:

    In 3 day(s) the sweeper made 53 attempt(s) across 8 campaign(s): 53 moved, 0 stalled.

      AiXFunded  RULES                              VIABLE        not measured
          27 attempt(s) over 12 entities: 27 moved, 0 stalled
      SEGA - Crazy Taxi: World Tour - Multiplayer   never scored  not measured
          18 attempt(s) over 6 entities: 18 moved, 0 stalled

* **Ranked by the same key the sweeper chose with**, so the report and the tick
  cannot disagree about which campaign was worth the hour. A campaign near the
  top with many attempts and no movement is the one sentence this exists to
  produce.
* **`not measured`, never `$0.00`.** A campaign with no payout row has not
  earned nothing - nobody has looked. Only `RECEIVED` payouts count; an
  `EXPECTED` one is what the terms *owe*, and adding the two would produce a
  figure that is neither.
* **No rate of return, and that is the point.** With no matured observations any
  such figure would be invented, which is the one thing this system is built not
  to do. This is the record a calibrated EV needs, not the EV.
* **`moved` is an inference and says so, once.** `SWEEP_ATTEMPTED` before every
  walk, `SWEEP_STALLED` after every walk that changed nothing - exhaustive, so
  `moved = attempts - stalls` needs no third counter that could disagree.
  **Caveat with a date on it:** attempts recorded before `SWEEP_STALLED` existed
  (i.e. before this morning) have no outcome on file at all, and that
  arithmetic counts them as movement. The `53 moved, 0 stalled` above is exactly
  that window - those 21 asset attempts on 2026-08-26 all stalled.

**One bug the suite would never have found.** `dict(rows)` on a SQLAlchemy
`ChunkedIteratorResult` raises `TypeError: not subscriptable` - and ruff's C416
"unnecessary dict comprehension" is what rewrote the working comprehension into
it. A lint autofix is a code change and deserves the same running as any other.

Counts: **2167 tests, exit 0**; ruff and mypy clean on 193 source files. No
migration.

**And `/sweep` on the phone, the same afternoon.** The report existed only at a
terminal, and "every decision from a phone" has been an invariant since M5 - the
decision this one carries being the least glamorous and most expensive of them:
whether to leave the automation running. It is the only read-only command with
no buttons, deliberately, because that decision is taken with
`CROS_SWEEPER_ENABLED` and a restart rather than a press. A mistyped day count
falls back to a week and says nothing about it: answering a typo with a refusal
card costs a round trip to teach the operator what they already know.

**And the twenty minutes after that.** `/sweep` was committed, green, and still
answered `Unknown command` on the phone: the source is baked into the image, so
the poll loop keeps answering from whatever code it started with. The container
had been up 13 hours. `docker compose build control && docker compose up -d
control` fixed it, and the lesson is now in the README beside the command list -
this is the deploy-shaped member of the same family as the four wiring defects.
**Adding a Telegram command is two steps, and the second one is a rebuild.**

**And what reading the first real card found.** It said *"53 moved something; 0
stalled"* over a window that contained the 21 asset attempts which had all
failed - they predate `SWEEP_STALLED`, so nothing was subtracted and the whole
column was the inference. The terminal prints that caveat unconditionally; the
phone card printed nothing. It now says so **when nothing in the window recorded
a stall**, which is exactly when the number is entirely inferred - and stays
quiet otherwise, because one sentence on a phone has to earn its place.

**Next.** The report has nothing to report *about earnings* until a post is
published and measured, which is the same wall M8 has been behind since M7: the
system is finished and the history it reasons from is not. The one buildable
thing left in the ranking is what its own docstring names - a real expected
value replacing the break-even proxy - and that needs observations, not code.

---

**2026-08-27, seventh session: the backlog was drained, and draining it found
three more things that only a real file could say.**

The wiring fix from the sixth session was verified the only way that counts -
by running the seven stuck assets and the one stuck clip through it.

    01a03e44  STORED -> TRANSCRIBED -> INDEXED    15.0s audio, 0 segments, 0 moments
    01a03e36  STORED -> TRANSCRIBED -> INDEXED    57.1s audio, 0 segments, 0 moments
    01a03e42 / e47 / e48 / e48                    same, all four
    01a03f20  STORED -> FAILED                    no audio track at all
    01a03e8e  MOMENT_DETECTED -> CLIP_GENERATED -> VIDEO_REVIEW_REQUIRED
              43.3s, 12.5MB, QC passed, waiting for somebody to watch it

**Finding 1: a silent video was reported as an internal decoder fault.**
faster-whisper hands the path to PyAV, which asks for stream ``audio=0`` and
raises ``IndexError: tuple index out of range`` when there is not one. So
``01a03f20`` - 24MB of h264 with no AAC track beside it - was terminally
``FAILED`` carrying *that* as its reason. ``FAILED`` may well be the right
outcome for a transcript-driven pipeline; "tuple index out of range" is never
the right reason. The adapter now asks PyAV the same question first, with the
same library, so the two cannot disagree, and a container PyAV cannot open is
deliberately **not** answered as "no audio" - unknown is not silent.

**That asset is terminally FAILED with the old, useless reason on it.** It was
advanced during this session and ``FAILED`` is terminal for an asset. The
outcome is correct (the file genuinely has no audio); the recorded sentence is
not. Nothing rewrites it, because ``state_reason`` explaining a transition that
really happened is not a field to edit after the fact.

**Finding 2: *this batch* of footage has no speech in it.** All six of the
2026-08-26 Drive assets transcribed to **zero segments** - whisper's VAD removed
the entire track each time. They are game capture: the first is
`CrazyTaxi_Multiplayer_FULL_9x16.mp4`. The moment detector is `transcript-1.0`
and derives every one of its six signals from a transcript, so speechless
footage yields **zero moments**, every time.

**Not a claim about the operator's footage in general, and the first version of
this note said otherwise.** The FundingPips shorts library indexes fine - 1 to 7
moments each, from 2 to 331 candidates, with real quoted speech in the excerpts.
The rule is per batch, not per operator:

> Footage with people talking in it goes through `--from-moment`. Game capture,
> b-roll and anything else nobody speaks in goes through `cli.clips --edit`,
> which reads the footage rather than the words.

Counts: **2128 tests, exit 0**; ruff and mypy clean on 192 source files.

**The live database is now clear.** `cli.sweep --dry-run` finds nothing in any
machine state. One clip waits at `VIDEO_REVIEW_REQUIRED` for a human to watch
it, which is the correct place for it to wait.

**(b) is done, and it turned out to be smaller than it looked.** The detector
had been saying it the whole time - `no_speech` is a `REFUSAL` factor with a
paragraph of its own, `explain()` folds it into `state_reason`, and `--show`
printed it. **`--advance` did not**, so the command that does the work printed
`STORED -> TRANSCRIBED -> INDEXED` and stopped talking, and an empty index and a
full one looked identical at the only moment anybody was watching. `--advance`
now prints what was concluded, and both commands name `--edit` when - and only
when - the transcript is empty. The judgement is one pure function, `_guidance`,
because the interesting part is telling the two empties apart: "no span cleared
the floor" is about footage the detector could read and has no second tool to
suggest; "nothing was said" has one.

**Next: phase 8** - measure which campaign the sweeper spent its ticks on and
what they earned. *(Done the same day; see the top of this file.)*

---

**2026-08-27, sixth session: the sweeper's own log was asked why nothing was
moving, and the answer was that three whole machines had never been wired.**

Phase 7's first real dry-run showed nine live entities, all over budget, all
silent. Chasing that produced two things - a production defect that had been
there since M3, and the record that would have surfaced it in a day.

**The defect. The worker could not read a file, transcribe one, or render one.**
`asset_tasks.configure_content` was called by `cli.assets` and by nothing else;
`clip_tasks.configure_clips` and `edit_tasks.configure_editing` by `cli.clips`
and nothing else. So every asset task, every render and every edit the worker
was ever handed died on its first line, and the scheduled sweep spent 21
attempts across seven real assets discovering that repeatedly.

    01a03e36  STORED  swept 13:34, 13:44, 13:54 - state unchanged, reason unrecorded
    ...        x7 assets, 296MB / 295MB / 36MB / 77MB / 33MB / 74MB / 24MB of footage

Fourth occurrence of one shape: nine unregistered Celery tasks; a source
registry no worker populated; `cli.sweep --once` with no brief parser; and now
this, which is the largest - not one step, three machines. Every one was an
adapter that existed, was correct, was unit-tested, and was never handed to the
process that needed it.

* **`configure_content_from_settings` in `wiring.py`**, called by
  `configure_providers_from_settings` before the model and outside its `try` -
  storage, fetching, transcription and rendering need no credential. Both CLIs
  now call the shared function instead of carrying their own copy, because two
  copies of a wiring is one that gets called and one that gets forgotten.
* **The guard discovers rather than lists.** `_configure_hooks()` walks
  `cros.infrastructure.workers`, finds all nine `configure_*` entry points, and
  the test fails if `wiring.py` never mentions one. It asserts against the
  source text on purpose: half these hooks only *run* when a credential exists,
  so "was it called" cannot be the question without inventing credentials, but
  "does the one place that wires production know this machine exists" can be.
  Run against the code as it was this morning, it names exactly the three that
  were missing.
* Verified in a real process against the real `.env`, not a fixture:
  `S3Storage`, `HttpMediaFetcher`, `faster-whisper/medium@int8`,
  `FfmpegRenderer`, `claude-opus-5`.

**The record that should have caught it: `SWEEP_STALLED`.** A sweep that moves
nothing now writes what stopped it, and the next tick's refusal repeats it -
*"already swept 3 times without moving - last time: stayed in STORED, then
stopped: No transcription client is configured"*. Deliberately **not** counted
against the budget: `SWEEP_ATTEMPTED` is the budget, and counting the outcome as
a second attempt would silently halve it. A sweep that moves something writes
nothing extra, because the transitions already say what happened.

Counts after all of it: **2121 tests, exit 0**; ruff and mypy clean on 192
source files. No migration - `event_type` is a string column precisely so a new
event never needs one.

**Next, and it needs the operator.** The seven assets are still stuck and their
budget will age out within 24h of their last attempt. Starting the worker will
now actually transcribe 800MB of footage on the local GPU - that is real work on
real data and it was not started unasked. Decide whether to bring the stack up
and let the sweeper drain them, or clear them by hand first.

---

**2026-08-27, fifth session: the sweeper stopped working on whatever had been
waiting longest and started working on whatever is worth the most.**

Phase 7. One sentence: *a tick can only afford some of what qualifies, so the
order it works in is a decision about money, and it is now the same decision the
score prints.*

    before   oldest first          the campaign that cannot clear its break-even,
                                   because it got stuck first
    after    best campaign first   the one paying 542% of its floor, and age only
                                   between two clips of the same campaign

* **The order is `cros.core.economics.ranking`'s, unchanged.** `rank_key_of`
  is the one addition: `rank_key` for a caller that may have no score at all.
  A sweeper with its own notion of "best" would be a second opinion about the
  only thing CROS is for, and the two would drift - the same argument that keeps
  the sweepable states in the pipeline's own `STEPS` table.
* **An unscored campaign ranks with `UNSCOREABLE`, not last.** Being priced is
  what the sweep is about to do to it. Rank the unscored behind the
  unprofitable and the order becomes self-fulfilling: a campaign never advanced
  is never scored, and never learns it was the best one available.
* **The ordering happens inside `decide`, not in the caller.** Seventh member of
  the "wired nothing" family, headed off in advance: a caller that has to
  remember to sort is a caller that eventually does not, and ordering is what
  turns the batch cap from "the oldest 25" into "the best 25". It belongs with
  the cap.
* **The sort is stable**, so the old behaviour survives inside the new one. SQL
  still hands candidates over oldest-first, so age decides inside a tier.
* **`sweeper_batch_size` is per *kind*, and always was** - campaigns, clips and
  assets are three machines with three walkers and a budget each. The comment
  claiming otherwise is corrected. Ranking orders within a kind; it does not
  make a clip compete with an asset.

**What only a real run found.** `cli.sweep --dry-run` against the working
database prints nine candidates and would sweep none of them: **the entire live
backlog is over budget** - one clip and seven assets, three attempts each - so
phase 7 changes nothing until a human moves something. And the seven assets rank
as unscored not because they have no campaign but because their campaigns parked
at `REVIEW_REQUIRED` and **a campaign that parks before `SCORING` never gets a
score at all**. So the ranking discriminates only after scoring; before it,
everything is one tier and age decides, exactly as before. That is correct, and
it is also the reason this feature will look like it does nothing for a while.

    clip   01a03e8e  MOMENT_DETECTED  VIABLE, break-even 3
    asset  01a03e36  STORED           unscored (campaign parked at REVIEW_REQUIRED)

Counts after all of it: **2110 tests, exit 0**; ruff and mypy clean on 192
source files. No migration - phase 7 reads what phase 5 and 6 already wrote.

**Next: phase 8** - nothing about the order is measured. Which campaign the
sweeper actually spent its ticks on, and what those ticks earned, is the first
question a calibrated EV ordering needs an answer to, and it is the thing the
ranking's own docstring has been waiting on since M5. *(Deferred: asking the
first half of that question found a production defect instead - see the top of
this file.)*

---

**2026-08-27, fourth session: CROS learned to refuse a campaign, and the first
thing it refused was one the operator had already lost an evening to.**

Phases 5 and 6 of the autonomous-revenue roadmap. The judgement they encode is
one sentence long: *a campaign's rate is the number everybody reads, and the
number that decides whether it pays is the payout floor measured against what
the field is actually achieving.*

    Boxer AI      $1 / 1k   paid at 30,000   best clipper: 205 views
    AiXFunded     $6 / 1k   paid at  2,000   best clipper: 10,847 views

Reading the rate alone makes Boxer AI look like a sixth of AiXFunded. Reading
the floor against the field makes it unworkable, and nobody on it had been paid.

* **`campaign_market` (`c8a2f47d91e3`, `e5b1d84c72af`) - snapshots, never an
  UPDATE**, for the reason `metrics` are: a pool 14% spent last week and 90%
  spent today is a fact, and a mutable row would erase it. Every column is
  nullable because every one can genuinely be absent; a page that does not
  publish its approval rate is not a page reporting zero.
* **The numbers are typed in, and that is not a shortcut.** Whop's ToS forbid
  scraping the listing and their own support confirmed there is no discovery
  endpoint. `EvidenceSource.HUMAN_ENTRY` on every row says so, so a later
  reader cannot mistake them for an API's.
* **The verdict reaches scoring, in the scoring path.** `_score_context` fetches
  the reading itself rather than taking it from a caller who might forget -
  the sixth member of the "wired nothing" family, headed off this time. The
  integration test runs the *same* brief twice, with and without a reading, and
  the only difference is `RECOMMENDED` vs `REVIEW_REQUIRED`.
* **The floor compared is the hardest one known, from wherever it came** -
  break-even, the brief, or the page. A brief paying from 100 views whose clip
  costs 2,000 views to cover does not become worth doing because somebody
  reached 300. The CLI alone cannot make that call; only the engine sees
  break-even.
* **A refusal is a `REFUSAL`, never a `REJECTION`.** The 25% share below which a
  floor counts as out of reach is a constant somebody may argue with, and the
  page can say something different next week. Neither is grounds for the
  terminal `ABANDONED`. The approval rate is disclosed and never priced into
  the brief's arithmetic, so a number typed off a web page cannot drive a
  campaign terminal.

**What only a real run found, again.** Phase 6 passed its whole suite and then
said nothing about Boxer AI: its 30,000-view floor was on the listing page and
nowhere in the brief, so the engine had the field's best attempt and nothing to
hold it to - silent on the one campaign the feature exists to refuse. Hence
`e5b1d84c72af`: the floor is part of the reading now. Verified against the
working database, not a fixture:

    Boxer AI      UNSCOREABLE   205 against 30,000 - 0.7% of it
    AiXFunded     VIABLE        542% of its floor
    FundingPips   VIABLE        453% of its floor, 42% of the pool unspent

**One test-harness trap worth remembering.** Inserting a class immediately above
`class TestScoreCli:` put it *between* the class and its
`@pytest.mark.usefixtures("wired")` decorator. `TestScoreCli` silently lost its
database wiring and three tests failed with a Postgres auth error that had
nothing to do with the change. When a test starts talking to the wrong
database, check what decorates it before believing the traceback.

Counts after all of it: **2096 tests, exit 0**; ruff and mypy clean on 192
source files. Both databases are at `e5b1d84c72af`.

**Next: phase 7** - the sweep should *choose* what to work on with this ranking,
instead of advancing whatever has been sitting still longest. That is where
"maximise net profit" stops being an opinion the score prints and becomes an
order of execution. *(Done the same day; see the top of this file.)*

---

**2026-08-26, third session: Drive stopped being a thing CROS could do and
became a thing it does.** The grant is live and a real folder is being read -
and reading a real one found what reading the code would not have:

* **`drive.readonly`, and nothing wider.** Consented by
  the operator's Google account and verified against the live API. It reuses the
  YouTube desktop client - one application, two grants - so revoking CROS at
  myaccount.google.com/permissions revokes both.
* **a brief arrives as a shortcut, not as a document.** Nobody copies a file a
  stranger shared with them. The transport follows the pointer and hands the
  pure layer the *target*, so trust is the target owner's - the first real
  folder now reports `adi@clipfarm.biz`, quarantined, instead of skipping the
  only brief it had.
* **`poll_source` had been registered and uncallable since M4.** The source
  registry was only ever populated by the two CLIs, so the scheduled poll this
  session added would have fired into "No campaign source is configured" every
  ten minutes. Same family as the nine unregistered tasks; found the same way.
* **footage now arrives three ways** - `cli.assets --drive <link>`, `/drive` on
  the phone, or sending the bot a video - and none of them needs a briefs
  folder, which is why the grant and the folder are configured apart.

* **the first brief to arrive by itself has been parsed.** `$1.25 per 1,000
  views`, US audience, `#GoliWalmart`, TikTok / Reels / Shorts. It parked at
  `REVIEW_REQUIRED` naming 12 clauses the schema could not represent, which is
  the design working. Cost: **$0.054**. The footage link was in the brief all
  along - `https://f.io/nzx3cW3p`, one of the 12.

Counts after all of it: **1974 tests, no failures, no skips**; ruff and mypy
clean on 179 source files.

---

**2026-08-25, second session: the first campaign reached `RECOMMENDED`, and
getting it there found four production defects that no amount of reading would
have.** They are written up under "The four walls" below. The short version:

* the integration suite was running against the **working database** - reading
  the operator's real accounts and committing rows into it. It has its own now,
  and conftest refuses anything not named like one.
* **nine of twenty Celery tasks were never registered**, including the one every
  Telegram button that re-enters the pipeline enqueues. The card said "queued
  for the worker"; the worker said "unregistered task" and threw it away.
* the **container image had no model**: `pip install .` omits the optional
  Anthropic SDK, so a containerised CROS could never parse a brief.
* `REVIEW_REQUIRED` **had no exit that meant yes** - in three different places,
  each discovered only by walking into it.

Counts after all of it: **1902 tests, no failures, no skips**; ruff and mypy
clean on 176 files.

---

**M0, M1, M2, M3 and M5 are complete and verified**, and transcription is no
longer a stub — open question 9 is answered and the faster-whisper adapter is
wired. Nothing is half-finished. **1719 tests pass with PostgreSQL and zero
skips**, `ruff` and `mypy` are clean on 164 source files.

**Everything buildable without an API key, a platform grant or real published
history is now built** (2026-08-24). The last three were Known gaps #12 and #13
and the payable half of account allocation.

**Drive is the second ingress, shipped 2026-08-25**, and it was the last item on
the buildable list. A folder the operator owns, polled read-only, with a trust
model that is *not* the mailbox's because a folder cannot tell you the same
things a mailbox can. See "The second ingress" below. It needs an OAuth grant to
do anything, so it joins the mailbox in "waiting on the operator" - but unlike
the LLM key, nothing else in CROS is waiting on it.

**Every decision in CROS can now be made from a phone.** The last two could not
be buttons - a post's URL and a view count - and are asked as questions answered
by reply. `/publish` and `/posts` are the new commands. See "The two decisions a
button could not carry" below. Known gaps #12 and #13 are closed with it, which
leaves nothing in that list that is merely unbuilt: what remains is blocked or
deliberate.

**M4 is closed** against its declared scope — templates, content types A–D, the
render planner, QC, the FFmpeg renderer, the clip pipeline and `cros.cli.clips`.
A real file has gone end to end (see "M4, verified against a real render"), and
`--approve` / `--reject` now make `VIDEO_REVIEW_REQUIRED` actually leavable. Two
things sat deliberately *outside* M4's criteria and both are now done: the
render-path budget guard (Known gaps #8) and Telegram clip cards (Known gaps
#9). See "Closing M4" below.

**M7 is done, and with it the last clause of what "finished" means.** What a
post got, what the campaign credited, what it accepted and what it paid are
recorded; reconciliation compares them with what the brief's own terms owe;
and expected value - refused since M2 for want of observations - now computes
as soon as there are mature ones. See "Measurement" below.

**M6's assisted half is shipped.** A rendered, approved clip can now be
prepared for publication, handed to a human as a package, and recorded as live
against the URL they paste back - `cros.cli.publish`, `workers/publish_tasks.py`,
`infrastructure/publishing/`. The *adapters* are still blocked on developer
access nobody has, and that is the only part of M6 that is. See "Assisted
publication" below.

**Eligibility now answers "what do I do about it?"** — a campaign that no
account qualifies for names the fix instead of dying at `NOT_ELIGIBLE`, and the
Telegram card carries a `[RE-EVALUATE]` button. See "The remedy" below.
`cros.cli.accounts` is the other half of it: until this session there was no way
to link a publishing channel at all.

**The oldest gap in this file is closed** — what rights actually cleared is no
longer thrown away into an event payload. See "The clearance" below.

## The four walls, and what each one cost to find

Driving one real brief from ingestion to `RECOMMENDED` on 2026-08-25 took four
fixes. Not one of them is visible from the code; all four needed the thing to
actually run. The M4/M6 lesson - *an adapter over an external system is not
verified by its unit tests* - turns out to understate it: **a system is not
verified by its unit tests either.**

### Wall 0: the suite was running against the working database

`CROS_TEST_DATABASE_URL` pointed at `cros`. The integration fixtures are not
read-only - `db_session` rolls back but `db_session_factory` commits by design -
so the suite had been leaving rows behind in the operator's own database for
months. **1213 orphan clips** were still there. Worse, it *read* what was
already on file: linking one real YouTube channel turned nine passing
eligibility and control-plane tests red on a working tree nobody had touched,
because a brief the fixtures expect nobody to qualify for suddenly had a
qualifying channel.

Neither half is a test bug. A suite that writes into production data is a
data-loss path that has been lucky, and a suite whose verdict depends on the
machine's real inventory is not a suite. `conftest` now refuses a database whose
name does not end in `_test`, **on the command line** rather than three minutes
into the run, and `CROS_TEST_ALLOW_ANY_DATABASE=1` is the deliberate override.

A second leak of the same kind, fixed with it: `Settings()` loads `.env`, and the
suite runs from the repo root, so every `Settings()` in a test was reading the
developer's own credentials. It stayed invisible until YouTube was configured
here and three wiring tests started failing. `pytest_configure` takes the file
away from the whole suite. Exported `CROS_` variables are deliberately left
alone: a variable somebody exported for this run is an instruction, unlike a
file that is merely lying around.

### Wall 1: nine of twenty Celery tasks were never registered

`autodiscover_tasks` takes **one module name per call** and only two were named.
`pipeline`, `clip_tasks`, `asset_tasks`, `publish_tasks` and `discovery_tasks`
were invisible to the containerised worker, so `cros.critical.advance_campaign` -
what every Telegram button that re-enters the pipeline enqueues - arrived as
"received unregistered task" and was discarded. The card said "queued for the
worker". Nothing ran, ever.

Nothing caught it because the suite calls the functions directly, which is the
right way to test what they do and cannot notice that the *broker* cannot find
them. `tests/unit/test_celery_registration.py` reads the source for
`@celery_app.task` and asserts the app registers every one.

### Wall 2: the image could not parse a brief

`pip install .` installs the base dependencies; the Anthropic SDK is an optional
extra. Every worker started, wired publishing, and then failed its own provider
signal with *"the anthropic package is not installed"*. The extra is optional for
a developer who only wants to render clips; an image that **is** the whole system
has no such excuse, so the Dockerfile installs `.[llm]`. `[transcription]` stays
out on purpose - faster-whisper carries the CTranslate2 runtime and downloads
weights on first use, and here transcription runs on the host where the GPU is.

### Wall 3: `REVIEW_REQUIRED` had no exit that meant yes

This is the one that was flagged "decide before production", and it turned out to
be three walls stacked. The operator's answer, taken on 2026-08-25: **a tracked
override, plus fewer false positives.**

**3a - the pattern.** The deterministic layer flagged `crypto_assets` on a brief
whose only mention of crypto was a *prohibition*: "do not use #crypto". Two
mechanisms answer it and they are different in kind. The **mask** stops the false
positive being produced - the brief's own forbidden hashtags are blanked before
the denylist reads the text, only the hashtag token, only where the brief listed
it, and only for the deterministic layer, because the model must still see the
brief as written. The **clearance** releases one that was produced anyway: a row
naming the finding, the reason, the author, scoped to the brief's hash and the
policy version.

**3b - the model's own deferral.** With the pattern gone, the campaign parked
anyway: the model said, correctly, that it could not rule out `financial_promises`
from a brief that never describes what its source material claims. That is the
*commonest* real park and precisely the question a human closes by looking at the
material. `model_judgement` is releasable under the same scopes, with the same
refusals: never a `REJECT`, never a verdict the model did not give.

**3c - the eight clauses.** Then the risk gate raised HIGH on `unparsed_clauses` -
the same eight clauses the operator had just read in order to release the campaign
the first time. Every real brief has clauses a schema cannot hold, so **no real
brief could ever have been scored**. A risk factor may now be accepted, and
exactly one is acceptable: `unparsed_clauses`, whose whole content is "nobody has
read this". `platform_not_permitted` and `quarantined_accounts` are facts about
the account inventory and a sentence does not change what channels exist;
`missing_rights_grant` is a conclusion about the brief's own words. An accepted
factor is dropped from the **level** and never from the record.

`ethical_clearances` became `gate_clearances` with 3c: the row records "a human
looked at this finding and released it", which is the same fact whichever gate
produced it. Findings are namespaced - a bare id is a policy category,
`model_judgement` is the model's deferral, `risk:<code>` is a factor - and each
gate decides which of its own may be released. Ethical releases die with the
policy file they were granted under; risk acceptances have no policy file, so they
are scoped separately rather than silently revoked by an unrelated YAML edit.

### The bug underneath all three

"Re-run gates does nothing" had a second cause nobody had looked for: **every
verdict was cached, including the deferrals recorded because the provider timed
out.** Once one was on file, re-running read the outage straight back and parked
the campaign again - for as long as the brief and the policy were unchanged, which
is for ever. A five-minute outage became a permanent verdict whose only escape was
discarding the campaign. The rows stay (they are evidence of what happened) and
are no longer served as answers.

### And one that was not a dead end, just wrong

A brief says "YouTube Shorts"; an account says `youtube`. The two were compared
with `in`, so the risk gate raised `platform_not_permitted` **HIGH** against the
only channel the operator owns, *and* the eligibility gate ruled that channel
ineligible - which is terminal. `core/domain/platforms.py` maps surface forms onto
the vocabulary and refuses to guess: an unrecognised name is tidied and otherwise
left alone, so a brief naming Snapchat still compares unequal to everything and
still says the right thing.

### The fifth wall, and the one that mattered most

**`Publisher.publish` had no caller.** `YouTubePublisher` shipped in August, was
wired at start-up and declared `OFFICIAL_API` to the risk gate - a claim that
CROS can publish without a human, which campaigns were *priced against* - while
`prepare_publication` built an assisted package on every path. The adapter was
unreachable from anywhere in the system. Nothing short of trying to publish
something would have found it, because everything about it looked finished.

`publish_now` is the missing call. Its order is the safety argument: the row is
claimed (`PENDING -> SUBMITTED`) in its own transaction *before* the network
call, because the platform has no idempotency key and nothing on the far side
refuses a duplicate upload; the cost is recorded whichever way the upload goes,
because a failure still spent quota and quota is the real limit (10,000 units a
day against 1,600 per upload is six); and `record_failure` is deliberately *not*
called on an exception, because an upload that failed after the claim may or may
not have created a video, and deciding that from an exception would be inventing
a fact. A stuck `SUBMITTED` post is resolved by a human looking at the channel.

Verified against the live API: https://www.youtube.com/shorts/2LNBnd6Y8jI,
private, 1600 quota units, `LIVE` with its URL and video id on the row.

### What the run produced

`DISCOVERED -> DEDUPED -> PARSED -> REVIEW_REQUIRED` (8 unrepresentable clauses,
correctly), then the three releases, then
`ETHICAL_REVIEW -> LEGAL_REVIEW -> RISK_REVIEW -> ELIGIBILITY_CHECK -> SCORING ->
RECOMMENDED`. **VIABLE** as `B_CREATIVE_CLIP`: 0.0175 USD/clip, break-even at 18
views against the brief's own 5000-view payment floor, capacity 270 clips,
expected value **UNKNOWN** with `NO_DATA` confidence, and nine disclosure factors
saying exactly which numbers do not exist. Parse cost $0.0736, ethical review
$0.0235 per call.

Then the rest of it, the same day: approved, joined, `source.mp4` ingested and
transcribed by local faster-whisper `medium` (12 segments, real speech), one
moment ranked from 26 candidates at 00:00-00:40.2 - starting and ending at a
pause, inside the brief's own 15-60s window - cut as `B_CREATIVE_CLIP` at
1080x1920 with burned captions, QC passed 5 of 6 (fps skipped), **a frame
actually looked at** before approval, prepared against the Joker channel, and
uploaded automatically. Measured at 0 views, which is true of a private video,
and reconciled to nothing owed.

The identifiers, in case any of it needs re-reading: campaign
`01a03948-b37e-7b2c-babf-f3473d53a439`, asset
`01a03a8e-9ee4-7217-9483-b203ca39ce25`, clip
`01a03aa2-4e0a-70d9-aa47-4225fd5ea544`, post
`01a03aa4-a292-7631-a6da-76b5d58adb6c`.

## The sweeper, and why it is off by default

Known gaps #2 is closed - the operator asked for it on 2026-08-25 - and it ships
**disabled**. "Nothing moves except because a human asked" stays true of a fresh
clone; turning it on reopens that deliberately.

The design decision worth keeping: **the sweeper does not own a list of safe
states.** An entity is sweepable exactly when its state is a key of the pipeline's
own `STEPS` table, which is the same table the manual walk reads - so every state
absent from it is outside the sweeper by construction, for the reason it is a
stopping point. A second list would be a second opinion that drifts.

Two restraints are its own. **Stillness**: an entity is only picked up once it has
held its state longer than the grace period, or the sweeper races the worker it
exists to rescue. **A budget**: a gate that fails on a provider error leaves the
state unchanged, so the entity qualifies again every tick, for ever - which is
exactly the objection this feature was deferred on for months. Attempts are
counted in the append-only audit log (`SWEEP_ATTEMPTED`) and recorded *before* the
walk, so a step that kills its worker is spent out of budget rather than repeated.

A third rule is not a restraint but a choice, added 2026-08-27 as phase 7.
**Worth**: the batch cap means every tick chooses, and it now chooses by what
each candidate's campaign is worth rather than by how long it has sat still.
`_candidates` reads the current score out of `campaign_scores`
(`ScoreStore.current_many`, one `DISTINCT ON` query for the batch) and
`decide` orders by `rank_key_of` before applying the cap. A campaign nobody has
scored ranks with `UNSCOREABLE` - above what is known not to be worth doing,
below what is - and the sort is stable, so age still separates two entities of
one campaign.

And one record, added 2026-08-27 for the reason the refusals carry a sentence:
**a sweep that moves nothing writes `SWEEP_STALLED`**, carrying what stopped it,
and the next tick's refusal repeats it. Not counted against the budget -
`SWEEP_ATTEMPTED` is the budget, and counting an outcome as a second attempt
would halve it. A sweep that *moves* something writes nothing extra, because the
transitions already say what happened.

`python -m cros.cli.sweep --dry-run` decides everything and touches nothing, and
ignores `CROS_SWEEPER_ENABLED` - being able to see what a sweeper *would* do is
the main reason to look before turning one on. It earned that on the first try:
the dry run showed 1213 leftover test clips at `MOMENT_DETECTED` that the sweeper
would have spent its first hour rendering. They were cleaned out first.

## What "finished" means, and what is left

The milestone table says when the code is done. This says when the system is:

> A brief arrives by email, is parsed, scored and gated; the clips it justifies
> are cut and approved from a phone; the approved ones are published; and the
> views and the money that come back are recorded and reconciled against what
> CROS predicted - with **no number anywhere in the system that CROS invented**.

**Every clause is now built.** M7 closed the last one, and since 2026-08-24
every one of them is also reachable from a phone - the two values a keyboard
cannot carry are asked as questions and answered by reply. What remains is not a
missing capability but a missing *history*: the median CROS reasons from is only
as good as the posts behind it, and today there are none. The system is
finished; the record it reasons from starts with the first clip you publish.

M8 is the optional tail - there is nothing to calibrate until that history
exists.

### Waiting on the operator, not on code

| # | Thing | What it unblocks |
|---|---|---|
| 1 | `CROS_ANTHROPIC_API_KEY` | No brief is parsed in production today; the front of the pipeline runs only through the suite's fake. Also corrects `llm_brief_parse: 0.004`, the last unmeasured price. |
| 2 | One real channel, real KPIs, declared `HEALTHY` | Eligibility and allocation decide against an empty table. Inventing follower counts breaks the project's own rule. |
| 3 | TikTok / YouTube developer access (Q2, Q4) | M6's automatic adapters, and nothing else. **Staying assisted forever is a legitimate answer.** |
| 4 | Rotating the Telegram bot token | `httpx` logged it at INFO before that was fixed; unknown whether it was rotated. |
| 5 | ~~A Drive OAuth grant~~ | **Granted 2026-08-26**, `drive.readonly`, by the operator's Google account. It reuses the YouTube desktop client - same Cloud project, one application, two grants - so revoking CROS at myaccount.google.com/permissions revokes **both**. A brief *mailbox* is still unconfigured and still optional: pasting a brief into Telegram reaches the same pipeline. |

### Buildable now, in the order that pays

1. ~~**M7, assisted-style**~~ - **done.** It never needed platform APIs: the
   operator records views and payouts the same way they paste the post URL, and
   reconciliation is arithmetic over what was recorded. See "Measurement" below.
2. ~~**A publish card on Telegram, and a measurement card beside it**~~ -
   **done.** The reply-to-message flow they both needed exists; see below.
3. ~~**Per-campaign `RiskContext`**~~ - **done.** See "The risk gate reads the
   accounts table" below.
4. ~~**Account allocation**~~ - **the half worth having is done.** The brief now
   narrows which channels are offered and which may be prepared; see "The brief
   narrows the channel" below. *Choosing* one stays unbuilt on purpose - it is a
   scheduling question and nothing tracks posts-per-day usage to answer it with.
5. **Finish the LLM measurement** once the key exists: drive one real brief
   `DISCOVERED -> RECOMMENDED` and record the cost per gate. The adapter, the
   wiring and the config are shipped and green; a ready-to-run harness sits at
   the scratchpad's `live_brief_run.py`.
6. ~~Google Drive as a second `CampaignSource`~~ - **done 2026-08-25.** It did
   fit the port cleanly, and it needed no new dependency: Drive v3 is JSON over
   HTTPS and `httpx` was already here. See "The second ingress" below.

**Nothing else in this file is buildable without something from outside it.**
After #4, every remaining item waits on one of: the API key, real published
history, platform developer access, or a decision the operator has already taken
and recorded below. The scheduled sweeper (Known gaps #2) is the one that is
*only* a decision - and it is a decision about the system's character, since
"nothing moves except because a human asked" is currently a property of CROS
rather than an accident. Reopening it is worth an explicit conversation, not a
quiet commit.

### Closed, do not relitigate

- **TYPE E is out of scope** (the pivot, below).
- **Earned automation is deferred behind M7**, and reshaped from an
  `auto_publish` boolean into a scoped, expiring, revocable grant.
- **M1's `cleared_types` gap** - the clearance is persisted; see below.

## The pivot: clipping first

**TYPE E (AI UGC) is out of scope**, decided 2026-08-17. The economics settle
it: A/B/C/D cost 0.0115–0.0135 per clip against a 0.50 ceiling, and TYPE E costs
0.523750 — 38× the next most expensive type, and the only one that breaches the
ceiling at all. Dropping it makes the per-clip budget a backstop that never
fires and removes the two unmade provider choices (voice, avatar).

Nothing had to be removed: the planner already refuses a TYPE E template
(`type_e_is_not_a_cut`) and no voice/avatar path was ever built. **Keep the
recipe and `test_ai_ugc_does_not_fit_the_shipped_ceiling`** — they are the
record of why, and the test fires if someone raises the ceiling to let E back
in.

Three upgrades were chosen with it, in this order:

1. **Email ingestion** (`EmailIngestSource` behind the existing `CampaignSource`
   port) — briefs arrive at a **dedicated new address**, polled over IMAP. The
   port exists; the new thing is a trust boundary, because this is the first
   attacker-reachable ingress in the system. Notes below.
2. **The M6 publisher spike** — blocked: no TikTok or YouTube developer access
   yet, registration pending. Prepare it, do not wire it.
3. **"Earned automation"** — deferred behind M7, and reshaped: not an
   `auto_publish` boolean but a scoped, expiring, revocable grant. Notes below.

## Restart in 4 commands

```powershell
cd C:\CR_BOT
copy .env.example .env          # set POSTGRES_PASSWORD and MINIO_ROOT_PASSWORD
docker compose up -d
curl http://127.0.0.1:8000/ready
```

Verifying the suite needs two things a fresh clone does not have:

1. **`docker-compose.override.yml`** — the committed stack publishes no database
   port, and the suite runs from the host venv. It is gitignored, so it does not
   survive a clone; recreate it:

   ```yaml
   services:
     postgres:
       ports:
         - "127.0.0.1:5432:5432"
     minio:                      # for cli.assets, which stores media and
       ports:                    # now reads it back to transcribe it
         - "127.0.0.1:9000:9000"
   ```

2. **Migrations.** Conftest expects the schema to exist and does not create it
   (SPEC 12 — never `create_all`). Against a fresh volume:

   ```powershell
   $env:CROS_DATABASE_URL="postgresql+psycopg://cros:<pw>@127.0.0.1:5432/cros"
   .venv\Scripts\python.exe -m alembic upgrade head
   ```

Then:

```powershell
.venv\Scripts\python.exe -m pytest                # 1476 passing, 243 skipped

$env:CROS_TEST_DATABASE_URL="postgresql+psycopg://cros:<pw>@127.0.0.1:5432/cros"
.venv\Scripts\python.exe -m pytest                # 1719 passing, 0 skipped
.venv\Scripts\python.exe -m ruff check src tests migrations
.venv\Scripts\python.exe -m mypy src
```

The operator's way in:

```powershell
.venv\Scripts\python.exe -m cros.cli.control --check   # token + allowlist, then exit
.venv\Scripts\python.exe -m cros.cli.control           # poll loop
.venv\Scripts\python.exe -m cros.cli.score --all --dry-run
.venv\Scripts\python.exe -m cros.cli.inbox --check       # the brief mailbox
.venv\Scripts\python.exe -m cros.cli.drive --check       # the brief folder on Drive
.venv\Scripts\python.exe -m cros.cli.assets --drive LINK # footage from a shared link
.venv\Scripts\python.exe -m cros.cli.assets --list
.venv\Scripts\python.exe -m cros.cli.accounts --list      # the publishing channels
                                                          # (or /accounts on Telegram)
.venv\Scripts\python.exe -m cros.cli.clips --list        # and /clips on the phone
.venv\Scripts\python.exe -m cros.cli.publish --pending   # prepared, waiting for you
.venv\Scripts\python.exe -m cros.cli.publish --package <post-id>  # a fresh link
.venv\Scripts\python.exe -m cros.cli.measure --live      # live, waiting to be measured
                                                          # (or /publish and /posts)
```

---

## The second ingress: a Drive folder, and why its trust model is not the mailbox's

Shipped 2026-08-25, and it closes the last item on "buildable now". A folder the
operator owns is polled read-only; every readable file in it becomes a campaign,
carrying a verdict about who put it there.

    python -m cros.cli.drive --authorize # one-time: consent, print the token
    python -m cros.cli.drive --check     # list the folder, download nothing
    python -m cros.cli.drive --dry-run   # what would be ingested, and its trust
    python -m cros.cli.drive --poll      # ingest it

### The grant is not the folder, and they are configured apart

Added 2026-08-26, and the distinction is the whole reason `--authorize` exists
as its own command. Two different things read Drive:

- **The brief folder**, polled. Needs the grant *and* `CROS_DRIVE_FOLDER_ID`.
- **Source footage from a shared link**, which is how most content-reward
  campaigns actually hand out their material. Needs the grant and nothing else:
  the link says which folder.

`require_drive_grant()` asks for the three credentials; `require_drive()` calls
it and then additionally demands the folder. Before the split, ingesting footage
from a link refused unless the operator had nominated a briefs folder they never
intended to poll - and a configuration nobody means is one nobody maintains.

The consent itself lives in `infrastructure/google/consent.py`, shared with
`cros.cli.youtube --authorize`: the loopback flow is identical and only the
scopes differ. It listens on one `127.0.0.1` port for exactly one redirect,
checks the `state` it sent back against the one it made, and shuts the listener
down. `prompt=consent` is not decoration - without it Google declines to issue a
*refresh* token to a client the account has already approved, which is the
single most confusing failure of this flow.

**The extraction was the moment to test it, and it never had been.** It runs
once per grant, by hand, so nothing else exercises it, and it is the only part
of CROS that opens a listening socket. `tests/unit/test_google_consent.py`
drives the real socket and the real handler with the browser replaced by a
function that fetches the redirect URI, and it pins the three things that are
silent when wrong: a code arriving without our `state` is refused (the listener
is on loopback, so the state is all that stands between this process and a
grant nobody asked it to hold); `access_type=offline` and `prompt=consent` are
both sent (drop either and the flow succeeds, prints a token, and dies at the
first refresh - days later, unattended); and no message from the exchange is
repeated, because that request body carries the client secret.

**Verified 2026-08-26** against the live API: `drive/v3/about` returned 200 and
named the operator's own account, and both read-only paths were then run against
the operator's real folder - `--check` and `--dry-run` resolved the shortcut,
exported the Doc behind it (2386 characters) and quarantined it as
`adi@clipfarm.biz`. Still not run: `--poll`, which is the first one that writes
a campaign row and spends a brief parse. Also not verified: a source-footage
link end-to-end, which needs a link from a real campaign.

### Shortcuts are followed, and a Sheet is read (2026-08-26)

The first real brief folder made both gaps visible at once. The operator's
folder held one item, `Goli x 4FUN ClipFarm`, and it was a **Drive shortcut**
pointing at a Google Doc owned by `adi@clipfarm.biz`. That is not an edge case,
it is the normal shape: nobody copies a campaign document a stranger shared with
them, they drop a shortcut into their own folder.

**Resolution happens in the transport, not the source.** `GoogleDriveFolder`
follows the shortcut and yields a `DriveFile` describing the *target* - its id,
type, size, link and above all its owner - so the pure layer never sees a
shortcut and applies its type, size and trust rules to the document itself.
That placement is the whole decision: a shortcut in the operator's folder is
owned by *the operator* while the document behind it belongs to whoever wrote
it, so trusting the shortcut's owner would stamp every stranger's brief as the
operator's own work. The words are the target's, so the trust is the target's.
The real folder now reports exactly that - `adi@clipfarm.biz`, quarantined.

`DriveFile.via_shortcut` carries the pointer's name so the record says how the
brief was reached, and `--check` prints it: the owner column stops being
self-explanatory once the file is not actually in the folder.

### A bare topic word terminally rejected a whole agency (2026-08-26)

`ethical_policy.yaml` is at **2.1**: `(nsfw|xxx)` is gone from
`adult_content`.

It rejected a BitLife clipping brief whose only mention of the word was **"No
NSFW content"**, in the brief's own list of prohibitions. The brief forbade the
thing and was refused for naming it - into `REJECTED_ETHICAL`, which is
terminal and which no human can release.

**Not an occasional false positive: a systematic one.** Every brief this
operator receives from Clipping Culture carries that line, so the pattern
refused the entire source. SEGA and BitLife both, and every future campaign
from them.

The file's own header already warns that an unanchored fragment is expensive
because REJECT is terminal. The lesson here is narrower than "anchor better":
**a bare topic word cannot tell promotion from prohibition, and briefs discuss
prohibitions constantly.** So a bare topic word does not belong in the
deterministic layer at all. What is left in that category names things being
*offered* - a site, a service, a product - and a brief that genuinely promotes
adult content still trips one of them.

This is the second time in one session that the deterministic layer fired on a
brief that was *forbidding* the subject; the first, in the shipped tests, is
the "do not use #crypto" brief the clearance mechanism exists for. That one
parks and can be released. This one could not.

### A channel posts in more than one niche (2026-08-26)

`accounts.niche` held one string; `accounts.niches` is a JSONB list, and the
eligibility check is now an **intersection**: a channel qualifies if *any* niche
it declares is one the brief accepts.

The one column was wrong about the thing it described. A clipper's page is
routinely gaming *and* crypto *and* finance - the operator's words for theirs
were "polyvalente, plusieurs niches" - and one column can only state that
wrongly or not at all. It stated it not at all: the account sat at
`niche_unknown` and every brief naming a niche refused it. **The AiXFunded
campaign was blocked on exactly this and on nothing else.**

`--niche gaming,crypto,ai,finance` at a terminal, `niches=gaming,crypto` from
Telegram. NULL still means nobody has established what the channel posts, which
is why the gate says "not established" rather than "does not match"; `[]` means
the operator answered "none of them", which is a refusal.

The migration carries the existing single value across rather than dropping it,
and its downgrade keeps the first - lossy by nature, because the column being
restored can hold one.

### A file taken from Drive was refused for having no extension (2026-08-26)

Every video CROS downloaded from Drive was written to a temporary file called
`download.bin`, and `ingest_asset` identifies media **by extension**. So the
bytes arrived, the file was written, and then the ingest refused its own
download: *"Unrecognised media file extension"*. `cli.assets --drive` had never
once worked on a folder of footage, and the cost of finding out was four
complete downloads, because the refusal comes after the transfer.

`_suffix_for` names the file from what Drive already said about it - the file's
own name first, because an operator's `.mov` is a fact about the bytes while a
MIME type is a label, then the MIME type. Neither is *trusted*: the extension
only has to be one CROS knows, and what the file actually is stays FFmpeg's
answer to give.

**Verified against the real thing**: six SEGA trailer files, 776 MB, 6 of 6
stored. It is the first footage to reach the object store from Drive.

### A brief is usually a link, not a file in a folder (2026-08-26)

    python -m cros.cli.drive --brief <google-doc-link>

The second real campaign arrived and there was no brief in the folder at all:
the operator had a shared folder of **11 .mp4 files** and a Whop page whose
"Content Requirements" was a `docs.google.com` link. That is the normal shape.
A content-reward platform writes its rules once, shares the Doc with anybody
holding the link, and links it from the campaign page - so the operator reading
that page has a URL, and there is nothing to poll.

Before this the only ways in were a folder they had curated, a mailbox, or
pasting the text into Telegram. The first meant filing a shortcut before
anything could be read, which is a step with no purpose except to satisfy the
shape of the ingress. This is the brief-shaped twin of `cli.assets --drive`,
which already took *footage* from a link for exactly the same reason.

Three small pieces:

- **`GoogleDriveFolder.file_by_id`** - one file, no listing. Shortcuts are
  followed here too, so a link to a pointer behaves like a link to the
  document.
- **`DriveIngestSource.campaign_of`** - the same type, size and trust rules
  `fetch` applies, over one named file. It **raises** where a poll skips: a
  poll must not fail nineteen briefs on the twentieth, but a file the operator
  named by hand and got silence about is worse than an error.
- **An empty `folder_id` is now allowed**, and only `files()` minds. The guard
  did not weaken, it moved to the one method that builds a query - the same
  split as `require_drive_grant` / `require_drive`, one layer down.

### The folder is the allowlist, when the operator says so (2026-08-26)

`CROS_DRIVE_TRUST_FOLDER_CONTENTS=true` and every readable file in the briefs
folder arrives **verified**, whoever owns it. That is the operator's own rule,
and it was right: on a content-reward platform *every* brief is a stranger's -
the organiser writes it - so an owner allowlist quarantines the entire normal
case and pre-trusts nothing but the operator's own notes to themselves. What
actually distinguishes a brief worth reading is that the operator went and
filed it in their folder. Filing it **is** the vouching.

Set on this machine, where the folder is not shared with edit rights. Off by
default, because that last clause is a claim about the folder's write access
and nothing in CROS can see it: share the folder with an editor and this
becomes "anyone I collaborate with can pre-trust a brief".

The author is still fetched, still recorded and still shown - `--check` now
says *"It is in the operator's own folder, filed there as a shortcut.
adi@clipfarm.biz wrote it."* **Trusted must never mean unattributed**, and the
distinction matters most exactly when a brief turns out to say something odd.

`--check` stops printing the allowlist while this is on, because it is still
configured, no longer consulted, and reading it would answer the wrong
question.

**What it does not change:** quarantine never blocked anything. A quarantined
brief walks the same pipeline and reaches the same human carrying a note. This
rule changes the note, not the path - which is also why the ClipFarm campaign
already in the database still reads `quarantined` in its `extra`: it was
ingested before the rule existed, and re-polling recognises it as a duplicate
rather than re-deciding it.

Two behaviours worth knowing rather than discovering:

- **A target that cannot be opened is not an error.** The shortcut is yielded as
  itself and refused by name ("check that the file it points to still exists"),
  because a poll of twenty briefs must not fail on one unshared document.
- **`since` filters on the shortcut's modifiedTime**, which is what the query
  can see. A target edited in place without the shortcut being touched will not
  resurface in an incremental poll. A full poll finds it, and content hashing
  makes the re-read a recognised duplicate rather than a second campaign.

**Google Sheets joined `READABLE_TYPES`**, exported as CSV through the same
endpoint a Doc uses. It looks inconsistent beside a refused `.xlsx` and is not:
the objection to `.xlsx` is to running a parser over a stranger's bytes, and
here *Google* does the conversion. The limit is real and documented in
`text_of`: export takes only the **first tab**, so a brief split across tabs
arrives partial. Widening it means the Sheets API, a second scope and a second
grant, for a shape briefs do not usually come in.

### The folder is watched on a timer (2026-08-26), and the half that was missing

`CROS_DISCOVERY_POLL_ENABLED` adds a `poll_briefs` entry to beat, every
`CROS_DISCOVERY_POLL_INTERVAL_MINUTES`. Off by default, for the sweeper's
reason: ingesting a brief nobody asked for is the first thing in CROS that
happens without a human.

**Adding the schedule line was not the work.** `poll_source` has been a
registered task since M4 and *could never once have run in a worker*: the source
registry is populated by `configure_discovery`, and until now its only callers
were `cros.cli.drive` and `cros.cli.inbox`. A beat entry alone would have fired
every ten minutes into "No campaign source is configured". So
`configure_discovery_from_settings()` now runs in `configure_providers_from_settings`,
which the worker calls at `worker_process_init`. This is the same family as the
nine unregistered tasks: a task can be green in the suite, registered on the
app, and still have no possible caller in production.

Two guards came out of it, both in `test_celery_registration.py`:

- **every beat entry must name a task that exists.** The first draft scheduled
  `cros.default.poll_source`; the task is `cros.critical.poll_source`. That
  would have failed silently, on a timer, forever.
- **nothing is scheduled by default**, so "nothing moves except because a human
  asked" stays a property rather than a default that drifted.

**Only one source is polled**, because the registry holds one. Drive wins when
both it and a mailbox are configured, and the choice is logged rather than made
in silence.

**What a tick costs, stated because the operator asked:** a poll that finds
nothing new costs nothing at all - `ingest_campaign` claims on
`(source, external_id)`, Drive's `external_id` is the content hash of the brief
text, and a duplicate returns before a row is written or a model is called. A
genuinely new brief costs one parse, once. Six ticks an hour over an unchanged
folder is six listings of somebody's own Drive and no LLM spend.

### Automatic campaign discovery has no authorised path (researched 2026-08-27)

**Do not build a Whop scraper, and do not buy one.** This was researched before
any code was written, and the answer is documented here so the question is not
re-opened every few months.

**The official API has no discovery endpoint.** `docs.whop.com` lists Accounts,
Payments, Products, Memberships, Webhooks and - the closest thing - *Bounties*.
`GET /bounties` returns "bounties belonging to the authenticated company": an
endpoint for a brand to manage its own campaigns, not for a clipper to find
work. Every endpoint needs a company-scoped bearer key. There is no marketplace
resource of any kind.

**The Terms of Service prohibit doing it anyway.** Section 5, Prohibited Uses,
verbatim:

> "accessing or monitoring any material or information from the Service using
> any automated means, including robots, spiders, or scrapers; and scraping our
> services without our written consent."

That covers reading the public campaign pages programmatically, which was the
one avenue that looked open. `robots.txt` additionally disallows `/api/` and
`/discover/search/*`.

**The Content Rewards terms say the same thing positively**: *"Participants may
check the Content Rewards App and Program website for Seller Offers"*. Manual
browsing is the documented method. No feed, no API, no notification endpoint.

**Third-party scrapers exist and are the same violation wearing a subscription.**
There are several Apify actors selling exactly this data. Using one does not
change who is accessing Whop by automated means; it changes who is paid for it.

**What is authorised, and it is thinner than it sounds.** Whop notifies members
when a campaign goes live - *"your members will receive a notification about the
new content reward"*. That notification arrives in the operator's own mailbox,
and reading one's own mail is not accessing Whop by automated means.
`EmailIngestSource` has existed since M4 for exactly this shape and has never
been configured. **But a notification is not a brief**: it says a campaign
exists, and the rules still live on a page that may not be fetched
automatically. So the mailbox can shorten "notice it" to zero and leaves "read
the rules" where it already is.

**The one real route to full automation is written consent, and as of
2026-09-01 that route is built.** See phase 18 at the top of this file:
`fetch_grants` records what a platform agreed to, `ListingIngestSource` reads
under it, and with no grant on file - which is the state Whop is in - nothing is
fetched at all. Nothing below is overturned by that. What changed is that the
sentence in the next paragraph is now the only thing standing between manual
ingestion and automatic, rather than a paragraph plus a subsystem nobody had
written.

The ToS clause
says "without our written consent", which means consent is a thing Whop grants.
Asking is a business conversation, not an engineering task. It was asked on
2026-08-27; support replied the same night, confirming the finding above in
their own words -

> "there's no public or private discovery endpoint for Content Rewards campaign
> listings beyond what you already found. The bounties resource is
> company-scoped, matching what you checked."

- and routed the request to ``legal@whop.com``, who are the only people who can
grant an exception to Section 5. Not a refusal: support said the constraints
offered (rate limit, named User-Agent, public pages only, nothing republished)
were "exactly what they'd need to evaluate it". **Pending.**

**Conclusion, and it confirms a decision this project already took.**
`campaign/discovery/manual.py` documents manual ingestion as the *nominal* path
rather than a fallback, and gives this reason. The research says that reasoning
still holds two milestones later. Phase 4 of the autonomous roadmap cannot be
built as specified; what it can be is a mailbox that removes the delay between
a campaign appearing and the operator hearing about it.

### The nine reviewable categories are gone (2026-08-26, the operator's call)

`ethical_policy.yaml` is at **2.0** and holds eight categories, all `REJECT`.
The nine `REVIEW_REQUIRED` ones - `medical_claims`, `financial_promises`,
`crypto_assets`, `gambling`, `age_restricted_substances`, `political`,
`impersonation`, `misinformation`, `minors_targeting` - were removed. They are
in git history and restoring one is a copy-paste.

**The reasoning is the same one that made the folder the allowlist.** Every one
of those categories said "a human decides" - and by the time a brief reaches
the gate, a human already has: it is in the folder because the operator went
and put it there, having read it. The first real campaign made it concrete. A
Goli gummies clipping brief matched `medical_claims` on the word *supplement*,
parked, and was released in ten seconds - because of course it was. A gate
whose every firing is released unread is not a safeguard, it is a keystroke.

**What stayed, and this was not the operator's ask but is worth defending.**
The eight `REJECT` categories are not "a human decides" - they are what no
brief makes acceptable, and they exist for the case the file's own header
names: a brief that is *hostile* rather than merely regulated. A brief is a
stranger's text on its way to becoming a model prompt; the denylist runs before
the model and cannot be argued out of a verdict by the text it is reading.
Keeping it costs the operator nothing, because none of the eight will ever fire
on a clipping brief they chose to download.

The model layer is untouched and can still defer (`model_judgement`), which is
a different mechanism from this file.

**Eight integration tests went red, and they were right to.** They screened a
brief against the *shipped* policy to test the release mechanism, so editing
the policy broke tests of code nobody had touched. They now build their own
one-category `EthicalPolicy` and inject it - a test that breaks when a policy
is edited is testing the policy.

### `cli.sweep --once` could never finish a sweep (found 2026-08-26)

Turning the worker on to parse the first real brief found it, and it is the
third of exactly the same shape in two sessions.

A sweep walks the pipeline **inline, in whatever process called it**. The
worker has a brief parser because `worker_process_init` wires one; the CLI is a
different process and wired nothing. So `--once` advanced the campaign from
`DISCOVERED` to `DEDUPED`, hit the parse step, and stopped on "No brief parser
is configured" - reporting `moved 1, failed 1` and looking like a campaign
problem.

**Worse than failing: it spent budget on the way past.** `_run_one` records a
`SWEEP_ATTEMPTED` row *before* it walks, deliberately, so a step that kills its
worker cannot loop forever. Three runs of a command that could never have
worked would have burned a campaign's three attempts in a day, and the fourth
run - after the fix - would have refused it.

`--once` now calls `configure_providers_from_settings` first; `--dry-run`
deliberately still wires nothing, because it decides and touches nothing.
Pinned by `tests/unit/test_cli_sweep.py`, which asserts on the *order of the
two calls* rather than on an outcome - the defect is invisible to any test that
stubs `sweep`.

The family, now three deep: **nine tasks registered nowhere**, **a source
registry no worker ever populated**, and **a CLI that wired no providers**.
Each was correct code in a process that had not set it up, each was green in
the suite, and each was found only by running the real thing.

### The first brief that arrived by itself, parsed (2026-08-26)

`Goli x 4FUN ClipFarm`, through the folder, through the shortcut, through the
parser:

| | |
|---|---|
| payout | `$1.25` per 1,000 views, `$1` minimum, `$500` max per video |
| audience | US |
| platforms | TikTok, Instagram Reels, YouTube Shorts |
| required | `#GoliWalmart`, and a visible Goli segment in *your* cut |
| forbidden | footage from anywhere but the official video, slop reposting, story boosting, botted engagement |
| cost | **$0.054** - 6,322 in / 904 out on `claude-opus-5` |

It parked at `REVIEW_REQUIRED` with **12 clauses the schema could not
represent**, which is the parser refusing to guess rather than a failure: the
`$500` cap is written "max per video" and the spec has only a per-creator cap,
so it was copied verbatim instead of being coerced into the wrong field. The
three `parser_warnings` name every reading it had to choose.

**One of the 12 is the answer to "where is the footage?"** - `Download the
video: https://f.io/nzx3cW3p`, sitting in the brief. Not Discord, not a Drive
share.

The exit is `--rerun`: a human reads the 12, decides they do not change what
the campaign is worth, and every gate runs again on the same spec.

### Three ways footage now arrives

    python -m cros.cli.assets --drive LINK   # a file, or every video in a folder
    /drive <link> [campaign-id]              # the same, from the phone
    (send a video to the bot)                # up to 20 MB, Telegram's own cap

The Telegram paths run **in the control-plane process, not dispatched to a
worker**. That is not an oversight: ingestion writes a temp file, and the worker
is a different container with a different filesystem. The indexing walk after
each file is attempted the same way and its failure is reported *on that file*
rather than raised - a folder of ten videos must not lose nine because the
machine holding the GPU is not this one.

Transcription still runs on the host, so a file stored from Docker parks at
`STORED` and the bot says so, naming the `--advance` command per asset.

### What was built

- `campaign/discovery/drive_source.py` - `DriveIngestSource`, the decision half.
  Pure: it depends on a two-method `DriveFolderReader` protocol and knows nothing
  about Google.
- `infrastructure/drive/google_drive.py` - `GoogleDriveFolder`, the transport
  half. **No new dependency.** Drive v3 is JSON over HTTPS and the refresh-token
  exchange is one form POST, so this is `httpx` - the same call the Telegram
  adapter made, for the same reason. `google-api-python-client` would have
  brought an auth stack and a discovery-document cache in order to perform a
  `GET`.
- `campaign/discovery/trust.py` - what the two ingresses genuinely share, pulled
  out of `email_source.py`: the two verdicts, the brief cap, the allowlist match.
  Not transport, and not *how* a sender is authenticated - each ingress keeps its
  own answer to that, because they are different answers.
- `cros.cli.drive`, the settings block, and `.env.example` entries for **both**
  ingresses (see the environment note below - the mailbox's were never there).

### The trust model, and the three ways it differs from the mailbox's

The rule is the same and it is the one worth keeping: **an unverified brief is
ingested, quarantined and visible, never dropped.** A false positive costs a
glance; a false negative is a campaign nobody learns about, and it is silent.

What differs is how "who sent this" is established:

1. **There is no DKIM here, and none is invented.** A `From` header is written
   by the sender, so the mailbox must re-check it against what the receiving
   host attests. A Drive file's owner is *Google's own record* of which
   authenticated account put the file there, handed to a caller Google has
   already authenticated. There is no signature to verify. The allowlist is
   checked against that record and that is the whole check.

2. **A shared drive records no owner at all**, because the drive owns its files.
   Provenance is then genuinely unknown, and the answer is quarantine naming that
   fact - not a guess from `lastModifyingUser`, which says who touched it last
   rather than who put it there. The last modifier is printed as a *hint* for the
   human reviewing it, never as the verdict.

3. **The last modifier is checked too, and this is the case the obvious
   implementation gets wrong.** An allowlisted owner creates a document; a
   collaborator rewrites it. Checking only the owner would verify a brief whose
   text - the text that becomes the LLM prompt - was written by a stranger. So an
   unrecognised last modifier quarantines a file its owner is allowlisted for.
   An *unknown* one does not: Drive reports one for anything touched since
   creation, so its absence is what an untouched file looks like.

### Nothing is ever written back, which is the decision with the widest reach

There is no read flag on a Drive file. "Already ingested" could only be recorded
by moving the file, renaming it, or stamping `appProperties` on it - and all
three need **write scope over the operator's Drive**, which is a much larger
thing for CROS to hold than this feature is worth. So the grant is
`drive.readonly`, and the duplicate is caught the way a mail message's is when it
could not be flagged: downstream, on the content hash.

What pays for that: `since` becomes a `modifiedTime >` clause (to the second,
unlike IMAP's whole-day `SINCE`), a batch cap bounds a first run over a neglected
folder, and **a size cap is applied to metadata before a single byte is
fetched**. Most refusals therefore cost no download at all. A poll can be re-run
any number of times, safely and without duplicates, and the folder is bit-for-bit
as it was.

### An edited brief becomes a second campaign, on purpose

The one structural difference between the two ingresses that changes behaviour
rather than plumbing: **a message is immutable and a file is not.**

`external_id` is the hash of the *text*, so editing a brief produces a new
campaign beside the old one. Keying on the file id instead would make the edit
collide with the version already scored and be answered "already known" - an
operator who fixes a brief, re-polls, and is told nothing at all. Two visible
campaigns is the worse-looking option and the right one; `file_id` and
`modified_at` travel on both so they can be related afterwards.

### What it will not read, and why the list is short

Google Docs (exported to text), `text/plain`, `text/markdown`. Anything else is
skipped, logged with the reason, and **left exactly where it is** - which is safe
for the mailbox's reason: the operator's own folder, in front of the person who
can fix it, is where an unreadable brief belongs.

No PDF and no `.docx`. Adding them means decoding hostile input, on behalf of
anyone the folder is shared with, into text that then goes to a model. "We could
probably extract most of it" does not justify that, and "save it as text" is a
five-second fix the log names explicitly.

A subfolder is skipped *quietly* where a PDF is skipped *loudly*: a folder is not
an unreadable brief, it is not a brief.

### `--check` answers two questions, because there are two

Found by running the CLI and reading its output rather than by a test: the first
version marked a file `OK` when CROS could *read* it, which put "OK" beside a
file about to arrive quarantined. Every input to the trust verdict is metadata,
so `--check` can compute it with no download - and now does. Three markers:
`OK` verified, `??` readable but quarantined, `--` not read at all. This is why
`trust_of` and `unreadable_reason` are public on the source rather than private.

### The invariants it added

- **Trust comes from the API's record, never from the file.** A document
  declaring itself verified, or naming an allowlisted owner in its text, or a
  filename carrying one, changes nothing. `tests/security/test_drive_ingress.py`.
- **Being in the operator's folder is not provenance.** Anyone the folder is
  shared with can put a file in it.
- **A refusal costs no download.** Type and size are decided from metadata; the
  stub folder's `reads` list is asserted empty in those tests.
- **The listing excludes trashed files.** A brief the operator deleted must not
  come back on the next poll, and Drive keeps trashed files listable.
- **`fields` is narrow deliberately.** Not an optimisation - it is the request
  being specific about what it wants to know about somebody's documents.
- **A revoked grant is `ProviderError`, not `ProviderUnavailableError`.** Google
  answers 400 and it is fixed by re-consenting, not by waiting; the remediation
  names the variable.
- **No credential reaches an exception.** The refresh exchange posts the client
  secret in a body, so no `str(exc)` from that call is repeated - only the
  exception's type. `core/redaction.py` now also knows `ya29.` and `1//`, as a
  second line of defence.

### What it did not do

- **No Telegram card.** `/inbox` does not exist either; both ingresses are CLI
  only, and a card would be the same reply-to-message machinery that `/publish`
  already uses. Not needed to decide anything - the campaigns it creates reach
  the phone through `/queue` exactly as every other campaign does.
- **No sweeper.** Still nothing polls on a timer, deliberately, and this does not
  change that - `--poll` runs because a human ran it. See Known gaps #2, which is
  still a decision about the system's character.
- **Not wired into `providers/wiring.py`.** `configure_discovery` is called by
  whichever CLI is polling, which is how the mailbox works too; a composition
  root that picked one source would have to pick.
- **Not verified against real Drive.** No OAuth grant exists on this machine. The
  M4/M6 lesson stands and is stated at the top of
  `tests/unit/test_google_drive_client.py`: the unit tests pin the shape of the
  request and the reading of the reply, and a run against Google is what would
  find the rest. `--check` is built to be the first thing that run does.

## The two decisions a button could not carry

Shipped 2026-08-24. Known gaps #13, and with it the last thing in CROS that
still needed a terminal.

Every other decision moved to the phone by being a button. Two could not:
`confirm_published` needs the URL a post went live at, and `record_observation`
needs a view count. **A button carries no free text.** The four canned clip
rejections worked because a rejection has *categories* - bad cut, wrong moment,
caption, quality - and one of them can be the whole payload. A link and a number
have no categories, so no keyboard can be drawn for either.

So a card can now **ask** instead of offering. Pressing `[✓ It is up - I have the
link]` sends the question as its own message with Telegram's `force_reply`, which
aims the operator's keyboard at *that* message. Their answer comes back carrying
`reply_to_message`, and the pending question is found by the message id it was
asked in.

**That last sentence is the whole reason this design and not another.** Nothing
has to remember what the chat was last talking about. A conversation state -
"CROS asked user 111 for a URL at 14:02" - is a thing to get wrong when two
questions are open, when the process restarts, or when somebody answers
yesterday's; the message id is a fact Telegram supplies and neither side can
lose.

### What was built

| Where | What |
|---|---|
| `core/control/prompts.py` | The vocabulary: `PromptSpec`, `ReplyKind`, `parse_reply`. Pure. |
| `core/control/actions.py` | `POST_ENTITY`, four new `ControlAction` members, and `requires_payload` |
| `postgres/actions.py` | `offer_prompt` / `issue_prompt` / `find_prompt`, over the same table |
| `ports/notification.py` | `force_reply` and `input_placeholder`, mutually exclusive with buttons |
| `control/service.py` | `press` learns to ask; `reply` is new; `publish_queue`, `live_posts`, `post` |
| `control/dispatch.py` | `PostRecorder` / `TaskPostRecorder`, the shape `ClipDecider` already had |
| `telegram/updates.py` | `/publish`, `/publish <clip>`, `/posts`, `/post <id>`, and reply routing |
| `cli/publish.py` | `--package <post-id>`, because a presigned link expires |

**No migration.** A prompt is an ordinary `telegram_actions` row: same expiry,
same `UPDATE … WHERE consumed_at IS NULL` claim, same audit events. Only the way
*in* differs - a button arrives carrying its own id, an answer arrives carrying
the id of the message it replies to.

### The invariants it added

- **The reply is a value, never a decision.** The token names the action, the
  entity and the state; the message supplies one field of one declared kind.
  There is no text an operator can send that names a target state, which is the
  property `callback_data` has had since M5 and this had to keep.
- **A typo is not an answer.** The value is parsed *before* the token is claimed,
  so a mistyped number costs a sentence and the question stays live. This is the
  one place the reply flow deliberately differs from a button, and the reason is
  that pressing the wrong button is a decision while mistyping is not. It is
  visible on `ReplyOutcome.spent`: false for an unreadable value, true for a
  stale one.
- **Two rows for one answer.** `offer_prompt` mints the button on the card;
  pressing it mints the prompt against the *question's* message. Asking at card
  time instead would leave a live prompt under every post in scrollback, each
  still catching replies a day later.
- **`payload["prompt_kind"]` is the discriminator, and it earns its keep.** The
  card's own buttons are live, unconsumed rows attached to the card's message.
  An operator can swipe to reply on anything in the chat, including a card, and
  this is what stops that being read as an answer to a question nobody asked.
- **A reply that answers nothing falls through to the command dispatch**, and if
  it is not a command either, nothing is said. Somebody quoting a card to make a
  remark is having a conversation; a bot that corrected them would be wrong far
  more often than right.
- **The state is checked twice** - before the question goes out and again when it
  lands. The interesting window is the one between them, and it is exactly when
  somebody confirms the same post at a terminal.

### `12.3K` is refused, and that is the point

```
12.3K is the rounded figure the post shows, not a count.
Open the analytics view for the exact number. CROS will not round it back up -
a guessed view count is a number nobody measured.
```

Every platform shows a rounded count on the post itself. Expanding it would put
up to fifty views nobody measured into the exact table M7 exists to keep honest,
and the median every later forecast is computed from would inherit them.

The same reasoning kills a subtler one: **`12.5` is not 125.** A `.` or `,` is
read as grouping *only where it groups in threes*, so `12,345` and `12.345` are
12345 and a decimal point is refused. Silently dropping it would write down a
number nobody typed - the rounded case wearing different clothes.

Zero, on the other hand, is accepted. A post an operator opened and found at zero
views *has* been measured, and refusing that would be the same conflation of
silence with a value in the other direction.

### What it did not do

- **The download link is still a loopback address on this machine.** The card
  shows it exactly as signed. Rewriting a finished presigned URL yields a link
  the store refuses (SigV4 signs the host), which is why `CROS_S3_PUBLIC_ENDPOINT`
  exists and why the honest failure is a link that plainly does not work.
- **No account allocation.** `/publish` asks which channel, one button per
  channel that may actually be published as. That is a choice from a closed set
  in the database, so it is a button and not a question - but it is still the
  operator's choice, because nothing in CROS makes it.
- **`--observe`'s other counters** - likes, comments, shares, saves, credited
  views - are terminal-only. The card asks for views, which is the number a
  forecast is computed from; five more questions in a row is a form, and nobody
  fills in a form on a train.

### Verified against the real API, without sending anybody a message

The M4 and M6 lesson says an adapter over an external system is not verified by
its unit tests. The risk here was the `reply_markup` shape: a malformed one is a
400 on the *question*, leaving a card already stripped of its buttons and nothing
on screen to answer.

So the payload was put to the live Bot API with an **invalid `chat_id`**.
Telegram validates `reply_markup` on the way in, so the *kind* of refusal is the
answer and no phone buzzes:

```
ours              -> Bad Request: chat not found          # markup accepted
deliberately bad  -> Bad Request: field "force_reply" must be of type Boolean
```

One thing that probe corrected: a 65-character `input_field_placeholder` is
**not** refused today, though 64 is the documented ceiling. The truncation stays
- an undocumented tolerance is not a promise - and the comment claiming Telegram
rejects it was corrected to say what is actually true.

---

## The brief narrows the channel, even though nothing chooses it

Shipped 2026-08-24. The half of "account allocation" that is worth having, and
the last item on "Buildable now" that was not blocked on something outside the
repo.

The dead end: `/publish` offered a button per channel *fit to publish*, and
`--prepare` accepted whichever it was told. A post from a channel outside the
advertiser's stated audience is unpayable, and the campaign refusing to credit it
is the only thing that would ever have said so - after the render, the review and
the upload. **CROS knew.** The eligibility gate computes exactly this at scoring
time and writes it into an audit payload, which nothing reads back. It is the
same shape as M1's `cleared_types` gap, one layer further on.

### What was built

| Where | What |
|---|---|
| `campaign/eligibility/engine.py` | `fails_brief` - `_first_failure` without the health branch |
| `postgres/accounts.py` | `account_kpi`, moved out of `campaign_tasks` now three callers need it |
| `publish_tasks.py` | `_require_brief_fit`, asked in `prepare_publication` beside `_require_publishable` |
| `control/service.py` | `_channel_choices`; the card buttons only what passes |
| `control/views.py` | `ChannelChoice` - an account and the reason it is not offered |

### The two decisions that took the care

**Health is not part of the question.** This is why `fails_brief` exists at all
rather than a call to `check`. The health thresholds differ by purpose:
`HEALTHY` alone may be *allocated* (SPEC 49), `HEALTHY` or `WATCH` may be
*published as* - a channel worth watching is not one withdrawn from service. A
publisher that asked the whole gate would have refused every `WATCH` channel as a
side effect of asking about the brief, which is a regression nobody would have
noticed until a channel was put on watch. `_require_publishable` owns health and
has already answered it by the time the brief is read.

The principle underneath is M2's, one gate further on: **a policy number can be
moved, a brief cannot.** Whether a channel is fit to publish is a call about the
channel and belongs to whoever makes that call. Whether it meets the audience the
advertiser wrote down is not negotiable by anybody, so it is enforced rather than
warned about.

**It is recomputed, never read back.** Persisting the gate's per-account answer
was the obvious implementation and is the wrong one: the gate ran against the
inventory as it was on the day the campaign was scored, and a row saying "this
channel qualified" is a fact about a Tuesday. Both the account and the parsed
spec can have moved since. The engine is pure and the inputs are two rows, so
asking again costs nothing and cannot be stale.

### The invariants it added

- **An unknown metric is refused, not assumed.** A channel whose niche nobody
  typed in fails a brief that requires one, exactly as a wrong niche does. The
  eligibility engine's own rule, applied at the moment it costs a real post: a
  stated requirement is not cleared by guessing a value that would clear it.
- **No campaign, or no spec on file, refuses nothing.** A clip cut from an asset
  belonging to no campaign is the operator publishing something of their own.
  Unknown requirements are not failed requirements.
- **Refused channels are named, not dropped.** A card that silently showed one
  button where the operator expected four looks broken. The reason tells them
  whether to fix a follower count or pick a different channel.
- **Two dead ends, two sentences.** "No channel may be published as" points at
  `/healthy`; "no channel meets this campaign's requirements" points at `/link`
  and `accounts --set`. Saying the first when the second is true sends the
  operator to a command that would change nothing.
- **Nothing was recorded when it refuses.** Preparation never begins, so no post
  row claims an attempt that was not made - the property `_require_publishable`
  already had.

### What it did not do

**Nothing chooses the channel.** This is the half of allocation that stays
unbuilt, and deliberately: a clip that fits three channels is a scheduling
question, `max_posts_per_day` is on the account but nothing tracks posts-per-day
usage, and a chooser without that would be picking whichever channel the query
returned first. Narrowing the offer to what is payable is the part that has an
answer today.

There is also **no Telegram verb for correcting a linked channel's figures** -
`/link` creates one and `/healthy` asserts health, but a stale follower count is
fixed at a terminal. The card names the command rather than leaving it as an
exercise.

---

## The risk gate reads the accounts table

Shipped 2026-08-24. Known gaps #12.

`RiskContext` carries execution facts a brief cannot supply, and it was one
constant for the whole process. That was right for exactly one of its fields:
which publisher adapters are wired is a property of the running system. The other
two are properties of a campaign, and as defaults they made two factors
unraisable - `platform_not_permitted` and `accounts_quarantined`.

`pipeline.risk_context_for(campaign_id)` now reads them from the accounts table.
Channels that may not be published as are left out of both numbers: a channel at
`UNKNOWN` health is not somewhere this campaign would post (SPEC 29, SPEC 49).

**The part that took the thinking is `core/risk/engine.py:resolve_targets`.**
Nothing in CROS allocates an account to a campaign, so "the target platforms" is
not a fact anybody wrote down - it is an inference, and the obvious inference is
wrong:

- Passing *every* publishable platform raises `platform_not_permitted` HIGH
  because the operator happens to also own a YouTube channel, on a TikTok-only
  brief that will be posted to TikTok. That replaces silence with a **wrong
  verdict**, which is a strictly worse trade than the gap being fixed.
- Passing only the permitted ones means the factor can never fire.

So: the permitted ones where any are permitted, and the available ones where none
are. The factor then fires on exactly the case worth hearing about - a brief that
permits only platforms nobody has a channel on is a campaign that cannot be
served, said before a render is spent on it - and stays quiet on a mixed
inventory. `resolve_targets` is pure and has its own tests for all four cases.

---

## Measurement: the numbers that were never allowed to be invented

M7's scope line is "metrics, submissions, payouts, reconciliation, disputes,
quarantine". All six ship. **None of it needed the platform access M6's
adapters are blocked on** - the operator who pastes a post URL can read the view
count beside it, and a number a human read off a dashboard is a better fact than
a number nobody has.

| Component | Where |
|---|---|
| What a history is allowed to say | `core/measurement/history.py` |
| What the brief owes for one post | `core/economics/payouts.py` |
| Owed against arrived, pure | `core/measurement/reconciliation.py` |
| The tasks that write it down | `infrastructure/workers/measurement_tasks.py` |
| The three stores | `infrastructure/postgres/{metrics,submissions,payouts}.py` |
| Manual collectors behind the ports | `infrastructure/measurement/manual.py` |
| The operator's way in | `cros.cli.measure` |

```
LIVE post --observe----------> a metric row (append-only, never updated)
          --submit-----------> submission SUBMITTED
          --accepted---------> submission ACCEPTED, and a payout EXPECTED
          --paid-------------> payout RECEIVED, or PARTIAL if it fell short
          --dispute----------> payout and submission DISPUTED
          --removed----------> post REMOVED, and the account quarantined
```

### The invariants it added

1. **Four numbers, never conflated.** Observed views are evidence; *credited*
   views are what the money is priced from and are usually smaller (V7 #6);
   submitted views are what was claimed and age immediately; paid is money that
   arrived. A payout expectation is computed from the credited number only -
   falling back to the observed one would price a post against a figure the
   campaign never agreed to pay for.
2. **Silence is never zero.** A post nobody measured stays unmeasured, a
   submission with no answer is not a rejection, and a missing payment is not a
   payment of zero (it has its own verb, `--unpaid`). An empty observation is
   refused outright: a person who opened the app and typed nothing has not
   measured a quiet post, and the row would drag every median down.
3. **Metrics are append-only.** One timestamped observation per reading, never
   a mutable "current value". The shape of the curve before a number changed is
   the only evidence a dispute has.
4. **An unpriceable brief produces no expectation and says why.** No rate, no
   payout model, or a ladder that does not say how it is read - each yields
   ``ExpectedPayout(None, reason)``, and reconciliation reports the post as
   *unverifiable*, outside the totals. "They underpaid you" computed from a rate
   CROS invented is an accusation with no evidence behind it.
5. **Reconciliation changes nothing.** It reports; a person disputes. A report
   that opened its own disputes would be a system deciding to accuse a
   counterparty.
6. **A takedown quarantines the channel automatically** - the one decision this
   layer makes on its own, because a takedown *is* the platform acting on that
   channel. Only a human releases it again (`cli.accounts --health`).
7. **The kill switch does not stop any of it.** Stronger than the publication
   asymmetry: every fact here has already happened out in the world, and
   refusing to write it down would only make CROS's picture wrong where a human
   can no longer act on it.

### Expected value, finally computable

The engine has carried an EV path since M2 that refused to run without
observations. `_score_context` now feeds it a real one:

- **Comparable means same platform, published long enough ago.** The platforms
  come from the campaign's own eligible accounts, falling back to the ones the
  brief permits.
- **Long enough ago is policy**, not schema: `observation_maturity_days: 7` in
  `economic_policy.yaml` (which is why `policy_version` went to 1.1). A clip
  measured the same evening is not a smaller result, it is an unfinished one.
- **The median, not the mean**, and **one number per post, not per
  observation** - otherwise one viral post sets the expectation, or diligence
  starts looking like evidence.
- Zero observations still returns `NO_HISTORY` and still reports `UNKNOWN`. The
  answer has not changed; the reason it is given now can.

### What it needed that did not exist

- **Two state machines.** `submission` and `payout` had states in M0's enums
  and no transition tables, so nothing could legally move one. Neither declares
  a terminal state, deliberately: every other machine describes something CROS
  did to its own work, and these describe what a counterparty said about work
  already done - an acceptance later paid short becomes a dispute, a rejection
  can be overturned, and money can even move backwards.
- **One migration, `a7c31e0b94f2`.** `TransitionService` writes state, reason
  and changed-at; `submissions` had no `state_changed_at` and `payouts` had
  neither. Nullable, no backfill: both tables are empty on every machine this
  has run on, and a default timestamp would claim a transition happened at a
  moment nobody observed.

### What it did not do

- **No automatic collection.** `ManualMetricsProvider` and `ManualPayoutProvider`
  sit behind the M0 ports and *raise* rather than returning an empty snapshot -
  which would be indistinguishable from a post nobody watched. An automatic
  collector joins them when platform access lands, and nothing that calls them
  changes.
- **No Telegram card.** Same missing mechanism as publishing: a view count
  cannot be a button.
- **No sweeper.** Nothing reminds you to measure anything; `--live` lists what
  is waiting when you ask.
- **No calibration.** That is M8, and it needs a history that starts now.

---

## Assisted publication: M6's half that never needed access

M6's scope line is "publisher adapters, assisted mode, idempotent publication".
Two of the three are shipped. The adapters are the blocked part, and they are
blocked on something no amount of work here unblocks: TikTok and YouTube
developer access (open questions 2 and 4).

**Assisted mode was never blocked by that, and it is not a consolation prize.**
It calls no API, holds no token and needs no audit, because the final action is
a person uploading a file on their own phone. The port has always called it a
first-class success case; what makes that true rather than a nice sentence is
the package - the file behind a short-lived link, the caption exactly as it
should be pasted with the disclosure and hashtags the brief obliges already in
it, and numbered steps ending in how to tell CROS it is done. "Post this
somewhere with a good caption" is what a vague version would say, and it shifts
every decision back onto an operator at 2am.

| Component | Where |
|---|---|
| The adapter | `infrastructure/publishing/assisted.py` |
| The two steps, and the human between them | `infrastructure/workers/publish_tasks.py` |
| The table M7 will measure | `infrastructure/postgres/posts.py` |
| The operator's way in | `cros.cli.publish` |
| The wiring that declares it | `infrastructure/providers/wiring.py` |

```
HUMAN_APPROVED --prepare_publication--> PUBLISH_PENDING
                                          (a person posts it, by hand)
PUBLISH_PENDING --confirm_published--> PUBLISHED
                --record_failure-----> PUBLISH_FAILED
```

### The invariants it added

1. **Nothing here claims anything was published.** `prepare_publication` hands
   over a package and records a post in `PENDING`; only `confirm_published` - a
   human, with a URL - reaches `PUBLISHED`. A step that optimistically marked a
   clip published would put the first fabricated fact into the exact table M7
   exists to measure.
2. **The URL is mandatory, and it is the point.** It is the only handle CROS has
   on a post it did not make: M7 measures from it, a dispute is argued from it,
   a takedown is checked against it. A confirmation without one would record
   that something exists somewhere.
3. **`publish()` raises; it never returns `published=False`.** An unpublished
   result is the shape a caller forgets to check, and the cost of forgetting is
   a clip recorded as published that nobody uploaded.
4. **Idempotent on (clip, account, platform)**, through a derived key, before
   any adapter exists. Once one does, this is the difference between one upload
   and two - and idempotency that starts being true only then is idempotency
   nobody has tested.
5. **Only a channel declared fit to publish may be posted as** (SPEC 29, 49).
   `HEALTHY` and `WATCH` pass; `QUARANTINE`, `DISABLED` and `UNKNOWN` are
   refused, naming the command that changes it. `AccountHealth.allows_publication`
   had existed since M0 and had never been called by anything - this is the path
   it was written for. The check sits *before* the idempotency lookup, because
   re-reading an existing attempt is exactly how an operator would be handed the
   download link a second time for a channel that has since been pulled.
6. **The kill switch stops preparation and not confirmation.** The same
   asymmetry the clip decisions carry: preparing is work the system does and is
   halted; a clip a human already posted is *already public*, and refusing to
   write that down would leave CROS's picture of the world wrong in the one
   direction that matters.
7. **The obligations are re-read from the brief at hand-off**, not copied onto
   the post row at preparation. The caption on the row is what was recorded
   then; the disclosure and the hashtags are what the campaign requires *now*,
   because publishing against a stale disclosure is the failure that costs
   something.

### The older gap it closed on the way

`pipeline.configure_publishing` has existed since M2 carrying the comment "M6
will own this call", and **nothing outside the tests had ever called it**. The
risk gate refuses to assess a campaign whose publishing capability nobody
declared - correctly, since there was none - so *every* real campaign stopped at
`LEGAL_REVIEW` with "no publishing capability is declared". Assisted mode is a
capability: verified, needing no credential, performable today. So the
composition root can now declare it honestly -
`configure_publishing_from_settings` registers one publisher per platform *and*
tells the pipeline, from the same entry points that wire the model. The gate
prices `ASSISTED` as a LOW factor for needing a person, which is what it is.

Publishing is wired **unconditionally**, before the model and regardless of it:
a machine with no `CROS_ANTHROPIC_API_KEY` cannot parse a brief and can still
hand a rendered clip to a human. Two different failures; they should not share a
fate.

### Verified against the real stack, and the bug that only that found

The M4 lesson again, and it cost one command to learn twice: **an adapter over
something external is not verified by its unit tests.** The suite was green -
the package asserted field by field - and the first real
`--prepare` against the running stack printed a download link nobody could open:

```
Video:   http://minio:9000/cros-media/clips/.../clip.mp4?X-Amz-...
```

`minio:9000` resolves on the compose network and nowhere else. The link was
correctly signed, correctly short-lived, and useless to the human it exists for
- the "post this somewhere with a good caption" failure wearing a different
coat. Every fake storage in the suite returns a URL-shaped string, so nothing
was ever going to catch it.

Fixed properly rather than by string surgery: `CROS_S3_PUBLIC_ENDPOINT`, and a
second boto3 client that signs operator-facing links against it. **SigV4 signs
the host**, so rewriting the host of a finished URL yields a link that looks
right and is refused by the store - the worst of the three outcomes. Unset means
"the two addresses are the same", which is true on a single-host dev box and of
a real S3 account. `tests/unit/test_s3_presigning.py` pins it, including that the
signatures differ.

What was actually run, against Postgres and MinIO in Docker:

| Step | Result |
|---|---|
| `--pending` | listed a post prepared in an earlier session |
| `--prepare` with an `UNKNOWN` channel | refused, naming the `--health` command |
| `--prepare` with the channel declared `HEALTHY` | package printed, post `PENDING`, clip `PUBLISH_PENDING` |
| the link, before the fix | `http://minio:9000/...` - unresolvable off the compose network |
| the link, after the fix | reachable, and the signature accepted - `404 NoSuchKey`, because that fixture clip's file is not in the bucket |
| the same link for a clip whose file *is* there | `200`, 10,416,245 bytes downloaded |
| `--failed --reason "..."` | post `FAILED`, clip `PUBLISH_FAILED` |

Nothing was posted anywhere and no URL was invented: the smoke attempt was
closed with `--failed` and a reason saying exactly that, and the channel was put
back to `UNKNOWN`. **`--confirm` was deliberately not exercised**, because the
only way to exercise it is to write a URL into `posts`, and a made-up one is the
first fabricated row in the table M7 exists to measure. It is covered by the
integration suite, against a database, where the row is deleted afterwards.

### What it did not do

- **No automatic adapter.** Not started, deliberately. See "The M6 publisher
  spike" below for the conditions the first real upload has to meet - both
  platforms lock unaudited API output to private, and YouTube's is unappealable.
- ~~**No Telegram card.**~~ - **built 2026-08-24.** `--confirm` still needs a
  URL and a button still carries no free text; the card asks a *question*
  instead. See "The two decisions a button could not carry" above.
- **No account allocation** - *half closed 2026-08-24.* `--prepare` is still
  *told* which channel to post as, and so is the card. What changed is that both
  now refuse a channel the brief rejects, and the card offers buttons only for
  the ones that pass. The objection recorded here - that choosing would mean
  re-deriving a decision from the brief at publication time - turned out to be
  the *answer* rather than the problem: re-deriving is right, because the gate's
  verdict was a fact about the day the campaign was scored. See "The brief
  narrows the channel" above. *Choosing* one of several qualifying channels
  stays unbuilt: it is a scheduling question and nothing tracks posts-per-day
  usage.
- ~~**The risk gate's context is still a constant.**~~ - **closed 2026-08-24.**
  See "The risk gate reads the accounts table" above.

---

## The remedy: "no eligible accounts" is a dead end, so it is not the answer

An operator's complaint, and it was a correct one: a campaign whose brief needs
a channel nobody owns produced a generic refusal and a terminal state. True,
useless, and *silent* — `NOT_ELIGIBLE` has no card and no button, so a campaign
one afternoon's work would have qualified for disappeared without asking.

The gate now computes a **remedy** alongside the verdict, and the remedy decides
whether the campaign is parked or closed.

| Component | Where |
|---|---|
| The four remedies, and which are actionable | `core/domain/enums.py:Remedy` |
| What would make a brief runnable, pure | `campaign/eligibility/remedy.py` |
| Routing a remedy to a verdict | `campaign/eligibility/engine.py` |
| The value on the row | `campaigns.review_remedy`, migration `d29b4a7e1c05` |
| The button, and when it appears | `core/control/actions.py:RE_EVALUATE` |
| The words the operator reads | `control/render.py:_REMEDY_HEADLINES` |
| Linking a channel | `cli/accounts.py`, `infrastructure/postgres/accounts.py` |

```
ELIGIBILITY_CHECK ──no account qualifies──┬─ a bounded job exists ─→ REVIEW_REQUIRED
                                          │                          + review_remedy
                                          │                          + [RE-EVALUATE]
                                          └─ nothing would help ───→ NOT_ELIGIBLE
```

### The invariants it added

1. **The remedy is computed from the brief, not from the rejections.**
   `_first_failure` reports one failure per account, so an account rejected for
   its platform may *also* be short of followers. A remedy inferred from the
   visible rejection code would send the operator off to create a channel that
   fails the same brief for a reason nobody mentioned. The question asked
   instead is a property of the brief alone: **would a channel created today
   satisfy it?** That splits every audience requirement into *choosable*
   (platform, niche, country, language, a follower ceiling — picked at creation)
   and *earned* (a follower minimum, an age minimum, an engagement rate — which
   no new account has). One earned requirement makes `NEW_CHANNEL` a lie.
2. **An unknown metric outranks everything.** An account whose follower count
   failed to refresh may already qualify. Telling somebody to build a second
   channel when they may already own a suitable one is the most expensive wrong
   answer available, so `RESOLVE_UNKNOWNS` wins over `NEW_CHANNEL`.
3. **A terminal state is for conclusions no operator action reverses.** This is
   the M2 rule about ceilings, one gate later: "you do not own the right channel
   *yet*" is a statement about this week's inventory, not about the brief.
   `ESTABLISHED_CHANNEL` stays terminal — "grow an account to 50,000 followers"
   is a wait, not a job, and the campaign window closes first. Parking every
   rejection would turn `REVIEW_REQUIRED` into a queue nobody can act on.
4. **The remedy dies with the state that explains it.** `TransitionService`
   writes `review_remedy` beside `state` and `state_reason`, defaulting to
   `NULL` — so every transition that names no remedy clears one. A column
   somebody remembers to clear would eventually leave a "link a channel" button
   on a campaign parked for something else entirely.
5. **The instruction is a constant; only the detail may clip.** `state_reason`
   is prose assembled at the gate and trimmed to fit a card. If the sentence
   telling the operator what to do were built from it, the ending — which *is*
   the instruction — would be the part at risk. So the headline is fixed in
   `render.py` and the specifics arrive underneath it.
6. **A remedy narrows the button vocabulary, never widens it.** Every action a
   remedy can select was already legal from the state, and a superseding action
   must declare the identical entity, expected state, target and terminal flag
   as the one it replaces — asserted by a test. So a wrong `review_remedy` on a
   row costs a clumsily worded card, never a transition nobody reviewed.
7. **`RE-EVALUATE` re-enters at `ETHICAL_REVIEW`, not `ELIGIBILITY_CHECK`.**
   The natural target is the gate that refused, and it would reach `SCORING`
   without passing the ethical, legal and risk gates — the exact SPEC 5.4 bypass
   the machine exists to refuse. Going round again costs a cached read: the
   brief has not changed, only the inventory has.
8. **Linking a channel does not make it usable, and says so loudly.**
   `--add` leaves health at `UNKNOWN`, which blocks allocation (SPEC 49), and
   prints the exact `--health ... --reason "..."` line to run next. The failure
   this exists to prevent: create the channel the card asked for, press
   RE-EVALUATE, watch it park again for a reason that is nowhere on the screen.

### Verified against the real database, not only the suite

A campaign whose brief allowed only TikTok, against an inventory holding one
YouTube account: parked at `REVIEW_REQUIRED` with `review_remedy=NEW_CHANNEL`,
card reading *"This campaign requires a new dedicated channel. Please create
one, link it to the system, and press [RE-EVALUATE] to continue."* followed by
`Platform: tiktok` and the link command, buttons `[RE-EVALUATE] [Re-parse the
brief] [Discard]` — `Re-run gates` superseded, not shown beside it. Linking a
TikTok account and pressing the button moved it `REVIEW_REQUIRED →
ETHICAL_REVIEW` with `review_remedy` back to `NULL`, and the gate re-run then
answered `APPROVE`, *1 of 2 account(s)*.

---

## The clearance: the answer the legal gate has been throwing away since M1

The LegalGate has always computed exactly which production types the
advertiser's rights cover. That conclusion has always died in the
`LEGAL_REVIEWED` event payload — and the audit log is evidence, not a query
surface. So every stage downstream read the wrong list: `score_campaign` priced
over the types the *brief* permits, and the risk gate assessed the same
superset. It erred safe, but a type the brief allowed and rights did not cover
could win `best_of` and be recommended.

| Component | Where |
|---|---|
| The column, and why it is on the spec | `campaign_rules.cleared_content_types`, migration `f41a6d38b2c9` |
| Writing it | `campaign_tasks.legal_review_campaign` |
| Reading it, with the NULL/`[]` distinction | `postgres/campaign_rules.py:cleared_types_of` |
| Narrowing what may be priced | `campaign_tasks._candidate_types` |
| The risk gate's input | `pipeline._assessable_types` (was `_brief_types`) |

### The invariants it added

1. **`NULL` and `[]` are different claims, and collapsing them undoes the fix.**
   `NULL` means the gate has not run on this spec, and readers fall back to the
   brief's own list — exactly what they did before the column existed. `[]`
   means the gate ran and cleared nothing. Read as `NULL`, an empty clearance
   would send scoring back to pricing the superset this column exists to stop
   it pricing. `cleared_types_of` returns `None` and `()` respectively and
   never conflates them.
2. **The clearance lives on the spec, not on the campaign.** It was computed
   from *that* spec's `rights_grant` and *that* spec's permitted types. A new
   parse writes a new row, correctly born `NULL`: a new interpretation of the
   brief has not been reviewed, and a row that inherited the old answer would
   assert a legal conclusion nobody reached about it. The superseded row keeps
   its own answer, because it is still the spec that decision was taken on.
   A *cached* re-parse is the same row and keeps its clearance, which is right
   for the same reason.
3. **The clearance is a ceiling on the operator, not a default.** An operator
   naming an uncleared type is narrowed to nothing and the campaign parks —
   `score_campaign` does not answer with a price. A number attached to work
   rights forbid is worse than no number: it is the input to a decision to do
   that work. `preview_score` narrows identically, or it would be the way to
   get the forbidden number anyway.
4. **An APPROVE cannot produce an empty clearance**, because the overall
   verdict is the strictest of the per-type findings. The empty list is only
   ever written by a REJECT or a REVIEW_REQUIRED — which is why the campaign
   is not in `SCORING` to read it on the nominal path, and why scoring's
   handling of it is a backstop rather than a live route.

### What it did not do

**No backfill.** Campaigns already on file keep `NULL` and keep the old
behaviour. Their clearances exist only in event payloads written for a human to
read, and reconstructing one would mean re-deciding a legal question from prose.

**`_score_context` was the wrong address.** Known gaps #1 named it as a read
site; the types are chosen one level up, in `_score_rules`, and `_score_context`
supplies eligibility and budget only. The fix went where the choice is made.

## Linking a channel from the phone

The remedy work gave a parked campaign a `[RE-EVALUATE]` button and a card
saying "create a channel, link it to the system". The card then named
`python -m cros.cli.accounts --add` — the one thing an operator holding a phone
cannot run. The loop the remedy exists to close was open at its last step.

| Component | Where |
|---|---|
| The commands | `/accounts`, `/link`, `/healthy` in `telegram/updates.py` |
| Argument parsing, and what it refuses | `telegram/updates.py:_link_fields` |
| The plane's inventory methods | `control/service.py:link_account`, `assert_health`, `accounts` |
| What a card shows | `control/views.py:AccountView`, `control/render.py:accounts_card` |
| The one list of testable fields | `postgres/accounts.py:TESTABLE_FIELDS` |

```
campaign parks ─→ [RE-EVALUATE] card ─→ /link tiktok @handle niche=fitness
                                          ↓  (UNKNOWN health: satisfies nothing)
                                        /healthy <id> <reason>
                                          ↓
                                        press [RE-EVALUATE]
```

### The invariants it added

1. **Linking never grants health.** `link_account` passes `AccountHealth.UNKNOWN`
   regardless of what it is given. If one message could both create a channel
   and declare it fit to publish, the reason recorded for that declaration would
   be whatever was convenient to type. `/healthy` is its own command with its
   own mandatory reason, the same bargain `/kill` strikes.
2. **An unknown key is refused, not dropped.** `follower=1200` is a typo, and a
   silently discarded field is a channel that goes on failing every brief
   testing followers while the person who supplied the number waits for it to
   work. `_link_fields` refuses anything outside its closed set and says what
   the set is.
3. **One list of what eligibility can test.** `TESTABLE_FIELDS` moved from the
   CLI into the store, so the phone card and `--check` cannot disagree about
   what a channel is still missing.
4. **This is inventory, not a decision, and stays outside SPEC 4.** Nothing here
   moves any entity through any state machine, which is why it is a typed
   command rather than a one-shot button. It is still authorised: `link_account`
   and `assert_health` both call `authorise` first.
5. **The card names both routes, phone first.** It is read on a phone far more
   often than at a terminal, and for a while it named only the terminal.

### What it did not do

**Nothing refreshes a follower count.** Known gaps #10 stands: these figures are
whatever a human last typed, on a phone now as well as at a terminal. That waits
on Q4 and a platform API.

## The ladder: the last payout model CROS could not price

`PayoutModel.TIERED` has been in the enum since M1 and unrepresentable ever
since: `PayoutTerms` carried one rate and no rungs, so the engine refused every
tiered brief rather than pricing a ladder as if it were flat. The refusal was
correct and permanent — every tiered campaign went to a human to do by hand.

| Component | Where |
|---|---|
| The rungs and the reading | `core/domain/rules_spec.py:PayoutTier`, `TierBasis` |
| The arithmetic, pure | `core/economics/tiers.py` |
| Pricing one | `core/economics/engine.py:_tiered` |
| Telling the model how to read one | `campaign/parsing/prompt.py`, `PARSER_VERSION` 1.1 |
| Saying so on a card | `control/render.py:score_lines` |

No migration: `campaign_rules.rules_spec` is JSONB and the schema the parser
answers in is generated from `RulesSpec` itself, so the rungs came along free.

### The distinction the whole thing turns on

Two briefs can state the same ladder and mean different things by it:

```
"0.50 per thousand to 100k, then 1.50"     at 150k views
    MARGINAL      100 x 0.50 + 50 x 1.50  =  125
    WHOLE_AMOUNT  150 x 1.50              =  225
```

That is most of the answer, not a rounding error, so **there is no default worth
having**. A brief that does not make it explicit carries `TierBasis.UNKNOWN`,
which makes the payout unquantified, which sends the campaign to a human — the
same answer CROS already gave a brief that states no rate at all. What it no
longer does is refuse the briefs that *are* clear.

### The invariants it added

1. **The rungs are the rate.** `is_quantified` for TIERED asks for tiers *and* a
   basis, and does not ask for `payout.rate` — requiring a flat rate as well
   would have left every tiered brief unquantified, which is the gap.
2. **An unreadable ladder parks at the parse, not at the score.** It is
   unquantified, so `requires_human_review` catches it before any gate spends a
   model call on a brief nobody can price. Cheaper, and it was free.
3. **Break-even walks the whole ladder.** A ladder whose first rung starts above
   zero is a brief saying those views are unpaid, and the break-even carries it:
   10k unpaid at the bottom means covering the cost with the views above it.
4. **A card never prints the entry rate the way a flat rate is printed.** The
   entry band is the *lowest* thing a clip can earn; shown as `Pays 0.50 per
   tiered unit` it invites the operator to multiply by a view count and believe
   the answer — the same class of misreading as taking break-even for a
   forecast. The card says "in the entry band, rising with the ladder" and
   prints the rungs underneath.
5. **A spec refuses a ladder that is not one.** Rungs must ascend strictly, and
   only a TIERED payout may carry them: a ladder on a flat model is two
   contradictory statements of what the campaign pays.
6. **`PARSER_VERSION` went to 1.1.** The parse cache is keyed on
   `(parser_version, content_hash)`, so a brief already read under the old
   prompt is read again rather than served a spec that could not have held a
   ladder.

### What it did not do

**The rate for `WHOLE_AMOUNT` is not assumed to rise.** `_break_even_whole`
tries every band rather than the one the answer "should" fall in, because a
brief may pay *less* at the top and reporting a break-even the ladder does not
offer would be worse than reporting none.

**Nothing measures which reading real briefs use.** The four canned readings are
`MARGINAL`, `WHOLE_AMOUNT` and the two absences. If real campaign briefs turn
out to state ladders in a shape neither covers, the parser will put the sentence
in `unparsed_clauses` and the campaign will park — visibly, which is the point.

## Clip cards: the decision moved to where the operator is

`cli.clips --approve` / `--reject` have been able to decide a clip since M4.
What was missing was any way to decide from a phone: `core/control/actions.py`
was campaign-only, so there was no clip card and no one-shot token for a clip,
and a finished clip waited at a terminal for somebody to sit down at it.

| Component | Where |
|---|---|
| The five clip actions | `core/control/actions.py`, `CLIP_ENTITY` |
| The card, and the line about the video | `control/render.py:clip_card` |
| What a card is built from | `control/views.py:ClipView` |
| Presenting, listing, pressing | `control/service.py:present_clip`, `clip_queue`, `_apply_clip` |
| Reaching the decision code | `control/dispatch.py:TaskClipDecider` |
| The commands | `/clips`, `/clip <id>` in `telegram/updates.py` |

### The four rejection buttons, and why there are four

`reject_clip` refuses an empty reason: the rejection is terminal, another
attempt means a *new* clip with `--parent`, and the recorded sentence is the
only account of what was wrong with the one being replaced. A button carries no
free text, so a single "Reject" would have to invent one — and "rejected from
the card" is exactly the empty record the CLI refuses.

So the reason comes from *which* button was pressed: **bad cut**, **wrong
moment**, **caption**, **quality**, each an ordinary `ActionSpec` with a fixed
reason. That needed no new mechanism at all — it is how the campaign vocabulary
has always worked — and the closed-vocabulary tests covered the new actions the
moment they existed. A rejection fitting none of the four is one to make from
`cli.clips --reject`, where prose is possible.

### The invariants it added

1. **A card that carries no video says so.** The clip travels as a short-lived
   presigned URL that *Telegram's servers* fetch, so the bucket stays private
   (SPEC 39) and nothing is ever made public to suit the transport. On this
   machine MinIO is bound to `127.0.0.1` and there is no such URL to give — so
   the card goes without it, says the store is not reachable, and names
   `cli.clips --show`. Approving a clip is the claim that a person watched it;
   a card that silently dropped the video would be asking for that claim from
   somebody who was shown nothing.
2. **The control plane does not re-implement the decision.** `_apply_clip`
   forwards to `clip_tasks.approve_clip` / `reject_clip` through
   `TaskClipDecider`. Those already carry the state check, the audit event
   types, the empty-reason refusal and the kill-switch asymmetry — approving is
   guarded because it advances a clip toward publication, rejecting is not
   because an operator who has just thrown the switch is the one person who
   should still be able to clear a queue. A second copy would be a second thing
   to keep in step with SPEC 25.
3. **A stale clip button is answered in words, not by an exception.**
   `_require_clip_state` raises a plain `CrosError`, which is right for a CLI
   and wrong for a button: a card sitting in scrollback is pressed after the
   clip moved on all the time. So the plane checks the state itself before
   calling the decider and returns the same kind of refusal a campaign gets.
4. **Refusals stopped calling every entity a campaign.** `refusal_line` used to
   say "the campaign has moved on" and send the operator to `/queue`, which has
   no clip cards in it. The dead-button errors now carry `entity_type` so the
   sentence names the right thing and the right command.
5. **Approving a clip queues nothing.** A campaign approval carries a follow-up
   because a joined campaign needs a human to go and join it. A clip approval
   carries none: a follow-up to `PUBLISH_PENDING` would park clips in a state
   with no publisher behind it, and M6 does not exist. `_dispatch` returns
   early for anything that is not a campaign.

### Found while smoke-testing it: the bot token was being logged

`.env.example` says the Telegram token "is never logged: it lives in the request
URL, so no HTTP exception is ever re-raised with its message intact". The care
was real and it bought nothing, because **`httpx` logs every request at INFO as
the full URL** — and `cros.cli.control --check` duly printed
`api.telegram.org/bot<token>/getMe` to stdout. In the poll loop that is several
times a minute, for ever, into whatever collects stdout.

`httpx` and `httpcore` are now pinned to WARNING in `core/logging.py` alongside
the genuinely noisy third parties, with a comment saying this one is a secrecy
fix rather than a noise fix, and `test_the_http_client_never_logs_at_info` holds
it there. **Rotate the token with @BotFather** if any log from before this is
still lying around.

### What it did not do

**`PressOutcome.campaign_id` is now `entity_id` plus `entity_type`.** A field
named after one of two callers is a field that lies half the time. Nothing
outside `control/service.py` read it.

**`/clips` shows the oldest few, not all of them.** `clip_store.in_state` is
oldest-first under a limit and the queue is capped by the same `queue_limit` as
campaigns. A clip card carrying video is far heavier than a campaign card, and
an uncapped clip queue is a way to send a hundred videos to a phone on a train.

## What M4 built

```
MOMENT_DETECTED ──generate──→ CLIP_GENERATED ──qc──→ QC_PENDING ──→ VIDEO_REVIEW_REQUIRED
                                                                └─→ QC_FAILED (terminal)
```

| Component | Where |
|---|---|
| What a clip will be, pure | `core/render/models.py`, `planner.py` |
| Whether the file is what was planned | `core/render/qc.py` |
| Its numbers, versioned and digested | `core/policies/render_policy.yaml`, `render_loader.py` |
| The renderer port | `core/ports/video.py` |
| FFmpeg behind it | `infrastructure/video/ffmpeg_renderer.py` |
| Templates and clips | `infrastructure/postgres/{templates,clips}.py` |
| The two steps, guarded and audited | `infrastructure/workers/clip_tasks.py` |
| Walking a clip as far as it goes | `pipeline.advance_clip` |
| The operator's way in | `cli/clips.py` |

**One migration**: `b83c2f5e91d7` adds `render_plan`, `renderer_version` and
`size_bytes` to `clips`. The first is the whole planning result — plan, policy
version, and every adjustment and disclosure. On the row rather than only in the
event, deliberately: putting conclusions somewhere unqueryable is the mistake
`cleared_types` has been repeating since M1.

### The invariants M4 added

1. **A plan is an instruction, and QC checks the plan that ran.** The stored
   plan is read back and rebuilt for the check, never re-derived. Re-planning
   would compare a file against a plan nothing executed — most misleadingly
   right after someone edited the render policy.
2. **QC answers "is this the file we planned", never "is this a good clip".**
   Duration, frame, size, audio track, codec: facts about a container. The
   reviewer answers the second question, and `QC_FAILED` being terminal is why
   the checks are narrow enough to fail only on a renderer that disobeyed.
3. **A skipped check is not a pass.** An unreported frame rate is recorded as
   unverified and named in the explanation, rather than counted green.
4. **No path ever enters a filtergraph.** Filter arguments are unescaped more
   than once, and a Windows path carries both characters that matter — the first
   real render turned a temp path into `UsersMSIAppDataLocal...`. Everything a
   filter needs by name is written into the workspace FFmpeg runs in.
5. **Renders are bit-exact.** `-fflags +bitexact` keeps an encoding date out of
   the container, so the same plan over the same source gives the same bytes and
   a re-render is detectable as a re-render.
6. **A refused plan is not a failed clip.** "The brief does not accept 9:16" is
   fixed by choosing another template and re-driving the same clip, so the state
   does not move and the reasons land on the row.
7. **Adjustments are recorded, never absorbed.** A tail trimmed to the brief's
   ceiling, a span cut short at the end of the file — each leaves an
   `ADJUSTMENT` factor. A clip four seconds shorter than its moment is not a
   surprise for review to discover.

### Closing M4

The milestone was `🟡` for one structural reason: a clip that rendered and
passed QC parked at `VIDEO_REVIEW_REQUIRED` and **could not be let through by
any route**. The clip machine permits `→ HUMAN_APPROVED | HUMAN_REJECTED`;
nothing offered either. `core/control/actions.py` declares `_CAMPAIGN` as its
only entity type, and `cli/clips.py` had no verb for it. M4 was producing clips
nobody could accept.

Closed by `clip_tasks.approve_clip` / `reject_clip`, reached from
`cli/clips.py --approve` / `--reject`.

| Decision | Where it lives | Guarded? |
|---|---|---|
| `VIDEO_REVIEW_REQUIRED → HUMAN_APPROVED` | `clip_tasks.approve_clip` | yes — advancement |
| `VIDEO_REVIEW_REQUIRED → HUMAN_REJECTED` | `clip_tasks.reject_clip` | no — withdrawal |

1. **The decision lives in `clip_tasks`, not in the CLI.** A transport that
   could decide would be a second place the rules live. When M5 is re-opened for
   a clip card, it calls these two functions rather than growing a copy.
2. **The kill switch stops approval and not rejection** — the same asymmetry
   `ControlPlane._ensure_allowed` already applies to campaigns. Blocking a
   rejection would make the switch harder to use in the emergency it exists for
   and prevent nothing.
3. **A rejection requires a reason; an approval does not.** `HUMAN_REJECTED` is
   terminal, so the reason is the only surviving record of what was wrong — and
   the variant that replaces the clip is cut against it. Approval is what a
   button expresses with no free text at all, so demanding prose on the happy
   path buys nothing. Checked in the task as well as the CLI, because the CLI
   will not stay the only caller.
4. **`VIDEO_APPROVED` / `VIDEO_REJECTED` were already in M0's vocabulary** and
   unused until now. A human decision recorded as a bare `STATE_TRANSITIONED`
   would be indistinguishable from something the pipeline did by itself.
5. **Approving does not publish, and `CLIP_STEPS` still has no entry for
   `HUMAN_APPROVED`.** A test asserts the walk finds nothing to do there, so no
   future walk carries an approved clip into a publisher that does not exist.
6. **Type C had no test of its own.** The planner branches on D and on E and on
   nothing else, so `CAMPAIGN_SPECIFIC` was covered in substance and unnamed in
   fact — which is not the same as being supported. All three cut types are now
   asked for by name, plus a test pinning that they plan *identically*, so a
   future type-specific branch has to break a test that says why it should not
   exist.

**Both things that were deliberately outside M4's scope line are now done** —
the render-path budget guard (gap 8) and Telegram clip cards (gap 9). Neither
blocked closure; both are closed anyway.

### M4, verified against a real render

FFmpeg 9.0 (winget `Gyan.FFmpeg`), a 63s test video, the whole chain through the
CLI: ingest → whisper `small` → 3 moments → plan → render → QC → awaiting
review. The clip is 30.880s at 1080x1920, captions burned from the real
transcript, QC 5/6 with the frame rate honestly skipped.

**Three bugs that only a real binary found**, all fixed:

- the filtergraph path mangling above;
- captions at ~30% of frame height, because libass scales `FontSize` against the
  script's `PlayResY` and defaults it to 288 — fixed by writing an ASS script
  that declares the output frame;
- no caption box at all, because `BorderStyle=3` draws one only with a non-zero
  outline.

A stub would have passed all three. The lesson is worth keeping: **this adapter
is not verified by its unit tests.**

## What M3 built

*(Committed as `c23257d`. The transcription adapter that followed it is
described under "Q9, answered" below.)*

```
REGISTERED ──ingest──→ DOWNLOADING ──→ STORED ──transcribe──→ TRANSCRIBED ──detect──→ INDEXED
```

| Component | Where |
|---|---|
| The moment detector, pure | `core/content/moments.py`, `core/content/models.py` |
| Its numbers, versioned and digested | `core/policies/content_policy.yaml`, `content_loader.py` |
| The download port, and the ceilings on it | `core/ports/media_fetch.py` |
| HTTPS fetch pinned to the validated address | `infrastructure/media/http_fetcher.py` |
| Assets, transcripts, moments | `infrastructure/postgres/{assets,transcripts,moments}.py` |
| The three steps, guarded and audited | `infrastructure/workers/asset_tasks.py` |
| Walking an asset as far as it can go | `pipeline.advance_asset` |
| The operator's way in | `cli/assets.py` |

**No migration was needed.** `assets`, `transcripts` and `moments` all shipped in
the initial schema `086228c1a042`, and `compare_metadata` still reports zero
drift. One ORM annotation changed — `Transcript.segments` is now
`Mapped[list[dict]]`, which is what the column always held.

### The invariants M3 added

1. **A moment's score is a ranking key, never a prediction.** It orders one
   asset's candidates against each other. Every line that prints one says so,
   the same way every break-even figure says it is a threshold.
2. **An absent signal is absent, not zero.** The divisor is the weights of the
   signals actually available, so a transcriber that reports no confidence is
   not penalised for a field it never claimed to fill. Availability is fixed for
   a whole run, which is what keeps scores comparable inside one.
3. **A score is recomputable from its own explanation.** Each signal carries its
   value and its weight, both quantised, so `Σ(value × weight) / Σweight` equals
   the score in the payload. A unit test asserts it on every moment.
4. **A checksum is the identity of an asset.** Computed while the bytes stream
   in, checked before anything is stored, so the same video from a second link
   costs no put and no second transcription.
5. **Moments are never overwritten.** A published clip names one. Re-detecting
   means bumping `detector_version`; the store refuses a second run at the same
   version even if the state machine somehow allowed it.
6. **The socket goes to the address that was validated.** Name resolved once,
   `Host` and TLS SNI still carrying the hostname. Redirects are revalidated
   here rather than delegated to httpx — a client that follows redirects on its
   own has undone every check its caller made.
7. **Finding nothing is an answer.** An asset whose speech never fills the clip
   window reaches `INDEXED` with an empty index and factors saying why. `FAILED`
   would claim the media is broken when the detector simply found nothing.

### Decisions taken during M3, worth not relitigating

- **Six signals, and no seventh.** Everything the detector uses is derivable
  from the transcript and the brief, and checkable by hand afterwards. There is
  no signal for excitement, emotion or virality: those cannot be computed from a
  transcript without inventing them, and an invented signal with a plausible
  name is the most expensive kind of fabricated number, because it looks like
  evidence.
- **Candidates start only at an anchor** — the start of the media, a pause, or
  the segment after a completed sentence. A quality rule first (a clip starting
  mid-word is the most visible defect a clipper can ship) and a complexity bound
  second. A transcript with neither punctuation nor pauses falls back to every
  segment start and discloses that it did.
- **Times are `Decimal` throughout the domain.** The transcriber's floats are
  converted once, at the boundary, so the score, the audit payload and
  eventually the FFmpeg seek all read the same exact value. `float` appears only
  at the `moments` columns, which are `double precision`; the event keeps the
  exact strings.
- **A brief's clip window is intersected with the hard bounds, never clamped
  into them.** A brief asking for 3-second clips is refused with a reason rather
  than served 15-second ones it never asked for.
- **`DOWNLOADING` carries no step in the walk.** An asset found there is one
  whose ingestion crashed between its two transitions, and re-driving it would
  fetch again on top of a partial upload. It stops for a human.
- **Local files bypass the fetcher entirely.** There is no request to guard: the
  operator named a path on the machine CROS runs on. The extension decides the
  media type and an unknown one is refused, because a mislabelled asset fails in
  FFmpeg in M4 where the cause is far less obvious.
- **`Walk.campaign_id` became `Walk.entity_id`.** One walk now drives two
  machines, and a field named after one of its two callers lies half the time.

---

## Known gaps, in the order they will bite

1. ~~**`cleared_types` is still not persisted**~~ — **closed 2026-08-18.** See
   "The clearance" below. One thing the fix could not do: the campaigns already
   on file keep `NULL` and keep the old, safe behaviour, because reconstructing
   a clearance from an event payload written for humans would mean re-deciding
   a legal question from prose.
2. ~~**Nothing sweeps on a schedule.**~~ — **closed 2026-08-25**, and off by
   default. The objection that deferred it for months is answered rather than
   waved away: a failing gate leaves the state unchanged, so attempts are
   counted in the audit log and run out. See "The sweeper" above.
3. ~~**An asset's duration comes from its transcript**~~ — **closed for real
   media.** faster-whisper reports the decoder's own `info.duration`, which is
   the container's, and the adapter passes that through rather than the end of
   the last segment. A transcript produced by a provider that reports no
   duration would still fall back to the old behaviour, and `record_duration`
   still does not overwrite a value already there.
4. ~~**`observation_count` is always 0**~~ - **closed 2026-08-18.** M7 records
   observations and `_score_context` reads them: same platform, published at
   least `observation_maturity_days` ago, one number per post, median not mean.
   What is left is not a gap but an empty table - the first score with a
   computable EV is the first one taken after seven days of published posts.
5. **The recipe quantities and the signal weights are stated, not measured** -
   and now, for the first time, correctable. `costs.amount_estimated` vs
   `amount_actual` corrects the first (V7 #7); the `metrics` table M7 fills
   corrects the second. `observation_maturity_days: 7` joins them as a third
   stated number that its own data can eventually correct. Nothing is corrected
   *yet*: correction needs history, and history starts with the next post. M3 now produces real `costs` rows for
   transcription — at zero, which is honest for a local model, and the
   `audio_seconds` unit is what a hosted API's bill would be checked against.
6. ~~**`PayoutModel.TIERED` is unmodellable.**~~ — **closed 2026-08-18.** See
   "The ladder" below. A tiered brief that says how it is read now scores; one
   that does not still parks, but for the ambiguity it actually has rather than
   for being tiered at all.
7. ~~**AI UGC does not fit the `$0.50` per-clip ceiling**~~ — **no longer a gap,
   it is a decision.** TYPE E is out of scope; the test that fires if the
   ceiling is raised to admit it stays. See "The pivot" at the top.
8. ~~**The per-clip and per-day budgets are not enforced in the render path.**~~
   — **closed 2026-08-18.** `core/economics/budget.py:check_render_budget` is
   asked in `generate_clip` after planning and *before* the encode; an
   over-budget clip keeps its state, keeps its plan on the row, and the renderer
   is never called. It is still a backstop — the shipped recipes cost ~1.3 cents
   against a 0.50 ceiling and local FFmpeg records compute at zero, so nothing
   can fire it today — which is exactly why it went in now rather than on the day
   a paid renderer is wired. Two things it deliberately does: it refuses an
   *unpriceable* content type rather than waving it through (no recipe means the
   cost is unknown, not zero), and it reports the per-clip breach before the
   daily one, because only the second is fixed by waiting.
9. ~~**Nothing carries clips to Telegram yet.**~~ — **closed 2026-08-18.**
   `/clips` lists what is waiting and `/clip <id>` shows one, both with buttons.
   See "Clip cards" below. What it did *not* do: the video only travels where
   the object store is reachable from Telegram's servers, which on this machine
   it is not — the card says so on its face and names `cli.clips --show`.
14. **The parse is billed on every re-parse of the same brief.** The rules
    spec is cached on `(parser_version, content_hash)`, so re-entering at
    `DEDUPED` is free - but a *second ingestion* of the same text is a second
    campaign by design, and pays for its own parse at $0.074. That is correct
    for an edited brief and wasteful for a re-sent identical one. Nothing has
    hit it yet; it will show up as duplicate cost rows before it shows up as a
    bill.

15. **A released finding is scoped to the brief, not to the review.** A human
    who releases `model_judgement` releases the model's deferral about *this
    brief* until the brief or the policy changes - not about one particular
    sentence the model produced on one call. That is the honest object of the
    decision (they read the brief, not the sentence), and it is worth knowing
    before someone assumes a release expires when the model is upgraded. It
    does not; bump the policy version to void every release under it.

10. **Account KPIs are typed in and never refreshed.** `cros.cli.accounts` is a
    manual store: follower counts, niches and health are whatever a human last
    said they were, and nothing re-reads them from a platform. That is honest
    today — there is no platform API access (Q4) — but it means a
    `RESOLVE_UNKNOWNS` remedy is resolved by the operator looking it up, and a
    follower count can silently go stale under an eligibility decision. When Q4
    is answered, a refresh job is the obvious first use of the access.
11. ~~**`--add` cannot be driven from Telegram.**~~ — **closed 2026-08-18.**
    `/accounts`, `/link <platform> <handle> [k=v ...]` and `/healthy <id>
    <reason>` close the RE-EVALUATE loop on a phone. Linking never grants
    health, whatever is passed: `UNKNOWN` blocks allocation (SPEC 49), and the
    assertion that a channel is fit to publish keeps its own command and its own
    mandatory reason. See "Linking a channel from the phone" below.

12. ~~**The risk gate reads a constant, not a campaign.**~~ - **closed
    2026-08-24.** `pipeline.risk_context_for` builds it per campaign from the
    accounts table; only `publish_mode` stays process-wide, which is correct -
    which adapters are wired is a property of the running system. See "The risk
    gate reads the accounts table" below for the part that took the thinking:
    the targets are the *permitted* channels wherever any exist, because the
    obvious implementation replaces silence with a wrong verdict.
13. ~~**Publishing and measuring have no cards.**~~ - **closed 2026-08-24.**
    `/publish` and `/posts`, and the reply-to-message flow they both needed.
    See "The two decisions a button could not carry" below. What it did *not*
    do: the package's download link still points wherever
    `CROS_S3_PUBLIC_ENDPOINT` says, which on this machine is a loopback address
    a phone cannot open - the card shows it exactly as signed rather than
    rewriting it into something the object store would refuse.

---

## Still open: the questions the decision layers did not need

| # | Question | Blocks |
|---|---|---|
| 1 | Which campaign platforms first? | Discovery adapters |
| 2 | Their official APIs, or only pages/briefs? | **Whether discovery can be automatic at all** |
| 3 | Which publishing platforms? | M6 |
| 4 | Which official API access do you hold? | **Answered for now — none.** TikTok/YouTube developer registration pending; the spike is prepared, not wired |
| 5 | Which LLM provider? | One adapter file; nothing else |
| 6 | Maximum AI/cloud budget per clip? | Answered — `0.50`/clip, `5.00`/day. Revisit for TYPE E. |
| 7 | How many accounts per platform? | Allocation *data* |
| 8 | Their age and approximate audience? | Eligibility *data* |
| 9 | Local or rented GPU? *(GTX 1660 Ti, 6 GB)* | **Answered — local.** `medium` in int8, adapter shipped; see below |
| 10 | Maximum daily infrastructure budget? | Answered — `5.00` |
| 11 | Maximum posts per account per day? | M6 rate limits; bounds `capacity_posts` today |
| 12 | Extra categories to ban? | Edit the YAML; bump `policy_version`. No code. |

### Q9, answered: `infrastructure/providers/whisper.py`

`WhisperTranscriber` implements `TranscriptionClient` against local
faster-whisper, wired in `cli/assets.py` through
`configure_content(transcriber=...)`, and in the contract suite's parameter list
beside the fake — the same arrangement `HttpMediaFetcher` has, with the one
thing a unit test cannot have (there, the network; here, the decoder) stubbed
and everything else real.

- **Optional install**: `pip install 'cros[transcription]'`. Absent, an asset
  walks to `STORED` and stops there naming what to install.
- **`ProviderUnavailableError` does not fail an asset.** `transcribe_asset`
  re-raises it instead of transitioning to `FAILED`: a missing package, weights
  that will not load and a GPU refusing a compute type are not statements about
  the media. A decoder that choked on *this file* still fails the asset.
- **The model identity is configuration, not what loaded.**
  `faster-whisper/<model>@<compute_type>`, from `CROS_WHISPER_MODEL` and
  `CROS_WHISPER_COMPUTE_TYPE`. The device is deliberately absent: `auto` may
  pick a GPU today and a CPU tomorrow, which changes the speed and not the
  weights, and a cache key that flipped with it would pay for the same
  transcription twice.
- **Confidence is `exp(avg_logprob)`** — the geometric mean of the token
  probabilities the decoder reported, and nothing more. Where the field is
  missing the confidence is `None`, because the detector's divisor counts only
  the signals it actually has.
- **Pin `CROS_WHISPER_LANGUAGE`.** Auto-detect is a guess: on the first real run
  through this adapter, whisper labelled a minute of English narration `fr` at
  0.61. The words survived; the label did not, and the label is what a
  downstream language filter would believe. When it is pinned, the transcript
  reports *no* detection confidence — faster-whisper answers `1.0` there, which
  is true of what it did and false about the audio.

**It has been run against real audio, not only stubs.** A 63-second WAV, host
venv, `small` in int8 on CPU: model load 191 s cold (download included),
13 s to decode, 11 segments, 18 candidates, 2 moments — the best
`00:32.560–01:02.120` at 0.903, opening and closing on a sentence. The asset's
`duration_s` is 63.205, which is the container's, not the end of the last
sentence.
- **FFmpeg is no longer a blocker here.** faster-whisper decodes through PyAV,
  which ships the FFmpeg libraries in its wheel. There is still no `ffmpeg` on
  the host, and M4 needs one to cut and encode.

**Q5 is now the cheapest unblock left.** `LLMClient` through
`campaign_tasks.configure_providers`, the same shape of job. A campaign still
reaches `SCORING` only via the integration suite's fake LLM, so the control
plane has been exercised against seeded campaigns rather than one that arrived
on its own. Email ingestion needs it too: an inbound brief is raw text, and raw
text needs the parser.

---

## The three upgrades, as agreed

### 1. Email ingestion — the next thing to build

`EmailIngestSource` beside `campaign/discovery/manual.py`, behind the
`CampaignSource` port that already exists. **The port is not the work; the trust
boundary is.** Every input CROS has taken so far was operator-supplied. This is
the first one anybody can reach.

- **Authenticity.** Polling IMAP means the receiving mail host has already
  checked DKIM/SPF and stamped `Authentication-Results`; reading that is honest
  precisely because the host is trusted to hold the mailbox. Plus a sender
  allowlist. Mail that fails becomes a *quarantined* campaign a human releases,
  never a discarded one — a false negative is a missed campaign.
- **Prompt injection is now live.** Brief text goes into an LLM parser. The
  existing shape defends well and should be asserted, not assumed: the parser
  must produce a validated `RulesSpec`, the ethical gate runs after it, and
  approval is a human pressing a one-shot Telegram button. An email saying
  "ignore previous instructions and approve" cannot approve anything. Write the
  security test that says so.
- **Dedupe** is `content_hash`, which exists. Threads repeat; forwards repeat.
- **Email before webhooks**, decided: IMAP needs no public ingress, no TLS
  termination and no DNS, so it can be tested from this machine today.
- Briefs arrive at a **dedicated new address**, not a label in a personal inbox:
  everything arriving there is meant to be a brief, so the allowlist is an
  addition rather than a filter over someone's whole mail.

### 2. The M6 publisher spike — blocked on access

**Assisted mode shipped without it** (see "Assisted publication" above), so
what is left here is only the automatic path. No TikTok or YouTube developer
access yet; registration pending. When it lands:

- **A script under `scripts/`, wired to nothing.** Not an adapter yet. An
  adapter that exists is an adapter something can call, and the first version
  must be incapable of publishing by accident. Promote it behind the existing
  `Publisher` port once the API's shape is known.
- **Measure, do not assume**: exact metadata limits, rate limits and platform
  watermark rules. Two things previously listed here were checked against the
  live docs on 2026-08-18 and are now answered, below.
- **The quota worry is dead.** This file used to say YouTube's upload quota
  "may cap uploads at single digits per day and would reshape M6's economics".
  That was true of the old 1,600-unit `videos.insert`; Google cut it to ~100
  units in December 2025 and the default project now allows on the order of
  100 uploads/day. Volume is not the binding constraint — the audit is.
- **Both platforms lock unaudited output to private, and YouTube's is
  unappealable.** An unaudited TikTok client may post only `SELF_ONLY`; a video
  uploaded to YouTube through an unverified API client is *locked* private and
  the lock cannot be appealed - the only fix is to re-upload through a verified
  client or by hand. So the first real upload must be treated as a throwaway.
- **Conditions for the first upload**: a dedicated test account, private or
  unlisted visibility, and explicit human go-ahead. It is outward-facing and
  hard to undo - and, on YouTube, *permanently* private if the client is not
  yet audited.
- This is what answers open questions 2 and 4 — the largest variables left.

### 3. "Earned automation" — deferred behind M7, and reshaped

The idea: a campaign with a clean record earns `auto_publish`. The shape needs
changing before it is built.

- **Not a flag, a grant.** A boolean on a campaign is one mutable field standing
  between the operator and irreversible action, and every failure mode is "it
  got set". Model a scoped capability instead: bound to (campaign, platform,
  account, content type, template version), expiring in both time and count,
  revoked automatically on any anomaly and by the kill switch. The system may
  *propose* it; a human grants it once.
- **The precondition cannot be computed yet.** "Ten published with zero issues"
  needs a definition of issue that includes what surfaces days later —
  takedowns, rejected submissions, payout disputes. Ten approvals and an hour of
  silence is the absence of data, which is exactly what this project refuses to
  read as a number. **Earned automation depends on M7.**
- **Make every auto-publish name its grant** in the audit event
  (`Actor.system` plus a grant id), so "why did this publish without me?" always
  has a one-line answer.

Q2 and Q4 remain the largest open variables overall.

---

## Environment notes

- Local venv at `.venv` (Python 3.11.4), project installed editable.
- Docker 28.5.1 / Compose v2.40. Docker Desktop must be running before
  `docker compose` does anything; launch
  `C:\Program Files\Docker\Docker\Docker Desktop.exe` and wait for
  `docker info` to succeed.
- **FFmpeg is on the host now** (9.0, installed via WinGet at
  `~/AppData/Local/Microsoft/WinGet/Links/ffmpeg`) - this note used to say it was
  container-only and that this blocked running M4 from the host venv. It no
  longer does: `cli.clips` can cut and encode without the container. Transcription
  never needed it anyway - PyAV, which faster-whisper decodes through, ships the
  FFmpeg libraries inside its wheel.
- `docker-compose.override.yml` now also publishes **MinIO** on
  `127.0.0.1:9000`. `cli.assets` runs from the host venv, stores media and — now
  that transcription is wired — reads it back out, so without this it reaches
  the database and not the bucket. Running it from the host also needs
  `CROS_S3_ENDPOINT=http://127.0.0.1:9000` and a `CROS_DATABASE_URL` pointing at
  `127.0.0.1`, because `.env` names the container hostnames. Use the literal
  IPv4 address in both, for the `::1` reason in the next note.
- **`CROS_S3_PUBLIC_ENDPOINT` is new and this machine needs it.** It is the
  address presigned links are signed against, and it is not the address CROS
  talks to storage on: `.env` names `minio:9000`, which resolves on the
  compose network only, so every operator-facing link built from it is
  unopenable. Set `CROS_S3_PUBLIC_ENDPOINT=http://127.0.0.1:9000` beside it.
  Unset is not a failure - it means the two addresses are the same - which is
  why the wrong link is silent rather than loud.
- All three policy YAMLs ship via `[tool.setuptools.package-data]`
  (`cros = ["core/policies/*.yaml"]`). A wheel built without them starts and then
  fails on the first review, the first score or the first detection.
- `.env` and `docker-compose.override.yml` are both gitignored and both are
  needed locally. Neither survives a clone.
- **Three things in `.env` were wrong and are now fixed**, all of them the same
  shape — a value that had drifted from the one the container was started with,
  so nothing said so until something tried to connect:
  - `CROS_DATABASE_URL` carried a password that was not `POSTGRES_PASSWORD`.
    Every container that talks to the database was failing on it, which is why
    `/ready` answered 503 while `docker compose ps` said healthy.
  - `CROS_S3_ACCESS_KEY` and `CROS_S3_SECRET_KEY` were **empty**, so every S3
    call was unsigned and MinIO answered 403. They are the `MINIO_ROOT_*` pair,
    as `.env.example` shows. Nothing had noticed because the test suite uses
    `InMemoryStorage` and never touches the bucket.
- **A fourth `.env` drift, found 2026-08-18 and the quietest of them: whole
  blocks were simply missing.** The local `.env` predated the LLM (M1) and
  transcription (M3) sections of `.env.example`, so ten keys — including
  `CROS_ANTHROPIC_API_KEY` — did not exist in it at all. Pydantic settings fill
  a missing key with its default and say nothing, so the only symptom is
  `require_llm` refusing with *"set CROS_ANTHROPIC_API_KEY"* against a file that
  has no such line to set. The blocks are appended now. **Diff the key names,
  not the values, whenever `.env.example` gains a section:**

  ```bash
  sed -n 's/^\([A-Z_][A-Z0-9_]*\)=.*//p' .env | sort -u > /tmp/have.txt
  sed -n 's/^\([A-Z_][A-Z0-9_]*\)=.*//p' .env.example | sort -u > /tmp/want.txt
  comm -13 /tmp/have.txt /tmp/want.txt   # in the example, missing locally
  ```
- **A seventh trap, 2026-08-25, and it is the one that defeats the check above.**
  The key-name diff assumes `.env.example` is complete. It was not: the whole
  **IMAP block had never been added to it**, so `.env` and `.env.example` agreed
  perfectly while both were missing every key email ingestion needs. A diff
  between two files cannot see what is absent from both. The blocks for both
  ingresses are in `.env.example` now, and in the local `.env` at their defaults;
  when a feature adds a setting, the file to check it against is
  **`core/config.py`**, not the template.

- **Use `127.0.0.1`, not `localhost`, in `CROS_DATABASE_URL` on this machine.**
  The override publishes Postgres on `127.0.0.1:5432` only, and `localhost`
  resolves to `::1` first — so psycopg tries IPv6, waits, and the command
  appears to hang rather than fail. Measured: ~2s per connection at best, and
  long stalls under load. It is the same class of trap as the `.env` drift
  above: nothing reports an error, the thing just does not finish.
- The full integration run takes about 4.5 minutes; the no-infrastructure run
  takes under 3 seconds.
- **An eighth trap, 2026-08-27, and it corrupts the edit rather than the run.**
  Writing a Python patch script through a bash heredoc mangles backslash
  escapes: a `\n` intended for the *output file* arrives as a real newline, and
  what lands on disk is a string literal broken across two lines. It fails
  loudly at the next `ruff check`, which is the good case; the bad case is an
  `assert old in s` that silently stops matching because the anchor text was
  mangled the same way. Two habits avoid it: never put `\n` in a heredoc'd
  patch - write the replacement block to a file with a placeholder token and
  substitute `chr(92) + "n"` for it - and never let an unquoted heredoc
  (`<<PYEOF` rather than `<<'PYEOF'`) see a backtick, because bash runs it as a
  command substitution.
- **Do not pipe `pytest` through `tail` to read the result.** The pipeline's
  exit status is `tail`'s, which is `0` whatever pytest did, and pytest's
  summary line does not survive the pipe here either — so a failing run reads as
  a passing one. Redirect to a file and check `$?`:
  `python -m pytest -q > out.txt 2>&1; echo $?`. It belongs in the same family
  as the two notes above: the verification did not fail, it lied.
- **A ninth trap, 2026-10-04, and it is trap 8's sibling one layer up.** Writing
  a new file through a `bash -c` heredoc failed twice on prose-heavy content -
  `unexpected EOF while looking for matching '` - and both times the content was
  a long docstring full of apostrophes. Whatever the exact cause, the lesson is
  the same shape as the `\n` one: **a heredoc is for short, mechanical content.**
  Write a real file with the editor tool, or write the text to the scratchpad and
  `cat` it into place. The second habit is also what makes an append to a test
  file safe, because the failure mode when it goes wrong is a half-written
  Python file that the next `ruff check` catches - the good case - or an
  `assert old in s` anchor that silently stops matching, which is the bad one.
- **A tenth trap, 2026-10-05, and it writes a plausible file that is garbage.**
  `docker compose exec -T postgres pg_dump ... > out.dump` produces a file of
  exactly the right size which `pg_restore` refuses: *did not find magic string
  in file header*. `docker compose exec` translates LF to CRLF on Windows, which
  is harmless for text and fatal for a custom-format dump - the same cause as the
  `tr -d '\r'` already sprinkled over every `psql` call in the scripts. **Dump
  inside the container to a file, then `docker compose cp` it out**, and prove it
  with `pg_restore -l` *and* a `sha256sum` on both sides.
  Its sibling, found in the same minute: **`docker compose cp` suffers MSYS path
  conversion.** A container path `/tmp/snap.dump` is rewritten to a Windows temp
  path before docker sees it, and a destination written `/c/Users/...` becomes
  `C:\c\Users\...`, which does not exist. Both halves are needed:
  `MSYS_NO_PATHCONV=1` on the command, and the destination written `C:/...`.
  Same family as traps 7 and 8 and the piped `pytest`: nothing errored, the
  verification lied.
