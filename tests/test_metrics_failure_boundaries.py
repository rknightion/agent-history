"""Inert failures at the collector and catalogue transaction boundaries."""

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_history import telemetry
from agent_history.metrics import Family
from agent_history.metrics.archive import ArchiveCollector
from agent_history.metrics.catalogue import TOKEN_QUERY, CatalogueCollector, gauge, loop_health
from agent_history.metrics.collection import Collection, State
from agent_history.metrics.self import SelfCollector

RAW = "opaque adapter detail"
KEEP = gauge("fixture_healthy", "Healthy sibling.", 7)
DROP = gauge("fixture_partial", "Incomplete result.", 9)


class OpaqueFailure(Exception):
    """Ordinary failure without a known filesystem, SQL or data exception type."""


def fail(*_args, **_kwargs):
    raise OpaqueFailure(RAW)


@pytest.mark.parametrize("section", ["storage", "archive"])
def test_archive_keeps_the_other_section(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, section: str
) -> None:
    archive = ArchiveCollector(None, None, None, None)
    healthy_tiers = {"hot": {"example.jsonl": (7, 1)}, "cold": {}}
    empty_tiers = {"hot": {}, "cold": {}}

    def collect_archive(by_tier):
        assert by_tier == (empty_tiers if section == "storage" else healthy_tiers)
        return [KEEP]

    monkeypatch.setattr(
        archive, "_storage", fail if section == "storage" else lambda: ([KEEP], healthy_tiers)
    )
    monkeypatch.setattr(archive, "_archive", fail if section == "archive" else collect_archive)
    output = Collection([archive, SelfCollector()], State(tmp_path)).metrics()

    sibling = "archive" if section == "storage" else "storage"
    assert f'agent_sessions_metrics_section_success{{section="{sibling}"}} 1' in output
    assert f'agent_sessions_metrics_section_success{{section="{section}"}} 0' in output
    assert "agent_sessions_metrics_collection_success 0\n" in output
    assert "fixture_healthy 7\n" in output
    assert RAW not in output


class TransactionStub:
    def __init__(self, failure: str):
        self.failure = failure
        self.active = False
        self.events: list[str] = []

    @contextmanager
    def transaction(self) -> Generator[None]:
        assert not self.active
        self.active = True
        self.events.append("begin")
        try:
            yield
            if self.failure == "commit":
                fail()
        except OpaqueFailure:
            self.events.append("rollback")
            raise
        else:
            self.events.append("commit")
        finally:
            self.active = False

    def execute(self, query: str, _params=()):
        assert self.active
        if self.failure == "token" and query == TOKEN_QUERY:
            fail()
        if self.failure == "reuse" and query.startswith("SELECT 1 FROM ah."):
            fail()


def test_failed_token_transaction_forces_recomputation() -> None:
    collector = CatalogueCollector("unused")
    conn = TransactionStub("")
    collector._tokens = {"sources": ((1, 0, 0, 0),)}
    result = []
    with collector.section(conn, result, "sources"):
        result.append(DROP)
    assert "sources" in collector.cache

    conn.failure = "token"
    collector._tokens = collector.read_tokens(conn)
    assert collector._tokens == {}
    result = []
    with collector.section(conn, result, "sources") as gate:
        assert not gate.reused
        result.append(KEEP)
    assert result == [KEEP]
    assert "sources" not in collector.cache
    assert conn.events == ["begin", "commit", "begin", "rollback", "begin", "commit"]


@pytest.mark.parametrize("failure", ["dependencies", "reuse", "body", "commit"])
def test_failed_catalogue_section_yields_then_rolls_back_and_drops_cache(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    collector = CatalogueCollector("unused", min_interval=0)
    conn = TransactionStub("")
    monkeypatch.setattr(loop_health, "dependencies", lambda _conn: ())
    collector._tokens = {"loop_health": ((1, 0, 0, 0),)}
    cached = []
    with collector.section(conn, cached, "loop_health"):
        cached.append(DROP)
    assert "loop_health" in collector.cache

    result = [KEEP]
    conn.failure = failure
    if failure != "reuse":
        collector._tokens = {"loop_health": ((1, 1, 0, 0),)}
        monkeypatch.setattr(
            loop_health, "dependencies", fail if failure == "dependencies" else lambda _conn: (1,)
        )
    with collector.section(conn, result, "loop_health") as gate:
        # Even pre-body failures yield to the caller with the transaction still open.
        assert conn.active
        assert gate.reused == (failure in {"dependencies", "reuse"})
        if not gate.reused:
            result.append(DROP)
            if failure == "body":
                fail()
    assert result == [KEEP]
    assert "loop_health" not in collector.cache
    assert collector.section_health["catalogue_loop_health"][1]
    assert conn.events[-2:] == ["begin", "rollback"]

    conn.failure = ""
    with collector.section(conn, result, "refresh"):
        result.append(gauge("fixture_later", "Later section.", 3))
    assert result[1].name == "fixture_later"
    assert conn.events[-2:] == ["begin", "commit"]


class BrokenCollector:
    name = "efficiency"

    def collect(self) -> Iterator[Family]:
        yield DROP
        fail()


class HealthyCollector:
    name = "healthy"

    def collect(self) -> tuple[Family, ...]:
        return (KEEP,)


class SpanRecorder:
    def __init__(self):
        self.attributes: dict[str, object] = {}

    def set_attributes(self, attributes: dict[str, object]) -> None:
        self.attributes.update(attributes)


class TracerRecorder:
    def __init__(self):
        self.spans: list[tuple[str, SpanRecorder]] = []

    @contextmanager
    def start_as_current_span(
        self,
        name: str,
        *,
        record_exception: bool,
        set_status_on_exception: bool,
        attributes: dict[str, object],
    ) -> Generator[SpanRecorder]:
        assert not record_exception and not set_status_on_exception
        span = SpanRecorder()
        span.set_attributes(attributes)
        self.spans.append((name, span))
        yield span


def test_collection_discards_partial_generator_and_keeps_error_opaque(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tracer = TracerRecorder()
    monkeypatch.setattr(telemetry, "tracer", lambda: tracer)
    output = Collection(
        [BrokenCollector(), HealthyCollector(), SelfCollector()], State(tmp_path)
    ).metrics()
    assert "fixture_healthy 7\n" in output
    assert "fixture_partial" not in output
    assert 'agent_sessions_metrics_section_success{section="efficiency"} 0\n' in output
    assert 'agent_sessions_metrics_section_success{section="healthy"} 1\n' in output
    assert "agent_sessions_metrics_collection_success 0\n" in output
    expected = {"agent_history.outcome": "error", "error.type": "error"}
    assert tracer.spans[0][1].attributes == expected
    assert tracer.spans[1][1].attributes == {"agent_history.collector": "efficiency", **expected}
    assert RAW not in output + caplog.text


def test_counter_state_rejects_non_object_with_fixed_value_error(tmp_path: Path) -> None:
    (tmp_path / "counters.json").write_text('["opaque adapter detail"]')
    with pytest.raises(ValueError, match="^invalid counter state$"):
        State(tmp_path)
