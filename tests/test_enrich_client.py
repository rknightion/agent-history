"""The enrichment HTTP client: request shapes, streamed Responses parsing, Decisions, retries.

Every test drives Client with a scripted urlopen (no network)."""

from __future__ import annotations

import io
import json
import urllib.error
from email.message import Message

import pytest
from test_embed_telemetry import attrs, otlp  # noqa: F401

from agent_history import enrich, telemetry
from agent_history.embed import ProviderError

SUMMARY = {
    "title": "Fix the flaky build",
    "objective": "Make CI pass.",
    "narrative": "The owner fixed a race.",
    "outcomes": ["commit abc"],
    "unfinished": [],
    "status": "completed",
    "project": "widget",
    "work_kind": "bug-fix",
}
KINDS = ["feature", "bug-fix"]
USAGE = {
    "input_tokens": 1200,
    "input_tokens_details": {"cached_tokens": 200},
    "output_tokens": 900,
    "output_tokens_details": {"reasoning_tokens": 700},
}


def sse(*events, terminal=True):
    out = []
    for event in events:
        # One payload over several data lines, as SSE allows (they rejoin with newlines).
        lines = "".join(f"data: {line}\n" for line in json.dumps(event, indent=1).splitlines())
        out.append(f"event: {event.get('type')}\n{lines}\n")
    return "".join(out).encode()


def completed(text, status="completed", content_type="output_text"):
    part = {"type": content_type}
    part["text" if content_type == "output_text" else "refusal"] = text
    response = {
        "status": status,
        "usage": USAGE,
        "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "content": [part]},
        ],
    }
    kind = {"completed": "response.completed", "incomplete": "response.incomplete"}.get(
        status, "response.failed"
    )
    return {"type": kind, "response": response}


def script(monkeypatch, *outcomes):
    """urlopen yields each outcome in turn: bytes (a response body) or an exception."""
    queue = list(outcomes)
    calls = []

    def fake(request, timeout=None):
        calls.append(request)
        outcome = queue.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return io.BytesIO(outcome)

    monkeypatch.setattr(enrich.urllib.request, "urlopen", fake)
    monkeypatch.setattr(enrich.time, "sleep", lambda _delay: None)
    return calls


def http_error(code, body=b"{}", retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(
        "http://gateway.invalid", code, "error", headers, io.BytesIO(body)
    )


def client():
    return enrich.Client(
        "http://gateway.invalid/v1", "synthetic-token", {"cf-aig-byok-alias": "synthetic"}
    )


def summarise(c=None):
    return (c or client()).summarise("gpt-6-luna", "max", "prompt", "<transcript>x", KINDS)


def test_summary_request_shape_and_headers(monkeypatch):
    calls = script(
        monkeypatch,
        sse({"type": "response.created"}, {"type": "response.output_text.delta", "delta": "{"})
        + sse(completed(json.dumps(SUMMARY))),
    )
    outcome = summarise()
    assert outcome.reason is None and outcome.value == SUMMARY
    assert (outcome.input_tokens, outcome.cached_tokens) == (1200, 200)
    assert (outcome.output_tokens, outcome.reasoning_tokens) == (900, 700)
    (request,) = calls
    assert request.full_url == "http://gateway.invalid/v1/responses"
    headers = {k.lower(): v for k, v in request.header_items()}
    assert headers["user-agent"] == enrich.USER_AGENT
    assert headers["authorization"] == "Bearer synthetic-token"
    assert headers["cf-aig-byok-alias"] == "synthetic"
    assert headers["cf-aig-collect-log-payload"] == "false"
    assert headers["cf-aig-skip-cache"] == "true"
    body = json.loads(request.data)
    assert body["model"] == "gpt-6-luna" and body["reasoning"] == {"effort": "max"}
    assert body["store"] is True and body["stream"] is True
    assert body["instructions"] == "prompt" and body["input"] == "<transcript>x"
    fmt = body["text"]["format"]
    assert fmt["type"] == "json_schema" and fmt["strict"] is True
    assert fmt["schema"] == enrich.summary_schema(KINDS)


def test_configured_headers_override_the_defaults(monkeypatch):
    calls = script(monkeypatch, sse(completed(json.dumps(SUMMARY))))
    c = enrich.Client("http://gateway.invalid/v1", "", {"cf-aig-skip-cache": "false"})
    assert summarise(c).reason is None
    headers = {k.lower(): v for k, v in calls[0].header_items()}
    assert headers["cf-aig-skip-cache"] == "false" and "authorization" not in headers


@pytest.mark.parametrize(
    ("stream", "reason"),
    [
        (sse(completed("not json")), "other"),
        (sse(completed(json.dumps({**SUMMARY, "status": "done"}))), "other"),
        (sse(completed(json.dumps({**SUMMARY, "work_kind": "unknown"}))), "other"),
        (sse(completed("I cannot help", content_type="refusal")), "refused"),
        (sse(completed("{", status="incomplete")), "incomplete"),
        (sse(completed("", status="failed")), "provider_error"),
        (sse({"type": "response.created"}), "incomplete"),  # the stream was cut
    ],
)
def test_unusable_model_output_is_a_failed_step_with_usage(monkeypatch, stream, reason):
    script(monkeypatch, stream)
    outcome = summarise()
    assert outcome.value is None and outcome.reason == reason
    if reason not in ("incomplete",) or b"response.incomplete" in stream:
        assert outcome.input_tokens == 1200


def test_stream_error_event_raises_a_provider_error(monkeypatch):
    script(monkeypatch, sse({"type": "error", "message": "echoed secret"}))
    with pytest.raises(ProviderError) as caught:
        summarise()
    assert caught.value.reason == "provider_error"


def test_read_stream_returns_the_terminal_response():
    final = enrich.read_stream(
        io.BytesIO(sse({"type": "response.in_progress"}, completed(json.dumps(SUMMARY))))
    )
    assert final is not None and final["status"] == "completed"
    # A final event without a blank line after it still counts.
    tail = b"data: " + json.dumps(completed("x")).encode()
    final = enrich.read_stream(io.BytesIO(tail))
    assert final is not None and final["status"] == "completed"
    assert enrich.read_stream(io.BytesIO(b"data: not json\n\n")) is None


def test_transient_http_errors_retry_then_succeed(monkeypatch):
    calls = script(
        monkeypatch, http_error(429), http_error(524), sse(completed(json.dumps(SUMMARY)))
    )
    assert summarise().value == SUMMARY
    assert len(calls) == 3


def test_a_rate_limit_waits_at_least_its_retry_after(monkeypatch):
    script(
        monkeypatch,
        http_error(429, retry_after="30"),
        http_error(429, retry_after="soon"),
        http_error(429, retry_after="9999"),
    )
    slept = []
    monkeypatch.setattr(enrich.time, "sleep", slept.append)
    with pytest.raises(ProviderError):
        summarise()
    # The header wins over the 5 s backoff, junk falls back to the backoff, and a huge value is capped.
    assert slept == [30.0, 10.0]
    assert enrich.retry_after({"Retry-After": "9999"}) == 120.0


@pytest.mark.parametrize(
    ("errors", "reason"),
    [
        ([http_error(401)], "auth"),
        ([http_error(404)], "route"),
        ([http_error(400)], "other"),
        (
            [http_error(429, b'{"error": {"code": "insufficient_quota"}}') for _ in "abc"],
            "billing_quota",
        ),
        ([http_error(503) for _ in "abc"], "provider_error"),
        ([urllib.error.URLError("refused")] * 3, "network"),
    ],
)
def test_http_failures_raise_a_fixed_reason(monkeypatch, errors, reason):
    calls = script(monkeypatch, *errors)
    with pytest.raises(ProviderError) as caught:
        summarise()
    assert caught.value.reason == reason
    assert len(calls) == len(errors)
    assert "echoed" not in str(caught.value)


def decisions(answers, usage=None):
    return json.dumps(
        {"model": "gpt-6-luna", "answers": answers, "usage": usage or {"input_tokens": 5000}}
    ).encode()


def test_decisions_request_shape_and_answers(monkeypatch):
    calls = script(
        monkeypatch,
        decisions(
            [
                {"type": "predicate", "name": "alpha", "probability": 0.91},
                {"type": "refusal", "name": "beta"},
                {"type": "predicate", "name": "gamma", "probability": 0},
                {"type": "predicate", "name": "unasked", "probability": 1},
                {"type": "predicate", "name": "delta", "probability": 1.5},
            ]
        ),
    )
    topics = [
        ("alpha", "A things."),
        ("beta", "B things."),
        ("gamma", "C things."),
        ("delta", "D."),
    ]
    outcome = client().decide("gpt-6-luna", "<transcript>x", topics)
    assert outcome.reason is None
    assert outcome.value == {"alpha": 0.91, "gamma": 0.0}
    assert outcome.input_tokens == 5000
    (request,) = calls
    assert request.full_url == "http://gateway.invalid/v1/decisions"
    body = json.loads(request.data)
    # The Decisions reference documents no store field, so none is sent.
    assert set(body) == {"model", "input", "questions"}
    assert body["questions"][0] == {
        "type": "predicate",
        "name": "alpha",
        "instructions": enrich.PREDICATE + "A things.",
    }


def test_more_than_400_topics_split_into_several_calls(monkeypatch):
    topics = [(f"t{i}", f"topic {i}") for i in range(450)]
    calls = script(
        monkeypatch,
        decisions([{"type": "predicate", "name": "t0", "probability": 0.5}]),
        decisions([{"type": "predicate", "name": "t449", "probability": 0.7}]),
    )
    outcome = client().decide("gpt-6-luna", "x", topics)
    assert outcome.value == {"t0": 0.5, "t449": 0.7}
    assert outcome.input_tokens == 10000
    sizes = [len(json.loads(c.data)["questions"]) for c in calls]
    assert sizes == [400, 50]


def test_a_later_batch_failure_keeps_the_usage_already_paid_for(monkeypatch):
    topics = [(f"t{i}", f"topic {i}") for i in range(450)]
    network = urllib.error.URLError("down")
    script(
        monkeypatch,
        decisions([{"type": "predicate", "name": "t0", "probability": 0.5}]),
        network,
        network,
        network,
    )
    outcome = client().decide("gpt-6-luna", "x", topics)
    # A failed step that replaces no tags, with the first batch's spend.
    assert outcome.reason == "network" and outcome.value is None
    assert outcome.input_tokens == 5000


def test_a_first_batch_failure_still_raises(monkeypatch):
    network = urllib.error.URLError("down")
    script(monkeypatch, network, network, network)
    with pytest.raises(ProviderError) as caught:
        client().decide("gpt-6-luna", "x", [("alpha", "A")])
    assert caught.value.reason == "network"


def test_malformed_decisions_response_is_a_failed_step(monkeypatch):
    script(monkeypatch, b'{"usage": {"input_tokens": 9}}')
    outcome = client().decide("gpt-6-luna", "x", [("alpha", "A")])
    assert outcome.value is None and outcome.reason == "other" and outcome.input_tokens == 9
    script(monkeypatch, b"not json")
    assert client().decide("gpt-6-luna", "x", [("alpha", "A")]).reason == "other"


def test_cli_enrich_dispatch(monkeypatch, capsys, tmp_path):
    from agent_history import cli, load

    class Conn:
        def close(self):
            pass

    monkeypatch.setattr(load, "connect", lambda dsn=None: Conn())
    absent = ["--config", str(tmp_path / "absent.toml")]
    assert "enrich" in cli.PERIODIC and "enrich" in cli.WORKER_COMMANDS
    # Off by default: no pass runs.
    monkeypatch.setattr(enrich, "run", lambda *a, **k: pytest.fail("ran while disabled"))
    assert cli.main([*absent, "enrich"]) == 2
    assert "enrich" in capsys.readouterr().err
    calls = {}
    monkeypatch.setattr(
        enrich,
        "retag",
        lambda conn, topic, summaries: (
            calls.setdefault("retag", (topic, summaries)) and {"tags": 0}
        ),
    )
    assert cli.main([*absent, "enrich", "retag", "--topic", "alpha"]) == 0
    assert calls["retag"] == ("alpha", False)
    monkeypatch.setattr(enrich, "from_config", lambda config: (enrich.Settings(["claude-a"]), None))
    monkeypatch.setattr(
        enrich,
        "run",
        lambda conn, settings, client, limit, session: (
            calls.setdefault("run", (limit, session)) and enrich.EnrichStats()
        ),
    )
    assert cli.main([*absent, "enrich", "--once", "--limit", "5", "--session", "s1"]) == 0
    assert calls["run"] == (5, "s1")
    for argv in (
        ["enrich", "--once", "--every", "5"],
        ["enrich", "--limit", "0"],
        ["enrich", "--every", "5", "retag"],
    ):
        with pytest.raises(SystemExit):
            cli.main([*absent, *argv])


def test_telemetry_is_content_free_genai(monkeypatch, otlp):  # noqa: F811
    secret_text = "<transcript>synthetic-content-marker</transcript>"
    script(
        monkeypatch,
        sse(completed(json.dumps(SUMMARY))),
        decisions([{"type": "predicate", "name": "alpha", "probability": 0.9}]),
        sse(completed("I cannot help", content_type="refusal")),
    )
    c = client()
    assert c.summarise("gpt-6-luna", "max", "prompt-marker", secret_text, KINDS).value == SUMMARY
    assert c.decide("gpt-6-luna", secret_text, [("alpha", "topic-marker")]).value == {"alpha": 0.9}
    assert c.summarise("gpt-6-luna", "max", "p", secret_text, KINDS).reason == "refused"
    enrich._count("summary", "error", "refused")
    enrich._spend("tags", 0.004)
    capture = otlp.finish()
    spans = sorted(
        (s for s in capture.spans() if s.name.startswith(("chat", "decisions"))),
        key=lambda s: s.start_time_unix_nano,
    )
    assert [s.name for s in spans] == ["chat gpt-6-luna", "decisions gpt-6-luna", "chat gpt-6-luna"]
    assert all(s.kind == s.SPAN_KIND_CLIENT and not s.events for s in spans)
    assert attrs(spans[0].attributes) == {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "openai-compatible",
        "gen_ai.request.model": "gpt-6-luna",
        "gen_ai.usage.input_tokens": 1200,
        "gen_ai.usage.output_tokens": 900,
        "gen_ai.usage.cache_read.input_tokens": 200,
        "gen_ai.usage.reasoning.output_tokens": 700,
        "agent_history.outcome": "success",
    }
    assert attrs(spans[1].attributes)["gen_ai.operation.name"] == "decisions"
    failed = attrs(spans[2].attributes)
    assert failed["error.type"] == "refused" and failed["agent_history.outcome"] == "error"
    assert spans[2].status.code == spans[2].status.STATUS_CODE_ERROR
    metrics = capture.metrics()
    assert {"gen_ai.client.operation.duration", "gen_ai.client.token.usage"} <= set(metrics)
    steps = metrics["agent_history.enrich.steps"].sum.data_points
    assert [attrs(p.attributes) for p in steps] == [
        {
            "agent_history.enrich.step": "summary",
            "agent_history.outcome": "error",
            "error.type": "refused",
        }
    ]
    cost = metrics["agent_history.enrich.cost"].sum.data_points
    assert [(attrs(p.attributes), round(p.as_double, 6)) for p in cost] == [
        ({"agent_history.enrich.step": "tags"}, 0.004)
    ]
    text = capture.every_text()
    for marker in (
        "synthetic-content-marker",
        "prompt-marker",
        "topic-marker",
        "gateway.invalid",
        "synthetic-token",
        SUMMARY["title"],
    ):
        assert marker not in text
    telemetry.shutdown()
