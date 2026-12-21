"""Enricher: summaries and topic tags for settled root sessions, written by the catalogue itself.

Off unless configured ([enrich] in the config file, see config.example.toml).

- Candidates are settled (ah.v_session_state), non-stub root sessions in the [enrich] namespaces,
  newest first. Two steps, each with its own staleness and retry state:
  - summary: no row, a journal row, or a row whose content fingerprint or prompt version differs;
  - tags: no successful ledger row (ah.enrich_call) at the session's content fingerprint and the
    active vocabulary version. No active topics means no tagging at all.
- A session with no human prompt, or under MIN_PACKED_BYTES of packed text, gets a deterministic
  summary row (model 'none') and a no-call tags ledger row; nothing is sent.
- The packed transcript has the embedder's secret-shaped spans replaced with [REDACTED] before it
  leaves the process. Nothing else is scrubbed.
- Summary: one streamed Responses call with a strict JSON schema; Tags: OpenAI Decisions, one
  predicate per active topic, answers at or above min_probability stored in ah.session_topic.
- Every attempt writes an ah.enrich_call ledger row with its cost (ah.priced_usd at today's list
  price). Today's (UTC) ledger total stops the pass at [enrich] daily_budget_usd.
- A failing step backs off 5, 30 and 120 minutes, then daily; after MAX_ATTEMPTS only a changed
  content fingerprint retries it.
- Own singleton lock; skips while a refresh holds the catalogue or a rebuild marker exists (any age).
"""

from __future__ import annotations

import contextvars
import hashlib
import http.client
import importlib
import json
import math
import time
import urllib.error
import urllib.request
from collections.abc import Generator, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import Any, cast

import psycopg

from . import embed_telemetry, telemetry, vocab
from .drain import stop_requested
from .embed import FAILURE_REASONS, ProviderError, failure_reason, redact, scrub_spans
from .enrich_prompt import SUMMARY_V1
from .load import ADVISORY_LOCK

ENRICH_LOCK = ADVISORY_LOCK + 3
PROMPT_VERSION = "summary-v1"
PROMPT = SUMMARY_V1
USER_AGENT = "agent-history-enrich/1"
# Sent on every request; [enrich] headers can override them. Harmless on a direct provider route.
DEFAULT_HEADERS = {"cf-aig-collect-log-payload": "false", "cf-aig-skip-cache": "true"}
STATUSES = ("completed", "partial", "blocked", "abandoned", "exploratory", "unclear")
MIN_PACKED_BYTES = 500
PACK_CAP = 192 * 1024
MAX_QUESTIONS = 400
MAX_OUTPUT_TOKENS = 64000
MAX_ATTEMPTS = 5
DEFAULT_LIMIT = 200
# The embedder's fixed failure reasons plus the two a model response adds.
REASONS = FAILURE_REASONS | {"incomplete", "refused"}
# No session is at fault: stop the pass and record nothing against the sessions in flight.
SYSTEMIC = frozenset({"auth", "billing_quota", "route"})
# Likely an outage: record the attempt (so the queue moves on) and stop the pass.
TRANSIENT = frozenset({"rate_limit", "provider_error", "network"})
PREDICATE = "This coding-agent session substantively involves: "


# --- packing ----------------------------------------------------------------------------------

PACK_SQL = """
SELECT ts, seq, 'm', message_class, text, NULL::boolean, NULL::text FROM ah.message
WHERE session_id = %(sid)s AND message_class IN ('human_prompt', 'queued_prompt', 'assistant_text',
                                                 'compaction_summary', 'interrupt_marker')
UNION ALL
SELECT c.started_at, c.seq, 't', c.tool_name, COALESCE(c.error_excerpt, ''), c.is_error, i.output_text
FROM ah.tool_call c
-- The owner's answer to a question tool is its stored result.
LEFT JOIN ah.tool_io i ON c.tool_name IN ('AskUserQuestion', 'request_user_input')
                      AND i.agent = c.agent AND i.io_uid = c.call_uid
WHERE c.session_id = %(sid)s
ORDER BY 1 NULLS LAST, 2 NULLS LAST
"""


def scrub(text: str) -> str:
    """The embedder's secret-span redaction."""
    return redact(text, scrub_spans(text)) if text else text


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + " [...]"


@dataclass
class Packed:
    text: str  # the whole user message: transcript and metadata
    body_bytes: int  # bytes of the transcript lines alone
    human_prompts: int
    first_prompt: str | None

    @property
    def tiny(self) -> bool:
        return self.human_prompts == 0 or self.body_bytes < MIN_PACKED_BYTES


def pack(rows: Iterable[tuple], namespace: str, cwd: str | None) -> Packed:
    """The evaluated packer. rows: (ts, seq, kind 'm' or 't', class or tool name, text, is_error,
    answer), in order. Each text is scrubbed before it is clipped, so a cut never exposes part of
    a secret; the head-and-tail cap then applies to already-scrubbed text."""
    lines: list[str] = []
    routine = omitted = humans = 0
    first: str | None = None
    for _ts, _seq, kind, name, text, is_error, answer in rows:
        text = scrub(text or "")
        if kind == "m":
            if name in ("human_prompt", "queued_prompt"):
                lines.append("human: " + clip(text, 4096))
                if name == "human_prompt":
                    humans += 1
                    if first is None and text.strip():
                        first = text
            elif name == "assistant_text":
                lines.append("assistant: " + clip(text, 6000))
            elif name == "compaction_summary":
                lines.append("compaction: " + clip(text, 2048))
            elif name == "interrupt_marker":
                lines.append("interrupt:")
        elif is_error:
            lines.append(f"tool {name}: error {clip(text, 400)}")
        elif name in ("AskUserQuestion", "request_user_input") and answer:
            lines.append(f"tool {name}: answer: {clip(scrub(answer), 500)}")
        elif routine < 2048:
            lines.append(f"tool {name}")
            routine += len(name) + 6
        else:
            omitted += 1
    if omitted:
        lines.append(f"[{omitted} routine tool calls omitted]")
    body = "\n".join(lines)
    raw = body.encode()
    if len(raw) > PACK_CAP:
        body = (
            raw[: PACK_CAP // 2].decode(errors="ignore")
            + "\n[... trimmed ...]\n"
            + raw[-PACK_CAP // 2 :].decode(errors="ignore")
        )
    meta = f"namespace: {namespace}\nworking directory: {scrub(cwd or '')}\n"
    text = f"<transcript>\n{body}\n</transcript>\n<metadata>\n{meta}</metadata>\n"
    return Packed(text, len(raw), humans, first)


def fallback_title(packed: Packed) -> str:
    """The deterministic title: the first line of the first human prompt, or '(no content)'."""
    for line in (packed.first_prompt or "").splitlines():
        if line.strip():
            return clip(line.strip(), 80)
    return "(no content)"


# --- the summary contract ---------------------------------------------------------------------


def summary_schema(work_kinds: list[str]) -> dict:
    strings = {"type": "array", "items": {"type": "string"}}
    properties: dict[str, Any] = {
        "title": {"type": "string"},
        "objective": {"type": "string"},
        "narrative": {"type": "string"},
        "outcomes": strings,
        "unfinished": strings,
        "status": {"type": "string", "enum": list(STATUSES)},
        "project": {"type": "string"},
    }
    if work_kinds:
        properties["work_kind"] = {"type": "string", "enum": list(work_kinds)}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


def instructions(work_kinds: list[tuple[str, str]]) -> str:
    if not work_kinds:
        return PROMPT
    listed = "\n".join(f"{slug}: {description}" for slug, description in work_kinds)
    return f"{PROMPT}\n<work_kinds>\n{listed}\n</work_kinds>\n"


def valid_summary(value: Any, work_kinds: list[str]) -> bool:
    """The strict schema, checked again here: output that does not match is a failed step."""
    if not isinstance(value, dict) or set(value) != set(summary_schema(work_kinds)["required"]):
        return False
    if not all(isinstance(value[k], str) for k in ("title", "objective", "narrative", "project")):
        return False
    if not all(
        isinstance(value[k], list) and all(isinstance(i, str) for i in value[k])
        for k in ("outcomes", "unfinished")
    ):
        return False
    if value["status"] not in STATUSES or not value["title"].strip():
        return False
    return not work_kinds or value["work_kind"] in work_kinds


# --- provider ---------------------------------------------------------------------------------


@dataclass
class Outcome:
    """One model step's result: a value, or a failure reason; usage whenever the provider stated it."""

    value: Any = None
    reason: str | None = None
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0

    def usage(self, usage: Any) -> None:
        if not isinstance(usage, dict):
            return

        def count(source: Any, key: str) -> int:
            value = source.get(key) if isinstance(source, dict) else None
            return value if type(value) is int and value >= 0 else 0

        self.input_tokens += count(usage, "input_tokens")
        self.cached_tokens += count(usage.get("input_tokens_details"), "cached_tokens")
        self.output_tokens += count(usage, "output_tokens")
        self.reasoning_tokens += count(usage.get("output_tokens_details"), "reasoning_tokens")


TERMINAL = frozenset({"response.completed", "response.incomplete", "response.failed"})


def read_stream(lines: Iterable[bytes]) -> dict | None:
    """The final Response object of a Responses SSE stream, or None when the stream ended first.

    Events are separated by blank lines; their data lines are joined. An 'error' event raises."""
    data: list[str] = []

    def event(payload: str) -> dict | None:
        try:
            value = json.loads(payload)
        except ValueError:
            return None
        if not isinstance(value, dict):
            return None
        if value.get("type") == "error":
            raise ProviderError(0, "stream error event", "provider_error")
        if value.get("type") in TERMINAL and isinstance(value.get("response"), dict):
            return value["response"]
        return None

    for raw in lines:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
            continue
        if line == "" and data:
            found = event("\n".join(data))
            data = []
            if found is not None:
                return found
    return event("\n".join(data)) if data else None


def response_text(response: dict) -> tuple[str | None, str | None]:
    """(output text, failure reason) of a final Response object."""
    status = response.get("status")
    if status == "incomplete":
        return None, "incomplete"
    if status != "completed":
        return None, "provider_error"
    parts: list[str] = []
    for item in response.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content") or []:
            if not isinstance(content, dict):
                continue
            if content.get("type") == "refusal":
                return None, "refused"
            if content.get("type") == "output_text" and isinstance(content.get("text"), str):
                parts.append(content["text"])
    return ("".join(parts), None) if parts else (None, "other")


class _NullCall:
    def done(self, outcome: Outcome) -> None:
        pass


class _Call:
    def __init__(self, span, base):
        self.span = span
        self.base = base
        self.outcome: Outcome | None = None

    def done(self, outcome: Outcome) -> None:
        self.outcome = outcome
        values = {
            "gen_ai.usage.input_tokens": outcome.input_tokens,
            "gen_ai.usage.output_tokens": outcome.output_tokens,
            "gen_ai.usage.cache_read.input_tokens": outcome.cached_tokens,
            "gen_ai.usage.reasoning.output_tokens": outcome.reasoning_tokens,
            "agent_history.outcome": "error" if outcome.reason else "success",
        }
        if outcome.reason:
            values["error.type"] = outcome.reason
        self.span.set_attributes(values)


@contextmanager
def genai_call(operation: str, model: str, trusted: frozenset = frozenset()) -> Generator[Any]:
    """A content-free GenAI CLIENT span with the duration and token histograms (semconv v1.41.0).
    Only the operation, a public or trusted model identifier, counts and a bounded reason."""
    if not telemetry.enabled():
        yield _NullCall()
        return
    api = importlib.import_module("opentelemetry.trace")
    name = embed_telemetry._model(model, trusted) or "other"
    base = {
        "gen_ai.operation.name": operation,
        "gen_ai.provider.name": embed_telemetry.PROVIDER,
        "gen_ai.request.model": name,
    }
    started = time.monotonic()
    error = None
    call = _Call(None, base)
    try:
        with telemetry.tracer().start_as_current_span(
            f"{operation} {name}",
            kind=api.SpanKind.CLIENT,
            attributes=base,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            call.span = span
            try:
                yield call
            except BaseException as exc:
                error = getattr(exc, "reason", None)
                error = error if error in REASONS else "_OTHER"
                span.set_attributes({"agent_history.outcome": "error", "error.type": error})
                span.set_status(api.Status(api.StatusCode.ERROR))
                status = getattr(exc, "status", None)
                log = {"error.type": "status" if type(status) is int and status > 0 else "io"}
                if type(status) is int and status > 0:
                    log["http.response.status_code"] = status
                telemetry.emit("outbound.call.failed", log)
                raise
            if call.outcome is not None and call.outcome.reason:
                error = call.outcome.reason
                span.set_status(api.Status(api.StatusCode.ERROR))
                telemetry.emit("outbound.call.failed", {"error.type": "error"})
    finally:
        with suppress(Exception):
            meter = telemetry.meter()
            attributes = dict(base, **({"error.type": error} if error else {}))
            meter.create_histogram(
                "gen_ai.client.operation.duration",
                unit="s",
                description="GenAI operation duration.",
                explicit_bucket_boundaries_advisory=embed_telemetry.DURATION_BOUNDARIES,
            ).record(time.monotonic() - started, attributes)
            if call.outcome is not None:
                usage = meter.create_histogram(
                    "gen_ai.client.token.usage",
                    unit="{token}",
                    description="Number of input and output tokens used.",
                    explicit_bucket_boundaries_advisory=embed_telemetry.TOKEN_BOUNDARIES,
                )
                usage.record(
                    call.outcome.input_tokens, dict(base, **{"gen_ai.token.type": "input"})
                )
                usage.record(
                    call.outcome.output_tokens, dict(base, **{"gen_ai.token.type": "output"})
                )


def retry_after(headers) -> float:
    """A rate limit's Retry-After in seconds (0 when absent or not a number), capped at 120."""
    try:
        value = float((headers or {}).get("Retry-After") or 0)
    except TypeError, ValueError:
        return 0.0
    return min(max(value, 0.0), 120.0) if math.isfinite(value) else 0.0


@dataclass
class Client:
    """An OpenAI-compatible endpoint: POST <base_url>/responses and <base_url>/decisions."""

    base_url: str
    token: str = ""
    headers: dict = field(default_factory=dict)
    trusted_models: frozenset = frozenset()
    attempts: int = 3
    timeout: float = 900.0

    def _open(self, path: str, body: dict):
        """An open HTTP response. Retries 408, 429, 5xx and network errors before any byte is read;
        raises ProviderError with a fixed reason otherwise."""
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT, **DEFAULT_HEADERS}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        headers.update(self.headers)
        url = self.base_url.rstrip("/") + path
        delay = 5.0
        for attempt in range(self.attempts):
            wait_for = delay
            request = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                return urllib.request.urlopen(request, timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                try:
                    detail = exc.read(65536).decode("utf-8", "replace")
                except OSError, http.client.HTTPException:
                    detail = ""
                retry = exc.code in (408, 429) or exc.code >= 500
                if not retry or attempt == self.attempts - 1:
                    raise ProviderError(
                        exc.code, "request failed", failure_reason(exc.code, detail)
                    ) from None
                wait_for = max(delay, retry_after(exc.headers))
            except urllib.error.URLError, TimeoutError, http.client.HTTPException:
                if attempt == self.attempts - 1:
                    raise ProviderError(0, "network", "network") from None
            time.sleep(wait_for)
            delay = min(delay * 2, 60)
        raise ProviderError(0, "unreachable", "network")

    def summarise(
        self, model: str, effort: str, prompt: str, text: str, work_kinds: list[str]
    ) -> Outcome:
        body = {
            "model": model,
            "instructions": prompt,
            "input": text,
            "reasoning": {"effort": effort},
            "store": True,
            "stream": True,
            "max_output_tokens": MAX_OUTPUT_TOKENS,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "session_summary",
                    "strict": True,
                    "schema": summary_schema(work_kinds),
                }
            },
        }
        outcome = Outcome()
        with genai_call("chat", model, self.trusted_models) as span:
            try:
                with self._open("/responses", body) as response:
                    final = read_stream(response)
            except OSError, http.client.HTTPException:
                final = None  # the stream broke after it started: nothing to retry safely
            if final is None:
                outcome.reason = "incomplete"
            else:
                outcome.usage(final.get("usage"))
                text_out, outcome.reason = response_text(final)
                if text_out is not None:
                    try:
                        parsed = json.loads(text_out)
                    except ValueError:
                        parsed = None
                    if valid_summary(parsed, work_kinds):
                        outcome.value = parsed
                    else:
                        outcome.reason = "other"
            span.done(outcome)
        return outcome

    def decide(self, model: str, text: str, topics: list[tuple[str, str]]) -> Outcome:
        """{slug: probability} for every topic the model answered (refusals left out)."""
        outcome = Outcome(value={})
        for start in range(0, len(topics), MAX_QUESTIONS):
            batch = topics[start : start + MAX_QUESTIONS]
            questions = [
                {"type": "predicate", "name": slug, "instructions": PREDICATE + description}
                for slug, description in batch
            ]
            part = Outcome()
            try:
                with genai_call("decisions", model, self.trusted_models) as span:
                    try:
                        with self._open(
                            "/decisions", {"model": model, "input": text, "questions": questions}
                        ) as response:
                            body = json.loads(response.read())
                    except ValueError:
                        body = None
                    except OSError, http.client.HTTPException:
                        raise ProviderError(0, "network", "network") from None
                    answers = body.get("answers") if isinstance(body, dict) else None
                    if isinstance(body, dict):
                        part.usage(body.get("usage"))
                    names = {slug for slug, _ in batch}
                    if not isinstance(answers, list):
                        part.reason = "other"
                    else:
                        for answer in answers:
                            if not isinstance(answer, dict) or answer.get("name") not in names:
                                continue
                            probability = answer.get("probability")
                            if (
                                answer.get("type") == "predicate"
                                and type(probability) in (int, float)
                                and math.isfinite(probability)
                                and 0 <= probability <= 1
                            ):
                                outcome.value[answer["name"]] = float(probability)
                    span.done(part)
            except ProviderError as error:
                if start == 0:
                    raise
                # Earlier batches were paid for: fail the step, keeping their usage.
                part = Outcome(reason=error.reason)
            outcome.input_tokens += part.input_tokens
            outcome.cached_tokens += part.cached_tokens
            outcome.output_tokens += part.output_tokens
            outcome.reasoning_tokens += part.reasoning_tokens
            if part.reason:
                outcome.reason = part.reason
                outcome.value = None
                break
        return outcome


# --- configuration ----------------------------------------------------------------------------


@dataclass
class Settings:
    namespaces: list[str]
    summary_model: str = "gpt-6-luna"
    summary_effort: str = "max"
    decisions_model: str = "gpt-6-luna"
    daily_budget_usd: float = 2.0
    concurrency: int = 4
    min_probability: float = 0.2


def from_config(config) -> tuple[Settings, Client]:
    """Settings and client of the [enrich] section; raises LookupError when enrichment is off."""
    cfg = config.enrich
    if not cfg.enabled:
        raise LookupError("enrichment is off ([enrich] enabled = false)")
    settings = Settings(
        list(cfg.namespaces or sorted(config.sources)),
        cfg.summary_model,
        cfg.summary_effort,
        cfg.decisions_model,
        cfg.daily_budget_usd,
        cfg.concurrency,
        cfg.min_probability,
    )
    client = Client(
        cfg.base_url, cfg.token(), dict(cfg.headers), frozenset(config.metrics_labels.models)
    )
    return settings, client


def classification(namespace: str) -> str:
    """'work' for a namespace whose profile is work or starts with work-, else 'personal'."""
    profile = namespace.partition("-")[2]
    return "work" if profile == "work" or profile.startswith("work-") else "personal"


# --- database ---------------------------------------------------------------------------------

DUE = """({f}.agent IS NULL OR {f}.content_fingerprint IS DISTINCT FROM st.content_fingerprint
       OR ({f}.attempts < %(max_attempts)s AND {f}.last_at + CASE {f}.attempts
           WHEN 1 THEN interval '5 minutes' WHEN 2 THEN interval '30 minutes'
           WHEN 3 THEN interval '120 minutes' ELSE interval '1 day' END <= now()))"""

CANDIDATES_SQL = (
    """
SELECT * FROM (
    SELECT st.session_id, st.agent, st.session_uid, st.agent_id, st.namespace, s.cwd,
           st.content_fingerprint, st.last_event_at,
           (ss.id IS NULL OR ss.source <> 'catalogue'
            OR ss.content_fingerprint IS DISTINCT FROM st.content_fingerprint
            OR ss.prompt_version IS DISTINCT FROM %(prompt_version)s) AND """
    + DUE.format(f="fs")
    + """
               AS summary_due,
           %(tagging)s AND NOT EXISTS (
               SELECT 1 FROM ah.enrich_call e
               WHERE e.agent = st.agent AND e.session_uid = st.session_uid AND e.agent_id = st.agent_id
                 AND e.step = 'tags' AND e.outcome = 'ok' AND NOT e.superseded
                 AND e.content_fingerprint = st.content_fingerprint AND e.version = %(vocab_version)s)
           AND """
    + DUE.format(f="ft")
    + """ AS tags_due
    FROM ah.v_session_state st
    JOIN ah.session s ON s.id = st.session_id
    LEFT JOIN ah.session_summary ss
           ON ss.agent = st.agent AND ss.session_uid = st.session_uid AND ss.agent_id = st.agent_id
    LEFT JOIN ah.enrich_failure fs ON fs.agent = st.agent AND fs.session_uid = st.session_uid
                                  AND fs.agent_id = st.agent_id AND fs.step = 'summary'
    LEFT JOIN ah.enrich_failure ft ON ft.agent = st.agent AND ft.session_uid = st.session_uid
                                  AND ft.agent_id = st.agent_id AND ft.step = 'tags'
    WHERE NOT s.is_subagent AND st.settled_at IS NOT NULL AND st.content_fingerprint IS NOT NULL
      AND st.namespace = ANY(%(namespaces)s)
      AND (%(session)s::text IS NULL OR st.session_uid = %(session)s)
) c
WHERE summary_due OR tags_due
ORDER BY last_event_at DESC NULLS LAST, session_id DESC
LIMIT %(limit)s
"""
)


def _scalar(cursor: psycopg.Cursor) -> Any:
    """The first column of a query that always returns one row (no FROM, or an ungrouped aggregate)."""
    return cast("tuple[Any, ...]", cursor.fetchone())[0]


SPENT_SQL = """
SELECT COALESCE(sum(cost_usd), 0) FROM ah.enrich_call
WHERE at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
"""


@dataclass
class Candidate:
    session_id: int
    agent: str
    session_uid: str
    agent_id: str
    namespace: str
    cwd: str | None
    fingerprint: str
    last_event_at: Any
    summary_due: bool
    tags_due: bool

    @property
    def key(self) -> tuple[str, str, str]:
        return self.agent, self.session_uid, self.agent_id

    @property
    def conversation_id(self) -> str:
        return f"ah:{self.agent}:{self.session_uid}:{self.agent_id}"


@dataclass
class Vocabulary:
    version: str
    topics: list[tuple[str, str]]
    work_kinds: list[tuple[str, str]]


def load_vocabulary(conn: psycopg.Connection) -> Vocabulary:
    rows = conn.execute(
        "SELECT facet, slug, description FROM ah.tag_vocab WHERE active ORDER BY facet, slug"
    ).fetchall()
    return Vocabulary(
        vocab.version(conn),
        [(s, d) for f, s, d in rows if f == "topic"],
        [(s, d) for f, s, d in rows if f == "work_kind"],
    )


def candidates(
    conn: psycopg.Connection,
    vocabulary: Vocabulary,
    namespaces: list[str],
    limit: int,
    session: str | None = None,
) -> list[Candidate]:
    rows = conn.execute(
        CANDIDATES_SQL,
        {
            "prompt_version": PROMPT_VERSION,
            "vocab_version": vocabulary.version,
            "tagging": bool(vocabulary.topics),
            "namespaces": namespaces,
            "session": session,
            "limit": limit,
            "max_attempts": MAX_ATTEMPTS,
        },
    ).fetchall()
    return [Candidate(*row) for row in rows]


def spent_today(conn: psycopg.Connection) -> float:
    return float(_scalar(conn.execute(SPENT_SQL)))


def unpriced(conn: psycopg.Connection, models: Iterable[str]) -> bool:
    """True when a model has no catalogue price today: its cost, and so the budget, would be unknown."""
    return any(
        _scalar(
            conn.execute("SELECT ah.priced_usd(%s, current_date, 1, 0, 0, 0, 1) IS NULL", (model,))
        )
        for model in set(models)
    )


def pack_session(conn: psycopg.Connection, candidate: Candidate) -> Packed:
    rows = conn.execute(PACK_SQL, {"sid": candidate.session_id}).fetchall()
    return pack(rows, candidate.namespace, candidate.cwd)


def _ledger(
    conn,
    candidate: Candidate,
    step: str,
    ok: bool,
    model: str,
    version: str | None,
    outcome: Outcome | None,
    output_priced: bool = True,
) -> float | None:
    """Write one ah.enrich_call row and return its cost (None when the model is unpriced)."""
    o = outcome or Outcome()
    cost = None
    if model != "none":
        cost = _scalar(
            conn.execute(
                "SELECT ah.priced_usd(%s, (now() AT TIME ZONE 'UTC')::date, %s, %s, 0, 0, %s)",
                (
                    model,
                    max(o.input_tokens - o.cached_tokens, 0),
                    o.cached_tokens,
                    o.output_tokens if output_priced else 0,
                ),
            )
        )
    conn.execute(
        "INSERT INTO ah.enrich_call (agent, session_uid, agent_id, step, outcome, model, "
        "content_fingerprint, version, input_tokens, cached_tokens, output_tokens, reasoning_tokens, "
        "cost_usd) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            *candidate.key,
            step,
            "ok" if ok else "failed",
            model,
            candidate.fingerprint,
            version,
            o.input_tokens,
            o.cached_tokens,
            o.output_tokens,
            o.reasoning_tokens,
            0 if model == "none" else cost,
        ),
    )
    return 0.0 if model == "none" else (None if cost is None else float(cost))


def _session_id(conn, candidate: Candidate) -> int | None:
    row = conn.execute(
        "SELECT id FROM ah.session WHERE agent = %s AND session_uid = %s "
        "AND agent_id = %s AND NOT is_stub",
        candidate.key,
    ).fetchone()
    return row[0] if row else None


def _summary_row(conn, candidate: Candidate, session_id: int | None):
    """The session's existing summary (id, journal_conversation_id), locked, or None."""
    row = conn.execute(
        "SELECT id, journal_conversation_id FROM ah.session_summary "
        "WHERE agent = %s AND session_uid = %s AND agent_id = %s FOR UPDATE",
        candidate.key,
    ).fetchone()
    if row is None and session_id is not None:
        # A journal row linked by id whose natural key was never recorded.
        row = conn.execute(
            "SELECT id, journal_conversation_id FROM ah.session_summary "
            "WHERE session_id = %s AND session_uid IS NULL ORDER BY id LIMIT 1 FOR UPDATE",
            (session_id,),
        ).fetchone()
    return row


def summary_revision(fingerprint: str, summary: dict) -> str:
    """The summary row's journal_revision_id: fingerprint, prompt version and a digest of the text.

    The digest makes a regenerated summary (enrich retag --summaries) a new revision, so the embedder
    re-embeds it; regenerating the same text keeps the revision."""
    digest = hashlib.sha256(json.dumps(summary, sort_keys=True).encode()).hexdigest()[:16]
    return f"{fingerprint}:{PROMPT_VERSION}:{digest}"


def write_summary(
    conn,
    candidate: Candidate,
    summary: dict,
    model: str,
    effort: str | None,
    outcome: Outcome | None,
) -> float | None:
    """Upsert the session's summary row, keeping its id (ah.chunk.summary_id stays valid)."""
    with conn.transaction():
        session_id = _session_id(conn, candidate)
        existing = _summary_row(conn, candidate, session_id)
        repo = (
            conn.execute(
                "SELECT regexp_replace(r.slug, '^.*/', '') FROM ah.session s "
                "JOIN ah.repo r ON r.id = s.repo_id WHERE s.id = %s",
                (session_id,),
            ).fetchone()
            if session_id
            else None
        )
        project = (repo[0] if repo else None) or (summary.get("project") or None)
        o = outcome or Outcome()
        values = {
            "session_id": session_id,
            "namespace": candidate.namespace,
            "revision": summary_revision(candidate.fingerprint, summary),
            "title": summary.get("title"),
            "objective": summary.get("objective"),
            "narrative": summary.get("narrative"),
            "outcomes": json.dumps(summary.get("outcomes") or []),
            "unfinished": json.dumps(summary.get("unfinished") or []),
            "classification": classification(candidate.namespace),
            "project": project,
            "model": model,
            "agent": candidate.agent,
            "session_uid": candidate.session_uid,
            "agent_id": candidate.agent_id,
            "status": summary.get("status"),
            "work_kind": summary.get("work_kind"),
            "fingerprint": candidate.fingerprint,
            "prompt_version": PROMPT_VERSION,
            "effort": effort,
            "input_tokens": o.input_tokens,
            "output_tokens": o.output_tokens,
            "reasoning_tokens": o.reasoning_tokens,
        }
        cost = _ledger(conn, candidate, "summary", True, model, PROMPT_VERSION, outcome)
        values["cost"] = cost
        assignments = """session_id = %(session_id)s, namespace = %(namespace)s,
            journal_revision_id = %(revision)s, title = %(title)s, objective = %(objective)s,
            narrative = %(narrative)s, outcomes = %(outcomes)s::jsonb, unfinished = %(unfinished)s::jsonb,
            classification = %(classification)s, project = %(project)s, model = %(model)s,
            analysed_at = now(), agent = %(agent)s, session_uid = %(session_uid)s,
            agent_id = %(agent_id)s, source = 'catalogue', status = %(status)s,
            work_kind = %(work_kind)s, content_fingerprint = %(fingerprint)s,
            prompt_version = %(prompt_version)s, effort = %(effort)s, input_tokens = %(input_tokens)s,
            output_tokens = %(output_tokens)s, reasoning_tokens = %(reasoning_tokens)s,
            cost_usd = %(cost)s"""
        if existing:
            conn.execute(
                f"UPDATE ah.session_summary SET {assignments} WHERE id = %(id)s",
                {**values, "id": existing[0]},
            )
        else:
            conn.execute(
                "INSERT INTO ah.session_summary (journal_conversation_id, session_id, journal_revision_id, "
                "namespace, title, objective, narrative, outcomes, unfinished, classification, project, "
                "model, analysed_at, agent, session_uid, agent_id, source, status, work_kind, "
                "content_fingerprint, prompt_version, effort, input_tokens, output_tokens, "
                "reasoning_tokens, cost_usd) VALUES (%(conversation)s, %(session_id)s, %(revision)s, "
                "%(namespace)s, %(title)s, %(objective)s, %(narrative)s, %(outcomes)s::jsonb, "
                "%(unfinished)s::jsonb, %(classification)s, %(project)s, %(model)s, now(), %(agent)s, "
                "%(session_uid)s, %(agent_id)s, 'catalogue', %(status)s, %(work_kind)s, %(fingerprint)s, "
                "%(prompt_version)s, %(effort)s, %(input_tokens)s, %(output_tokens)s, "
                "%(reasoning_tokens)s, %(cost)s)",
                {**values, "conversation": candidate.conversation_id},
            )
        conn.execute(
            "DELETE FROM ah.enrich_failure WHERE agent = %s AND session_uid = %s "
            "AND agent_id = %s AND step = 'summary'",
            candidate.key,
        )
    return cost


def write_tags(
    conn,
    candidate: Candidate,
    probabilities: dict[str, float],
    floor: float,
    vocab_version: str,
    model: str,
    outcome: Outcome,
) -> float | None:
    """Replace the session's topic rows (both provenances) with its Decisions answers >= floor."""
    with conn.transaction():
        session_id = _session_id(conn, candidate)
        existing = conn.execute(
            "SELECT journal_conversation_id FROM ah.session_summary "
            "WHERE agent = %s AND session_uid = %s AND agent_id = %s",
            candidate.key,
        ).fetchone()
        conversation = existing[0] if existing else candidate.conversation_id
        conn.execute(
            "DELETE FROM ah.session_topic WHERE (session_agent = %s AND session_uid = %s "
            "AND session_agent_id = %s) OR journal_conversation_id = %s "
            "OR (%s::bigint IS NOT NULL AND session_id = %s)",
            (*candidate.key, conversation, session_id, session_id),
        )
        rows = [
            (
                conversation,
                slug,
                session_id,
                round(p, 4),
                *candidate.key,
                vocab_version,
                candidate.fingerprint,
            )
            for slug, p in sorted(probabilities.items())
            if p >= floor
        ]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO ah.session_topic (journal_conversation_id, topic, session_id, provenance, "
                "confidence, session_agent, session_uid, session_agent_id, vocab_version, "
                "content_fingerprint) VALUES (%s, %s, %s, 'decisions', %s, %s, %s, %s, %s, %s)",
                rows,
            )
        cost = _ledger(
            conn, candidate, "tags", True, model, vocab_version, outcome, output_priced=False
        )
        conn.execute(
            "DELETE FROM ah.enrich_failure WHERE agent = %s AND session_uid = %s "
            "AND agent_id = %s AND step = 'tags'",
            candidate.key,
        )
    return cost


def write_no_tags(conn, candidate: Candidate, vocab_version: str) -> None:
    """A tiny session: tags are current with nothing sent and existing topic rows left alone."""
    with conn.transaction():
        _ledger(conn, candidate, "tags", True, "none", vocab_version, None)


def write_failure(
    conn,
    candidate: Candidate,
    step: str,
    model: str,
    version: str | None,
    reason: str,
    outcome: Outcome | None,
) -> float | None:
    with conn.transaction():
        cost = _ledger(
            conn, candidate, step, False, model, version, outcome, output_priced=step == "summary"
        )
        conn.execute(
            "INSERT INTO ah.enrich_failure (agent, session_uid, agent_id, step, attempts, last_reason, "
            "last_at, content_fingerprint) VALUES (%s, %s, %s, %s, 1, %s, now(), %s) "
            "ON CONFLICT (agent, session_uid, agent_id, step) DO UPDATE SET "
            "attempts = CASE WHEN enrich_failure.content_fingerprint IS DISTINCT FROM "
            "EXCLUDED.content_fingerprint THEN 1 ELSE enrich_failure.attempts + 1 END, "
            "last_reason = EXCLUDED.last_reason, last_at = EXCLUDED.last_at, "
            "content_fingerprint = EXCLUDED.content_fingerprint",
            (*candidate.key, step, reason, candidate.fingerprint),
        )
    return cost


def write_spend(
    conn, candidate: Candidate, step: str, model: str, version: str | None, outcome: Outcome
) -> None:
    """A failed call that blames no session: its paid usage still goes in the ledger the budget reads."""
    if outcome.input_tokens or outcome.output_tokens:
        with conn.transaction():
            cost = _ledger(
                conn,
                candidate,
                step,
                False,
                model,
                version,
                outcome,
                output_priced=step == "summary",
            )
        _spend(step, cost)


def retag(conn: psycopg.Connection, topic: str | None = None, summaries: bool = False) -> dict:
    """Mark steps stale so the normal queue redoes them, and clear their retry state.

    summaries: every catalogue summary (its prompt_version is cleared; its text stays until it is
    replaced). Otherwise tags: every session's, or with topic only the sessions now tagged with it."""
    with conn.transaction():
        if summaries:
            marked = conn.execute(
                "UPDATE ah.session_summary SET prompt_version = NULL "
                "WHERE source = 'catalogue' AND prompt_version IS NOT NULL"
            ).rowcount
            conn.execute("DELETE FROM ah.enrich_failure WHERE step = 'summary'")
            return {"summaries": marked}
        if topic is None:
            marked = conn.execute(
                "UPDATE ah.enrich_call SET superseded = true WHERE step = 'tags' AND NOT superseded"
            ).rowcount
            conn.execute("DELETE FROM ah.enrich_failure WHERE step = 'tags'")
            return {"tags": marked}
        tagged = (
            "(SELECT DISTINCT session_agent, session_uid, session_agent_id FROM ah.session_topic "
            "WHERE topic = %s AND provenance = 'decisions') t"
        )
        marked = conn.execute(
            "UPDATE ah.enrich_call e SET superseded = true FROM "
            + tagged
            + " WHERE e.step = 'tags' "
            "AND NOT e.superseded AND e.agent = t.session_agent AND e.session_uid = t.session_uid "
            "AND e.agent_id = t.session_agent_id",
            (topic,),
        ).rowcount
        conn.execute(
            "DELETE FROM ah.enrich_failure f USING " + tagged + " WHERE f.step = 'tags' "
            "AND f.agent = t.session_agent AND f.session_uid = t.session_uid "
            "AND f.agent_id = t.session_agent_id",
            (topic,),
        )
        return {"tags": marked}


# --- the pass ---------------------------------------------------------------------------------


@dataclass
class EnrichStats:
    started: float = field(default_factory=time.time)
    sessions: int = 0  # candidates taken up
    summarised: int = 0
    tagged: int = 0
    deterministic: int = 0
    failed_steps: int = 0
    deferred: int = 0  # candidates left when the budget stopped the pass
    cost_usd: float = 0.0
    skipped: str = ""
    reasons: dict = field(default_factory=dict)


def gate(conn: psycopg.Connection) -> str | None:
    """Reason to skip this pass, or None. Takes the enrich singleton lock when returning None."""
    if not _scalar(conn.execute("SELECT pg_try_advisory_lock(%s)", (ENRICH_LOCK,))):
        conn.commit()
        return "enrich_running"
    busy = not _scalar(conn.execute("SELECT pg_try_advisory_lock(%s)", (ADVISORY_LOCK,)))
    if not busy:
        conn.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK,))
    # CONTRACT.md: the rebuild marker is honoured at any age (no expiry, unlike the embedder's).
    rebuilding = conn.execute("SELECT 1 FROM ah.meta WHERE key = 'rebuild_in_progress'").fetchone()
    conn.commit()
    if busy or rebuilding:
        conn.execute("SELECT pg_advisory_unlock(%s)", (ENRICH_LOCK,))
        conn.commit()
        return "refresh_running" if busy else "rebuild_in_progress"
    return None


def _count(step: str, outcome: str, reason: str | None = None) -> None:
    with suppress(Exception):
        attributes = {"agent_history.enrich.step": step, "agent_history.outcome": outcome}
        if reason:
            attributes["error.type"] = reason if reason in REASONS else "_OTHER"
        telemetry.meter().create_counter(
            "agent_history.enrich.steps",
            unit="{step}",
            description="Enrichment steps by step and outcome.",
        ).add(1, attributes)


def _spend(step: str, cost: float | None) -> None:
    if cost:
        with suppress(Exception):
            telemetry.meter().create_counter(
                "agent_history.enrich.cost",
                unit="USD",
                description="Estimated list-price cost of enrichment calls.",
            ).add(cost, {"agent_history.enrich.step": step})


@telemetry.instrument_pass("enrich.pass")
def run(
    conn: psycopg.Connection,
    settings: Settings,
    client: Client,
    limit: int = DEFAULT_LIMIT,
    session: str | None = None,
) -> EnrichStats:
    stats = EnrichStats()
    reason = gate(conn)
    if reason:
        stats.skipped = reason
        return stats
    try:
        _pass(conn, settings, client, limit, session, stats)
    finally:
        with suppress(psycopg.Error):
            conn.rollback()
            conn.execute("SELECT pg_advisory_unlock(%s)", (ENRICH_LOCK,))
            conn.commit()
    return stats


def _pass(
    conn, settings: Settings, client: Client, limit: int, session: str | None, stats: EnrichStats
) -> None:
    if unpriced(conn, (settings.summary_model, settings.decisions_model)):
        conn.commit()
        stats.skipped = "unpriced"
        return
    vocabulary = load_vocabulary(conn)
    queue = candidates(conn, vocabulary, settings.namespaces, limit, session)
    conn.commit()
    kinds = [slug for slug, _ in vocabulary.work_kinds]
    prompt = instructions(vocabulary.work_kinds)
    width = max(1, settings.concurrency)
    pool = ThreadPoolExecutor(max_workers=width)
    # Calls in flight, with their candidate and step. A freed slot starts the next session at once,
    # so one slow call no longer holds back the rest of its batch.
    pending: dict[Future, tuple[Candidate, str]] = {}
    systemic: ProviderError | None = None
    transient = False
    halted = False
    position = 0
    try:
        while True:
            while (
                not halted
                and systemic is None
                and not transient
                and position < len(queue)
                and len(pending) < width
            ):
                if stop_requested():
                    halted = True
                    break
                if conn.execute(
                    "SELECT 1 FROM ah.meta WHERE key = 'rebuild_in_progress'"
                ).fetchone():
                    conn.commit()
                    stats.skipped = "rebuild_in_progress"
                    halted = True
                    break
                if spent_today(conn) >= settings.daily_budget_usd:
                    conn.commit()
                    stats.deferred = len(queue) - position
                    stats.skipped = "deferred_budget"
                    halted = True
                    break
                candidate = queue[position]
                position += 1
                jobs = []
                stats.sessions += 1
                packed = pack_session(conn, candidate)
                conn.commit()
                if packed.tiny:
                    if candidate.summary_due:
                        write_summary(
                            conn,
                            candidate,
                            {
                                "title": fallback_title(packed),
                                "status": "unclear",
                                "outcomes": [],
                                "unfinished": [],
                            },
                            "none",
                            None,
                            None,
                        )
                        _count("summary", "skipped")
                    if candidate.tags_due:
                        write_no_tags(conn, candidate, vocabulary.version)
                        _count("tags", "skipped")
                    stats.deterministic += 1
                    continue
                if candidate.summary_due:
                    jobs.append(
                        (
                            candidate,
                            "summary",
                            pool.submit(
                                contextvars.copy_context().run,
                                client.summarise,
                                settings.summary_model,
                                settings.summary_effort,
                                prompt,
                                packed.text,
                                kinds,
                            ),
                        )
                    )
                if candidate.tags_due:
                    jobs.append(
                        (
                            candidate,
                            "tags",
                            pool.submit(
                                contextvars.copy_context().run,
                                client.decide,
                                settings.decisions_model,
                                packed.text,
                                vocabulary.topics,
                            ),
                        )
                    )
                for job_candidate, job_step, job in jobs:
                    pending[job] = (job_candidate, job_step)
            if not pending:
                break
            # Calls already started finish and are recorded, even after a stop, a budget halt
            # or an error: they are paid for.
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                candidate, step = pending.pop(future)
                model = settings.summary_model if step == "summary" else settings.decisions_model
                version = PROMPT_VERSION if step == "summary" else vocabulary.version
                error: ProviderError | None = None
                try:
                    outcome = future.result()
                except ProviderError as exc:
                    outcome = Outcome(reason=exc.reason)
                    error = exc
                # A raised error and a returned reason are classified alike.
                if outcome.reason in SYSTEMIC:
                    systemic = systemic or error or ProviderError(0, "systemic", outcome.reason)
                    write_spend(conn, candidate, step, model, version, outcome)
                    _count(step, "error", outcome.reason)
                    continue
                transient = transient or outcome.reason in TRANSIENT
                if outcome.reason:
                    cost = write_failure(
                        conn, candidate, step, model, version, outcome.reason, outcome
                    )
                    stats.failed_steps += 1
                    stats.reasons[outcome.reason] = stats.reasons.get(outcome.reason, 0) + 1
                    _count(step, "error", outcome.reason)
                elif step == "summary":
                    cost = write_summary(
                        conn, candidate, outcome.value, model, settings.summary_effort, outcome
                    )
                    stats.summarised += 1
                    _count(step, "success")
                else:
                    cost = write_tags(
                        conn,
                        candidate,
                        outcome.value,
                        settings.min_probability,
                        vocabulary.version,
                        model,
                        outcome,
                    )
                    stats.tagged += 1
                    _count(step, "success")
                stats.cost_usd += cost or 0.0
                _spend(step, cost)
        if systemic is not None:
            raise systemic
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
