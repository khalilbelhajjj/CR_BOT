---
name: cros-llm
description: How CROS talks to a language model, and how to change which one answers. Use before touching the LLM port, either provider adapter, the brief parser, the ethical gate, or anything about model choice, prompt shape, token cost or parse strategy. Encodes the port contract - a failure is never an approval, a price is never invented - and the measured numbers behind the local-versus-hosted decision.
---

# The model layer

`cros/core/ports/llm.py` describes what the domain needs; the domain never
names a vendor. Two adapters implement it and are interchangeable by
construction:

- `providers/anthropic_llm.py` - hosted, priced per call
- `providers/ollama_llm.py` - a model on this machine, free

Every caller - brief parser, ethical gate, tagger, editor - is written against
the port and cannot tell which one it holds.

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

**A price is never invented.** `PRICES` in `anthropic_llm.py` carries published
list prices per model. A model absent from it is refused at construction with
`ConfigurationError`, listing the priced models and offering `price=`. Do not
add an entry you cannot source from an invoice or a pricing page - a fabricated
zero is the exact failure the table exists to prevent. As of 2026-09-30 the
table is dated 2026-08-18 and has `claude-fable-5` but not `claude-fable-5-1`;
that is a missing entry, not a bug.

Costs are **measured, not estimated**: the adapter reports what the call
actually cost from the returned token counts with `is_estimate=False`, which is
what makes the recipe estimate in `economic_policy.yaml` correctable.

## Switching provider

Configuration only. No code change is involved.

```
CROS_LLM_PROVIDER=anthropic          # or ollama
CROS_LLM_MODEL=claude-opus-5
CROS_ANTHROPIC_API_KEY=...
CROS_LLM_EFFORT=medium               # low|medium|high|xhigh|max
```

`config.py` defaults to `anthropic` / `claude-opus-5`; `.env` currently
overrides to `ollama` / `llama3.1`.

**`llm_parse_strategy=auto` resolves by provider**, and this matters more than
it looks: local gets `sectioned` (one narrow question per topic) and hosted gets
`single` (the whole schema at once). The `sectioned` path exists only because a
local 8B model handed the full schema returned every field null, and it pays
five times the input tokens. Flipping the provider drops the workaround
automatically. Do not hardcode a strategy.

After changing `.env`, the services need a rebuild - the build context is the
working tree, and a committed change is not a running one. See `cros-stack`.
**Not while a pass is walking**, which restarting `worker` would kill.

## Deciding with numbers, not opinion

```bash
python scripts/ab_parse.py --sample 5 --dry-run   # spends nothing
python scripts/ab_parse.py --sample 5             # real calls, real cost
```

It diffs the spec on file against what Claude makes of the same brief, field by
field, with the latency and cost read off the `ProviderCall`. It writes nothing
to the database and never re-parses the local side (ollama contention - see
`cros-reparse`).

Measured 2026-09-30 on real briefs:

| | per brief | 41 campaigns | all 167 on file |
|---|---|---|---|
| `claude-opus-5` | ~$0.029 | ~$1.20 | ~$4.90 |
| `claude-sonnet-5` | ~$0.018 | ~$0.72 | ~$2.90 |
| `claude-haiku-4-5` | ~$0.006 | ~$0.24 | ~$1.00 |

Against a local median of 465s per brief and three passes killed by machine
sleeps over twelve-hour walks.

## Prompt caching does not apply here

Investigated 2026-09-30 and dropped. The adapter prices
`cache_read_input_tokens` but never sends `cache_control`, which looks like an
easy 90% off the input. It is not:

- the big stable artefact is the ~11,800-char `RulesSpec` schema, and it travels
  in `output_config.format` - not one of the three places a cache breakpoint can
  sit (`system`, `messages`, `tools`)
- the system prompt, which *is* cacheable, is ~776 tokens - under the ~1,024 a
  prefix must reach to be cached at all

Moving the schema into the system prompt to make it cacheable would mean giving
up schema-constrained output, a much worse trade. `ab_parse.py --dry-run`
prints both figures so this does not get re-derived.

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
