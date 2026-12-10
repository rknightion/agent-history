"""Configuration: database, transcript sources, contexts, owner identities and embeddings.

One TOML file, `$AGENT_HISTORY_CONFIG` or `~/.config/agent-history/config.toml`. Every key is
optional; see config.example.toml. Without a file the indexer reads the three default agent homes:

    claude-local = ~/.claude      codex-local = ~/.codex      pi-local = ~/.pi/agent

A namespace is `<agent>-<profile>`: the agent (claude, codex, pi, opencode or antigravity) picks the parser (the older Claude-shaped files of antigravity and opencode reuse the Claude one), the profile is
a free label. Contexts are named search scopes over namespaces, not access-control boundaries: a
reader can query every row through the `sql` tool. Use separate databases for real separation;
reader roles on shared tables do not isolate rows without row-level security.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_SOURCES = {
    "claude-local": "~/.claude",
    "codex-local": "~/.codex",
    "pi-local": "~/.pi/agent",
}
NAMESPACE = re.compile(r"^(claude|codex|pi|opencode|antigravity)-[a-z0-9][a-z0-9_-]{0,62}$")
DIMENSIONS = 1024  # ah.embedding is halfvec(1024)


# The config keys a ConfigError may name. A worker's failure line and event carry only one of these
# fixed names, never a value, a path or an operator-written key.
CONFIG_KEYS = frozenset(
    {
        "config_file",
        "top_level",
        "dsn_file",
        "reader_dsn_file",
        "sources",
        "cold_sources",
        "contexts",
        "default_context",
        "collector",
        "collector.homes",
        "collector.repo_contexts",
        "collector.workspace_roots",
        "loop_live",
        "loop_live.enabled",
        "loop_live.reasoning",
        "loop_live.jev_url",
        "loop_live.summary_url",
        "loop_live.api_key_env",
        "loop_live.api_key_file",
        "efficiency",
        "efficiency.workflow_transcripts",
        "litellm",
        "litellm.namespaces",
        "litellm.dsn_env",
        "litellm.dsn_file",
        "litellm.lookback_days",
        "embedding",
        "embedding.api_key_file",
        "embedding.dimensions",
        "enrich",
        "enrich.enabled",
        "enrich.api_key_file",
        "enrich.headers",
        "enrich.namespaces",
        "enrich.daily_budget_usd",
        "enrich.concurrency",
        "enrich.min_probability",
        "exporter",
        "exporter.collectors",
        "exporter.refresh_interval",
        "git",
        "identities",
        "metrics_labels",
        "classification",
        "classification.automation_prefixes",
    }
)


class ConfigError(ValueError):
    """A configuration error. `key` is the fixed config key at fault (from CONFIG_KEYS), or None."""

    def __init__(self, message: str, key: str | None = None):
        super().__init__(message)
        self.key = key if key in CONFIG_KEYS else None


def config_path() -> Path:
    explicit = os.environ.get("AGENT_HISTORY_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "agent-history" / "config.toml"


def _secret(value: str | None, file: str | None, env: str | None, key: str) -> str | None:
    """A value given inline, in a file (first line) or in an environment variable.

    An unreadable file names its config key, not the path: the message reaches worker logs."""
    if env and os.environ.get(env):
        return os.environ[env]
    if file:
        try:
            return Path(file).expanduser().read_text().strip().splitlines()[0].strip()
        except OSError, IndexError:
            raise ConfigError(f"{key}: cannot read the file it names", key=key) from None
    return value


@dataclass
class Embedding:
    enabled: bool = False
    base_url: str = "https://api.openai.com/v1"
    model: str = "text-embedding-3-large"
    dimensions: int = DIMENSIONS
    batch: int = 96
    api_key_env: str | None = "OPENAI_API_KEY"
    api_key_file: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    def token(self) -> str:
        return _secret(None, self.api_key_file, self.api_key_env, "embedding.api_key_file") or ""


@dataclass
class Enrich:
    """Session summaries and topic tags (`agent-history enrich`). Off by default: it sends packed
    transcripts to the configured provider. Empty namespaces means every [sources] namespace."""

    enabled: bool = False
    base_url: str = "https://api.openai.com/v1"
    api_key_env: str | None = "OPENAI_API_KEY"
    api_key_file: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    summary_model: str = "gpt-6-luna"
    summary_effort: str = "max"
    decisions_model: str = "gpt-6-luna"
    namespaces: tuple[str, ...] = ()
    daily_budget_usd: float = 2.0
    concurrency: int = 4
    min_probability: float = 0.2

    def token(self) -> str:
        return _secret(None, self.api_key_file, self.api_key_env, "enrich.api_key_file") or ""


ENRICH_KEYS = frozenset(Enrich.__dataclass_fields__)


def _enrich(value: dict[str, Any]) -> Enrich:
    """Strict: unknown keys and wrong types are refused, naming only the fixed key."""
    unknown = set(value) - ENRICH_KEYS
    if unknown:
        raise ConfigError(f"unknown enrich keys: {', '.join(sorted(unknown))}", key="enrich")
    out = Enrich()
    if "enabled" in value:
        if not isinstance(value["enabled"], bool):
            raise ConfigError("enrich.enabled must be true or false", key="enrich.enabled")
        out.enabled = value["enabled"]
    for key in (
        "base_url",
        "api_key_env",
        "api_key_file",
        "summary_model",
        "summary_effort",
        "decisions_model",
    ):
        if key in value:
            if not isinstance(value[key], str) or not value[key].strip():
                raise ConfigError(f"enrich.{key} must be a non-empty string", key="enrich")
            setattr(out, key, value[key])
    headers = value.get("headers", {})
    if not isinstance(headers, dict) or not all(
        isinstance(k, str) and k and isinstance(v, str) for k, v in headers.items()
    ):
        raise ConfigError("enrich.headers must be a table of strings", key="enrich.headers")
    out.headers = dict(headers)
    namespaces = value.get("namespaces", [])
    if not isinstance(namespaces, list) or not all(
        isinstance(n, str) and NAMESPACE.match(n) for n in namespaces
    ):
        raise ConfigError("enrich.namespaces must be a list of namespaces", key="enrich.namespaces")
    out.namespaces = tuple(dict.fromkeys(namespaces))
    budget = value.get("daily_budget_usd", out.daily_budget_usd)
    if type(budget) not in (int, float) or not 0 <= budget < float("inf"):
        raise ConfigError(
            "enrich.daily_budget_usd must be a finite non-negative number",
            key="enrich.daily_budget_usd",
        )
    out.daily_budget_usd = float(budget)
    concurrency = value.get("concurrency", out.concurrency)
    if type(concurrency) is not int or not 1 <= concurrency <= 32:
        raise ConfigError("enrich.concurrency must be 1 to 32", key="enrich.concurrency")
    out.concurrency = concurrency
    floor = value.get("min_probability", out.min_probability)
    if type(floor) not in (int, float) or not 0 <= floor <= 1:
        raise ConfigError("enrich.min_probability must be 0 to 1", key="enrich.min_probability")
    out.min_probability = float(floor)
    return out


@dataclass
class LoopLive:
    """Optional paid enrichment. URLs and authentication are operator configuration only."""

    enabled: bool = False
    jev_url: str | None = None
    summary_url: str | None = None
    api_key_env: str | None = "AGENT_HISTORY_LOOP_LIVE_TOKEN"
    api_key_file: str | None = None
    reasoning: str | None = None  # Set only after the operator's summary evaluation.

    def token(self) -> str:
        return _secret(None, self.api_key_file, self.api_key_env, "loop_live.api_key_file") or ""


@dataclass
class Identities:
    owner_emails: frozenset[str] = frozenset()
    git_owners: frozenset[str] = frozenset()  # "host/owner", e.g. "github.com/example-org"
    git_repos: frozenset[str] = (
        frozenset()
    )  # Exact "host/owner/name" admission, independent of aliases.

    def is_owner(self, email: str) -> bool:
        return email.strip().lower() in self.owner_emails


# Efficiency collector configuration (lane C): independent of catalogue ingestion.
@dataclass
class Efficiency:
    baseline_ts: float = 0.0
    loop_dsn: str | None = None
    first_parse_days: int = 3
    workflow_transcripts: bool = True


# Optional usage source for proxied Claude Code namespaces: a read-only LiteLLM spend-log database.
@dataclass
class LiteLLM:
    """Fill unknown llm_call usage from LiteLLM_SpendLogs by request id. Off without a DSN.

    The DSN is resolved only by `resolve_dsn`, when the usage fill runs: no other command needs it,
    and an unreadable DSN file must leave every other command and the rest of an index pass working.
    """

    dsn: str | None = None
    namespaces: tuple[str, ...] = ()
    lookback_days: int = 3
    batch: int = 500
    dsn_file: str | None = None
    dsn_env: str | None = "AGENT_HISTORY_LITELLM_DSN"

    @property
    def enabled(self) -> bool:
        configured = self.dsn or self.dsn_file or (self.dsn_env and os.environ.get(self.dsn_env))
        return bool(configured) and bool(self.namespaces)

    def resolve_dsn(self) -> str:
        """The spend-log DSN: the environment variable, else the file's first line, else the inline value."""
        dsn = _secret(self.dsn, self.dsn_file, self.dsn_env, "litellm.dsn_file")
        if not dsn:
            raise ConfigError("litellm: no dsn", key="litellm")
        return dsn


# Metric collection settings, run by the periodic indexer. The table keeps its historical name
# `[exporter]`. All roots are optional; no private paths are defaults.
@dataclass
class Exporter:
    refresh_interval: float = 15.0
    state_dir: Path = field(default_factory=lambda: Path.home() / ".local/state/agent-history")
    collectors: tuple[str, ...] = ("archive", "catalogue", "runs", "efficiency", "self")
    hot: Path | None = None
    cold: Path | None = None
    incoming: Path | None = None
    conflicts: Path | None = None


@dataclass(frozen=True)
class MetricsLabels:
    """Explicit trust for verbatim labels. Malformed input grants no trust."""

    machines: frozenset[str] = frozenset()
    models: frozenset[str] = frozenset()


def _metrics_labels(value: Any) -> MetricsLabels:
    if not isinstance(value, dict) or set(value) - {"machines", "models"}:
        return MetricsLabels()
    for key, items in value.items():
        if not isinstance(items, list) or not all(
            isinstance(item, str)
            and item
            and len(item) <= 128
            and not any(ord(char) < 32 or ord(char) == 127 for char in item)
            and (key != "machines" or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", item))
            for item in items
        ):
            return MetricsLabels()
    return MetricsLabels(frozenset(value.get("machines", [])), frozenset(value.get("models", [])))


@dataclass(frozen=True)
class Classification:
    """Prompt classification settings. automation_prefixes: a prompt whose text starts with one of
    these (after leading whitespace) has prompt_origin 'automation'."""

    automation_prefixes: tuple[str, ...] = ()


def _classification(value: Any) -> Classification:
    if value is None:
        return Classification()
    if not isinstance(value, dict) or set(value) - {"automation_prefixes"}:
        raise ConfigError("[classification] accepts only automation_prefixes", key="classification")
    prefixes = value.get("automation_prefixes", [])
    if not isinstance(prefixes, list) or not all(
        isinstance(p, str) and p.strip() for p in prefixes
    ):
        raise ConfigError(
            "classification.automation_prefixes must be a list of non-empty strings",
            key="classification.automation_prefixes",
        )
    return Classification(tuple(prefixes))


@dataclass
class CollectorConfig:
    machine: str | None = None
    homes: dict[str, str] = field(default_factory=dict)
    repo_contexts: dict[str, str] = field(default_factory=dict)
    workspace_roots: list[Path] = field(default_factory=list)
    lock_file: Path = field(
        default_factory=lambda: Path.home() / ".local/state/agent-history/collect.lock"
    )


@dataclass
class Config:
    dsn: str | None = None
    reader_dsn: str | None = None
    sources: dict[str, Path] = field(default_factory=dict)
    cold_sources: dict[str, Path] = field(default_factory=dict)
    contexts: dict[str, list[str]] = field(default_factory=dict)
    default_context: str = "default"
    identities: Identities = field(default_factory=Identities)
    git_repos: list[Path] = field(default_factory=list)
    git_days: int = 180
    git_extra_branches: dict[str, tuple[str, ...]] = field(default_factory=dict)
    git_repo_aliases: dict[str, str] = field(default_factory=dict)
    collector: CollectorConfig = field(default_factory=CollectorConfig)
    embedding: Embedding = field(default_factory=Embedding)
    enrich: Enrich = field(default_factory=Enrich)
    loop_live: LoopLive = field(default_factory=LoopLive)
    efficiency: Efficiency = field(default_factory=Efficiency)
    litellm: LiteLLM = field(default_factory=LiteLLM)
    exporter: Exporter = field(default_factory=Exporter)
    metrics_labels: MetricsLabels = field(default_factory=MetricsLabels)
    classification: Classification = field(default_factory=Classification)
    path: Path | None = None

    def namespaces(self, context: str | None = None) -> list[str]:
        name = context or self.default_context
        if name not in self.contexts:
            raise ConfigError(
                f"unknown context {name!r} (known: {', '.join(sorted(self.contexts))})",
                key="contexts",
            )
        return list(self.contexts[name])


def _table(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{key}] must be a table", key=key)
    return value


def _repo_name(value: Any, *, hosted: bool, key: str) -> str:
    """Validate explicit slugs, never URLs or owner-wide selectors."""
    if not isinstance(value, str):
        raise ConfigError("repository names must be strings", key=key)
    value = value.strip().lower().rstrip("/")
    pattern = r"[a-z0-9][a-z0-9.-]*/" if hosted else ""
    if not re.fullmatch(pattern + r"[a-z0-9._-]+/[a-z0-9._-]+", value) or any(
        part in (".", "..") for part in value.split("/")
    ):
        raise ConfigError("repository names must be exact slugs", key=key)
    return value


def _read_branches(value: Any) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, dict):
        raise ConfigError("git.extra_branches must be a table", key="git")
    out = {}
    for slug, branches in value.items():
        slug = _repo_name(slug, hosted=True, key="git")
        if not isinstance(branches, list) or not all(
            isinstance(b, str)
            and b
            and not b.startswith(("-", "/"))
            and not b.endswith(("/", "."))
            and not any(c in b for c in ("..", "@{", "//"))
            and not re.search(r"[\x00-\x20\x7f~^:?*\[\\\\]", b)
            and all(not p.startswith(".") and not p.endswith(".lock") for p in b.split("/"))
            for b in branches
        ):
            raise ConfigError("git.extra_branches requires lists of valid branch names", key="git")
        if slug in out:
            raise ConfigError("duplicate git.extra_branches repository", key="git")
        out[slug] = tuple(dict.fromkeys(branches))
    return out


def _repo_aliases(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ConfigError("git.repo_aliases must be a table", key="git")
    aliases = {}
    for old, new in value.items():
        old = _repo_name(old, hosted=False, key="git")
        new = _repo_name(new, hosted=False, key="git")
        if old in aliases or old == new:
            raise ConfigError("duplicate or self-referencing git.repo_aliases", key="git")
        aliases[old] = new
    # Store a flat map. A transfer chain must explicitly name its final identity for every alias.
    if set(aliases) & set(aliases.values()):
        raise ConfigError("git.repo_aliases cannot contain chains or cycles", key="git")
    return aliases


def parse_config(data: dict[str, Any], path: Path | None = None) -> Config:
    known = {
        "dsn",
        "dsn_file",
        "reader_dsn",
        "reader_dsn_file",
        "sources",
        "cold_sources",
        "contexts",
        "default_context",
        "identities",
        "git",
        "collector",
        "embedding",
        "enrich",
        "loop_live",
        "efficiency",  # lane C
        "litellm",
        "exporter",
        "metrics_labels",
        "classification",
    }
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown top-level keys: {', '.join(sorted(unknown))}", key="top_level")
    sources_raw = _table(data, "sources") if "sources" in data else dict(DEFAULT_SOURCES)
    sources: dict[str, Path] = {}
    for namespace, directory in sources_raw.items():
        if not NAMESPACE.match(namespace):
            raise ConfigError(
                "sources namespace key must look like claude-<name>, codex-<name>, pi-<name>, opencode-<name> or antigravity-<name>",
                key="sources",
            )
        if not isinstance(directory, str):
            raise ConfigError(f"source {namespace}: directory must be a string", key="sources")
        # The configured home itself may be a symlink (resolved here); symlinked transcript files
        # inside it are still skipped by the loader.
        sources[namespace] = Path(directory).expanduser().resolve()
    cold_sources: dict[str, Path] = {}
    for namespace, directory in _table(data, "cold_sources").items():
        if namespace not in sources or not isinstance(directory, str) or not directory:
            raise ConfigError(
                "cold_sources must map configured source namespaces to directory strings",
                key="cold_sources",
            )
        cold_sources[namespace] = Path(directory).expanduser().resolve()
    contexts_raw = _table(data, "contexts")
    contexts: dict[str, list[str]] = {}
    for name, namespaces in contexts_raw.items():
        if not isinstance(namespaces, list) or not all(
            isinstance(n, str) and NAMESPACE.match(n) for n in namespaces
        ):
            raise ConfigError(f"context {name!r} must be a list of namespaces", key="contexts")
        contexts[name] = list(namespaces)
    if not contexts:
        contexts = {"default": sorted(sources)}
    default_context = data.get("default_context") or (
        "default" if "default" in contexts else min(contexts)
    )
    if default_context not in contexts:
        raise ConfigError(
            f"default_context {default_context!r} is not a context", key="default_context"
        )
    ident = _table(data, "identities")
    identities = Identities(
        owner_emails=frozenset(e.strip().lower() for e in ident.get("owner_emails", [])),
        git_owners=frozenset(o.strip().lower().rstrip("/") for o in ident.get("git_owners", [])),
        git_repos=frozenset(
            _repo_name(r, hosted=True, key="identities") for r in ident.get("git_repos", [])
        ),
    )
    git = _table(data, "git")
    col = _table(data, "collector")
    allowed_collector = {
        "machine",
        "homes",
        "repo_contexts",
        "workspace_roots",
        "lock_file",
    }
    if set(col) - allowed_collector:
        raise ConfigError(
            f"unknown collector keys: {', '.join(sorted(set(col) - allowed_collector))}",
            key="collector",
        )
    homes = col.get("homes", {})
    repo_contexts = col.get("repo_contexts", {})
    workspace_roots_raw = col.get("workspace_roots", [])
    if not isinstance(homes, dict) or not all(
        isinstance(p, str) and isinstance(n, str) and NAMESPACE.match(n) for p, n in homes.items()
    ):
        raise ConfigError(
            "collector.homes must map home paths to namespaces", key="collector.homes"
        )
    if not isinstance(repo_contexts, dict) or not all(
        isinstance(p, str) and isinstance(n, str) for p, n in repo_contexts.items()
    ):
        raise ConfigError(
            "collector.repo_contexts must map repo slugs to contexts", key="collector.repo_contexts"
        )
    if not isinstance(workspace_roots_raw, list) or not all(
        isinstance(p, str) and p.strip() for p in workspace_roots_raw
    ):
        raise ConfigError(
            "collector.workspace_roots must be a list of directory paths",
            key="collector.workspace_roots",
        )
    collector = CollectorConfig(
        machine=col.get("machine"),
        homes=homes,
        repo_contexts={p.lower(): n for p, n in repo_contexts.items()},
        workspace_roots=[Path(p).expanduser() for p in workspace_roots_raw],
        lock_file=Path(
            col.get("lock_file", Path.home() / ".local/state/agent-history/collect.lock")
        ).expanduser(),
    )
    live = _table(data, "loop_live")
    live_keys = {"enabled", "jev_url", "summary_url", "api_key_env", "api_key_file", "reasoning"}
    if set(live) - live_keys:
        raise ConfigError(
            f"unknown loop_live keys: {', '.join(sorted(set(live) - live_keys))}", key="loop_live"
        )
    loop_live = LoopLive(**live)
    if not isinstance(loop_live.enabled, bool):
        raise ConfigError("loop_live.enabled must be true or false", key="loop_live.enabled")
    if loop_live.reasoning not in (None, "off", "low", "high", "max"):
        raise ConfigError(
            "loop_live.reasoning must be off, low, high or max", key="loop_live.reasoning"
        )
    for key in ("jev_url", "summary_url", "api_key_env", "api_key_file"):
        value = getattr(loop_live, key)
        if value is not None and (not isinstance(value, str) or not value):
            raise ConfigError(f"loop_live.{key} must be a non-empty string", key=f"loop_live.{key}")
    if loop_live.enabled:
        from urllib.parse import urlsplit

        for key in ("jev_url", "summary_url"):
            url = urlsplit(getattr(loop_live, key) or "")
            if (
                url.scheme != "https"
                or not url.netloc
                or url.username
                or url.password
                or url.query
                or url.fragment
            ):
                raise ConfigError(
                    f"loop_live.{key} requires an explicit HTTPS Gateway route",
                    key=f"loop_live.{key}",
                )
        if loop_live.reasoning is None:
            raise ConfigError(
                "loop_live.reasoning must be selected by the summary evaluation before enabling",
                key="loop_live.reasoning",
            )
    emb = _table(data, "embedding")
    # Efficiency collector configuration (lane C).
    eff = _table(data, "efficiency")
    unexpected = set(eff) - {"baseline_ts", "loop_dsn", "first_parse_days", "workflow_transcripts"}
    if unexpected:
        raise ConfigError(
            f"unknown efficiency keys: {', '.join(sorted(unexpected))}", key="efficiency"
        )
    efficiency = Efficiency(
        baseline_ts=float(eff.get("baseline_ts", 0.0)),
        loop_dsn=eff.get("loop_dsn"),
        first_parse_days=int(eff.get("first_parse_days", 3)),
        workflow_transcripts=eff.get("workflow_transcripts", True),
    )
    if not isinstance(efficiency.workflow_transcripts, bool):
        raise ConfigError(
            "efficiency workflow_transcripts must be true or false",
            key="efficiency.workflow_transcripts",
        )
    if efficiency.first_parse_days < 0 or efficiency.baseline_ts < 0:
        raise ConfigError(
            "efficiency baseline and first_parse_days must be non-negative", key="efficiency"
        )
    lite = _table(data, "litellm")
    unexpected = set(lite) - {"dsn", "dsn_file", "dsn_env", "namespaces", "lookback_days", "batch"}
    if unexpected:
        raise ConfigError(f"unknown litellm keys: {', '.join(sorted(unexpected))}", key="litellm")
    lite_namespaces = lite.get("namespaces", [])
    if not isinstance(lite_namespaces, list) or not all(
        isinstance(n, str) and NAMESPACE.match(n) and n.startswith("claude-")
        for n in lite_namespaces
    ):
        raise ConfigError(
            "litellm.namespaces must be a list of claude-<name> namespaces",
            key="litellm.namespaces",
        )
    dsn_env = lite.get("dsn_env", "AGENT_HISTORY_LITELLM_DSN")
    if not isinstance(dsn_env, str) or not dsn_env:
        raise ConfigError("litellm.dsn_env must be a non-empty string", key="litellm.dsn_env")
    lookback, batch = lite.get("lookback_days", 3), lite.get("batch", 500)
    if (
        type(lookback) is not int
        or not 1 <= lookback <= 366
        or type(batch) is not int
        or not 1 <= batch <= 10000
    ):
        raise ConfigError(
            "litellm.lookback_days must be 1 to 366 and litellm.batch 1 to 10000",
            key="litellm.lookback_days",
        )
    dsn_file = lite.get("dsn_file")
    if dsn_file is not None and (not isinstance(dsn_file, str) or not dsn_file):
        raise ConfigError("litellm.dsn_file must be a non-empty string", key="litellm.dsn_file")
    litellm = LiteLLM(
        dsn=lite.get("dsn"),
        dsn_file=dsn_file,
        dsn_env=dsn_env,
        namespaces=tuple(lite_namespaces),
        lookback_days=lookback,
        batch=batch,
    )
    embedding = Embedding(
        enabled=bool(emb.get("enabled", False)),
        base_url=str(emb.get("base_url", Embedding.base_url)),
        model=str(emb.get("model", Embedding.model)),
        dimensions=int(emb.get("dimensions", DIMENSIONS)),
        batch=int(emb.get("batch", 96)),
        api_key_env=emb.get("api_key_env", "OPENAI_API_KEY"),
        api_key_file=emb.get("api_key_file"),
        headers={str(k): str(v) for k, v in (emb.get("headers") or {}).items()},
    )
    # Metric collection: reject misspellings and unsafe collector selectors. `listen` is accepted and
    # ignored so a config written for the retired HTTP exporter still loads.
    exp = _table(data, "exporter")
    allowed = {
        "listen",
        "refresh_interval",
        "state_dir",
        "collectors",
        "hot",
        "cold",
        "incoming",
        "conflicts",
    }
    if set(exp) - allowed:
        raise ConfigError(
            f"unknown [exporter] keys: {', '.join(sorted(set(exp) - allowed))}", key="exporter"
        )
    selected = exp.get("collectors", ["archive", "catalogue", "runs", "efficiency", "self"])
    if (
        not isinstance(selected, list)
        or len(set(selected)) != len(selected)
        or not set(selected) <= {"archive", "catalogue", "runs", "self", "efficiency"}
    ):
        raise ConfigError(
            "exporter.collectors must be unique names: archive, catalogue, runs, self, efficiency",
            key="exporter.collectors",
        )
    import math

    try:
        interval = float(exp.get("refresh_interval", 15))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(
            "exporter.refresh_interval must be finite and positive", key="exporter.refresh_interval"
        ) from exc
    if not math.isfinite(interval) or interval <= 0:
        raise ConfigError(
            "exporter.refresh_interval must be finite and positive", key="exporter.refresh_interval"
        )
    exporter = Exporter(
        refresh_interval=interval,
        state_dir=Path(
            exp.get("state_dir", Path.home() / ".local/state/agent-history")
        ).expanduser(),
        collectors=tuple(selected),
        **{
            key: Path(exp[key]).expanduser() if exp.get(key) else None
            for key in ("hot", "cold", "incoming", "conflicts")
        },
    )
    if embedding.dimensions != DIMENSIONS:
        raise ConfigError(
            f"embedding.dimensions must be {DIMENSIONS} (the ah.embedding column type)",
            key="embedding.dimensions",
        )
    return Config(
        dsn=_secret(data.get("dsn"), data.get("dsn_file"), None, "dsn_file"),
        reader_dsn=_secret(
            data.get("reader_dsn"), data.get("reader_dsn_file"), None, "reader_dsn_file"
        ),
        sources=sources,
        cold_sources=cold_sources,
        contexts=contexts,
        default_context=default_context,
        identities=identities,
        git_repos=[Path(p).expanduser() for p in git.get("repos", [])],
        git_days=int(git.get("days", 180)),
        git_extra_branches=_read_branches(git.get("extra_branches", {})),
        git_repo_aliases=_repo_aliases(git.get("repo_aliases", {})),
        collector=collector,
        embedding=embedding,
        enrich=_enrich(_table(data, "enrich")),
        loop_live=loop_live,
        efficiency=efficiency,
        litellm=litellm,
        exporter=exporter,
        metrics_labels=_metrics_labels(data.get("metrics_labels")),
        classification=_classification(data.get("classification")),
        path=path,
    )


def load_config(path: Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        return parse_config({}, None)
    with path.open("rb") as handle:
        try:
            data = tomllib.load(handle)
        except tomllib.TOMLDecodeError:
            raise ConfigError("the config file is not valid TOML", key="config_file") from None
    return parse_config(data, path)
