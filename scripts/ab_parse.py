"""Compare what the local model made of a brief against what Claude makes of it.

**Read-only, and it does not disturb the running pass.** The local side is not
re-parsed: it is the ``rules_spec`` already on file from the pass that produced
it. Deliberate twice over - ollama holds one model at a time, so a second
request would queue behind whatever a current pass is walking and slow it; and
the stored row is the *actual* artefact the operator's board draws today, which
is the thing worth comparing against.

The hosted side is a real call and costs real money, so it only happens when a
key is present. With no key the script says there is no comparison rather than
filling the other column with a default, for the same reason nothing else here
does.

Nothing is written to the database. This script decides nothing; it produces
the numbers the provider decision needs.

    # what a comparison would cost, and what caching would buy - spends nothing
    python scripts/ab_parse.py --sample 5 --dry-run

    # the real thing, once CROS_ANTHROPIC_API_KEY is set
    python scripts/ab_parse.py --sample 5
    python scripts/ab_parse.py <campaign-uuid> [<campaign-uuid> ...]
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

#: Roughly where a cacheable prefix has to start to be cached at all. Printed
#: by --dry-run because this number against the system prompt's size is the
#: whole argument about whether prompt caching is worth wiring on this call.
CACHE_MINIMUM_TOKENS = 1024

#: Characters per token, for counting prompts that have not been tokenised.
#: Crude on purpose and labelled as such wherever it is used - the point of the
#: dry run is an order of magnitude, and a wrong precise-looking figure would be
#: worse than an honest rough one.
CHARS_PER_TOKEN = 4


@dataclass(frozen=True, slots=True)
class Side:
    """One parse of one brief, from whichever model produced it."""

    label: str
    spec: dict[str, Any]
    model_id: str | None
    parser_version: str | None
    latency_ms: int | None = None
    cost_usd: Decimal | None = None


def _rows(ids: list[str], sample: int) -> list[dict[str, Any]]:
    """Briefs with a current spec on file, newest first."""
    from sqlalchemy import text

    from cros.infrastructure.postgres.session import session_scope

    # Two whole statements rather than one with an interpolated WHERE. The
    # interpolated version was built from literals and was safe, but a reader
    # cannot see that at a glance and neither can a linter.
    select = """
        SELECT c.id::text AS id, c.source, c.external_id, c.url, c.title,
               c.advertiser, c.raw_brief, c.discovered_at,
               r.rules_spec, r.parser_version, r.model_id
        FROM campaigns c
        JOIN campaign_rules r ON r.campaign_id = c.id
        WHERE r.is_current
    """
    tail = " ORDER BY c.discovered_at DESC LIMIT :limit"
    params: dict[str, Any] = {"limit": len(ids) if ids else sample}
    if ids:
        sql = text(select + " AND c.id::text = ANY(:ids)" + tail)
        params["ids"] = ids
    else:
        sql = text(select + tail)
    with session_scope() as session:
        return [dict(row) for row in session.execute(sql, params).mappings()]


def _hosted(row: dict[str, Any]) -> Side:
    """Parse the same brief through Claude, the way the pipeline would.

    Built explicitly rather than through ``build_llm_client``, because that
    reads ``CROS_LLM_PROVIDER`` from the environment and this script's whole
    job is to ask the *other* provider than the one configured.
    """
    from cros.campaign.parsing.llm_parser import LLMBriefParser
    from cros.core.config import get_settings
    from cros.core.ports.campaign_source import RawCampaign
    from cros.infrastructure.providers.anthropic_llm import AnthropicLLMClient

    settings = get_settings()
    # **Read through settings, not the process environment.** This line used to
    # be `os.environ.get("CROS_ANTHROPIC_API_KEY")`, which is not where the key
    # lives on this machine: it is in `.env`, and pydantic settings is what reads
    # that file. So on 2026-10-04 the script refused to measure the hosted side
    # on a correctly configured machine and told the operator to set a key that
    # had been set for six weeks - the script whose entire job is to decide
    # whether to switch provider, declining to answer. The same family as
    # piping pytest through `tail`: the check did not fail, it lied.
    secret = settings.anthropic_api_key
    key = secret.get_secret_value() if secret is not None else ""
    if not key:
        raise RuntimeError(
            "No Anthropic key is configured, so there is no hosted side. Set "
            "CROS_ANTHROPIC_API_KEY in .env, or run with --dry-run for the local "
            "side and what this would have cost."
        )

    client = AnthropicLLMClient(
        key,
        model=settings.llm_model,
        effort=settings.llm_effort,
        thinking_headroom=settings.llm_thinking_headroom,
        timeout_s=settings.llm_timeout_seconds,
        max_retries=settings.llm_max_retries,
    )
    # LLMBriefParser, not the sectioned one: `single` is what `auto` resolves to
    # for a hosted provider, so asking a frontier model five narrow questions
    # would measure a configuration nobody would ship.
    parser = LLMBriefParser(client)
    campaign = RawCampaign(
        source=row["source"],
        external_id=row["external_id"],
        url=row["url"],
        title=row["title"],
        raw_brief=row["raw_brief"],
        discovered_at=row["discovered_at"],
        advertiser=row["advertiser"],
    )
    call = parser.parse(campaign)
    return Side(
        label="claude",
        spec=json.loads(call.result.rules.model_dump_json()),
        model_id=call.result.model_id,
        parser_version=call.result.parser_version,
        latency_ms=call.usage.latency_ms,
        cost_usd=call.usage.cost.amount,
    )


def _flat(node: Any, prefix: str = "") -> dict[str, Any]:
    """A spec as ``path -> scalar``, so two of them can be compared by field.

    Lists are indexed rather than compared whole: "platform_rates differs" says
    nothing a person can act on, and "platform_rates[1].rate: 0.5 vs 1.0" says
    everything.
    """
    out: dict[str, Any] = {}
    if isinstance(node, dict):
        for key, value in node.items():
            out.update(_flat(value, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            out.update(_flat(value, f"{prefix}[{index}]"))
    else:
        out[prefix] = node
    return out


def _short(value: Any) -> str:
    if value is None:
        return "-"
    text = str(value)
    return text if len(text) <= 24 else text[:21] + "..."


def _diff(left: Side, right: Side) -> None:
    a, b = _flat(left.spec), _flat(right.spec)
    disagreements = [k for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]
    if not disagreements:
        print("    the two specs agree on every field")
        return
    width = max(len(k) for k in disagreements)
    print(f"    {'field'.ljust(width)}  {left.label[:24]:>24}  {right.label[:24]:>24}")
    for key in disagreements:
        print(f"    {key.ljust(width)}  {_short(a.get(key)):>24}  {_short(b.get(key)):>24}")


def _clauses(spec: dict[str, Any]) -> int:
    """How much of the brief was parked for a human to read."""
    parked = spec.get("unparsed_clauses")
    return len(parked) if isinstance(parked, list) else 0


def _dry_run(rows: list[dict[str, Any]]) -> None:
    """What the comparison would cost, and what caching would and would not buy.

    The input figures are counted from the real artefacts rather than guessed:
    the system prompt and the schema are constants in this repo and the brief is
    the row's own text. The output figure is the one thing that cannot be
    counted - it is the spec the model has yet to write - so it is taken from
    the spec already on file and labelled.
    """
    from cros.campaign.parsing.prompt import SYSTEM_PROMPT, rules_schema
    from cros.core.config import get_settings
    from cros.infrastructure.providers.anthropic_llm import PRICES

    schema_chars = len(json.dumps(rules_schema(), separators=(",", ":")))
    system_tokens = len(SYSTEM_PROMPT) // CHARS_PER_TOKEN
    schema_tokens = schema_chars // CHARS_PER_TOKEN

    print("The stable part of every call, measured:")
    print(f"  system prompt    {len(SYSTEM_PROMPT):>7,} chars  ~{system_tokens:>6,} tokens")
    print(f"  RulesSpec schema {schema_chars:>7,} chars  ~{schema_tokens:>6,} tokens")
    print()
    print("  A cache breakpoint can sit on `system`, `messages` or `tools`. The")
    print("  schema travels in `output_config.format`, which is none of those,")
    print(f"  `system` alone is ~{system_tokens:,} tokens - under the")
    print(f"  ~{CACHE_MINIMUM_TOKENS:,} a cacheable prefix has to reach.")
    print("  Prompt caching buys nothing on")
    print("  this call shape as it stands.")
    print()

    model = get_settings().llm_model
    price = PRICES.get(model)
    if price is None:
        print(f"  {model!r} is not in the price table, so no estimate is possible.")
        print("  That is the table refusing to bill an unpriceable call as zero.")
        return

    print(f"What {model} would cost on these {len(rows)} brief(s):")
    total = Decimal(0)
    for row in rows:
        brief_tokens = len(row["raw_brief"]) // CHARS_PER_TOKEN
        out_tokens = len(json.dumps(row["rules_spec"], separators=(",", ":"))) // CHARS_PER_TOKEN
        in_tokens = system_tokens + schema_tokens + brief_tokens
        cost = (
            Decimal(in_tokens) * price.input_per_mtok + Decimal(out_tokens) * price.output_per_mtok
        ) / Decimal(1_000_000)
        total += cost
        print(
            f"  {row['id'][:8]}  in ~{in_tokens:>6,}  out ~{out_tokens:>5,}  "
            f"${cost:.4f}  {row['title'][:36]}"
        )
    print(f"\n  total ${total:.4f} for {len(rows)}, ~${total / len(rows):.4f} each")
    print("  Input counted, output taken from the specs on file, tokens at")
    print(f"  {CHARS_PER_TOKEN} chars each. An order of magnitude, not a quote.")


def main() -> int:
    # Campaign titles come off foreign web pages and this project runs on
    # Windows, where stdout defaults to cp1252 and "Pablo Pérez" prints as
    # mojibake. Replace rather than raise: a diagnostic that dies on an accent
    # is worse than one that prints a question mark.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("ids", nargs="*", help="campaign ids; default is the newest --sample")
    ap.add_argument("--sample", type=int, default=3, help="how many briefs (default 3)")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="token counts and cost only; makes no hosted call and spends nothing",
    )
    args = ap.parse_args()

    rows = _rows(args.ids, args.sample)
    if not rows:
        print("No campaign with a current spec on file matched.", file=sys.stderr)
        return 1

    if args.dry_run:
        _dry_run(rows)
        return 0

    failures = 0
    for row in rows:
        local = Side(
            label=row["model_id"] or "local",
            spec=row["rules_spec"],
            model_id=row["model_id"],
            parser_version=row["parser_version"],
        )
        print(f"\n{'=' * 78}")
        print(f"{row['id']}  {row['title'][:56]}")
        print("=" * 78)
        print(f"  brief {len(row['raw_brief']):,} chars, on file as {local.parser_version}")
        try:
            hosted = _hosted(row)
        except Exception as exc:  # one failed comparison is data, not a crash
            failures += 1
            print(f"  no hosted side: {exc}")
            continue
        cost = f"${hosted.cost_usd:.4f}" if hosted.cost_usd is not None else "unpriced"
        latency = f"{hosted.latency_ms:,}ms" if hosted.latency_ms is not None else "?"
        print(f"  {hosted.model_id} answered in {latency} for {cost}")
        print(
            f"  clauses parked for a human: {_clauses(local.spec)} ({local.label})"
            f" vs {_clauses(hosted.spec)} ({hosted.label})"
        )
        _diff(local, hosted)

    return 1 if failures == len(rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
