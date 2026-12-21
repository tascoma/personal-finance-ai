"""The models a sweep tries, and what each costs.

Refreshed by hand. Models: Anthropic's and OpenAI's from the gateway's model lists, Google's
(`google-cloud`, as in webapp) from the genai-prices data, since the gateway's Google route
doesn't list models. Prices: Anthropic's from its docs, OpenAI's and Google's from genai-prices.
USD per million tokens, at the base rate (no caching, no long-context tier).

Every provider here sees scrubbed and masked statement rows. Only providers the user has
approved are allowed: adding one to `APPROVED_PROVIDERS` is a deliberate edit, never a
side effect of adding a model.
"""

from dataclasses import dataclass
from decimal import Decimal

# Approved 2026-12-21.
APPROVED_PROVIDERS = frozenset({"anthropic", "openai", "google-cloud"})


@dataclass(frozen=True)
class Candidate:
    name: str  # gateway/<provider>:<model>
    input_per_m: Decimal
    output_per_m: Decimal

    @property
    def provider(self) -> str:
        return self.name.removeprefix("gateway/").split(":", 1)[0]


def _c(name: str, input_per_m: str, output_per_m: str) -> Candidate:
    return Candidate(f"gateway/{name}", Decimal(input_per_m), Decimal(output_per_m))


# 2026-12-21. Each provider's current text models, cheapest first. Older generations a newer
# one beats on price are left out, as are pro, codex, image, audio and domain variants. The
# top tiers (Opus, Fable, Sonnet, GPT-6.2 Sol, GPT-6.3 Astra, Gemini 4 Hydrogen, Neon, Argon,
# Carbon, Gemini 3.8 Flash) are left out by choice: too costly for a monthly classifier.
CATALOG: tuple[Candidate, ...] = (
    _c("anthropic:claude-haiku-5-5", "0.10", "0.50"),
    _c("openai:gpt-6-luna", "0.20", "0.50"),
    _c("openai:gpt-5.4-mini", "0.75", "4.50"),
    _c("openai:gpt-6.1-terra", "2.00", "5.00"),
    _c("google-cloud:gemini-3.1-flash-lite", "0.25", "1.50"),
    _c("google-cloud:gemini-3.5-flash-lite", "0.30", "2.50"),
)

_BY_NAME = {c.name: c for c in CATALOG}


def check_approved(names: list[str]) -> None:
    """Refuse a model from a provider the user hasn't approved, before anything is sent."""
    for name in names:
        provider = name.removeprefix("gateway/").split(":", 1)[0]
        if provider not in APPROVED_PROVIDERS:
            raise SystemExit(
                f"{name}: {provider} isn't an approved provider ({', '.join(sorted(APPROVED_PROVIDERS))})."
            )


def cost(name: str, input_tokens: int, output_tokens: int) -> Decimal | None:
    """What the tokens cost at the catalog's price, or None for a model not in it."""
    c = _BY_NAME.get(name)
    if c is None:
        return None
    return (c.input_per_m * input_tokens + c.output_per_m * output_tokens) / 1_000_000


assert all(c.provider in APPROVED_PROVIDERS for c in CATALOG), "a catalog model's provider isn't approved"
