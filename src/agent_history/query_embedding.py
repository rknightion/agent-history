"""Query embedding providers shared by the CLI and MCP readers."""

from __future__ import annotations

import json
import math
import os
import re
import urllib.request
from contextlib import suppress
from pathlib import Path

from .config import DIMENSIONS, Embedding

# Frozen instruction string for the workers_ai adapter: must match agent_history/embed.py's
# QUERY_INSTRUCTION exactly (same model family, so the same instruction prefix).
QUERY_INSTRUCTION = (
    "Given a question about past AI coding-agent work, retrieve transcript passages that answer it"
)

IDENTIFIER_LIKE = re.compile(r"[_./]|::|--|[a-z][A-Z]|[A-Za-z][0-9]|[0-9][A-Za-z]")


def default_vector_weight(query: str) -> float:
    """0.35 for short or identifier-shaped queries, 0.7 otherwise (bake-off result)."""
    if len(query.split()) <= 3 or IDENTIFIER_LIKE.search(query):
        return 0.35
    return 0.7


def _load_embed_env() -> dict[str, str] | None:
    """Read the explicitly configured environment file, or return None if unavailable."""
    configured = os.environ.get("AGENT_HISTORY_EMBED_ENV")
    if not configured:
        return None
    path = Path(configured)
    if not path.is_file():
        return None
    env: dict[str, str] = {}
    try:
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip().strip("'\"")
    except OSError, UnicodeDecodeError:
        return None
    return env


def _vector_literal(vec: list[float], dimensions: int) -> str | None:
    if len(vec) != dimensions:
        return None
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    if not math.isfinite(norm):
        return None
    return "[" + ",".join(f"{x / norm:.6g}" for x in vec) + "]"


def _embed_post(url: str, body: dict, headers: dict, timeout: float) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def query_vector(
    text: str, timeout: float = 3.0, *, embedding: Embedding | None = None
) -> str | None:
    """Use an enabled configured provider, otherwise the explicit environment file.

    The CLI can pass no configured provider when the environment file takes precedence.
    A provider failure falls back to BM25, not to a different provider.
    """
    clipped = text[:12000]
    if embedding is None or not embedding.enabled:
        return _legacy_vector(clipped, timeout)
    with suppress(Exception):
        body = {"model": embedding.model, "input": [clipped], "dimensions": embedding.dimensions}
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "agent-history-mcp/1",
            **embedding.headers,
        }
        token = embedding.token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        out = _embed_post(embedding.base_url.rstrip("/") + "/embeddings", body, headers, timeout)
        return _vector_literal(out["data"][0]["embedding"], embedding.dimensions)
    return None


def _legacy_vector(text: str, timeout: float) -> str | None:
    """Legacy reader provider adapters. Configuration is entirely environment-file driven.

    EMBED_BASE_URL is the provider-specific base URL for the gateway's OpenAI or Cohere route.
    The Workers AI adapter uses the official API and optional CF_AIG_GATEWAY_ID.
    Missing configuration and provider errors fall back to BM25, as before.
    """
    env = _load_embed_env()
    if not env:
        return None
    # The optional legacy adapter must not take out keyword search on any provider failure.
    with suppress(Exception):
        provider = env.get("EMBED_PROVIDER", "openai")
        model = env["EMBED_MODEL"]
        token = env["CF_AIG_TOKEN"]
        # A User-Agent is required: Cloudflare's bot filter answers Python-urllib with 403 / error 1010.
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "agent-history-cli/1",
            "cf-aig-collect-log-payload": "false",
            "cf-aig-skip-cache": "true",
        }
        # EMBED_BYOK_ALIAS picks a non-default stored provider key in the gateway (cf-aig-byok-alias).
        alias = (
            {"cf-aig-byok-alias": env["EMBED_BYOK_ALIAS"]} if env.get("EMBED_BYOK_ALIAS") else {}
        )
        if provider == "openai":
            # No Authorization header: the gateway uses the stored provider key (BYOK).
            out = _embed_post(
                env["EMBED_BASE_URL"].rstrip("/") + "/embeddings",
                {"model": model, "input": [text], "dimensions": DIMENSIONS},
                headers | {"cf-aig-authorization": f"Bearer {token}"} | alias,
                timeout,
            )
            vec = out["data"][0]["embedding"]
        elif provider == "cohere":
            out = _embed_post(
                env["EMBED_BASE_URL"].rstrip("/") + "/embed",
                {
                    "model": model,
                    "texts": [text],
                    "input_type": "search_query",
                    "embedding_types": ["float"],
                    "output_dimension": DIMENSIONS,
                },
                headers | {"cf-aig-authorization": f"Bearer {token}"} | alias,
                timeout,
            )
            vec = out["embeddings"]["float"][0]
        elif provider == "workers_ai":
            account = env.get("CF_ACCOUNT_ID", "")
            out = _embed_post(
                f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{model}",
                {"queries": text, "instruction": QUERY_INSTRUCTION},
                headers
                | {
                    "Authorization": f"Bearer {token}",
                    "cf-aig-gateway-id": env.get("CF_AIG_GATEWAY_ID", "default"),
                },
                timeout,
            )
            result = out.get("result") or {}
            vectors = result.get("data")
            if vectors is None:
                return None
            vec = vectors[0]
        else:
            return None
        return _vector_literal([float(x) for x in vec][:DIMENSIONS], DIMENSIONS)
    return None
