"""Explicit harness context windows; unknown identifiers have no default."""

import re

# Owner policy 2026-09-30: Opus, Sonnet and Fable use 1M; Haiku 4.5 uses 200K. Haiku 5.5 is 1M (model overview, 2026-11-30).
# Bare public identifiers (including date suffixes) do not need a [1m] marker.
CLAUDE_CONTEXT_WINDOWS: dict[str, int] = {
    "opus": 1000000,
    "sonnet": 1000000,
    "fable": 1000000,
    "haiku-5-5": 1000000,
    "haiku-4-5": 200000,
}


def claude_context_window(model: object) -> int | None:
    """Resolve only owner-approved public model families, never a fallback."""
    if not isinstance(model, str):
        return None
    identifier = model.removesuffix("[1m]")
    match = re.fullmatch(r"claude-(opus|sonnet|fable)-[a-z0-9]+(?:-[a-z0-9]+)*", identifier)
    if match:
        return CLAUDE_CONTEXT_WINDOWS[match[1]]
    match = re.fullmatch(r"claude-(haiku-(?:4|5)-5)(?:-[a-z0-9]+)*", identifier)
    if match:
        return CLAUDE_CONTEXT_WINDOWS[match[1]]
    return None


PI_CONTEXT_WINDOWS: dict[str, int] = {
    # pi overlay models.json: providers.openai.models[id=gpt-6.1-sol].contextWindow.
    "gpt-6.1-sol": 700000,
    # pi overlay models.json: providers.openai.modelOverrides.gpt-6-luna.contextWindow.
    "gpt-6-luna": 700000,
    # pi overlay models.json: providers.openai.modelOverrides.gpt-6-astra.contextWindow.
    "gpt-6-astra": 700000,
    # pi overlay models.json: providers.openai.modelOverrides.gpt-6.2-sol.contextWindow.
    "gpt-6.2-sol": 600000,
    # No overlay override: pi's own catalogue value for the openai provider.
    "gpt-6.1-terra": 272000,
    "gpt-6.2-astra": 272000,
    "gpt-6.3-astra": 272000,
}
