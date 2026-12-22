"""What model calls cost at list price, from the model's own maker. A model that several hosts serve at their own
prices is not listed. An estimate: it knows nothing of discounts, batches, or subscriptions."""

import re

AS_OF = "2026-12-19"

# US dollars per million tokens: input, 5-minute cache write, 1-hour cache write, cache read, output
PRICES = {
    "claude-fable-5-2": (8, 10, 16, 0.20, 40),
    "claude-fable-5-1": (10, 12.50, 20, 0.25, 50),
    "claude-fable-5": (10, 12.50, 20, 1, 50),
    "claude-opus-5-5": (4, 5, 8, 0.20, 20),
    "claude-opus-5": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-8": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-7": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-6": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-5": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-1": (15, 18.75, 30, 1.50, 75),
    "claude-opus-4": (15, 18.75, 30, 1.50, 75),
    "claude-sonnet-5-5": (2, 2.50, 4, 0.10, 10),
    "claude-sonnet-5": (2, 2.50, 4, 0.20, 10),
    "claude-sonnet-4-6": (3, 3.75, 6, 0.30, 15),
    "claude-sonnet-4-5": (3, 3.75, 6, 0.30, 15),
    "claude-sonnet-4": (3, 3.75, 6, 0.30, 15),
    "claude-haiku-5-5": (0.10, 0.125, 0.20, 0.01, 0.50),
    "claude-haiku-4-5": (1, 1.25, 2, 0.10, 5),
    # https://developers.openai.com/api/docs/pricing, read on 2026-12-19. OpenAI keeps its cache for 30 minutes or 12
    # hours, which stand here for 5 minutes and 1 hour. Up to gpt-5.5, writing to the cache costs as much as other
    # input.
    "gpt-6.3-astra": (8, 10, 20, 0.40, 40),
    "gpt-6.2-sol": (2, 2.50, 5, 0.10, 10),
    "gpt-6.2-astra": (8, 10, 20, 0.40, 40),
    "gpt-6-astra": (10, 12.50, 25, 1, 50),
    "gpt-6.1-sol": (2, 2.50, 5, 0.10, 10),
    "gpt-6.1-terra": (1, 1.25, 2.50, 0.05, 5),
    "gpt-6-sol": (2, 2.50, 5, 0.20, 10),
    "gpt-6-luna": (0.10, 0.125, 0.25, 0.01, 0.50),
    "gpt-5.6-sol": (5, 6.25, 12.50, 0.50, 30),
    "gpt-5.6-terra": (2, 2.50, 5, 0.20, 12),
    "gpt-5.6-luna": (0.20, 0.25, 0.50, 0.02, 1.20),
    "gpt-5.5": (5, 5, 5, 0.50, 30),
    "gpt-4o-mini": (0.15, 0.15, 0.15, 0.075, 0.60),
    "gpt-4.1-mini": (0.40, 0.40, 0.40, 0.10, 1.60),
    "text-embedding-3-small": (0.02, 0.02, 0.02, 0.02, 0),  # embeddings: input only, no cache price
    # https://ai.google.dev/gemini-api/docs/pricing, Standard tier, read on 2026-12-19, and docs/caching for what is
    # written to the cache. Google charges nothing extra for that yet, so it costs as other input. Output includes
    # thinking. The prices for text; where audio costs more, as for the older Flash models, it is counted as text, since
    # a call says nothing of it.
    "gemini-4-carbon": (4, 4, 4, 0.20, 20),
    "gemini-4-neon": (3, 3, 3, 0.15, 15),
    "gemini-helium": (1.50, 1.50, 1.50, 0.075, 7.50),
    "gemini-4-hydrogen": (1.50, 1.50, 1.50, 0.075, 7.50),
    "gemini-3.8-flash": (0.75, 0.75, 0.75, 0.075, 3.75),
    "gemini-3.6-flash": (0.75, 0.75, 0.75, 0.075, 3.75),
    "gemini-3.5-flash-lite": (0.30, 0.30, 0.30, 0.03, 2.50),
    "gemini-3.1-flash-lite": (0.25, 0.25, 0.25, 0.025, 1.50),
    "gemini-3.1-pro-preview": (2, 2, 2, 0.20, 12),
    "gemini-3-flash-preview": (0.50, 0.50, 0.50, 0.05, 3),
    "gemini-2.5-flash-lite": (0.10, 0.10, 0.10, 0.01, 0.40),
}
# a model whose price depends on the length of the prompt, cached tokens included: above how many tokens, and the prices
# there
LONG_PRICES = {
    "claude-haiku-5-5": (100_000, (0.50, 0.625, 1, 0.05, 2.50)),
    "gpt-6.3-astra": (272_000, (16, 20, 40, 0.80, 60)),
    "gpt-6.2-sol": (272_000, (4, 5, 10, 0.20, 15)),
    "gpt-6.2-astra": (272_000, (16, 20, 40, 0.80, 60)),
    "gpt-6-astra": (272_000, (20, 25, 50, 2, 75)),
    "gpt-6.1-sol": (272_000, (4, 5, 10, 0.20, 15)),
    "gpt-6.1-terra": (272_000, (2, 2.50, 5, 0.10, 7.50)),
    "gpt-6-sol": (272_000, (4, 5, 10, 0.40, 15)),
    "gpt-6-luna": (272_000, (0.20, 0.25, 0.50, 0.02, 0.75)),
    "gpt-5.6-sol": (272_000, (10, 12.50, 25, 1, 45)),
    "gpt-5.6-terra": (272_000, (4, 5, 10, 0.40, 18)),
    "gpt-5.6-luna": (272_000, (0.40, 0.50, 1, 0.04, 1.80)),
    "gpt-5.5": (272_000, (10, 10, 10, 1, 45)),
    "gemini-3.1-pro-preview": (200_000, (4, 4, 4, 0.40, 18)),
}
# a model whose price changes on a day that Google has named: from then on (midnight UTC; Google names no time zone),
# the prices there. A call is priced by when it was made, so that calls of December keep their price in January.
LATER = {
    "gemini-3.8-flash": ("2027-01-01", (1.50, 1.50, 1.50, 0.15, 7.50)),
    "gemini-3.6-flash": ("2027-01-01", (1.50, 1.50, 1.50, 0.15, 7.50)),
    # writing to the cache costs 1.25 times the input on all Gemini 4 models, among which docs/caching counts Gemini
    # Helium
    "gemini-4-carbon": ("2027-01-12", (4, 5, 5, 0.20, 20)),
    "gemini-4-neon": ("2027-01-12", (3, 3.75, 3.75, 0.15, 15)),
    "gemini-helium": ("2027-01-12", (1.50, 1.875, 1.875, 0.075, 7.50)),
    "gemini-4-hydrogen": ("2027-01-12", (1.50, 1.875, 1.875, 0.075, 7.50)),
}
FAST = {"claude-fable-5-2", "claude-opus-5-5", "claude-opus-5"}  # twice the price in fast mode
US = re.compile(r"claude-(fable-5|opus-(5|4-[678])|sonnet-(5|4-6)|haiku-5)")  # 1.1 times the price when kept in the US
WEB_SEARCH = 0.01

SUFFIX = re.compile(r"(-\d{8}|-\d{4}-\d\d-\d\d)?(\[1m\])?$")


def is_long(model, tokens):
    """The SQL that says whether a call is above its model's limit, from the expressions for the model and for its
    tokens."""
    name = f"regexp_replace({model}, '{SUFFIX.pattern}', '')"
    limits = " ".join(f"when '{n}' then {tokens} > {limit}" for n, (limit, _) in LONG_PRICES.items())
    return f"coalesce(case {name} {limits} end, false)"


def is_later(model, ts):
    """The SQL that says whether a call was made after its model's price changed, from the expressions for the model
    and its time."""
    name = f"regexp_replace({model}, '{SUFFIX.pattern}', '')"
    days = " ".join(f"when '{n}' then {ts} >= timestamptz '{day}T00:00:00Z'" for n, (day, _) in LATER.items())
    return f"coalesce(case {name} {days} end, false)"


def cost(model, t, long=False, fast=False, us=False, later=False):
    """Dollars for token counts `t`, or None if the model's price is not known. `later`: made after its price changed
    (LATER)."""
    name = SUFFIX.sub("", model or "", count=1)
    if not any(t[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")):
        return t["web_searches"] * WEB_SEARCH
    p = (
        LONG_PRICES[name][1]
        if long and name in LONG_PRICES
        else LATER[name][1]
        if later and name in LATER
        else PRICES.get(name)
    )
    if not p or (fast and name not in FAST):
        return None
    hour = min(t["cache_write_1h_tokens"], t["cache_write_tokens"])
    usd = (
        t["input_tokens"] * p[0]
        + (t["cache_write_tokens"] - hour) * p[1]
        + hour * p[2]
        + t["cache_read_tokens"] * p[3]
        + t["output_tokens"] * p[4]
    ) / 1e6
    return usd * (2 if fast else 1) * (1.1 if us and US.match(name) else 1) + t["web_searches"] * WEB_SEARCH
