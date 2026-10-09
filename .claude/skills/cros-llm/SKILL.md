---
name: cros-llm
description: How CROS talks to a language model, which is a local one and the only one there is. Use before touching the LLM port, the ollama adapter, the brief parser, the ethical gate, or anything about model choice, prompt shape, token cost or parse strategy. Encodes the port contract - a failure is never an approval, a price is never invented - why the paid adapter was deleted rather than switched off, and the fact that ollama answers from inside a container and not from the host.
---

# The model layer

`cros/core/ports/llm.py` describes what the domain needs; the domain never
names a vendor. **One adapter implements it today** - `providers/ollama_llm.py`,
a model on this machine, free - and the port is still the boundary rather than a
formality: `providers/anthropic_llm.py` existed until `c8d9266` and nothing
outside `wiring.py` noticed it leave.

Every caller - brief parser, ethical gate, tagger, editor - is written against
the port and cannot tell which adapter it holds.

## Three contract rules that are not style

**A failure is never an approval (SPEC 49).** A timeout, a refusal, or an
unparseable answer must raise. There is no path that turns one into a
permissive default. On the hosted side a safety refusal arrives as HTTP 200
with `stop_reason: "refusal"` and empty content - code that read that as
"nothing objectionable" would invert the ethical gate.

**Determinism by default.** `temperature` defaults to 0, because a gate that
classifies the same brief differently on two runs is not a gate. Current Claude
models reject sampling parameters outright, so the adapter refuses a non-default
value rather than silently dropping it.

**A price is never invented.** Nothing is priced any more - ollama reports
`Usage.free`, and `RuleBriefParser` reports `Usage.free("rule-parser")`, which
still records *that* a call happened, because a zero-cost parse is not the same
event as no parse. The rule is kept here because it is the rule that would be
broken first if a priced adapter ever came back: the deleted one refused at
construction any model absent from its published-price table, and a fabricated
zero is the exact failure such a table exists to prevent.

Costs are **measured, not estimated**: the adapter reports what the call
actually cost from the returned token counts with `is_estimate=False`, which is
what makes the recipe estimate in `economic_policy.yaml` correctable.

## ollama answers on exactly one side of the container boundary

`.env` sets `CROS_OLLAMA_BASE_URL=http://host.docker.internal:11434`. Measured
both ways on 2026-10-09: **200 from inside a container, and it does not resolve
from the host at all.** So anything that calls a model has to run inside the
stack -

```bash
docker compose exec -T api python -c "
import uuid
from cros.infrastructure.providers.wiring import configure_providers_from_settings
from cros.infrastructure.workers import pipeline
configure_providers_from_settings()
print(pipeline.advance(uuid.UUID('<id>')).summary())"
```

- and `.venv/Scripts/python.exe -m cros.cli.review --rerun <id>` on the host
cannot work, whatever else is right about it. **It fails as a wall of warnings
rather than one error**: eight `ethical_gate.category_failed` lines carrying
`PROVIDER_UNAVAILABLE`, 21 seconds apart, while holding the campaign's
`pg_try_advisory_lock` - so the walk you then start inside the stack answers
*another worker is already advancing this campaign* and the diagnosis points at
concurrency instead of a hostname.

Two things that failure got right, and both are the port contract working:
**no `ethical_reviews` row was written**, and the campaign stayed where a retry
can pick it up. A failure is never an approval, and an outage is not a verdict.

The mirror image is `CROS_DATABASE_URL`: it holds `@postgres:5432`, which
resolves only *inside* the stack, so a host script needs `127.0.0.1` - and
`127.0.0.1`, not `localhost`, which resolves to `::1` first and looks like a
hang. One `.env`, two hostnames, each wrong on one side.


## There is one provider, and it is not a setting any more

`LLM_PROVIDERS` is `frozenset({"ollama"})`. `c8d9266` (2026-10-05) **deleted**
the Anthropic adapter, its 684 lines, its tests, `CROS_LLM_MODEL` and
`CROS_ANTHROPIC_API_KEY`, because the operator said *je vais pas payer* and an
option that can be switched back on is not what that asked for. Do not propose a
top-up, a hosted fallback, or re-adding the adapter; adding a name to that
frozenset means writing an adapter, and `LOCAL_LLM_PROVIDERS` must *declare* it
free, because that set answers "may a timer call this without anybody watching
an invoice".

```
CROS_LLM_PROVIDER=ollama             # the only accepted value
CROS_OLLAMA_MODEL=llama3.1
CROS_OLLAMA_BASE_URL=http://host.docker.internal:11434
CROS_LLM_PARSE_STRATEGY=rules        # what .env carries today
```

**Three ways a brief gets read, and `auto` reaches only two of them.**
`Settings.parse_strategy()` resolves `auto` to `sectioned` on a local model and
`single` on a hosted one - the `sectioned` path exists because a local 8B model
handed the whole schema returns every field null, and it pays five times the
input tokens. **`auto` never resolves to `rules`**: a parser that reads half a
brief by design is chosen, not fallen into. `_parser_for` builds the client even
for `rules` and leaves it unused, which is correct - the provider stays wired
for the ethical gate and the tagger, which patterns do not replace and cannot.

After changing `.env`, the services need a rebuild - the build context is the
working tree, and a committed change is not a running one. See `cros-stack`.
**Not while a pass is walking**, which restarting `worker` would kill.

## Deciding with numbers, not opinion

`scripts/ab_parse.py` was deleted with the adapter it compared against. What
replaces it for the parser is `scripts/measure_rule_parser.py`, which scores the
pattern parser against both models' specs already on file - **held out by
source**, because 100 of the 191 briefs are contentrewards and share a layout, so
a random split measures memorisation rather than reading. It calls nothing and
costs nothing. `scripts/_clause_census.py` does the same for the clause list.

The figures below are kept as the record of why this machine runs a free parser,
not as a menu. Measured 2026-09-30 on real briefs, when the adapter existed:

| | per brief | 41 campaigns | all 167 on file |
|---|---|---|---|
| `claude-opus-5` | ~$0.029 | ~$1.20 | ~$4.90 |
| `claude-sonnet-5` | ~$0.018 | ~$0.72 | ~$2.90 |
| `claude-haiku-4-5` | ~$0.006 | ~$0.24 | ~$1.00 |

Against a local median of 465s per brief and three passes killed by machine
sleeps over twelve-hour walks.

## Prompt caching does not apply here, and there is no longer an adapter it could

Investigated 2026-09-30 and dropped, and `c8d9266` settled it: the adapter it
concerned is gone, ollama bills nothing, and a cache saves money only where
money is spent. Kept so the reasoning is not re-derived if a hosted adapter ever
returns. The adapter priced
`cache_read_input_tokens` but never sends `cache_control`, which looks like an
easy 90% off the input. It is not:

- the big stable artefact is the ~11,800-char `RulesSpec` schema, and it travels
  in `output_config.format` - not one of the three places a cache breakpoint can
  sit (`system`, `messages`, `tools`)
- the system prompt, which *is* cacheable, is ~776 tokens - under the ~1,024 a
  prefix must reach to be cached at all

Moving the schema into the system prompt to make it cacheable would mean giving
up schema-constrained output, a much worse trade. Both figures came off
`ab_parse.py --dry-run`, which no longer exists; the numbers above are the
record of them.

## Prompt shape

`campaign/parsing/prompt.py` holds `SYSTEM_PROMPT` and `rules_schema()`. Two
things there were learned the hard way and should not be "simplified":

- **The schema asks for the amount and the views it was printed against, and
  the division happens in `per_thousand()`.** llama3.1 converted "$80 per 100k"
  correctly six times out of eleven and left `80` standing the other five - a
  hundred times the true rate, on the figure every downstream number builds on.
  Dividing by a hundred is not a thing to ask a model to do once per brief and
  trust each time.
- **`unparsed_clauses` is not a parsing failure.** It is the brief-specific
  obligations no generic schema anticipates - a bio link, an overlay, a pinned
  comment - deliberately parked for a human (SPEC 5.3/49). Never describe it to
  the operator as "the brief was not understood".
